"""Tests for RecoveryReconnectService — one-shot post-restore peer reconnect.

After a Recovery Kit restore + restart, peers still hold our OLD inbox URL.
On the FIRST boot after a restore the service fans ``URL_UPDATED`` out to every
confirmed peer, guarded by an instance_config marker so it runs exactly once.
"""

from __future__ import annotations

import io
import tarfile

import pytest

from socialhome.db.database import AsyncDatabase
from socialhome.repositories.instance_config_repo import SqliteInstanceConfigRepo
from socialhome.services import backup_service
from socialhome.services.backup_service import BACKUP_RESTORED_AT_KEY, BackupService
from socialhome.services.recovery_kit_service import RECOVERED_AT_KEY
from socialhome.services.recovery_reconnect_service import (
    RECONNECTED_AT_KEY,
    RecoveryReconnectService,
    restored_from_kit_alone,
)


async def _make_db(data_dir):
    db = AsyncDatabase(data_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    return db


async def _set(db, key, value):
    await db.enqueue(
        "INSERT INTO instance_config(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


async def _get(db, key):
    row = await db.fetchone("SELECT value FROM instance_config WHERE key=?", (key,))
    return None if row is None else row["value"]


class _UrlUpdateStub:
    def __init__(self, ret=3, raises=False):
        self.calls: list[dict] = []
        self._ret = ret
        self._raises = raises

    async def publish(self, *, new_inbox_base_url: str) -> int:
        self.calls.append({"new_inbox_base_url": new_inbox_base_url})
        if self._raises:
            raise RuntimeError("boom")
        return self._ret


class _AdapterStub:
    def __init__(self, base="https://new.example/inbox"):
        self._base = base

    async def get_federation_base(self) -> str | None:
        return self._base


@pytest.mark.asyncio
async def test_recovered_and_base_present_fans_out_and_marks(tmp_path):
    db = await _make_db(tmp_path)
    await _set(db, RECOVERED_AT_KEY, "2026-06-14T00:00:00+00:00")
    url_update = _UrlUpdateStub()
    adapter = _AdapterStub("https://new.example/inbox")
    svc = RecoveryReconnectService(SqliteInstanceConfigRepo(db), url_update, adapter)

    ran = await svc.maybe_reconnect()

    assert ran is True
    assert url_update.calls == [{"new_inbox_base_url": "https://new.example/inbox"}]
    assert await _get(db, RECONNECTED_AT_KEY) is not None
    await db.shutdown()


@pytest.mark.asyncio
async def test_not_recovered_does_nothing(tmp_path):
    db = await _make_db(tmp_path)
    url_update = _UrlUpdateStub()
    svc = RecoveryReconnectService(
        SqliteInstanceConfigRepo(db), url_update, _AdapterStub()
    )

    ran = await svc.maybe_reconnect()

    assert ran is False
    assert url_update.calls == []
    assert await _get(db, RECONNECTED_AT_KEY) is None
    await db.shutdown()


@pytest.mark.asyncio
async def test_already_reconnected_does_nothing(tmp_path):
    db = await _make_db(tmp_path)
    await _set(db, RECOVERED_AT_KEY, "2026-06-14T00:00:00+00:00")
    await _set(db, RECONNECTED_AT_KEY, "2026-06-14T01:00:00+00:00")
    url_update = _UrlUpdateStub()
    svc = RecoveryReconnectService(
        SqliteInstanceConfigRepo(db), url_update, _AdapterStub()
    )

    ran = await svc.maybe_reconnect()

    assert ran is False
    assert url_update.calls == []
    await db.shutdown()


@pytest.mark.asyncio
async def test_recovered_but_no_base_is_retryable(tmp_path):
    db = await _make_db(tmp_path)
    await _set(db, RECOVERED_AT_KEY, "2026-06-14T00:00:00+00:00")
    url_update = _UrlUpdateStub()
    svc = RecoveryReconnectService(
        SqliteInstanceConfigRepo(db), url_update, _AdapterStub(base=None)
    )

    ran = await svc.maybe_reconnect()

    assert ran is False
    assert url_update.calls == []
    # Marker stays unset so a later boot (once a base is set) retries.
    assert await _get(db, RECONNECTED_AT_KEY) is None
    await db.shutdown()


@pytest.mark.asyncio
async def test_publish_raises_still_marks_done(tmp_path):
    db = await _make_db(tmp_path)
    await _set(db, RECOVERED_AT_KEY, "2026-06-14T00:00:00+00:00")
    url_update = _UrlUpdateStub(raises=True)
    svc = RecoveryReconnectService(
        SqliteInstanceConfigRepo(db), url_update, _AdapterStub()
    )

    ran = await svc.maybe_reconnect()

    assert ran is True
    assert url_update.calls == [{"new_inbox_base_url": "https://new.example/inbox"}]
    # Durable outbox retries delivery; we mark done to avoid re-fanning.
    assert await _get(db, RECONNECTED_AT_KEY) is not None
    await db.shutdown()


# ── v_44: one authority rotation per restore ─────────────────────────────


class _RotationStub:
    def __init__(self, raises=False):
        self.calls = 0
        self._raises = raises

    async def rotate_hosted_after_restore(self, marker=None) -> int:
        self.calls += 1
        if self._raises:
            raise RuntimeError("boom")
        return 2


@pytest.mark.asyncio
async def test_rotation_runs_once_per_restore(tmp_dir):
    from socialhome.services.backup_service import BACKUP_RESTORED_AT_KEY

    db = await _make_db(tmp_dir)
    try:
        svc = RecoveryReconnectService(
            SqliteInstanceConfigRepo(db), _UrlUpdateStub(), _AdapterStub()
        )
        rot = _RotationStub()
        assert await svc.maybe_rotate_space_authority(rot) == 0  # no restore
        assert rot.calls == 0
        await _set(db, RECOVERED_AT_KEY, "2026-10-01T00:00:00+00:00")
        assert await svc.maybe_rotate_space_authority(rot) == 2
        assert await svc.maybe_rotate_space_authority(rot) == 0  # same restore
        assert rot.calls == 1
        await _set(db, BACKUP_RESTORED_AT_KEY, "2026-10-02T00:00:00+00:00")
        assert await svc.maybe_rotate_space_authority(rot) == 2  # a new restore
        assert rot.calls == 2
    finally:
        await db.shutdown()


@pytest.mark.asyncio
async def test_rotation_failure_is_retried_next_boot(tmp_dir):
    db = await _make_db(tmp_dir)
    try:
        svc = RecoveryReconnectService(
            SqliteInstanceConfigRepo(db), _UrlUpdateStub(), _AdapterStub()
        )
        await _set(db, RECOVERED_AT_KEY, "2026-10-01T00:00:00+00:00")
        assert await svc.maybe_rotate_space_authority(_RotationStub(raises=True)) == 0
        assert await svc.maybe_rotate_space_authority(_RotationStub()) == 2
    finally:
        await db.shutdown()


@pytest.mark.asyncio
async def test_authority_rotation_pending_until_the_restore_rotated(tmp_dir):
    """v_46 restore gate: pending from a restore until its post-restore
    rotation ran; a failed rotation keeps it pending (fail closed)."""
    db = await _make_db(tmp_dir)
    try:
        svc = RecoveryReconnectService(
            SqliteInstanceConfigRepo(db), _UrlUpdateStub(), _AdapterStub()
        )
        assert await svc.authority_rotation_pending() is False  # no restore
        await _set(db, RECOVERED_AT_KEY, "2026-10-01T00:00:00+00:00")
        assert await svc.authority_rotation_pending() is True
        await svc.maybe_rotate_space_authority(_RotationStub(raises=True))
        assert await svc.authority_rotation_pending() is True
        await svc.maybe_rotate_space_authority(_RotationStub())
        assert await svc.authority_rotation_pending() is False
    finally:
        await db.shutdown()


@pytest.mark.asyncio
async def test_rotation_gets_the_restore_marker_and_failure_warns(tmp_dir, caplog):
    db = await _make_db(tmp_dir)
    try:
        seen: list = []

        class _Rec(_RotationStub):
            async def rotate_hosted_after_restore(self, marker=None) -> int:
                seen.append(marker)
                return await super().rotate_hosted_after_restore(marker)

        svc = RecoveryReconnectService(
            SqliteInstanceConfigRepo(db), _UrlUpdateStub(), _AdapterStub()
        )
        await _set(db, RECOVERED_AT_KEY, "2026-10-01T00:00:00+00:00")
        with caplog.at_level("WARNING"):
            await svc.maybe_rotate_space_authority(_RotationStub(raises=True))
        assert any("echo healing" in r.getMessage() for r in caplog.records)
        await svc.maybe_rotate_space_authority(_Rec())
        assert seen == ["2026-10-01T00:00:00+00:00|"]
    finally:
        await db.shutdown()


@pytest.mark.parametrize(
    ("recovered", "backup", "expect"),
    [
        (None, None, False),
        ("2026-12-01T10:00:00+00:00", None, True),
        ("2026-12-01T10:00:00+00:00", "2026-12-01T10:05:00+00:00", False),
        (None, "2026-12-01T10:05:00+00:00", False),
    ],
)
async def test_restored_from_kit_alone(tmp_path, recovered, backup, expect):
    """A Recovery Kit restore with no data backup imported after it."""
    db = await _make_db(tmp_path)
    try:
        if recovered:
            await _set(db, RECOVERED_AT_KEY, recovered)
        if backup:
            await _set(db, BACKUP_RESTORED_AT_KEY, backup)
        assert await restored_from_kit_alone(SqliteInstanceConfigRepo(db)) is expect
    finally:
        await db.shutdown()


async def _archive_of_one_person() -> bytes:
    blob = io.BytesIO()
    members = {
        "manifest.json": b'{"schema_version": 1, "instance_id": "x"}',
        "tables/users.json": b'[{"username": "a", "user_id": "a", "display_name": "A"}]',
        "tables/feed_posts.json": (
            b'[{"id": "p", "author": "a", "type": "text", "content": "x"}]'
        ),
    }
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return blob.getvalue()


async def test_a_failed_backup_import_after_a_kit_still_reads_kit_alone(
    tmp_path, monkeypatch
):
    """A data backup that stops part-way imports nothing and records no
    restore: the startup sweep keeps the seats (no half roster to judge
    them on), and a retry that succeeds then counts as the backup."""
    db = await _make_db(tmp_path)
    try:
        await _set(db, RECOVERED_AT_KEY, "2026-12-01T00:00:00+00:00")
        svc = BackupService(db, tmp_path / "media")
        archive = await _archive_of_one_person()
        real = backup_service._restored_row

        def boom(table, *args):
            if table == "feed_posts":
                raise RuntimeError("disk gone")
            return real(table, *args)

        monkeypatch.setattr(backup_service, "_restored_row", boom)
        with pytest.raises(RuntimeError):
            await svc.restore_from_bytes(archive)
        config = SqliteInstanceConfigRepo(db)
        assert await restored_from_kit_alone(config) is True
        monkeypatch.undo()
        await svc.restore_from_bytes(archive)
        assert await restored_from_kit_alone(config) is False
    finally:
        await db.shutdown()
