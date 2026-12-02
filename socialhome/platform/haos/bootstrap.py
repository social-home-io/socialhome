"""One-time HA add-on bootstrap (§5.2).

Runs on startup when Social Home is deployed as a Home Assistant add-on.
The bootstrap:

* looks up the Home Assistant owner via the **user directory** and
  provisions them as the Social Home admin;
* generates a persistent API token for the HA integration to use;
* pushes a **Supervisor discovery** entry so the official HA
  integration can find us automatically.

Two narrow collaborators do these two jobs:

* :class:`HaUserDirectory` (HA Core, WS ``config/auth/list``) — the
  single source of HA user records.
* :class:`SupervisorClient` (Supervisor REST) — addon info +
  discovery push. The Supervisor's own ``/auth/list`` REST is
  deliberately not consulted; see #297 / #298 for the slug-vs-
  username gotchas a forked identity source introduces.

The bootstrap is idempotent — the ``ha_bootstrap_done`` flag in
``instance_config`` gates the one-off provisioning steps, while the
discovery push runs on every boot (so HA recovers from a restart even
before it next re-polls its discovery cache).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiofiles
import aiofiles.os

from ...db import AsyncDatabase
from ...domain.user import HA_INTEGRATION_TOKEN_LABEL
from ...identity_bootstrap import derive_local_user_id
from .supervisor import SupervisorClient

if TYPE_CHECKING:
    from ...repositories.instance_config_repo import AbstractInstanceConfigRepo
    from ...services.user_service import UserService
    from ..ha.providers import HaUserDirectory

log = logging.getLogger(__name__)

BOOTSTRAP_FLAG = "ha_bootstrap_done"
INTEGRATION_TOKEN_FILENAME = "integration_token.txt"
INTEGRATION_TOKEN_LABEL = HA_INTEGRATION_TOKEN_LABEL


class HaBootstrap:
    """Provision the HA owner, mint an integration token, push discovery.

    Parameters
    ----------
    db:
        The application database.
    instance_config:
        ``instance_config`` key/value repo — holds the one-off
        provisioning flag (:data:`BOOTSTRAP_FLAG`).
    users:
        :class:`HaUserDirectory` from the haos adapter — the source of
        the HA owner record (auth-provider ``username`` + display
        ``name``). Backed by HA Core's WS ``config/auth/list``.
    supervisor:
        :class:`SupervisorClient` — addon info + discovery push.
        Identity data is NOT pulled from here; that's the directory's
        job.
    data_dir:
        Directory where the raw integration token is persisted so the
        discovery push can read it on subsequent boots. Typically
        ``config.data_dir`` — ``/data`` in add-on mode.
    user_service:
        :class:`UserService` used to follow a HA-side person rename onto
        the local row (matched by ``external_id``) so the rename cascades
        and federates, and to bring a deprovisioned owner back the one way
        every path does (:meth:`UserService.provision`).
    """

    __slots__ = (
        "_data_dir",
        "_db",
        "_instance_config",
        "_sv",
        "_user_service",
        "_users",
    )

    def __init__(
        self,
        db: AsyncDatabase,
        instance_config: AbstractInstanceConfigRepo,
        users: HaUserDirectory,
        supervisor: SupervisorClient,
        data_dir: str,
        user_service: UserService,
    ) -> None:
        self._db = db
        self._instance_config = instance_config
        self._users = users
        self._sv = supervisor
        self._data_dir = data_dir
        self._user_service = user_service

    # ─── Public entry point ───────────────────────────────────────────────

    async def run(self) -> None:
        """Run the full bootstrap. Idempotent.

        The owner is re-mirrored on *every* boot (not just first boot): a
        HA-side person rename drifts the HA username away from the stored
        ``users.username``, and :meth:`_mirror_owner` follows it onto the
        local row. The one-off steps (integration token, ``ha_bootstrap_done``
        flag) stay gated by :meth:`_is_done` — except that an owner brought
        back from a deprovision starts with no tokens, so the integration
        gets a fresh one.
        """
        owner = await self._users.get_owner()
        if owner is not None:
            came_back = await self._mirror_owner(
                username=owner.username,
                display_name=owner.display_name,
                external_id=owner.external_id,
            )
            if came_back or not await self._is_done():
                await self._generate_integration_token(owner.username)
                await self._mark_done()
                log.info(
                    "ha_bootstrap: admin provisioned as %r",
                    owner.username,
                )
        else:
            log.warning("ha_bootstrap: could not determine HA owner — skipping")

        await self._push_discovery()

    async def _mirror_owner(
        self,
        *,
        username: str,
        display_name: str,
        external_id: str | None,
    ) -> bool:
        """Reconcile the local HA owner row with HA's current person record.

        Runs every boot. Matches the existing row by the stable
        ``external_id`` (the HA ``user_id``), so a HA-side rename is followed
        rather than orphaning the old row / inserting a duplicate:

        * existing row found, HA name changed → rename-follow via
          :meth:`UserService.apply_ha_username` (cascades + federates);
        * existing row found, name unchanged → no-op;
        * no row for this ``external_id`` → first provision (INSERT).

        Returns whether a deprovisioned owner was brought back.
        """
        if external_id is not None:
            existing = await self._db.fetchone(
                "SELECT user_id FROM users WHERE external_id=? AND source='ha'",
                (external_id,),
            )
            if existing is not None:
                # Known HA row — follow any HA-side rename onto it (no-op when
                # the name is unchanged). Keeps is_admin/source/external_id via
                # the cascade-preserving repo rename; never inserts a dupe.
                await self._user_service.apply_ha_username(external_id, username)
                came_back = await self._bring_back(existing["user_id"])
                await self._db.enqueue(
                    # A protected account is not an admin (migration 0167).
                    "UPDATE users SET is_admin=CASE WHEN child_protection_enabled"
                    " = 1 THEN is_admin ELSE 1 END, source='ha'"
                    " WHERE external_id=? AND source='ha'",
                    (external_id,),
                )
                return came_back

        return await self._provision_admin(
            username=username,
            display_name=display_name,
            external_id=external_id,
        )

    # ─── Provisioning ────────────────────────────────────────────────────

    async def _provision_admin(
        self,
        *,
        username: str,
        display_name: str,
        external_id: str | None,
    ) -> bool:
        """Insert or re-enable the HA owner as a SH admin.

        Persists ``external_id`` — the HA ``user_id`` from
        ``config/auth/list[].id`` — so downstream joins (the
        picture lifter; future presence / device-tracker bridges)
        don't have to re-resolve username → id. The id is stable
        across HA display-name renames that would otherwise change
        the entity slug.

        The existing-row lookup is keyed on the stable ``external_id``
        when HA supplied one (the HA username may have drifted via a
        rename); it falls back to the username only when no
        ``external_id`` is known. :meth:`_mirror_owner` handles the
        rename-follow before this is reached, so the existing-row branch
        here just re-asserts ``is_admin`` / ``source`` without inserting
        a duplicate. Returns whether a deprovisioned owner was brought back.
        """
        existing = None
        if external_id is not None:
            existing = await self._db.fetchone(
                "SELECT user_id FROM users WHERE external_id=? AND source='ha'",
                (external_id,),
            )
        if existing is None:
            existing = await self._db.fetchone(
                "SELECT user_id FROM users WHERE username=?",
                (username,),
            )
        if existing is not None:
            # Already provisioned — ensure is_admin=1 in case it was demoted
            # and stamp source='ha' + the latest external_id so the row
            # tracks any HA-side rotation.
            came_back = await self._bring_back(existing["user_id"])
            await self._db.enqueue(
                # A protected account is not an admin (migration 0167).
                "UPDATE users SET is_admin=CASE WHEN child_protection_enabled"
                " = 1 THEN is_admin ELSE 1 END, source='ha',"
                " external_id=? WHERE user_id=?",
                (external_id, existing["user_id"]),
            )
            return came_back

        # HAOS owners are username-anchored (not uuid-anchored like
        # standalone users): the bootstrap re-mirrors HA persons on every
        # boot, so the derived user_id must stay deterministic + stable
        # across re-runs. identity_anchor == username keeps it legacy-style
        # (works on all peers) and ensures the column is never NULL. Shared
        # with the standalone / ha admin-mirror paths so there is exactly one
        # id-minting rule for username-anchored local users.
        user_id = await derive_local_user_id(self._db, username)

        await self._db.enqueue(
            """
            INSERT INTO users(user_id, username, display_name, is_admin,
                              created_at, source, external_id, identity_anchor,
                              handle)
            VALUES(?, ?, ?, 1, ?, 'ha', ?, ?, ?)
            """,
            (
                user_id,
                username,
                display_name or username,
                datetime.now(UTC).isoformat(),
                external_id,
                username,
                username,
            ),
        )
        return False

    async def _bring_back(self, user_id: str) -> bool:
        """Reactivate a deprovisioned owner the way every path does
        (:meth:`UserService.provision` → ``SqliteUserRepo.reactivate``):
        a fresh sign-in, so no token from before comes alive with them.
        Returns whether the owner was brought back."""
        user = await self._user_service.get_by_user_id(user_id)
        if user is None or user.is_active():
            return False
        await self._user_service.provision(
            username=user.username,
            display_name=user.display_name,
            is_admin=True,
            source="ha",
        )
        return True

    async def _generate_integration_token(self, username: str) -> None:
        """Create (or reuse) a no-expiry API token for the HA integration.

        The SHA-256 hash is stored in ``api_tokens`` and the raw token is
        written to ``<data_dir>/integration_token.txt`` (mode ``0o600``)
        so :meth:`_push_discovery` can read it on every boot.
        """
        user = await self._db.fetchone(
            "SELECT user_id FROM users WHERE username=?",
            (username,),
        )
        if user is None:
            log.warning(
                "ha_bootstrap: user %r not found — cannot create token",
                username,
            )
            return

        # Only the owner's own live token counts: a token someone else
        # holds under the label is not the integration's.
        existing = await self._db.fetchone(
            """
            SELECT token_id FROM api_tokens
             WHERE user_id=? AND label=? AND revoked_at IS NULL
            """,
            (user["user_id"], INTEGRATION_TOKEN_LABEL),
        )
        if existing is not None:
            log.debug("ha_bootstrap: integration token already exists")
            return

        raw_token = secrets.token_urlsafe(48)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

        await self._db.enqueue(
            """
            INSERT INTO api_tokens(token_id, user_id, label, token_hash, created_at)
            VALUES(?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                user["user_id"],
                INTEGRATION_TOKEN_LABEL,
                token_hash,
                datetime.now(UTC).isoformat(),
            ),
        )

        token_path = self._token_path()
        try:
            await aiofiles.os.makedirs(self._data_dir, exist_ok=True)
            async with aiofiles.open(token_path, "w", encoding="utf-8") as f:
                await f.write(raw_token)
            # aiofiles has no chmod; it's a single syscall off the loop.
            await asyncio.to_thread(os.chmod, token_path, 0o600)
            log.info("ha_bootstrap: integration token written to %s", token_path)
        except OSError as exc:
            # Discovery push will notice the file missing and log — the DB
            # row is already in place so there is nothing to retry.
            log.warning(
                "ha_bootstrap: could not write %s: %s",
                token_path,
                exc,
            )

    # ─── Discovery ───────────────────────────────────────────────────────

    async def _push_discovery(self) -> None:
        """Advertise the integration to HA via the Supervisor.

        Runs on every boot so HA recovers its discovery cache after a
        Supervisor restart. The payload carries the integration
        token plus the add-on's reachable ``host`` + ``port`` (read
        from ``GET /addons/self/info``) so HA Core's ``socialhome``
        config flow can talk to us straight away — no slug-to-host
        substitution on the integration side.
        """
        token_path = self._token_path()
        if not await aiofiles.os.path.exists(token_path):
            log.debug("ha_bootstrap: no integration token file — skipping discovery")
            return
        try:
            async with aiofiles.open(token_path, encoding="utf-8") as f:
                raw_token = (await f.read()).strip()
        except OSError as exc:
            log.warning("ha_bootstrap: could not read %s: %s", token_path, exc)
            return
        if not raw_token:
            log.warning(
                "ha_bootstrap: empty integration token file — skipping discovery"
            )
            return

        info = await self._sv.get_self_info()
        if info is None:
            log.warning(
                "ha_bootstrap: /addons/self/info missing hostname/ingress_port"
                " — skipping discovery"
            )
            return

        payload = {
            "service": "socialhome",
            "config": {
                "host": info.hostname,
                "port": info.ingress_port,
                "token": raw_token,
            },
        }
        if await self._sv.push_discovery(payload):
            log.info(
                "ha_bootstrap: discovery pushed (host=%s port=%d)",
                info.hostname,
                info.ingress_port,
            )

    # ─── Config-flag helpers ──────────────────────────────────────────────

    async def _is_done(self) -> bool:
        return await self._instance_config.get(BOOTSTRAP_FLAG) == "1"

    async def _mark_done(self) -> None:
        await self._instance_config.set(BOOTSTRAP_FLAG, "1")

    def _token_path(self) -> str:
        return os.path.join(self._data_dir, INTEGRATION_TOKEN_FILENAME)


__all__ = [
    "BOOTSTRAP_FLAG",
    "INTEGRATION_TOKEN_FILENAME",
    "INTEGRATION_TOKEN_LABEL",
    "HaBootstrap",
]
