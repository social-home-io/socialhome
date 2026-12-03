"""One-shot post-restore peer reconnect (§ Recovery Kit).

After a Recovery Kit restore + process restart, peers still hold our OLD
inbox URL. On the FIRST boot after a restore this service fans
``URL_UPDATED`` out to every confirmed peer so they update our inbox URL and
re-establish their transport; the existing §4.4 sync then resumes over the
re-established channel.

It runs **exactly once**, guarded by the ``recovery.reconnected_at``
instance_config marker: the fan-out fires only when a restore happened
(``recovery.recovered_at`` set) but no reconnect has been recorded yet. A
missing federation base leaves the marker unset so a later boot — once the
base is configured — retries.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .backup_service import BACKUP_RESTORED_AT_KEY
from .recovery_kit_service import RECOVERED_AT_KEY

if TYPE_CHECKING:
    from ..platform.adapter import PlatformAdapter
    from ..repositories.instance_config_repo import AbstractInstanceConfigRepo
    from .space_authority_rotation_service import SpaceAuthorityRotationService
    from .url_update_outbound import UrlUpdateOutbound

log = logging.getLogger(__name__)

#: instance_config key recording the wall-clock time the one-shot reconnect ran.
RECONNECTED_AT_KEY = "recovery.reconnected_at"

#: instance_config key recording WHICH restore (its timestamp marker) the
#: post-restore authority rotation already ran for (v_44).
AUTHORITY_ROTATED_FOR_KEY = "authority.rotated_after_restore"


async def restored_from_kit_alone(instance_config: AbstractInstanceConfigRepo) -> bool:
    """Whether this household came back from a Recovery Kit with no data
    backup imported after it: the trust layer (identity, seats, ``spaces``)
    is back, the people, rosters and ``space_instances`` are not — and a
    backup can't follow once a person exists. Both markers are never
    cleared."""
    return bool(await instance_config.get(RECOVERED_AT_KEY)) and not (
        await instance_config.get(BACKUP_RESTORED_AT_KEY)
    )


class RecoveryReconnectService:
    """One-shot post-restore peer reconnect (see module docstring)."""

    __slots__ = ("_adapter", "_instance_config", "_url_update")

    def __init__(
        self,
        instance_config: AbstractInstanceConfigRepo,
        url_update: UrlUpdateOutbound,
        adapter: PlatformAdapter,
    ) -> None:
        self._instance_config = instance_config
        self._url_update = url_update
        self._adapter = adapter

    async def maybe_reconnect(self) -> bool:
        """Fan ``URL_UPDATED`` out to all confirmed peers on first boot after
        a restore, then mark the reconnect done.

        Returns ``True`` if it ran the fan-out, ``False`` otherwise. Never
        raises — startup must not break.
        """
        if not await self._get(RECOVERED_AT_KEY):
            return False
        if await self._get(RECONNECTED_AT_KEY):
            return False
        try:
            base = await self._adapter.get_federation_base()
        except Exception:
            log.warning(
                "post-restore reconnect: get_federation_base failed",
                exc_info=True,
            )
            return False
        if not base:
            # No reachable base yet — leave the marker unset so a later boot
            # (once the base is configured) retries the fan-out.
            log.warning(
                "post-restore reconnect: no federation base configured; "
                "peers keep the kit's stored inbox URL until one is set"
            )
            return False
        try:
            n = await self._url_update.publish(new_inbox_base_url=base)
            log.info(
                "post-restore reconnect: notified %d confirmed peer(s) "
                "of inbox base %s",
                n,
                base,
            )
        except Exception:
            log.warning(
                "post-restore reconnect: URL_UPDATED fan-out failed",
                exc_info=True,
            )
            # URL_UPDATED is enqueued durably per peer; mark done so we don't
            # re-fan every boot. The outbox retries delivery.
        await self._set(RECONNECTED_AT_KEY, datetime.now(UTC).isoformat())
        return True

    async def maybe_rotate_space_authority(
        self, rotation: SpaceAuthorityRotationService
    ) -> int:
        """Once per restore, rotate every hosted space's authority key (v_44).

        A backup or Recovery Kit restore brings back ``spaces`` rows as they
        were: possibly a key an admin revoked since still holds, and an epoch
        the members already moved past (they refuse a lower one, so the owner
        would be locked out of its own space). A fresh rotation — epoch at
        least wall-clock seconds — puts the owner ahead again. Keyed on the
        restore's own timestamp, so a second restore rotates again and a
        plain reboot never does. Never raises.
        """
        marker = await self._restore_marker()
        if marker == "|" or await self._get(AUTHORITY_ROTATED_FOR_KEY) == marker:
            return 0
        try:
            n = await rotation.rotate_hosted_after_restore(marker)
        except Exception:
            log.warning(
                "post-restore authority rotation failed — authority epoch "
                "echo healing and seed sharing are paused; the next boot "
                "retries the spaces not rotated yet",
                exc_info=True,
            )
            return 0
        log.info("post-restore: rotated the authority key of %d hosted space(s)", n)
        await self._set(AUTHORITY_ROTATED_FOR_KEY, marker)
        return n

    async def authority_rotation_pending(self) -> bool:
        """A restore happened and its post-restore authority rotation has not
        run (or failed) yet (v_46). Until then the hosted ``spaces`` rows are
        the restored ones — delegation possibly still on, the admin list
        possibly stale — so nothing may rotate off them and share a seed."""
        marker = await self._restore_marker()
        return marker != "|" and await self._get(AUTHORITY_ROTATED_FOR_KEY) != marker

    async def _restore_marker(self) -> str:
        return "|".join(
            v or ""
            for v in (
                await self._get(RECOVERED_AT_KEY),
                await self._get(BACKUP_RESTORED_AT_KEY),
            )
        )

    async def _get(self, key: str) -> str | None:
        return await self._instance_config.get(key) or None

    async def _set(self, key: str, value: str) -> None:
        await self._instance_config.set(key, value)
