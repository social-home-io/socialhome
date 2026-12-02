"""Peer-user visibility (outbound) — admin-controlled allow / deny list
of which local users surface to a given paired peer.

Default behaviour (no row) = visible for an adult, **hidden for a
protected account** (``users.child_protection_enabled``; owner decision
2026-12-02): a newly paired or re-paired household sees a protected
account only once a household admin allows it (an explicit ``visible=1``
row). A row with ``visible=0`` hides anyone. This module is the one place
the default is decided — every outbound gate (``VisibilityMixin``), the
roster snapshot, the admin's toggle and the DM rule
(``SqliteCpRepo.get_remote_instance_status``, the SQL twin) read it.

See ``docs/superpowers/specs/2026-05-10-peer-user-visibility-design.md``
for the design rationale.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..db import AsyncDatabase


@dataclass(slots=True, frozen=True)
class PeerUserVisibilityRow:
    """One ``peer_user_visibility`` row — used by the route layer when
    rendering the per-pair admin view alongside the local users list.
    Users without a DB row are not represented; their effective value is
    the default (visible for an adult, hidden for a protected account).
    """

    instance_id: str
    user_id: str
    visible: bool
    set_at: str
    set_by: str | None


@runtime_checkable
class AbstractPeerUserVisibilityRepo(Protocol):
    async def is_visible(self, instance_id: str, user_id: str) -> bool: ...
    async def list_for_peer(self, instance_id: str) -> list[PeerUserVisibilityRow]: ...
    async def set_visibility(
        self,
        *,
        instance_id: str,
        user_id: str,
        visible: bool,
        set_by: str | None,
    ) -> None: ...
    async def hidden_user_ids_for_peer(self, instance_id: str) -> frozenset[str]: ...


class SqlitePeerUserVisibilityRepo:
    """SQLite-backed :class:`AbstractPeerUserVisibilityRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def is_visible(self, instance_id: str, user_id: str) -> bool:
        """A missing row means visible for an adult, hidden for a protected
        account (the module docstring)."""
        row = await self._db.fetchone(
            "SELECT v.visible, u.child_protection_enabled AS protected"
            " FROM (SELECT ? AS user_id) k"
            " LEFT JOIN peer_user_visibility v"
            "   ON v.instance_id = ? AND v.user_id = k.user_id"
            " LEFT JOIN users u ON u.user_id = k.user_id",
            (user_id, instance_id),
        )
        if row is None or row["visible"] is None:
            return not (row is not None and bool(row["protected"]))
        return bool(row["visible"])

    async def list_for_peer(self, instance_id: str) -> list[PeerUserVisibilityRow]:
        rows = await self._db.fetchall(
            "SELECT instance_id, user_id, visible, set_at, set_by "
            "FROM peer_user_visibility WHERE instance_id=?",
            (instance_id,),
        )
        return [
            PeerUserVisibilityRow(
                instance_id=str(r["instance_id"]),
                user_id=str(r["user_id"]),
                visible=bool(r["visible"]),
                set_at=str(r["set_at"]),
                set_by=(str(r["set_by"]) if r["set_by"] is not None else None),
            )
            for r in rows
        ]

    async def hidden_user_ids_for_peer(self, instance_id: str) -> frozenset[str]:
        """Hot-path lookup for the federation outbound filter.

        Returns only the *hidden* user_ids: those hidden by a row, and every
        protected account no row allows (hidden by default). Empty in the
        common case (no rows, no protected accounts). The outbound filter
        then short-circuits with ``user_id in hidden``.
        """
        rows = await self._db.fetchall(
            "SELECT user_id FROM peer_user_visibility"
            " WHERE instance_id=? AND visible=0"
            " UNION"
            " SELECT u.user_id FROM users u"
            " WHERE u.child_protection_enabled = 1"
            "   AND NOT EXISTS ("
            "     SELECT 1 FROM peer_user_visibility v"
            "      WHERE v.instance_id=? AND v.user_id=u.user_id AND v.visible=1)",
            (instance_id, instance_id),
        )
        return frozenset(str(r["user_id"]) for r in rows)

    async def set_visibility(
        self,
        *,
        instance_id: str,
        user_id: str,
        visible: bool,
        set_by: str | None,
    ) -> None:
        await self._db.enqueue(
            "INSERT INTO peer_user_visibility(instance_id, user_id, visible, set_by) "
            "VALUES(?,?,?,?) "
            "ON CONFLICT(instance_id, user_id) DO UPDATE SET "
            "visible=excluded.visible, "
            "set_at=datetime('now'), "
            "set_by=excluded.set_by",
            (instance_id, user_id, 1 if visible else 0, set_by),
        )
