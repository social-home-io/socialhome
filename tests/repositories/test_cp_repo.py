"""Tests for :class:`SqliteCpRepo` — the guardian-block reads (§CP.F2)."""

from __future__ import annotations

import pytest

from socialhome.domain.errors import CodedError
from socialhome.repositories.cp_repo import (
    SqliteCpRepo,
    guardian_block_counterparts_sql,
)


@pytest.fixture
async def repo(db):
    for name, protected in (("kid", 1), ("bob", 0), ("sis", 1), ("amy", 0)):
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name,"
            " child_protection_enabled) VALUES(?,?,?,?)",
            (name, f"u-{name}", name.title(), protected),
        )
    r = SqliteCpRepo(db)
    await r.block_user(
        minor_user_id="u-kid", blocked_user_id="u-bob", blocked_by="u-amy"
    )
    await r.block_user(
        minor_user_id="u-kid", blocked_user_id="remote-rex", blocked_by="u-amy"
    )
    return r


async def test_blocked_pair_holds_in_both_directions(repo):
    assert await repo.is_blocked_pair("u-kid", "u-bob")
    assert await repo.is_blocked_pair("u-bob", "u-kid")
    assert await repo.is_blocked_pair("remote-rex", "u-kid")


async def test_unrelated_pairs_are_not_blocked(repo):
    assert not await repo.is_blocked_pair("u-kid", "u-amy")
    assert not await repo.is_blocked_pair("u-bob", "u-amy")
    assert not await repo.is_blocked_pair("u-sis", "u-bob")


async def test_counterparts_cover_both_sides(repo):
    assert await repo.list_block_counterparts("u-kid") == frozenset(
        {"u-bob", "remote-rex"}
    )
    assert await repo.list_block_counterparts("u-bob") == frozenset({"u-kid"})
    assert await repo.list_block_counterparts("u-amy") == frozenset()


async def test_a_block_counts_only_while_the_account_is_protected(repo, db):
    await repo.disable_protection("kid")
    assert not await repo.is_blocked_pair("u-kid", "u-bob")
    assert await repo.list_block_counterparts("u-bob") == frozenset()
    assert await repo.list_block_counterparts("u-kid") == frozenset()
    # The block itself is kept for when protection comes back.
    assert await repo.is_blocked_for_minor("u-kid", "u-bob")


async def test_unblock_clears_the_pair(repo):
    await repo.unblock_user(minor_user_id="u-kid", blocked_user_id="u-bob")
    assert not await repo.is_blocked_pair("u-bob", "u-kid")
    assert await repo.list_block_counterparts("u-kid") == frozenset({"remote-rex"})


async def test_blocks_someone_homed_on_a_household(repo, db):
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES('peer-x', 'X', ?, 'k1', 'k2',"
        " 'https://x/wh', 'wh-x', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES('remote-rex', 'peer-x', 'rex', 'Rex')"
    )
    assert await repo.blocks_someone_homed_on("peer-x")
    assert await repo.blocks_someone_homed_on("peer-x", minor_user_id="u-kid")
    assert not await repo.blocks_someone_homed_on("peer-x", minor_user_id="u-sis")
    assert not await repo.blocks_someone_homed_on("peer-other")
    await repo.disable_protection("kid")
    assert not await repo.blocks_someone_homed_on("peer-x")


async def test_counterparts_sql_takes_an_outer_column(repo, db):
    rows = await db.fetchall(
        "SELECT u.username FROM users u WHERE 'u-bob' IN ("
        + guardian_block_counterparts_sql("u.user_id")
        + ")"
    )
    assert [r["username"] for r in rows] == ["kid"]


async def _pair(
    db, iid: str, *, status: str = "confirmed", via=None, source: str = "manual"
) -> None:
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, relay_via)"
        " VALUES(?, 'P', 'aa', 'k', 'k', 'https://x', ?, ?, ?, ?)",
        (iid, f"wh-{iid}", status, source, via),
    )


async def test_remote_instance_status_reads_whether_the_household_sees_the_user(
    repo, db
):
    """The DM rule (§CP.F3, owner 2026-12-02): a paired household may
    message a protected account it is allowed to see. The read carries the
    per-pair visibility for that one account; how the pair came about (QR
    or the §11 trust relay) no longer matters. No row: hidden for a
    protected account until an admin allows it (owner 2026-12-02),
    visible for an adult."""
    await _pair(db, "qr-iid")
    await _pair(db, "intro-iid", via="introducer-iid")
    await db.enqueue(
        "INSERT INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES('qr-iid', 'u-kid', 0), ('intro-iid', 'u-kid', 1)"
    )
    assert await repo.get_remote_instance_status("qr-iid", user_id="u-kid") == {
        "status": "confirmed",
        "source": "manual",
        "visible": False,
    }
    assert await repo.get_remote_instance_status("intro-iid", user_id="u-kid") == {
        "status": "confirmed",
        "source": "manual",
        "visible": True,
    }
    # No row: a protected account (Sis) is hidden, an adult (Bob) visible.
    status = await repo.get_remote_instance_status("qr-iid", user_id="u-sis")
    assert status is not None and status["visible"] is False
    status = await repo.get_remote_instance_status("qr-iid", user_id="u-bob")
    assert status is not None and status["visible"] is True
    assert await repo.get_remote_instance_status("nope", user_id="u-kid") is None


async def _allows(db, user_id: str) -> set[tuple[str, int]]:
    rows = await db.fetchall(
        "SELECT instance_id, visible FROM peer_user_visibility WHERE user_id=?",
        (user_id,),
    )
    return {(r["instance_id"], int(r["visible"])) for r in rows}


async def test_turning_protection_on_keeps_what_existing_pairs_see(repo, db):
    """Owner 2026-12-03: existing pairs keep what they see. Protecting an
    adult writes the allow that "no row" meant on every pair confirmed now;
    an allow and a hide stay as they were. A pair still pending, or made
    later, starts hidden."""
    await _pair(db, "p1")
    await _pair(db, "p2")
    await _pair(db, "p3")
    await _pair(db, "later", status="pending_sent")
    await db.enqueue(
        "INSERT INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES('p1', 'u-bob', 1), ('p2', 'u-bob', 0), ('p1', 'u-amy', 1)"
    )
    await repo.enable_protection(
        minor_username="bob", declared_age=9, date_of_birth=None
    )
    assert await _allows(db, "u-bob") == {("p1", 1), ("p2", 0), ("p3", 1)}
    assert await _allows(db, "u-amy") == {("p1", 1)}
    await db.enqueue("UPDATE remote_instances SET status='confirmed' WHERE id='later'")
    status = await repo.get_remote_instance_status("later", user_id="u-bob")
    assert status is not None and status["visible"] is False


async def test_a_space_seat_gets_no_allow_so_its_upgrade_starts_hidden(repo, db):
    """A space seat isn't a pair: protecting her writes no switch there, so
    when the seat becomes a pair (upgraded in place) she starts hidden."""
    await _pair(db, "seat", source="space_session")
    await repo.enable_protection(
        minor_username="bob", declared_age=9, date_of_birth=None
    )
    assert await _allows(db, "u-bob") == set()
    await db.enqueue("UPDATE remote_instances SET source='manual' WHERE id='seat'")
    status = await repo.get_remote_instance_status("seat", user_id="u-bob")
    assert status is not None and status["visible"] is False


async def test_re_saving_a_protected_account_keeps_its_allows(repo, db):
    """Updating an already protected account (its age) is not protection
    turning on: an allow an admin gave the child stays, and a household
    paired while she was protected (no row) stays hidden."""
    await _pair(db, "p1")
    await _pair(db, "new")
    await db.enqueue(
        "INSERT INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES('p1', 'u-kid', 1)"
    )
    await repo.enable_protection(
        minor_username="kid", declared_age=10, date_of_birth=None
    )
    assert await _allows(db, "u-kid") == {("p1", 1)}


async def test_is_admin_takes_one_definition_of_active(db):
    for name, extra in (
        ("ok", ""),
        ("gone", ", state='inactive'"),
        ("half", ", deleted_at='2026-01-01T00:00:00+00:00'"),
    ):
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name, is_admin)"
            " VALUES(?,?,?,1)",
            (name, f"u-{name}", name),
        )
        if extra:
            await db.enqueue(f"UPDATE users SET {extra[2:]} WHERE username=?", (name,))
    r = SqliteCpRepo(db)
    assert [await r.is_admin(f"u-{n}") for n in ("ok", "gone", "half")] == [
        True,
        False,
        False,
    ]


async def test_protecting_the_last_admin_answers_a_coded_error(db):
    """Fable 5: only a race gets here (the service refuses an admin first);
    the trigger's abort is a coded refusal, not a raw IntegrityError."""
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('boss', 'u-boss', 'Boss', 1)"
    )
    with pytest.raises(CodedError):
        await SqliteCpRepo(db).enable_protection(
            minor_username="boss", declared_age=15, date_of_birth=None
        )
