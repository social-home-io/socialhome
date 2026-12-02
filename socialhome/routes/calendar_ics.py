"""iCalendar (.ics) routes — Phase F.

Two surfaces:

* Per-event download — :class:`CalendarEventIcsView` returns one VEVENT
  for ``GET /api/calendars/events/{id}/export.ics``, as an attachment
  named after the event. Member-only via the standard auth flow (bearer
  token, or the ingress headers under haos): the SPA fetches it through
  its ``api`` client and saves the Blob — a plain link navigation would
  carry no bearer and get 401 in standalone / ha.

* Per-(user, space) subscribable feed — :class:`SpaceCalendarFeedView`
  returns a multi-VEVENT VCALENDAR for the next 90 days at
  ``GET /api/spaces/{space_id}/calendar.ics?token=...``. The token is
  embedded in the URL because most desktop calendar clients (Apple
  Calendar, Outlook, Thunderbird) refresh the feed daily *without* an
  OAuth round-trip — they need a stable URL with a secret. Tokens are
  per-(user, space), revocable; managed via
  :class:`SpaceCalendarFeedTokenView`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from aiohttp import web

from .. import app_keys as K
from ..security import error_response
from ..serialization.ics import (
    feed_etag,
    serialize_event,
    serialize_feed,
)
from ..services.gallery_download import content_disposition, safe_label
from ..services.space_member_guard import seat_of
from .base import BaseView
from .calendar import event_access

#: Characters a ``Content-Disposition`` parser reads as syntax
#: (``filename*=UTF-8''…;``), control characters and bidi overrides (a
#: title could flip ``exe.ics`` into ``sci.exe``) — never left in a
#: remote-chosen title. Joiners stay ("👨‍👩‍👧", Persian words).
_UNSAFE_IN_NAME = re.compile(
    "[=';%\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\u2028\u2029]"
)


def ics_filename(summary: str) -> str:
    """The file name an event downloads as. The title is chosen by any
    member of the space, on any household: it keeps no control or bidi
    character or bidi override, no header syntax, and — through the
    gallery's ``safe_label`` — no path separator or reserved character,
    at most 80 characters, ``event`` when nothing is left. Always
    ``.ics``."""
    return f"{safe_label(_UNSAFE_IN_NAME.sub(' ', summary), 'event')}.ics"


def _ics_response(
    payload: bytes, *, request: web.BaseRequest, filename: str | None = None
) -> web.Response:
    """Render an .ics body with proper headers + ETag conditional GET.
    *filename*: served as an attachment under that name."""
    etag = feed_etag(payload)
    inm = request.headers.get("If-None-Match")
    if inm and inm == etag:
        return web.Response(status=304, headers={"ETag": etag})
    headers = {
        "ETag": etag,
        # 15 min — calendar clients honour this and skip refetches.
        "Cache-Control": "private, max-age=900",
    }
    if filename is not None:
        # One person's download (their reminders ride as VALARMs): always
        # revalidated (the ETag still answers 304), never handed from the
        # browser cache to whoever signs in next on the same browser.
        headers["Cache-Control"] = "private, no-cache"
        headers["Content-Disposition"] = content_disposition(filename)
    return web.Response(
        body=payload,
        content_type="text/calendar",
        charset="utf-8",
        headers=headers,
    )


class CalendarEventIcsView(BaseView):
    """``GET /api/calendars/events/{id}/export.ics`` — one event as VCALENDAR.

    The "Add to my calendar" item: one VEVENT the user imports into their
    native calendar. Who may save an event is who may read it
    (``GET /api/calendars/events/{id}``): a space event its space's
    members (the shared id-only gate), a household event the household
    (§23.60 household trust) — a later occurrence of a household series
    saves the series. Unknown ids are 404 on both.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        event_id = self.match("id")
        space_cal_svc = self.svc(K.space_cal_service_key)
        if await space_cal_svc.resolve_space_id(event_id) is None:
            event = await self.svc(K.calendar_service_key).get_event_or_series(event_id)
            # No per-person reminders on a household event: no VALARMs.
            return _ics_response(
                serialize_event(event),
                request=self.request,
                filename=ics_filename(event.summary),
            )
        # Shared id-only gate: non-member → 404, then the space's
        # ``calendar`` feature.
        _space_id, event, _member = await event_access(self, event_id, ctx.user_id)
        # Pull this user's reminders so VALARMs land in the export.
        reminders = await space_cal_svc.list_reminders(
            event_id=event_id,
            user_id=ctx.user_id,
        )
        payload = serialize_event(event, reminders=reminders)
        return _ics_response(
            payload, request=self.request, filename=ics_filename(event.summary)
        )


class SpaceCalendarFeedView(BaseView):
    """``GET /api/spaces/{id}/calendar/export.ics?token=...`` — subscribable feed.

    Returns the next 90 days of events for the space. The ``token``
    is per-(user, space) and ties the feed to a specific user's
    reminder set. Revoked tokens return 401.
    """

    async def get(self) -> web.Response:
        space_id = self.match("id")
        token = self.request.query.get("token", "").strip()
        if not token:
            return error_response(401, "UNAUTHORIZED", "feed token required")
        space_cal_svc = self.svc(K.space_cal_service_key)
        repo = space_cal_svc._repo
        owner = await space_cal_svc.resolve_feed_token(token)
        if owner is None:
            return error_response(401, "UNAUTHORIZED", "feed token invalid or revoked")
        token_user, token_space = owner
        if token_space != space_id:
            return error_response(401, "UNAUTHORIZED", "token / space mismatch")
        # Verify the user is still a member — leaving the space should
        # invalidate the feed regardless of token.
        # ``seat_of``: a banned user's leftover seat counts as none. This
        # public (token-authorized) route sits outside the space seat gate.
        space_repo = self.svc(K.space_repo_key)
        if await seat_of(space_repo, space_id, token_user) is None:
            return error_response(401, "UNAUTHORIZED", "no longer a member")
        # The space's calendar tab switched off → no feed either.
        await self.require_space_feature(space_id, "calendar")
        now = datetime.now(UTC)
        events = await repo.list_events_in_range(
            space_id,
            start=now,
            end=now + timedelta(days=90),
        )
        # Attach this user's reminders per event for VALARM blocks.
        rby: dict = {}
        for ev in events:
            base_id = ev.id.split("@", 1)[0]
            if base_id in rby:
                continue
            rby[base_id] = await repo.list_reminders(
                event_id=base_id,
                user_id=token_user,
            )
        payload = serialize_feed(events, reminders_by_event=rby)
        return _ics_response(payload, request=self.request)


class SpaceCalendarFeedTokenView(BaseView):
    """``POST`` / ``DELETE /api/spaces/{id}/calendar/feed-token`` — token mgmt.

    POST generates a new token for this user/space pair, replacing any
    previous one, and returns ``{token, url, external_url}``. The raw
    token exists only in this response (the table stores its hash).
    DELETE revokes the current token; future fetches return 401 until a
    fresh POST.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        space_repo = self.svc(K.space_repo_key)
        if await space_repo.get_member(space_id, ctx.user_id) is None:
            return error_response(403, "FORBIDDEN", "Not a space member.")
        await self.require_space_feature(space_id, "calendar")
        token = await self.svc(K.space_cal_service_key).issue_feed_token(
            user_id=ctx.user_id,
            space_id=space_id,
        )
        url = f"/api/spaces/{space_id}/calendar/export.ics?token={token}"
        # Calendar apps poll this from outside the SPA, so a relative
        # ``url`` isn't enough — under ingress the SPA's own base is not
        # reachable by them. ``external_url`` is the absolute link when
        # the deployment has a direct public address, else ``None`` (the
        # SPA explains why instead of showing a link that can't work).
        public = await self.svc(K.platform_adapter_key).get_public_base_url()
        return web.json_response(
            {
                "token": token,
                "url": url,
                "external_url": f"{public}{url}" if public else None,
            },
            status=201,
        )

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        space_repo = self.svc(K.space_repo_key)
        if await space_repo.get_member(space_id, ctx.user_id) is None:
            return error_response(403, "FORBIDDEN", "Not a space member.")
        # Deliberately NOT feature-gated: revoking a feed token is a
        # safety action and must work while the calendar tab is off
        # (otherwise a leaked token would come back to life when the
        # feature is switched on again). The feed itself is gated.
        space_cal_svc = self.svc(K.space_cal_service_key)
        repo = space_cal_svc._repo
        await repo.revoke_feed_token(user_id=ctx.user_id, space_id=space_id)
        return web.json_response({"ok": True})
