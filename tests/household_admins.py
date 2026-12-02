"""Test helper: a household keeps a usable admin (migration 0166).

``users_keep_a_usable_admin`` refuses the change that takes the last usable
admin away (demoted, deprovisioned, marked deleted). A test that turns its
fixture's only admin into a member — to check a non-admin answer — adds a
spare admin first, as a real household would need one.
"""

from __future__ import annotations


async def add_spare_admin(db) -> None:
    """Seat an extra, otherwise unused, usable admin (idempotent)."""
    await db.enqueue(
        "INSERT OR IGNORE INTO users(username, user_id, display_name, is_admin)"
        " VALUES('spare-admin', 'spare-admin-id', 'Spare admin', 1)"
    )
