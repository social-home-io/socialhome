"""Presence routes — /api/presence/* (§23.21, §23.8.5)."""

from __future__ import annotations

from datetime import UTC, datetime

from wirehawk import web

from ..app_keys import (
    child_protection_service_key,
    media_signer_key,
    online_status_service_key,
    preferences_service_key,
    presence_service_key,
    rate_limiter_key,
    user_repo_key,
)
from ..domain.presence import LocationUpdate, PresenceState
from ..media_signer import sign_media_urls_in
from ..security import error_response
from .base import BaseView

#: ``POST /api/presence/location``: fixes a minute per person posted. The
#: per-principal middleware rule in ``app.py`` is only a ceiling over a
#: whole household's token.
LOCATION_FIXES_PER_PERSON: int = 10
LOCATION_WINDOW_S: int = 60


def _derive_state(zone_name: str | None) -> PresenceState:
    """Map the HA-sourced ``zone_name`` to a :class:`PresenceState` value.

    §7.3 / §23.8.5 — the HA integration forwards HA's aggregated person
    entity state as a zone name, then nulls it when HA reports
    ``not_home`` / ``unknown`` / ``unavailable``. The core derives the
    four-value :class:`PresenceState` from that:

    * ``"home"`` → ``"home"`` (the member is at the household's home zone).
    * Any other non-empty zone → ``"zone"`` (named away-zone like "Work").
    * ``None`` or empty → ``"away"`` (not in any tracked zone).
    """
    if not zone_name:
        return "away"
    if zone_name == "home":
        return "home"
    return "zone"


class PresenceCollectionView(BaseView):
    """``GET /api/presence`` — return household presence list.

    Each row carries both *physical* presence (``state`` / ``zone_name``
    / GPS) and *session* presence (``is_online`` / ``is_idle`` /
    ``last_seen_at``). The two signals are orthogonal and the frontend
    surfaces them independently.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        await self.svc(preferences_service_key).require_enabled("presence")
        entries = await self.svc(presence_service_key).list_presence()
        online_svc = self.request.app.state.get(online_status_service_key)
        # ``user_repo.list_by_ids`` is the source for offline users'
        # ``last_seen_at`` (online users get the live timestamp from the
        # service, which is more recent than the persisted column).
        user_repo = self.request.app.state.get(user_repo_key)
        persisted: dict[str, str | None] = {}
        statuses: dict[str, dict] = {}
        if user_repo is not None and entries:
            users = await user_repo.list_by_ids({p.user_id for p in entries})
            persisted = {u.user_id: u.last_seen_at for u in users}
            # Emoji + text status (``PATCH /api/me``); an expired one reads
            # as unset even before the expiry sweep clears it.
            now = datetime.now(UTC)
            statuses = {
                u.user_id: live
                for u in users
                if (live := u.status.visible_dict(now)) is not None
            }
        # §Privacy — drop blocked household members from the viewer's
        # presence list. The block is local to this viewer; other
        # members still see the full roster. A guardian block (§CP.F2)
        # counts either way round, as on ``/api/friends``.
        blocked: set[str] = set()
        if user_repo is not None and ctx is not None:
            blocked = {uid for uid, _ in await user_repo.list_blocked(ctx.user_id)}
        cp = self.request.app.state.get(child_protection_service_key)
        if cp is not None and ctx is not None:
            blocked |= await cp.guardian_block_counterparts(ctx.user_id)
        if blocked:
            entries = [p for p in entries if p.user_id not in blocked]
        rows: list[dict] = []
        for p in entries:
            is_online = bool(online_svc and online_svc.is_online(p.user_id))
            is_idle = bool(online_svc and online_svc.is_idle(p.user_id))
            if is_online and online_svc is not None:
                last_dt = online_svc.last_seen(p.user_id)
                last_seen = last_dt.isoformat() if last_dt is not None else None
            else:
                last_seen = persisted.get(p.user_id)
            rows.append(
                {
                    "username": p.username,
                    "user_id": p.user_id,
                    "display_name": p.display_name,
                    "picture_url": p.picture_url,
                    "state": p.state,
                    "zone_name": p.zone_name,
                    "latitude": p.latitude,
                    "longitude": p.longitude,
                    "gps_accuracy_m": p.gps_accuracy_m,
                    "updated_at": p.updated_at,
                    # When the place last changed — "here since …".
                    "located_since": p.located_since or p.updated_at,
                    "is_online": is_online,
                    "is_idle": is_idle,
                    "last_seen_at": last_seen,
                    "status": statuses.get(p.user_id),
                }
            )
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(rows, signer)
        return self._json(rows)


class PresenceLocationView(BaseView):
    """``POST /api/presence/location`` — upsert a presence row.

    Wire contract (§23.8.5): the HA integration (separate
    ``ha-integration/`` repo) subscribes to HA's ``state_changed`` bus
    and POSTs canonical ``{username, latitude, longitude, accuracy_m,
    zone_name}`` bodies here. The core derives :class:`PresenceState`
    from ``zone_name`` (``home`` / ``zone`` / ``away``) and returns
    204 No Content. A body with neither a ``zone_name`` key nor a
    ``state`` (standalone mode, other clients) gets its zone from the
    server-side match against the household zones in
    :meth:`PresenceService.update_location`; ``"zone_name": null`` means
    "not in a zone" and is kept.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        await self.svc(preferences_service_key).require_enabled("presence")
        body = await self.body()

        username = body.get("username")
        if not username:
            return error_response(422, "UNPROCESSABLE", "username is required.")

        # Self-or-admin gate. The HA integration pushes presence
        # for every household member through one admin bearer (the
        # auto-provisioned HA-owner token), so admin must pass; an
        # ordinary user is only allowed to push their own row (mobile
        # apps, future first-party SH clients). Without this check
        # any authenticated household member could spoof another
        # member's location.
        if username != ctx.username and not ctx.is_admin:
            return error_response(
                403,
                "FORBIDDEN",
                "Can only push presence for yourself unless you are admin.",
            )

        # Only a person of this household (``users`` holds local users only;
        # a remote user's id or an unknown name is not one) — checked before
        # the bucket below, so a refused name never spends one.
        if await self.svc(user_repo_key).get(username) is None:
            return error_response(404, "NOT_FOUND", "No such household member.")
        # 10 fixes a minute per PERSON posted (owner decision 2026-10-22):
        # Home Assistant posts every member's location with one token, and a
        # per-token limit made the whole household share 10.
        limiter = self.request.app.state.get(rate_limiter_key)
        if limiter is not None and not limiter.is_allowed(
            f"presence-location:{username}",
            limit=LOCATION_FIXES_PER_PERSON,
            window_s=LOCATION_WINDOW_S,
        ):
            return error_response(
                429, "RATE_LIMITED", "Too many requests — wait a moment."
            )

        zone_name = body.get("zone_name")
        explicit_state = body.get("state")
        state: PresenceState = explicit_state or _derive_state(zone_name)
        # Did the client state its zone? The HA integration always does:
        # socialhome-client 2026.5.11 ``client.py:291-299`` ``post_location``
        # sends the ``zone_name`` key on every push, ``null`` for HA's
        # not_home / unknown / unavailable (ha-integration
        # ``custom_components/socialhome/presence.py:89-91,176``) — a
        # statement "not in a zone", never a gap. Only a body with neither
        # the key nor a ``state`` gets the server-side household-zone match.
        zone_asserted = "zone_name" in body or bool(explicit_state)
        lat = body.get("latitude")
        lon = body.get("longitude")
        accuracy = body.get("accuracy_m")

        await self.svc(presence_service_key).update_location(
            LocationUpdate(
                username=username,
                state=state,
                zone_name=zone_name,
                latitude=float(lat) if lat is not None else None,
                longitude=float(lon) if lon is not None else None,
                gps_accuracy_m=float(accuracy) if accuracy is not None else None,
                zone_asserted=zone_asserted,
            )
        )
        return web.Response(status=204)
