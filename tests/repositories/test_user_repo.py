"""Tests for socialhome.repositories.user_repo."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import orjson
import pytest

from socialhome.domain.errors import AdminCannotBeProtectedError
from socialhome.domain.user import RemoteUser, UserStatus


@pytest.fixture
async def env(tmp_dir):
    """Minimal env with a user repo over a real SQLite database."""
    from socialhome.crypto import derive_instance_id, generate_identity_keypair
    from socialhome.db.database import AsyncDatabase
    from socialhome.infrastructure.event_bus import EventBus
    from socialhome.repositories.user_repo import SqliteUserRepo
    from socialhome.services.user_service import UserService

    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )

    class Env:
        pass

    e = Env()
    e.db = db
    e.kp = kp
    e.user_repo = SqliteUserRepo(db)
    e.user_svc = UserService(
        e.user_repo, EventBus(), own_instance_public_key=kp.public_key
    )
    yield e
    await db.shutdown()


async def test_save_and_get_by_username(env):
    """A provisioned user can be retrieved by username."""
    u = await env.user_svc.provision(username="alice", display_name="Alice")
    got = await env.user_repo.get("alice")
    assert got is not None
    assert got.user_id == u.user_id


async def test_save_persists_and_reads_back_identity_anchor(env):
    """The repo round-trips the identity_anchor column on a saved User."""
    from socialhome.domain.user import User

    await env.user_repo.save(
        User(
            user_id="uid-anchored",
            username="anchored",
            display_name="Anchored",
            identity_anchor="deadbeefdeadbeef" * 4,
        )
    )
    got = await env.user_repo.get("anchored")
    assert got is not None
    assert got.identity_anchor == "deadbeefdeadbeef" * 4
    # And it landed in the column, not just the dataclass.
    row = await env.db.fetchone(
        "SELECT identity_anchor FROM users WHERE username=?",
        ("anchored",),
    )
    assert row["identity_anchor"] == "deadbeefdeadbeef" * 4


async def test_set_user_identity_key_persists_both_halves(env):
    """set_user_identity_key writes the public + KEK-wrapped private columns."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    await env.user_repo.set_user_identity_key(
        "alice",
        public_key_hex="ab" * 32,
        private_key_wrapped="wrapped-seed",
    )
    row = await env.db.fetchone(
        "SELECT user_identity_public_key, user_identity_private_key "
        "FROM users WHERE username=?",
        ("alice",),
    )
    assert row["user_identity_public_key"] == "ab" * 32
    assert row["user_identity_private_key"] == "wrapped-seed"


async def test_get_missing_user_returns_none(env):
    """Getting a non-existent username returns None."""
    got = await env.user_repo.get("nobody")
    assert got is None


async def test_get_user_identity_keypair_roundtrips_decrypted_seed(env):
    """get_user_identity_keypair returns the raw (public, private-seed) bytes,
    decrypting the KEK-wrapped private column via the attached key_manager."""
    import os

    from socialhome.crypto import generate_identity_keypair
    from socialhome.infrastructure.key_manager import KeyManager

    km = KeyManager(os.urandom(32))
    env.user_repo.attach_key_manager(km)
    await env.user_svc.provision(username="alice", display_name="Alice")

    kp = generate_identity_keypair()
    await env.user_repo.set_user_identity_key(
        "alice",
        public_key_hex=kp.public_key.hex(),
        private_key_wrapped=km.encrypt(kp.private_key),
    )

    got = await env.user_repo.get_user_identity_keypair("alice")
    assert got is not None
    public_key, private_seed = got
    assert public_key == kp.public_key
    assert private_seed == kp.private_key


async def test_get_user_identity_keypair_none_when_unminted(env):
    """A user with no identity columns (NULL) returns None — never a partial
    or crashing result."""
    import os

    from socialhome.infrastructure.key_manager import KeyManager

    env.user_repo.attach_key_manager(KeyManager(os.urandom(32)))
    # Provision WITHOUT a key_manager on the service so no key is minted.
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name, state) VALUES(?,?,?,?)",
        ("bob", "u-bob", "Bob", "active"),
    )
    assert await env.user_repo.get_user_identity_keypair("bob") is None
    assert await env.user_repo.get_user_identity_keypair("nobody") is None


async def test_get_user_identity_keypair_requires_key_manager(env):
    """Without an attached KEK the getter raises — never returns a wrapped
    blob masquerading as a seed."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    await env.user_repo.set_user_identity_key(
        "alice",
        public_key_hex="ab" * 32,
        private_key_wrapped="wrapped",
    )
    with pytest.raises(RuntimeError):
        await env.user_repo.get_user_identity_keypair("alice")


async def test_list_active_users(env):
    """list_active returns all users with active state."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    await env.user_svc.provision(username="bob", display_name="Bob")
    users = await env.user_svc.list_active()
    assert len(users) == 2


async def test_get_by_user_id(env):
    """get_by_user_id returns the user for a known user_id."""
    u = await env.user_svc.provision(username="alice", display_name="Alice")
    got = await env.user_svc.get_by_user_id(u.user_id)
    assert got.username == "alice"


async def test_get_by_external_id_scoped_to_ha_source(env):
    """get_by_external_id resolves an HA-source row by external_id and
    ignores rows with the same external_id under a non-ha source."""
    from socialhome.crypto import derive_user_id

    # An HA user with a stable external_id.
    pk = env.kp.public_key
    await env.db.enqueue(
        "INSERT INTO users(user_id, username, display_name, is_admin,"
        " created_at, source, external_id, identity_anchor)"
        " VALUES(?,?,?,1,?,'ha',?,?)",
        (
            derive_user_id(pk, "haguy"),
            "haguy",
            "HA",
            "2026-01-01T00:00:00+00:00",
            "ha-x",
            "haguy",
        ),
    )
    got = await env.user_repo.get_by_external_id("ha-x")
    assert got is not None and got.username == "haguy"

    # Unknown external_id → None.
    assert await env.user_repo.get_by_external_id("nope") is None

    # A manual row carrying the same external_id is NOT matched.
    await env.db.enqueue(
        "INSERT INTO users(user_id, username, display_name, is_admin,"
        " created_at, source, external_id, identity_anchor)"
        " VALUES(?,?,?,0,?,'manual',?,?)",
        (
            derive_user_id(pk, "manualguy"),
            "manualguy",
            "M",
            "2026-01-01T00:00:00+00:00",
            "ha-manual",
            "anchor",
        ),
    )
    assert await env.user_repo.get_by_external_id("ha-manual") is None


async def test_provision_persists_handle_equal_to_username(env):
    """provision writes handle == username into the column."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    row = await env.db.fetchone("SELECT handle FROM users WHERE username=?", ("alice",))
    assert row["handle"] == "alice"
    got = await env.user_repo.get("alice")
    assert got is not None and got.handle == "alice"


async def test_get_by_handle_is_case_insensitive(env):
    """get_by_handle resolves regardless of case."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    got = await env.user_repo.get_by_handle("ALICE")
    assert got is not None and got.username == "alice"
    assert await env.user_repo.get_by_handle("nope") is None


async def test_set_handle_persists(env):
    """set_handle writes the new handle to the row."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    await env.user_repo.set_handle("alice", "ali")
    got = await env.user_repo.get("alice")
    assert got is not None and got.handle == "ali"
    # And resolvable by the new handle, case-insensitively.
    by_handle = await env.user_repo.get_by_handle("ALI")
    assert by_handle is not None and by_handle.username == "alice"


async def test_list_blocked_returns_newest_first(env):
    """list_blocked returns (blocked_user_id, blocked_at) ordered desc."""
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    b = await env.user_svc.provision(username="bob", display_name="Bob")
    c = await env.user_svc.provision(username="carol", display_name="Carol")

    # Force differentiable timestamps so the ORDER BY is meaningful.
    await env.db.enqueue(
        "INSERT INTO user_blocks(blocker_user_id, blocked_user_id, blocked_at) "
        "VALUES(?, ?, ?)",
        (a.user_id, b.user_id, "2026-01-01T00:00:00Z"),
    )
    await env.db.enqueue(
        "INSERT INTO user_blocks(blocker_user_id, blocked_user_id, blocked_at) "
        "VALUES(?, ?, ?)",
        (a.user_id, c.user_id, "2026-02-01T00:00:00Z"),
    )

    blocked = await env.user_repo.list_blocked(a.user_id)
    assert [bid for bid, _ in blocked] == [c.user_id, b.user_id]
    assert blocked[0][1] == "2026-02-01T00:00:00Z"


async def test_list_blocked_empty(env):
    """list_blocked is [] when nobody is blocked."""
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    assert await env.user_repo.list_blocked(a.user_id) == []


# ── Follows (§Momentum) ──────────────────────────────────────────────


async def test_follow_unfollow_roundtrip(env):
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    b = await env.user_svc.provision(username="bob", display_name="Bob")
    assert not await env.user_repo.is_following(a.user_id, b.user_id)
    await env.user_repo.follow(a.user_id, b.user_id)
    assert await env.user_repo.is_following(a.user_id, b.user_id)
    await env.user_repo.unfollow(a.user_id, b.user_id)
    assert not await env.user_repo.is_following(a.user_id, b.user_id)


async def test_follow_self_rejected(env):
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    import pytest as _pt

    with _pt.raises(ValueError):
        await env.user_repo.follow(a.user_id, a.user_id)


async def test_follow_is_idempotent(env):
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    b = await env.user_svc.provision(username="bob", display_name="Bob")
    await env.user_repo.follow(a.user_id, b.user_id)
    await env.user_repo.follow(a.user_id, b.user_id)  # no-op
    rows = await env.user_repo.list_following(a.user_id)
    assert len(rows) == 1


async def test_list_following_newest_first(env):
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    b = await env.user_svc.provision(username="bob", display_name="Bob")
    c = await env.user_svc.provision(username="carol", display_name="Carol")
    await env.db.enqueue(
        "INSERT INTO user_follows(follower_user_id, followed_user_id, created_at) "
        "VALUES(?, ?, ?)",
        (a.user_id, b.user_id, "2026-01-01T00:00:00Z"),
    )
    await env.db.enqueue(
        "INSERT INTO user_follows(follower_user_id, followed_user_id, created_at) "
        "VALUES(?, ?, ?)",
        (a.user_id, c.user_id, "2026-02-01T00:00:00Z"),
    )
    following = await env.user_repo.list_following(a.user_id)
    assert [uid for uid, _ in following] == [c.user_id, b.user_id]


async def test_get_remote_by_member_roundtrip(env):
    """``RemoteConversationMember`` carries ``(instance_id, remote_username)``
    rather than the global ``user_id``, so the DM list / members endpoints
    need a side index on ``remote_users`` to enrich a roster row with the
    peer's display_name + picture hash."""
    from socialhome.domain.user import RemoteUser

    # ``remote_users.instance_id`` has a FK to ``remote_instances``; seed
    # the parent row first so the upsert doesn't rollback.
    await env.db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk, key_self_to_remote,
               key_remote_to_self, remote_inbox_url, local_inbox_id,
               status, source
           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "peer-b",
            "Peer B",
            "00" * 32,
            "k1",
            "k2",
            "https://peer-b.example/federation/inbox/x",
            "local-inbox",
            "confirmed",
            "manual",
        ),
    )
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="uid-brother-remote",
            instance_id="peer-b",
            remote_username="brother",
            display_name="Brother",
            picture_hash="0a1b2c3d4e5f6a7b",
        ),
    )
    got = await env.user_repo.get_remote_by_member("peer-b", "brother")
    assert got is not None
    assert got.user_id == "uid-brother-remote"
    assert got.display_name == "Brother"
    assert got.picture_hash == "0a1b2c3d4e5f6a7b"
    # Lookup with the wrong instance OR wrong username returns None —
    # the index is on the composite, not either half alone.
    assert await env.user_repo.get_remote_by_member("peer-x", "brother") is None
    assert await env.user_repo.get_remote_by_member("peer-b", "sister") is None


async def _seed_peer(env, iid: str = "peer-b") -> None:
    await env.db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk, key_self_to_remote,
               key_remote_to_self, remote_inbox_url, local_inbox_id,
               status, source
           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            iid,
            "Peer",
            "00" * 32,
            "k1",
            "k2",
            "https://x/inbox",
            "li",
            "confirmed",
            "manual",
        ),
    )


async def test_set_remote_status_persists_and_survives_profile_upsert(env):
    """``USER_STATUS_UPDATED`` caches the status on the row; a later
    ``USER_UPDATED`` profile upsert (which carries no status) keeps it,
    and ``None`` clears it."""
    await _seed_peer(env)
    ru = RemoteUser(
        user_id="ru-1", instance_id="peer-b", remote_username="bob", display_name="Bob"
    )
    await env.user_repo.upsert_remote(ru)
    blob = UserStatus(emoji="🌴", text="Away").to_json()
    await env.user_repo.set_remote_status("ru-1", blob)
    assert (await env.user_repo.get_remote("ru-1")).status_json == blob

    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="ru-1",
            instance_id="peer-b",
            remote_username="bob",
            display_name="Bobby",
            bio="new bio",
        )
    )
    got = await env.user_repo.get_remote("ru-1")
    assert got.display_name == "Bobby"
    assert got.bio == "new bio"
    assert got.status_json == blob

    await env.user_repo.set_remote_status("ru-1", None)
    assert (await env.user_repo.get_remote("ru-1")).status_json is None
    # Unknown user: silent no-op.
    await env.user_repo.set_remote_status("nobody", blob)


async def test_set_remote_user_identity_key_persists_verified_key(env):
    """``set_remote_user_identity_key`` stores the verified per-user identity
    public key on the ``remote_users`` row without disturbing the rest of it."""
    from socialhome.domain.user import RemoteUser

    await env.db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk, key_self_to_remote,
               key_remote_to_self, remote_inbox_url, local_inbox_id,
               status, source
           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "peer-c",
            "Peer C",
            "11" * 32,
            "k1",
            "k2",
            "https://peer-c.example/federation/inbox/x",
            "local-inbox",
            "confirmed",
            "manual",
        ),
    )
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="uid-remote-c",
            instance_id="peer-c",
            remote_username="carol",
            display_name="Carol",
        ),
    )

    await env.user_repo.set_remote_user_identity_key(
        "uid-remote-c", public_key_hex="cd" * 32
    )

    row = await env.db.fetchone(
        "SELECT user_identity_public_key, display_name FROM remote_users "
        "WHERE user_id=?",
        ("uid-remote-c",),
    )
    assert row["user_identity_public_key"] == "cd" * 32
    # The rest of the row is untouched.
    assert row["display_name"] == "Carol"
    # No anchor supplied → the column stays NULL.
    row2 = await env.db.fetchone(
        "SELECT identity_anchor FROM remote_users WHERE user_id=?",
        ("uid-remote-c",),
    )
    assert row2["identity_anchor"] is None


async def test_set_remote_user_identity_key_persists_anchor(env):
    """``set_remote_user_identity_key`` with an ``identity_anchor`` writes both
    the pubkey and the anchor column (proto v_26)."""
    from socialhome.domain.user import RemoteUser

    await env.db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk, key_self_to_remote,
               key_remote_to_self, remote_inbox_url, local_inbox_id,
               status, source
           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "peer-d",
            "Peer D",
            "22" * 32,
            "k1",
            "k2",
            "https://peer-d.example/federation/inbox/x",
            "local-inbox",
            "confirmed",
            "manual",
        ),
    )
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="uid-remote-d",
            instance_id="peer-d",
            remote_username="dave",
            display_name="Dave",
        ),
    )

    anchor = "11111111-2222-3333-4444-555555555555"
    await env.user_repo.set_remote_user_identity_key(
        "uid-remote-d", public_key_hex="ef" * 32, identity_anchor=anchor
    )
    row = await env.db.fetchone(
        "SELECT user_identity_public_key, identity_anchor FROM remote_users "
        "WHERE user_id=?",
        ("uid-remote-d",),
    )
    assert row["user_identity_public_key"] == "ef" * 32
    assert row["identity_anchor"] == anchor

    # A later anchor-less call (a v_25 re-publish) must NOT clobber the anchor.
    await env.user_repo.set_remote_user_identity_key(
        "uid-remote-d", public_key_hex="ab" * 32
    )
    row2 = await env.db.fetchone(
        "SELECT user_identity_public_key, identity_anchor FROM remote_users "
        "WHERE user_id=?",
        ("uid-remote-d",),
    )
    assert row2["user_identity_public_key"] == "ab" * 32
    assert row2["identity_anchor"] == anchor


async def test_get_user_identity_anchor_reads_column(env):
    """``get_user_identity_anchor`` returns the local user's anchor (uuid)."""
    from socialhome.domain.user import User

    await env.user_repo.save(
        User(
            user_id="uid-a",
            username="alice",
            display_name="Alice",
            identity_anchor="anchor-uuid-1",
        )
    )
    assert await env.user_repo.get_user_identity_anchor("alice") == "anchor-uuid-1"


async def test_get_user_identity_anchor_none_when_unknown_or_null(env):
    """Unknown username → None; a row with a NULL anchor → None."""
    assert await env.user_repo.get_user_identity_anchor("nobody") is None
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name, state, identity_anchor) "
        "VALUES(?,?,?,?,?)",
        ("bob", "u-bob", "Bob", "active", None),
    )
    assert await env.user_repo.get_user_identity_anchor("bob") is None


async def test_rename_username_cascades_and_updates_post_comments(env):
    """``rename_username`` renames the users row, lets the FK cascade carry
    child rows (presence), updates the non-FK ``post_comments.author``, and
    renames the ``platform_users`` standalone-login row."""
    u = await env.user_svc.provision(username="bob", display_name="Bob")
    # FK child that should cascade via ON UPDATE CASCADE.
    await env.db.enqueue(
        "INSERT INTO presence(username, entity_id, state) VALUES(?,?,?)",
        ("bob", "person.bob", "home"),
    )
    # Standalone-login row (cascades platform_tokens, but renamed directly).
    await env.db.enqueue(
        "INSERT INTO platform_users(username, display_name) VALUES(?,?)",
        ("bob", "Bob"),
    )
    # Non-FK comment author (plain username text column).
    await env.db.enqueue(
        "INSERT INTO feed_posts(id, author, type, content) VALUES(?,?,?,?)",
        ("post-1", u.user_id, "text", "hi"),
    )
    await env.db.enqueue(
        "INSERT INTO post_comments(id, post_id, author, type, content) "
        "VALUES(?,?,?,?,?)",
        ("c-1", "post-1", "bob", "text", "nice"),
    )

    await env.user_repo.rename_username("bob", "bobby")

    assert await env.user_repo.get("bob") is None
    renamed = await env.user_repo.get("bobby")
    assert renamed is not None
    assert renamed.user_id == u.user_id  # user_id unchanged

    pres = await env.db.fetchone(
        "SELECT username FROM presence WHERE entity_id=?", ("person.bob",)
    )
    assert pres["username"] == "bobby"

    pu = await env.db.fetchone(
        "SELECT username FROM platform_users WHERE display_name=?", ("Bob",)
    )
    assert pu["username"] == "bobby"

    com = await env.db.fetchone("SELECT author FROM post_comments WHERE id=?", ("c-1",))
    assert com["author"] == "bobby"


async def test_rename_username_noop_when_no_platform_user_row(env):
    """A user with no ``platform_users`` row (HA-style) renames cleanly."""
    await env.user_svc.provision(username="ada", display_name="Ada")
    await env.user_repo.rename_username("ada", "ada2")
    assert await env.user_repo.get("ada") is None
    assert await env.user_repo.get("ada2") is not None


async def test_rename_username_updates_locally_owned_space_owner(env):
    """Renaming a local space owner carries ``spaces.owner_username`` so
    owner-authority paths keep resolving the actor after the rename."""
    from socialhome.crypto import derive_instance_id

    self_iid = derive_instance_id(env.kp.public_key)
    await env.user_svc.provision(username="bob", display_name="Bob")
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?,?,?,?,?)",
        ("space-1", "Bob's Space", self_iid, "bob", "ab" * 32),
    )

    await env.user_repo.rename_username("bob", "bobby")

    row = await env.db.fetchone(
        "SELECT owner_username FROM spaces WHERE id=?", ("space-1",)
    )
    assert row["owner_username"] == "bobby"


async def test_rename_username_leaves_remote_owned_space_untouched(env):
    """A remote-owned space whose remote owner happens to share the local
    username is NOT touched (scoped to our own instance)."""
    await env.user_svc.provision(username="bob", display_name="Bob")
    # Remote owner coincidentally also named 'bob', on a different instance.
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?,?,?,?,?)",
        (
            "space-remote",
            "Remote Space",
            "REMOTEINSTANCEID00000000000000AA",
            "bob",
            "cd" * 32,
        ),
    )

    await env.user_repo.rename_username("bob", "bobby")

    row = await env.db.fetchone(
        "SELECT owner_username FROM spaces WHERE id=?", ("space-remote",)
    )
    assert row["owner_username"] == "bob"


# ── Move-out redirect (MO-1, migration 0044) ──────────────────────────────


async def _seed_remote_instance(env, instance_id: str) -> None:
    """Seed the ``remote_instances`` parent row a ``remote_users`` FK needs."""
    await env.db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk, key_self_to_remote,
               key_remote_to_self, remote_inbox_url, local_inbox_id,
               status, source
           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            instance_id,
            instance_id.title(),
            "00" * 32,
            "k1",
            "k2",
            f"https://{instance_id}.example/federation/inbox/x",
            f"local-inbox-{instance_id}",
            "confirmed",
            "manual",
        ),
    )


async def _seed_remote_user(env, *, user_id: str, instance_id: str) -> None:
    """Seed a ``remote_users`` row (parent instance first) for move tests."""
    from socialhome.domain.user import RemoteUser

    await _seed_remote_instance(env, instance_id)
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id=user_id,
            instance_id=instance_id,
            remote_username=user_id,
            display_name=user_id.title(),
        ),
    )


async def test_record_user_move_sets_redirect_and_resolves(env):
    """``record_user_move`` writes the forwarding pointer; ``get_move_link``
    returns the stored JSON and ``resolve_current_identity`` forwards the old
    id to the new identity."""
    await _seed_remote_user(env, user_id="old", instance_id="oi")
    await _seed_remote_user(env, user_id="new", instance_id="ni")

    await env.user_repo.record_user_move(
        old_user_id="old",
        new_user_id="new",
        new_instance_id="ni",
        issued_at="2026-06-16T12:00:00+00:00",
        move_link_json='{"to":"new"}',
    )

    assert await env.user_repo.get_move_link("old") == '{"to":"new"}'
    assert await env.user_repo.resolve_current_identity("old") == ("new", "ni")


async def test_record_user_move_is_monotonic_on_issued_at(env):
    """A second move with an OLDER ``issued_at`` is rejected (StaleMoveLink);
    a strictly-NEWER one wins and updates the redirect."""
    from socialhome.domain.move_errors import StaleMoveLink

    await _seed_remote_user(env, user_id="old", instance_id="oi")
    await _seed_remote_user(env, user_id="new", instance_id="ni")
    await _seed_remote_user(env, user_id="newer", instance_id="zi")

    await env.user_repo.record_user_move(
        old_user_id="old",
        new_user_id="new",
        new_instance_id="ni",
        issued_at="2026-06-16T12:00:00+00:00",
        move_link_json='{"to":"new"}',
    )

    # Older issued_at — rejected, redirect unchanged.
    with pytest.raises(StaleMoveLink):
        await env.user_repo.record_user_move(
            old_user_id="old",
            new_user_id="newer",
            new_instance_id="zi",
            issued_at="2026-06-16T11:00:00+00:00",
            move_link_json='{"to":"newer"}',
        )
    assert await env.user_repo.resolve_current_identity("old") == ("new", "ni")

    # Strictly newer issued_at — accepted, redirect updated.
    await env.user_repo.record_user_move(
        old_user_id="old",
        new_user_id="newer",
        new_instance_id="zi",
        issued_at="2026-06-16T13:00:00+00:00",
        move_link_json='{"to":"newer"}',
    )
    assert await env.user_repo.resolve_current_identity("old") == ("newer", "zi")


async def test_resolve_current_identity_walks_chain(env):
    """A chain A->B->C resolves the head to the tip identity."""
    await _seed_remote_user(env, user_id="A", instance_id="ai")
    await _seed_remote_user(env, user_id="B", instance_id="bi")
    await _seed_remote_user(env, user_id="C", instance_id="ci")

    await env.user_repo.record_user_move(
        old_user_id="A",
        new_user_id="B",
        new_instance_id="bi",
        issued_at="2026-06-16T12:00:00+00:00",
        move_link_json='{"to":"B"}',
    )
    await env.user_repo.record_user_move(
        old_user_id="B",
        new_user_id="C",
        new_instance_id="ci",
        issued_at="2026-06-16T12:30:00+00:00",
        move_link_json='{"to":"C"}',
    )

    assert await env.user_repo.resolve_current_identity("A") == ("C", "ci")


async def test_resolve_current_identity_unmoved_resolves_to_self(env):
    """An unmoved seeded user resolves to its own (user_id, instance_id)."""
    await _seed_remote_user(env, user_id="stay", instance_id="si")
    assert await env.user_repo.resolve_current_identity("stay") == ("stay", "si")


async def test_resolve_current_identity_unknown_returns_none(env):
    """An unknown user_id resolves to None."""
    assert await env.user_repo.resolve_current_identity("ghost") is None


async def test_get_remote_user_identity_pubkey_round_trips(env):
    """The stored verified P is returned hex→bytes; None when absent/unknown."""
    await _seed_remote_user(env, user_id="moverP", instance_id="siP")
    # No key stored yet → None.
    assert await env.user_repo.get_remote_user_identity_pubkey("moverP") is None
    await env.user_repo.set_remote_user_identity_key("moverP", public_key_hex="ab" * 32)
    got = await env.user_repo.get_remote_user_identity_pubkey("moverP")
    assert got == bytes.fromhex("ab" * 32)
    # Unknown user_id → None.
    assert await env.user_repo.get_remote_user_identity_pubkey("ghost") is None


async def _seed_peer_instance(env, instance_id: str = "peer-b") -> None:
    await env.db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk, key_self_to_remote,
               key_remote_to_self, remote_inbox_url, local_inbox_id,
               status, source
           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            instance_id,
            "Peer B",
            "00" * 32,
            "k1",
            "k2",
            "https://peer-b.example/federation/inbox/x",
            "local-inbox",
            "confirmed",
            "manual",
        ),
    )


async def test_upsert_remote_rebinds_a_stale_natural_key_row(env):
    """A peer that repaired its synthetic ``uid-<name>`` id re-broadcasts a
    NEW ``user_id`` under the SAME ``(instance_id, remote_username)``.

    That pair is UNIQUE and is *not* the ``ON CONFLICT(user_id)`` target, so a
    single-target upsert raised ``IntegrityError`` forever — the cached row
    could never learn the repaired id (migration 0049). The second conflict
    target rebinds the existing row onto the new id instead.
    """
    from socialhome.domain.user import RemoteUser

    await _seed_peer_instance(env)
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="uid-admin",
            instance_id="peer-b",
            remote_username="admin",
            display_name="Old Admin",
        ),
    )

    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="derivedadminid",
            instance_id="peer-b",
            remote_username="admin",
            display_name="Admin",
        ),
    )

    rows = await env.db.fetchall(
        "SELECT user_id, display_name FROM remote_users WHERE instance_id='peer-b'"
    )
    assert [(r["user_id"], r["display_name"]) for r in rows] == [
        ("derivedadminid", "Admin")
    ]
    got = await env.user_repo.get_remote_by_member("peer-b", "admin")
    assert got is not None and got.user_id == "derivedadminid"


async def test_upsert_remote_never_rehomes_a_cached_user(env):
    """A row cached for one household is never moved onto another one."""
    from socialhome.domain.user import RemoteUser

    await _seed_peer_instance(env, "peer-b")
    await env.db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES('peer-c', 'C', ?, 'k1', 'k2',"
        " 'https://c/wh', 'wh-c', 'confirmed', 'manual')",
        ("11" * 32,),
    )
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="u-x",
            instance_id="peer-b",
            remote_username="x",
            display_name="X",
        ),
    )
    await env.user_repo.upsert_remote(
        RemoteUser(
            user_id="u-x",
            instance_id="peer-c",
            remote_username="x",
            display_name="Forged",
        ),
    )
    got = await env.user_repo.get_remote("u-x")
    assert got is not None
    assert (got.instance_id, got.display_name) == ("peer-b", "X")


# ── API-token expiry (timestamp-shape regression) ──────────────────────────


def _expired_today_iso() -> str:
    """A tz-aware timestamp at the very start of the current UTC day.

    Always in the past, and always on the *same calendar date* as SQLite's
    ``datetime('now')`` — the only window where a raw TEXT compare went
    wrong ("T" 0x54 outranks " " 0x20 only once the date digits tie). Using
    it makes the regression fire deterministically rather than only when
    the wall clock happens to cooperate.
    """
    return f"{datetime.now(UTC).date().isoformat()}T00:00:00.000001+00:00"


async def _token_for(env, expires_at):
    """Provision a user and mint an API token with an exact expiry."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    user = await env.user_repo.get("alice")
    await env.user_repo.create_api_token(
        user.user_id, "hash-exp", "test", expires_at=expires_at
    )
    return user


async def test_expired_api_token_does_not_authenticate(env):
    """A token that expired an hour ago must not resolve to its user.

    Regression: ``api_tokens.expires_at`` is stored verbatim from the
    ``POST /api/me/tokens`` body — tz-aware ISO 8601 — and was compared as
    raw TEXT against SQLite's naive ``datetime('now')``. ``"T"`` (0x54)
    sorts above ``" "`` (0x20), so an expired bearer token kept
    authenticating for the rest of the UTC day it expired on.
    """
    await _token_for(env, _expired_today_iso())
    assert await env.user_repo.get_user_by_token_hash("hash-exp") is None


async def test_future_api_token_authenticates(env):
    """A token with an expiry in the future still resolves."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    user = await _token_for(env, future)
    got = await env.user_repo.get_user_by_token_hash("hash-exp")
    assert got is not None
    assert got.user_id == user.user_id


async def test_api_token_without_expiry_authenticates(env):
    """``expires_at IS NULL`` means the token never expires."""
    user = await _token_for(env, None)
    got = await env.user_repo.get_user_by_token_hash("hash-exp")
    assert got is not None
    assert got.user_id == user.user_id


async def test_api_token_non_utc_offset_expiry_is_converted(env):
    """A non-UTC offset is applied, not ignored.

    The wall-clock digits read as the future; the instant is in the past.
    """
    plus2 = timezone(timedelta(hours=2))
    past = datetime.fromisoformat(_expired_today_iso()).astimezone(plus2)
    await _token_for(env, past.isoformat())
    assert await env.user_repo.get_user_by_token_hash("hash-exp") is None


async def test_api_token_with_unparseable_expiry_fails_closed(env):
    """A malformed ``expires_at`` denies access rather than never expiring.

    ``datetime('not-a-date')`` is NULL, which fails the guard — the raw
    TEXT compare would have let any non-numeric string outrank
    ``datetime('now')`` and authenticate forever.
    """
    await _token_for(env, "whenever")
    assert await env.user_repo.get_user_by_token_hash("hash-exp") is None


async def test_list_with_expired_status(env):
    """Only rows whose ``status_expires_at`` is at/before ``now`` come back."""
    now = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
    for name in ("gone", "later", "forever", "blank"):
        await env.user_svc.provision(username=name, display_name=name)
    await env.user_svc.set_status("gone", text="a", clear_after="30m", now=now)
    await env.user_svc.set_status("later", text="b", clear_after="4h", now=now)
    await env.user_svc.set_status("forever", text="c", now=now)
    probe = (now + timedelta(hours=1)).isoformat(timespec="seconds")
    got = await env.user_repo.list_with_expired_status(probe)
    assert [u.username for u in got] == ["gone"]
    # Boundary: expiring exactly "now" counts as expired.
    exact = (now + timedelta(minutes=30)).isoformat(timespec="seconds")
    assert [
        u.username for u in await env.user_repo.list_with_expired_status(exact)
    ] == ["gone"]


async def test_revoke_api_token_for_user_only_revokes_the_owners_token(env):
    """The self-service revoke is scoped by ``user_id``: another user's id
    leaves the token live; the owner's id revokes it."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    await env.user_svc.provision(username="bob", display_name="Bob")
    alice = await env.user_repo.get("alice")
    bob = await env.user_repo.get("bob")
    tid = await env.user_repo.create_api_token(alice.user_id, "hash-own", "laptop")
    await env.user_repo.revoke_api_token_for_user(bob.user_id, tid)
    assert await env.user_repo.get_user_by_token_hash("hash-own") is not None
    await env.user_repo.revoke_api_token_for_user(alice.user_id, tid)
    assert await env.user_repo.get_user_by_token_hash("hash-own") is None


async def test_list_remote_by_ids_reads_a_roster_in_one_go(env):
    from socialhome.domain.user import RemoteUser

    await _seed_peer_instance(env, "peer-b")
    for uid in ("u-a", "u-b"):
        await env.user_repo.upsert_remote(
            RemoteUser(
                user_id=uid,
                instance_id="peer-b",
                remote_username=uid,
                display_name=uid.upper(),
            ),
        )
    got = await env.user_repo.list_remote_by_ids({"u-a", "u-b", "u-nobody"})
    assert sorted(r.user_id for r in got) == ["u-a", "u-b"]
    assert await env.user_repo.list_remote_by_ids(set()) == []


async def test_list_blockers_names_everyone_who_blocked_a_person(env):
    a = await env.user_svc.provision(username="alice", display_name="Alice")
    b = await env.user_svc.provision(username="bob", display_name="Bob")
    c = await env.user_svc.provision(username="carol", display_name="Carol")
    assert await env.user_repo.list_blockers(b.user_id) == frozenset()
    await env.user_repo.block(a.user_id, b.user_id)
    await env.user_repo.block(c.user_id, b.user_id)
    await env.user_repo.block(b.user_id, a.user_id)
    assert await env.user_repo.list_blockers(b.user_id) == {a.user_id, c.user_id}
    assert await env.user_repo.list_blockers(a.user_id) == {b.user_id}


async def test_touch_preference_entry_moves_only_an_existing_entry(env):
    """D10: activity on a muted post moves its stamp in one statement — and
    never brings back a mute that was removed meanwhile."""
    u = await env.user_svc.provision(username="tina", display_name="Tina")
    await env.user_svc.patch_preferences(
        "tina", {"notif_muted_posts": {"post:p1": "old"}, "theme": "dark"}
    )
    await env.user_repo.touch_preference_entry(
        u.user_id, "notif_muted_posts", "post:p1", "new"
    )
    await env.user_repo.touch_preference_entry(
        u.user_id, "notif_muted_posts", "post:gone", "new"
    )
    got = await env.user_repo.get("tina")
    assert '"post:p1":"new"' in got.preferences_json
    assert "post:gone" not in got.preferences_json
    assert '"theme":"dark"' in got.preferences_json


async def test_touch_preference_entry_refuses_odd_keys(env):
    with pytest.raises(ValueError):
        await env.user_repo.touch_preference_entry("u", 'a"b', "c", "v")
    with pytest.raises(ValueError):
        await env.user_repo.touch_preference_entry("u", "a", "c d", "v")


async def test_set_preference_key_replaces_one_key_only(env):
    """On this day settings are written in one statement: every other key
    of the blob stays."""
    u = await env.user_svc.provision(username="otto", display_name="Otto")
    await env.user_svc.patch_preferences("otto", {"theme": "dark", "locale": "de"})
    await env.user_repo.set_preference_key(
        u.user_id, "gallery_on_this_day", {"off": True, "excluded_albums": ["a"]}
    )
    got = await env.user_repo.get("otto")
    assert orjson.loads(got.preferences_json) == {
        "theme": "dark",
        "locale": "de",
        "gallery_on_this_day": {"off": True, "excluded_albums": ["a"]},
    }
    await env.user_repo.set_preference_key(u.user_id, "gallery_on_this_day", {})
    got = await env.user_repo.get("otto")
    assert orjson.loads(got.preferences_json)["gallery_on_this_day"] == {}


async def test_set_preference_key_starts_over_on_a_broken_blob(env):
    u = await env.user_svc.provision(username="bea", display_name="Bea")
    await env.db.enqueue(
        "UPDATE users SET preferences_json = ? WHERE user_id = ?",
        ("not json", u.user_id),
    )
    await env.user_repo.set_preference_key(u.user_id, "k", [1, 2])
    got = await env.user_repo.get("bea")
    assert orjson.loads(got.preferences_json) == {"k": [1, 2]}
    with pytest.raises(ValueError):
        await env.user_repo.set_preference_key(u.user_id, 'a"b', 1)


@pytest.mark.parametrize("protected_after_read", [True, False])
async def test_a_stale_save_never_writes_protection(env, protected_after_read):
    """Fable review: a profile save reads the row, then writes all of it. A
    protection toggle in between must survive the stale write — protection
    is written only by the child-protection repo, never by a user save."""
    from dataclasses import replace

    await env.user_svc.provision(username="kid", display_name="Kid")
    if not protected_after_read:
        await env.db.enqueue(
            "UPDATE users SET child_protection_enabled=1, is_minor=1,"
            " declared_age=12, date_of_birth='2014-01-01' WHERE username='kid'"
        )
    stale = await env.user_repo.get("kid")
    await env.db.enqueue(
        "UPDATE users SET child_protection_enabled=?, is_minor=?,"
        " declared_age=?, date_of_birth=? WHERE username='kid'",
        (1, 1, 12, "2014-01-01") if protected_after_read else (0, 0, None, None),
    )
    await env.user_repo.save(replace(stale, display_name="Kiddo"))
    row = await env.db.fetchone(
        "SELECT display_name, child_protection_enabled, is_minor, declared_age,"
        " date_of_birth FROM users WHERE username='kid'"
    )
    assert row["display_name"] == "Kiddo"
    expect = (1, 1, 12, "2014-01-01") if protected_after_read else (0, 0, None, None)
    assert (
        row["child_protection_enabled"],
        row["is_minor"],
        row["declared_age"],
        row["date_of_birth"],
    ) == expect


async def test_a_token_of_a_row_still_marked_deleted_is_refused(env):
    """One definition of active (``state='active' AND deleted_at IS NULL``,
    as ``User.is_active``): a row an older HAOS boot left half-reactivated
    signs nobody in."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    alice = await env.user_repo.get("alice")
    await env.user_repo.create_api_token(alice.user_id, "hash-half", "laptop")
    await env.db.enqueue(
        "UPDATE users SET deleted_at='2026-01-01T00:00:00+00:00' WHERE username='alice'"
    )
    assert await env.user_repo.get_user_by_token_hash("hash-half") is None


async def test_count_usable_admins(env):
    """Active (one definition), admin and not protected."""
    for name in ("a", "b", "c", "d", "e"):
        await env.user_svc.provision(username=name, display_name=name)
    await env.db.enqueue(
        "UPDATE users SET is_admin=1 WHERE username IN ('a','b','c','d')"
    )
    await env.db.enqueue("UPDATE users SET state='inactive' WHERE username='b'")
    await env.db.enqueue(
        "UPDATE users SET deleted_at='2026-01-01T00:00:00+00:00' WHERE username='c'"
    )
    # A legacy row that is both (inserted so; no update can make one).
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin,"
        " child_protection_enabled) VALUES('f', 'f-id', 'F', 1, 1)"
    )
    assert await env.user_repo.count_usable_admins() == 2  # a, d


async def test_a_racing_promotion_of_a_protected_row_answers_the_coded_error(env):
    """The service refuses first; a promotion racing a protection hits
    migration 0167's trigger and still answers ADMIN_PROTECTED (422), not
    a raw IntegrityError (500)."""
    await env.user_svc.provision(username="kid", display_name="Kid")
    await env.db.enqueue(
        "UPDATE users SET child_protection_enabled=1 WHERE username='kid'"
    )
    with pytest.raises(AdminCannotBeProtectedError):
        await env.user_repo.set_admin("kid", True)


async def _feed_token_for(env, username: str) -> str:
    """A space calendar feed link (``.ics`` URL token) of *username*."""
    user = await env.user_repo.get(username)
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp-feed', 'S', 'inst-x', ?, ?)",
        (username, "aabb" * 16),
    )
    await env.db.enqueue(
        "INSERT INTO space_calendar_feed_tokens(user_id, space_id, token_hash)"
        " VALUES(?, 'sp-feed', 'feed-hash')",
        (user.user_id,),
    )
    return user.user_id


async def _live_feed_tokens(env, user_id: str) -> int:
    return int(
        await env.db.fetchval(
            "SELECT COUNT(*) FROM space_calendar_feed_tokens"
            " WHERE user_id=? AND revoked_at IS NULL",
            (user_id,),
        )
    )


async def test_end_sessions_revokes_calendar_feed_links(env):
    """Final review N3: a feed link is a credential like a token — ending
    the sessions revokes it, so a reactivated person's old ``.ics`` URLs
    stay dead (coming back is a fresh start)."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    alice = await env.user_repo.get("alice")
    await env.user_repo.create_api_token(alice.user_id, "hash-a", "laptop")
    uid = await _feed_token_for(env, "alice")
    await env.user_repo.end_sessions(uid, "alice")
    assert await _live_feed_tokens(env, uid) == 0
    assert await env.user_repo.get_user_by_token_hash("hash-a") is None


async def test_deprovision_then_reactivate_brings_no_feed_link_back(env):
    await env.user_svc.provision(username="alice", display_name="Alice")
    await env.user_svc.provision(username="boss", display_name="Boss")
    await env.user_repo.set_admin("boss", True)
    uid = await _feed_token_for(env, "alice")
    await env.user_svc.deprovision("alice")
    await env.user_svc.provision(username="alice", display_name="Alice")
    assert (await env.user_repo.get("alice")).is_active()
    assert await _live_feed_tokens(env, uid) == 0


async def test_reactivate_revokes_tokens_in_the_same_write(env):
    """Final review N2: reactivating and revoking the tokens from before
    are one transaction — a token is never live on an active row in
    between."""
    await env.user_svc.provision(username="alice", display_name="Alice")
    alice = await env.user_repo.get("alice")
    await env.user_repo.create_api_token(alice.user_id, "hash-old", "laptop")
    await env.user_repo.soft_delete("alice")
    calls: list[str] = []
    real_enqueue = env.db.enqueue

    async def _spy(sql, *args, **kw):
        calls.append(sql)
        return await real_enqueue(sql, *args, **kw)

    env.db.enqueue = _spy
    try:
        await env.user_repo.reactivate("alice", is_admin=False)
    finally:
        env.db.enqueue = real_enqueue
    assert calls == []
    assert (await env.user_repo.get("alice")).is_active()
    assert await env.user_repo.get_user_by_token_hash("hash-old") is None
