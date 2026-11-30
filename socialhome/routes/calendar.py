"""Calendar routes — /api/calendars/* (§5.2)."""

from __future__ import annotations

import base64
from collections.abc import Sequence

from aiohttp import web

from .. import app_keys as K
from ..app_keys import (
    calendar_service_key,
    federation_repo_key,
    media_signer_key,
    user_repo_key,
)
from ..domain.calendar import (
    ANSWER_FOR_INVITE_STATUS,
    INVITE_STATUS_FOR_ANSWER,
    CalendarEvent,
    CalendarEventCopy,
)
from ..domain.child_protection import name_only
from ..domain.errors import CodedError, NotFoundError
from ..domain.space import CONTENT_AUTHORITY_ROLES, SpaceMember
from ..media_signer import sign_media_urls_in, strip_signature_query
from ..security import error_response
from ..services.calendar_import_service import (
    AICalendarImportError,
    AICalendarImportUnavailable,
)
from ..services.calendar_service import UNSET_COVER, UNSET_LOCATION
from ..services.inbound_media_store import verbatim_local_media_ref
from .base import BaseView


def _sign_payload(request: web.Request, payload):
    """Sign nested ``cover_url`` so the SPA can render the event banner
    via ``<img src>`` without a Bearer token attached."""
    signer = request.app.get(media_signer_key)
    if signer is not None:
        sign_media_urls_in(payload, signer)
    return payload


def _cal_dict(cal) -> dict:
    return {
        "id": cal.id,
        "name": cal.name,
        "color": cal.color,
        "owner_username": cal.owner_username,
        "calendar_type": cal.calendar_type,
    }


def _event_dict(event, *, copies: Sequence[CalendarEventCopy] = ()) -> dict:
    """Serialise an event.

    ``copies`` is the server-authoritative sibling set of a
    household fan-out (see :meth:`CalendarService.list_event_copies`).
    It defaults to empty so every space-calendar caller — space
    events live in ``space_calendar_events`` and have no household
    fan-out — keeps emitting ``[]`` without opting in.
    """
    return {
        "id": event.id,
        "calendar_id": event.calendar_id,
        "summary": event.summary,
        "start": event.start.isoformat() if event.start else None,
        "end": event.end.isoformat() if event.end else None,
        "all_day": event.all_day,
        "description": event.description,
        "attendees": list(event.attendees),
        "created_by": event.created_by,
        # ``remote_invite``: this household's copy of another household's
        # invite — the invitee answers it (``…/rsvp``). Space events have
        # no origin; they read ``local``.
        "origin": getattr(event, "origin", "local"),
        "rrule": event.rrule,
        "capacity": getattr(event, "capacity", None),
        "rsvp_enabled": getattr(event, "rsvp_enabled", False),
        # Only a local media reference ever reaches an ``<img>``: a cover
        # stored before the local-only rule (or mirrored before inbound
        # filtering) is served as ``null`` — docs/principles.md "No
        # third-party fetches from user content".
        "cover_url": verbatim_local_media_ref(getattr(event, "cover_url", None)),
        "location": getattr(event, "location", None),
        # IANA wall-clock anchor — the SPA uses it to render the
        # event in the host's tz with an optional "your time" hint.
        "tz": getattr(event, "tz", "UTC"),
        # Client-stamped grouping uuid (issue #327). The SPA's
        # composer mints one before a multi-target fan-out and ships
        # it on every POST in the batch so :func:`groupSharedEvents`
        # can merge the resulting rows by intent.
        "client_event_uuid": getattr(event, "client_event_uuid", None),
        # §23.15 — whether this event also mirrors to the space feed.
        "announce_in_feed": getattr(event, "announce_in_feed", False),
        # Authoritative sibling rows of the household fan-out, resolved
        # server-side from ``client_event_uuid``. Independent of which
        # calendars the caller currently has visible — that independence
        # is the whole point: the SPA used to infer the set from the
        # loaded agenda and so POSTed duplicates when editing a shared
        # event. ``[]`` for rows with no ``client_event_uuid`` (legacy /
        # ICS-imported) and for space events. Never contains
        # ``remote_invite`` mirrors — those carry the *peer's* uuid and
        # are not ours to edit.
        "copies": [
            {
                "event_id": c.event_id,
                "calendar_id": c.calendar_id,
                "owner_username": c.owner_username,
            }
            for c in copies
        ],
    }


async def _event_dicts_with_copies(svc, events) -> list[dict]:
    """Serialise personal-calendar events with their fan-out copies.

    One batched ``list_event_copies`` call for the whole list — never
    one per event. Recurring events arrive here already expanded into
    synthetic ``{id}@{iso}`` occurrences, but the copy ids come from the
    repo and are always the STORED row ids, which is what the SPA has
    to PATCH.

    Only ``origin='local'`` rows get a lookup.
    :mod:`socialhome.services.federation_inbound.personal_calendar`
    stores an inbound peer's ``client_event_uuid`` verbatim — no
    ``_clean_client_event_uuid``, no length bound — so a collision with
    one of our own group uuids would make a ``remote_invite`` mirror
    report OUR household's rows as its copies, chipping our members
    into the dialog and seeding an edit that rewrites events the peer
    never touched. The group side of the lookup already filters on
    ``origin`` (``list_copies_for_client_event_uuids``); this is the
    reader side of the same rule.
    """
    groups = await svc.list_event_copies(events)
    return [
        _event_dict(
            e,
            copies=(
                groups.get(getattr(e, "client_event_uuid", None) or "", ())
                if getattr(e, "origin", "local") == "local"
                else ()
            ),
        )
        for e in events
    ]


def _invitee_row(m) -> dict:
    """One remote person in the ``GET /api/calendars/invitees`` picker."""
    return {
        "user_id": m.user_id,
        "instance_id": m.instance_id,
        "remote_username": m.remote_username,
        "display_name": m.display_name,
        "picture_hash": m.picture_hash,
        "picture_url": (
            f"api/users/{m.user_id}/picture?v={m.picture_hash}"
            if m.picture_hash
            else None
        ),
    }


class CalendarInviteesView(BaseView):
    """``GET /api/calendars/invitees`` — list cross-household invitees.

    Returns members of confirmed paired peer instances grouped by
    instance. Local household members are intentionally NOT included:
    coordinating an event with a household member is done by writing
    directly to that member's personal calendar (any active household
    member can write to any other member's personal calendar — no
    invite, no RSVP). The "Invite + RSVP" surface is reserved for
    cross-household friends, where it actually carries new information.

    Empty list → the SPA renders an "no paired households yet" CTA
    pointing at the pairing flow.
    """

    async def get(self) -> web.Response:
        self.require_user()
        fed_repo = self.svc(federation_repo_key)
        user_repo = self.svc(user_repo_key)
        # §CP.F2: a guardian-block counterpart shows by name only.
        withheld = await self.guardian_block_counterparts()
        # §D2b: social surface — a ``space_session`` row (a household we
        # only share a space with, via an invite link) is not a social
        # peer, so read the social list, not every CONFIRMED row.
        instances = await fed_repo.list_social_instances()
        groups: list[dict] = []
        for inst in instances:
            members = await user_repo.list_remote_for_instance(inst.id)
            groups.append(
                {
                    "instance_id": inst.id,
                    "instance_name": inst.display_name,
                    "members": [
                        name_only(_invitee_row(m))
                        if m.user_id in withheld
                        else _invitee_row(m)
                        for m in members
                    ],
                },
            )
        payload: dict = {"instances": groups}
        return web.json_response(_sign_payload(self.request, payload))


class CalendarCollectionView(BaseView):
    """``GET /api/calendars`` — list calendars.

    ``POST /api/calendars`` — create a calendar.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(calendar_service_key)
        scope = self.request.query.get("scope", "user")
        if scope not in ("user", "household"):
            return error_response(
                422,
                "UNPROCESSABLE",
                "scope must be 'user' or 'household'.",
            )
        cals = await svc.list_calendars(ctx.username, scope=scope)
        return web.json_response([_cal_dict(c) for c in cals])

    async def post(self) -> web.Response:
        ctx = self.user
        body = await self.body()
        svc = self.svc(calendar_service_key)
        cal = await svc.create_calendar(
            name=body.get("name", ""),
            owner_username=ctx.username,
            color=body.get("color"),
        )
        return web.json_response(_cal_dict(cal), status=201)


class CalendarEventsView(BaseView):
    """``GET /api/calendars/{id}/events`` — list events in a calendar.

    ``POST /api/calendars/{id}/events`` — create an event in a calendar.

    Authorization: any active household member may create / edit
    events on any household member's personal calendar. The household
    is the unit of trust for personal calendars (§23.60) — coordinating
    "an event on Lina's calendar" is just writing to Lina's calendar
    directly. Owner-only gating would force users to "invite" each
    other, which is precisely the friction we removed by separating
    invites (cross-household, RSVP-bearing) from direct writes
    (intra-household, no RSVP).
    """

    async def get(self) -> web.Response:
        self.require_user()
        calendar_id = self.match("id")
        start = self.request.query.get("start")
        end = self.request.query.get("end")
        if not start or not end:
            return error_response(
                422, "UNPROCESSABLE", "Query params 'start' and 'end' are required."
            )
        svc = self.svc(calendar_service_key)
        events = await svc.list_events_in_range(calendar_id, start=start, end=end)
        return web.json_response(
            _sign_payload(self.request, await _event_dicts_with_copies(svc, events))
        )

    async def post(self) -> web.Response:
        ctx = self.user
        calendar_id = self.match("id")
        body = await self.body()
        svc = self.svc(calendar_service_key)
        event = await svc.create_event(
            calendar_id=calendar_id,
            summary=body.get("summary", ""),
            start=body.get("start", ""),
            end=body.get("end", ""),
            created_by=ctx.user_id,
            all_day=bool(body.get("all_day", False)),
            description=body.get("description"),
            attendees=body.get("attendees"),
            rrule=body.get("rrule"),
            rsvp_enabled=bool(body.get("rsvp_enabled", False)),
            # See ``strip_signature_query`` — drops any ``?exp=&sig=``
            # the SPA echoed back from a signed upload preview.
            cover_url=strip_signature_query(body.get("cover_url")),
            location=body.get("location"),
            # IANA wall-clock anchor the SPA computed for this event.
            # When absent the service falls back to user.tz → household.tz.
            tz=body.get("tz"),
            # Composer-stamped grouping uuid (issue #327). Optional —
            # absent / malformed values collapse to ``None`` inside the
            # service via ``_clean_client_event_uuid``, and the SPA's
            # content-key fallback covers those rows.
            client_event_uuid=body.get("client_event_uuid"),
        )
        payload = (await _event_dicts_with_copies(svc, [event]))[0]
        return web.json_response(_sign_payload(self.request, payload), status=201)


class CalendarEventDeleteView(BaseView):
    """``GET /api/calendars/events/{id}`` — read;
    ``PATCH /api/calendars/events/{id}`` — edit;
    ``DELETE /api/calendars/events/{id}`` — delete an event."""

    async def get(self) -> web.Response:
        """Read a single calendar event by id.

        The SPA's :class:`EventPostCard` fetches an event lazily by
        ``linked_event_id`` so it can render the full event card under
        an event-typed feed post.  Without this view the SPA fell back
        to the "🗓 This event isn't here anymore" placeholder for every
        event post — including events that exist and the user has
        permission to see.

        Space-scoped events are member-only (a non-member gets 404, like
        an unknown id); personal-calendar events fall back to the
        calendar repo (household trust rule, §23.60).
        """
        ctx = self.user
        event_id = self.match("id")
        space_cal_svc = self.svc(K.space_cal_service_key)
        if await space_cal_svc.resolve_space_id(event_id) is not None:
            # Same gate as every id-only space-event route: a non-member
            # gets the "not found" answer, never a 403 oracle.
            space_id, event, _member = await event_access(self, event_id, ctx.user_id)
            # Space events live in ``space_calendar_events`` and have no
            # household fan-out, so ``copies`` stays empty here (and in
            # every other space-calendar view) by design — don't "fix"
            # this by wiring ``_event_dicts_with_copies`` in.
            payload = _event_dict(event)
            # UI hint: the SPA hides RSVP controls when the caller can't
            # write (read-only subscriber, archived space). The RSVP
            # route still enforces it (403).
            payload["can_rsvp"] = await space_cal_svc.can_write(space_id, ctx.user_id)
            # UI hint: the event post card offers "Edit" only when the
            # calendar's access level lets the caller change it (§4.3).
            payload["can_edit"] = await space_cal_svc.can_edit_event(
                space_id, ctx.user_id, event
            )
            return web.json_response(_sign_payload(self.request, payload))
        # Fall through to personal-calendar lookup.  ``get_event``
        # raises ``KeyError`` when the event has been deleted; BaseView
        # maps it to the same 404 body as the space branch's non-member
        # answer, so the SPA shows the "isn't here anymore" hint
        # consistently and the two cases are indistinguishable.
        svc = self.svc(calendar_service_key)
        event = await svc.get_event(event_id)
        payload = (await _event_dicts_with_copies(svc, [event]))[0]
        return web.json_response(_sign_payload(self.request, payload))

    async def delete(self) -> web.Response:
        self.require_user()
        event_id = self.match("id")
        svc = self.svc(calendar_service_key)
        await svc.delete_event(event_id)
        return web.json_response({"ok": True})

    async def patch(self) -> web.Response:
        self.require_user()
        event_id = self.match("id")
        body = await self.body()
        svc = self.svc(calendar_service_key)
        # ``cover_url`` is tri-state: omitted = leave alone; explicit
        # ``null`` = clear; string = set. Pass the sentinel through
        # when the field isn't in the body so ``update_event`` keeps
        # the existing value.
        cover = (
            strip_signature_query(body["cover_url"])
            if "cover_url" in body
            else UNSET_COVER
        )
        # Tri-state again for ``location``: omitted = leave; ``null`` =
        # clear; string = set. The service trims + clamps the value.
        location = body.get("location", UNSET_LOCATION)
        event = await svc.update_event(
            event_id,
            summary=body.get("summary"),
            start=body.get("start"),
            end=body.get("end"),
            all_day=body.get("all_day"),
            description=body.get("description"),
            attendees=body.get("attendees"),
            rrule=body.get("rrule"),
            rsvp_enabled=body.get("rsvp_enabled"),
            cover_url=cover,
            location=location,
            tz=body.get("tz"),
            actor_user_id=self.user.user_id,
            # Composer-stamped grouping uuid (issue #327). Optional —
            # attaches a legacy event to a shared household group;
            # absent / null leaves any existing group id untouched.
            client_event_uuid=body.get("client_event_uuid"),
        )
        payload = (await _event_dicts_with_copies(svc, [event]))[0]
        return web.json_response(_sign_payload(self.request, payload))


async def _persist_imported_events(view, calendar_id, created_by, events):
    """Write parsed import events; report how many were added vs updated.

    An event whose ``client_event_uuid`` (derived from the ICS ``UID``)
    already sits on this calendar is updated in place, so re-importing
    the same file converges instead of duplicating. Events that vanished
    from the file are left alone — import is not a sync.
    """
    svc = view.svc(calendar_service_key)
    persisted = []
    created = 0
    for ev in events:
        event, was_created = await svc.import_event(
            calendar_id=calendar_id,
            created_by=created_by,
            event=ev,
        )
        persisted.append(event)
        created += int(was_created)
    return web.json_response(
        _sign_payload(
            view.request,
            {
                "events": [_event_dict(e) for e in persisted],
                "created": created,
                "updated": len(persisted) - created,
            },
        ),
        status=201,
    )


class CalendarImportIcsView(BaseView):
    """``POST /api/calendars/{id}/import_ics`` — import events from an ICS file.

    Accepts raw ``text/calendar`` bytes OR a JSON body ``{"ics": "..."}``.
    Does not require AI support.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        calendar_id = self.match("id")
        import_svc = self.request.app[K.calendar_import_service_key]

        content_type = self.request.headers.get("Content-Type", "")
        if "application/json" in content_type:
            payload = await self.body()
            ics_text = str(payload.get("ics") or "")
            if not ics_text:
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    "Missing 'ics' in JSON body",
                )
            ics_bytes = ics_text.encode("utf-8")
        else:
            ics_bytes = await self.request.read()

        try:
            events = await import_svc.import_ics(ics_bytes=ics_bytes)
        except AICalendarImportError as exc:
            return error_response(422, "ICS_PARSE_ERROR", str(exc))

        return await _persist_imported_events(
            self,
            calendar_id,
            ctx.user_id,
            events,
        )


class CalendarImportImageView(BaseView):
    """``POST /api/calendars/{id}/import_image`` — AI-generate events from a photo.

    Accepts raw ``image/*`` bytes OR JSON ``{"image_data_url", "caption"}``.
    Returns 503 when the adapter has no AI backend.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        calendar_id = self.match("id")
        import_svc = self.request.app[K.calendar_import_service_key]

        content_type = self.request.headers.get("Content-Type", "")
        caption: str | None = self.request.query.get("caption")
        if content_type.startswith("image/"):
            body = await self.request.read()
            mime = content_type
        else:
            payload = await self.body()
            data_url: str = str(payload.get("image_data_url") or "")
            caption = caption or payload.get("caption")
            if not data_url.startswith("data:"):
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    "image_data_url must start with 'data:'",
                )
            try:
                header, b64 = data_url.split(",", 1)
                mime = header.split(":", 1)[1].split(";", 1)[0]
                body = base64.b64decode(b64)
            except (ValueError, IndexError) as exc:
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    f"Could not decode image_data_url: {exc}",
                )

        try:
            events = await import_svc.import_from_image(
                image_bytes=body,
                mime_type=mime or "image/jpeg",
                locale=getattr(ctx, "metadata", {}).get("locale") or "en",
                caption=caption,
            )
        except AICalendarImportUnavailable as exc:
            return error_response(503, "AI_AGENT_UNAVAILABLE", str(exc))
        except AICalendarImportError as exc:
            return error_response(422, "AI_PARSE_ERROR", str(exc))

        return await _persist_imported_events(
            self,
            calendar_id,
            ctx.user_id,
            events,
        )


class CalendarImportPromptView(BaseView):
    """``POST /api/calendars/{id}/import_prompt`` — AI-generate events from text.

    Body is JSON ``{"prompt": "..."}``. Returns 503 when the adapter has no
    AI backend.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        calendar_id = self.match("id")
        import_svc = self.request.app[K.calendar_import_service_key]

        payload = await self.body()
        prompt = str(payload.get("prompt") or "").strip()
        if not prompt:
            return error_response(
                422,
                "UNPROCESSABLE",
                "Missing 'prompt' in JSON body",
            )

        try:
            events = await import_svc.import_from_prompt(
                prompt=prompt,
                locale=getattr(ctx, "metadata", {}).get("locale") or "en",
            )
        except AICalendarImportUnavailable as exc:
            return error_response(503, "AI_AGENT_UNAVAILABLE", str(exc))
        except AICalendarImportError as exc:
            return error_response(422, "AI_PARSE_ERROR", str(exc))

        return await _persist_imported_events(
            self,
            calendar_id,
            ctx.user_id,
            events,
        )


# ── Space-scoped calendar + RSVPs (§23.7) ─────────────────────────────
#
# Scope (§24.11): every ``/api/spaces/{id}/calendar/events[/{eid}]``
# handler checks membership of the PATH space (403 for a non-member,
# before any feature or id check), honours the per-space ``calendar``
# feature, and passes the path space into the service — an event id
# from another space is 404 and nothing changes. Writes additionally
# require a writable seat (subscribers → 403) in a non-archived space
# (→ 403) via :meth:`SpaceCalendarService.require_writer`.


class _SpaceCalendarBase(BaseView):
    """Shared membership / feature / writer gate for the space calendar."""

    async def _require_member(
        self, space_id: str, user_id: str, *, write: bool = False
    ) -> bool:
        space_repo = self.svc(K.space_repo_key)
        if await space_repo.get_member(space_id, user_id) is None:
            return False
        await self.require_space_feature(space_id, "calendar")
        if write:
            await self.svc(K.space_cal_service_key).require_writer(space_id, user_id)
        return True


class SpaceCalendarEventsView(_SpaceCalendarBase):
    """``GET /api/spaces/{id}/calendar/events`` — list events in a space calendar.

    ``POST /api/spaces/{id}/calendar/events`` — create an event in a space calendar.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        start = self.request.query.get("start")
        end = self.request.query.get("end")
        if not start or not end:
            return error_response(
                422,
                "UNPROCESSABLE",
                "Query params 'start' and 'end' are required.",
            )
        space_cal_svc = self.svc(K.space_cal_service_key)
        events = await space_cal_svc.list_events_in_range(
            space_id,
            start=start,
            end=end,
        )
        # UI hint per row: may the caller edit / delete it (the calendar's
        # access level, §4.3)? The write routes re-check.
        hints = await space_cal_svc.can_edit_events(space_id, ctx.user_id, events)
        rows = [
            {**_event_dict(e), "can_edit": allowed}
            for e, allowed in zip(events, hints, strict=True)
        ]
        return web.json_response(_sign_payload(self.request, rows))

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        space_cal_svc = self.svc(K.space_cal_service_key)
        try:
            event = await space_cal_svc.create_event(
                space_id=space_id,
                summary=str(body.get("summary") or body.get("title") or ""),
                start=str(body.get("start") or body.get("start_at") or ""),
                end=str(body.get("end") or body.get("end_at") or ""),
                created_by=ctx.user_id,
                description=body.get("description"),
                all_day=bool(body.get("all_day", False)),
                # Validated by the service (ids, once each, a cap).
                attendees=body.get("attendees"),
                rrule=body.get("rrule"),
                capacity=body.get("capacity"),
                cover_url=strip_signature_query(body.get("cover_url")),
                location=body.get("location"),
                tz=body.get("tz"),
                announce_in_feed=bool(body.get("announce_in_feed", False)),
            )
        except CodedError:
            # ``InvalidMediaRefError`` is also a ``ValueError`` — let
            # ``BaseView._iter`` answer it with its stable code.
            raise
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        # Service publishes CalendarEventCreated internally — don't
        # double-publish (previous route called bus.publish again,
        # double-firing HA bridge + WS).
        payload = _event_dict(event)
        if bool(body.get("announce_in_feed", False)) and not event.announce_in_feed:
            # Saved, but the feed card did not go out (§4.3 posts level).
            # Under MODERATED it waits in the review queue; otherwise it was
            # dropped. Tell the creator which, so the SPA can say so.
            moderation = self.request.app.get(K.space_moderation_service_key)
            card = (
                await moderation.find_pending(
                    space_id, ctx.user_id, linked_event_id=event.id
                )
                if moderation is not None
                else None
            )
            if card is not None:
                payload["announce_queued"] = True
                payload["announce_item_id"] = card.id
            else:
                payload["announce_suppressed"] = True
                payload[
                    "announce_suppressed_reason"
                ] = await space_cal_svc.announce_refusal(space_id, ctx.user_id)
        return web.json_response(_sign_payload(self.request, payload), status=201)


class SpaceCalendarEventDetailView(_SpaceCalendarBase):
    """``PATCH`` / ``DELETE /api/spaces/{id}/calendar/events/{eid}``."""

    async def patch(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        event_id = self.match("eid")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        space_cal_svc = self.svc(K.space_cal_service_key)
        body = await self.body()
        try:
            cover = (
                strip_signature_query(body["cover_url"])
                if "cover_url" in body
                else UNSET_COVER
            )
            location = body.get("location", UNSET_LOCATION)
            event = await space_cal_svc.update_event(
                event_id,
                space_id=space_id,
                actor_user_id=ctx.user_id,
                summary=body.get("summary") or body.get("title"),
                start=body.get("start") or body.get("start_at"),
                end=body.get("end") or body.get("end_at"),
                all_day=body.get("all_day"),
                description=body.get("description"),
                attendees=body.get("attendees"),
                rrule=body.get("rrule"),
                capacity=body.get("capacity"),
                clear_capacity=bool(body.get("clear_capacity", False)),
                cover_url=cover,
                location=location,
                tz=body.get("tz"),
            )
        except KeyError:
            return error_response(404, "NOT_FOUND", "Event not found.")
        except CodedError:
            raise
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response(_sign_payload(self.request, _event_dict(event)))

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        event_id = self.match("eid")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        space_cal_svc = self.svc(K.space_cal_service_key)
        await space_cal_svc.delete_event(
            event_id, space_id=space_id, actor_user_id=ctx.user_id
        )
        return web.json_response({"ok": True})


# Back-compat alias — the old name is still used in some tests/imports.
SpaceCalendarEventDeleteView = SpaceCalendarEventDetailView


#: Subscriber-refusal wording for RSVP writes.
_RSVP_ACTION = "RSVP to events"


class CalendarEventRsvpView(BaseView):
    """``POST`` / ``DELETE /api/calendars/events/{id}/rsvp`` — RSVP to / clear-RSVP from an event.

    Space-scoped: the event's ``calendar_id`` doubles as the owning
    ``space_id`` (see :class:`SpaceCalendarService.create_event`). We
    reject non-members so a user who only knows the event id can't
    vote on a private space, and scope the fan-out to space members
    so RSVP counts don't leak to unrelated households.

    For recurring events, ``occurrence_at`` is required (body field on
    POST, query string on DELETE) and must match a real occurrence
    under the event's RRULE. For non-recurring events it may be
    omitted; the service defaults to ``event.start``.

    A personal-calendar event answers the same way: the invitee answers
    their copy of another household's invite (``origin='remote_invite'``)
    with the same three words, and the answer goes to the organiser as
    ``PERSONAL_CALENDAR_RSVP_*`` (:meth:`CalendarService.set_rsvp`). One
    answer per invite — ``occurrence_at`` is not read.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        event_id = self.match("id")
        body = await self.body()
        status = str(body.get("status") or "")
        occurrence_at = body.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        if await space_cal_svc.resolve_space_id(event_id) is None:
            invite_status = INVITE_STATUS_FOR_ANSWER.get(status)
            if invite_status is None:
                return error_response(
                    422, "UNPROCESSABLE", "Answer going, maybe or declined."
                )
            cal_svc = self.svc(calendar_service_key)
            await cal_svc.get_event(event_id)  # 404 for an unknown id
            await cal_svc.set_rsvp(
                event_id=event_id, user_id=ctx.user_id, status=invite_status
            )
            return web.json_response({"ok": True, "status": status})

        space_id, _event, _member = await event_access(
            self, event_id, ctx.user_id, write=True, action=_RSVP_ACTION
        )

        try:
            await space_cal_svc.rsvp(
                event_id=event_id,
                user_id=ctx.user_id,
                status=status,
                occurrence_at=occurrence_at,
            )
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        except KeyError:
            return error_response(404, "NOT_FOUND", "Event not found.")

        return await _broadcast_rsvp_counts(
            self,
            event_id=event_id,
            space_id=space_id,
            occurrence_at=occurrence_at,
        )

    async def delete(self) -> web.Response:
        ctx = self.user
        event_id = self.match("id")
        occurrence_at = self.request.query.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        if await space_cal_svc.resolve_space_id(event_id) is None:
            cal_svc = self.svc(calendar_service_key)
            await cal_svc.get_event(event_id)  # 404 for an unknown id
            await cal_svc.clear_rsvp(event_id=event_id, user_id=ctx.user_id)
            return web.json_response({"ok": True})

        space_id, _event, _member = await event_access(
            self, event_id, ctx.user_id, write=True, action=_RSVP_ACTION
        )

        try:
            await space_cal_svc.remove_rsvp(
                event_id=event_id,
                user_id=ctx.user_id,
                occurrence_at=occurrence_at,
            )
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))

        return await _broadcast_rsvp_counts(
            self,
            event_id=event_id,
            space_id=space_id,
            occurrence_at=occurrence_at,
        )


async def _broadcast_rsvp_counts(
    view: BaseView,
    *,
    event_id: str,
    space_id: str,
    occurrence_at: str | None,
    extra: dict | None = None,
) -> web.Response:
    """Aggregate RSVP counts (per-occurrence when given), broadcast a
    ``calendar.rsvp_updated`` WS frame, return the JSON response."""
    space_cal_svc = view.svc(K.space_cal_service_key)
    space_repo = view.svc(K.space_repo_key)
    rsvps = await space_cal_svc.list_rsvps(
        event_id,
        occurrence_at=occurrence_at,
    )
    counts: dict[str, int] = {
        "going": 0,
        "maybe": 0,
        "declined": 0,
        "requested": 0,
        "waitlist": 0,
    }
    for r in rsvps:
        counts[r.status] = counts.get(r.status, 0) + 1
    ws = view.svc(K.ws_manager_key)
    member_ids = await space_repo.list_local_member_user_ids(space_id)
    frame: dict = {
        "type": "calendar.rsvp_updated",
        "event_id": event_id,
        "space_id": space_id,
        "counts": counts,
    }
    if occurrence_at is not None:
        frame["occurrence_at"] = occurrence_at
    await ws.broadcast_to_users(member_ids, frame)
    body: dict = {"ok": True, "counts": counts}
    if extra:
        body.update(extra)
    return web.json_response(body)


async def event_access(
    view: BaseView,
    event_id: str,
    user_id: str,
    *,
    write: bool = False,
    action: str = "edit the calendar",
) -> tuple[str, CalendarEvent, SpaceMember]:
    """Gate for the id-only ``/api/calendars/events/{id}/…`` space-event routes.

    The event's own space (resolved from the row, never a client
    claim) decides. An unknown event and an event in a space the caller
    is not a member of are the SAME answer — :class:`KeyError` (→ 404)
    — so the id-only routes are no existence oracle for other spaces'
    events. Membership is the local ``space_members`` row only: an
    accepted invitation is not membership (a member who left or was
    removed keeps their accepted invitation row). Then the space's
    ``calendar`` feature (403 ``FEATURE_DISABLED``); ``write`` (RSVP /
    approval) additionally refuses a read-only subscriber and an
    archived space (403) via :meth:`SpaceCalendarService.require_writer`,
    naming ``action`` in the subscriber refusal.
    """
    svc = view.svc(K.space_cal_service_key)
    space_id = await svc.resolve_space_id(event_id)
    if space_id is None:
        raise NotFoundError(f"event {event_id!r} not found")
    member = await view.svc(K.space_repo_key).get_member(space_id, user_id)
    if member is None:
        raise NotFoundError(f"event {event_id!r} not found")
    await view.require_space_feature(space_id, "calendar")
    if write:
        await svc.require_writer(space_id, user_id, action=action)
    event = await svc.get_event_in_space(event_id, space_id=space_id)
    return space_id, event, member


class CalendarEventApprovalView(BaseView):
    """``POST /api/calendars/events/{id}/approve`` — host approval action.

    Phase C: approve or deny a member's pending request-to-join on a
    capped event. Body: ``{"user_id": str, "occurrence_at"?: str,
    "action": "approve" | "deny"}``. Approver gate: caller must be the
    event creator OR a space owner / admin / moderator.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        event_id = self.match("id")
        body = await self.body()
        target_user = str(body.get("user_id") or "").strip()
        action = str(body.get("action") or "").strip()
        occurrence_at = body.get("occurrence_at")
        if not target_user or action not in ("approve", "deny"):
            return error_response(
                422,
                "UNPROCESSABLE",
                "user_id and action ('approve' | 'deny') required.",
            )

        space_cal_svc = self.svc(K.space_cal_service_key)
        # Approver = event creator OR content authority (owner / admin /
        # moderator) — deciding on somebody else's event is moderation; a
        # member with a writable seat in a non-archived space.
        space_id, event, member = await event_access(
            self, event_id, ctx.user_id, write=True, action="approve RSVPs"
        )
        is_creator = event.created_by == ctx.user_id
        is_moderator = member.role in CONTENT_AUTHORITY_ROLES
        if not (is_creator or is_moderator):
            return error_response(
                403,
                "FORBIDDEN",
                "Only the event creator or a space moderator can approve.",
            )

        try:
            if action == "approve":
                new_status = await space_cal_svc.approve_rsvp(
                    event_id=event_id,
                    user_id=target_user,
                    occurrence_at=occurrence_at,
                )
            else:
                await space_cal_svc.deny_rsvp(
                    event_id=event_id,
                    user_id=target_user,
                    occurrence_at=occurrence_at,
                )
                new_status = None
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))

        return await _broadcast_rsvp_counts(
            self,
            event_id=event_id,
            space_id=space_id,
            occurrence_at=occurrence_at,
            extra={"action": action, "new_status": new_status},
        )


class CalendarEventPendingView(BaseView):
    """``GET /api/calendars/events/{id}/pending`` — list pending requests.

    Phase C: returns ``requested`` RSVPs for the host UI. Approver-only.
    Optional ``?occurrence_at=`` query string to scope to one occurrence.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        event_id = self.match("id")
        occurrence_at = self.request.query.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        _space_id, event, member = await event_access(self, event_id, ctx.user_id)
        is_moderator = member.role in CONTENT_AUTHORITY_ROLES
        if event.created_by != ctx.user_id and not is_moderator:
            return error_response(
                403,
                "FORBIDDEN",
                "Only the event creator or a space moderator can list pending "
                "requests.",
            )
        pending = await space_cal_svc.list_pending(
            event_id,
            occurrence_at=occurrence_at,
        )
        return web.json_response(
            {
                "pending": [
                    {
                        "user_id": r.user_id,
                        "occurrence_at": r.occurrence_at,
                        "updated_at": r.updated_at,
                    }
                    for r in pending
                ],
            }
        )


class CalendarEventRemindersView(BaseView):
    """``GET / POST / DELETE /api/calendars/events/{id}/reminders``.

    Phase D: per-user, per-occurrence reminders. The scheduler polls
    rows whose ``fire_at`` window has come due and emits a push.
    """

    async def _ensure_member(self, event_id: str) -> tuple[str, str]:
        ctx = self.user
        # Reminders are the caller's own, never federated — read access
        # to the event is enough (subscribers may set them too).
        space_id, _event, _member = await event_access(self, event_id, ctx.user_id)
        return space_id, ctx.user_id

    async def get(self) -> web.Response:
        event_id = self.match("id")
        _space_id, user_id = await self._ensure_member(event_id)
        occurrence_at = self.request.query.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        reminders = await space_cal_svc.list_reminders(
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occurrence_at,
        )
        return web.json_response(
            {
                "reminders": [
                    {
                        "minutes_before": r.minutes_before,
                        "occurrence_at": r.occurrence_at,
                        "fire_at": r.fire_at,
                        "sent_at": r.sent_at,
                    }
                    for r in reminders
                ]
            }
        )

    async def post(self) -> web.Response:
        event_id = self.match("id")
        _space_id, user_id = await self._ensure_member(event_id)
        body = await self.body()
        try:
            minutes_before = int(body.get("minutes_before", -1))
        except TypeError, ValueError:
            return error_response(
                422,
                "UNPROCESSABLE",
                "minutes_before must be an integer.",
            )
        occurrence_at = body.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        try:
            reminder = await space_cal_svc.add_reminder(
                event_id=event_id,
                user_id=user_id,
                minutes_before=minutes_before,
                occurrence_at=occurrence_at,
            )
        except KeyError:
            return error_response(404, "NOT_FOUND", "Event not found.")
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response(
            {
                "minutes_before": reminder.minutes_before,
                "occurrence_at": reminder.occurrence_at,
                "fire_at": reminder.fire_at,
            },
            status=201,
        )

    async def delete(self) -> web.Response:
        event_id = self.match("id")
        _space_id, user_id = await self._ensure_member(event_id)
        try:
            minutes_before = int(self.request.query.get("minutes_before", -1))
        except TypeError, ValueError:
            return error_response(
                422,
                "UNPROCESSABLE",
                "minutes_before query string required.",
            )
        occurrence_at = self.request.query.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        await space_cal_svc.remove_reminder(
            event_id=event_id,
            user_id=user_id,
            minutes_before=minutes_before,
            occurrence_at=occurrence_at,
        )
        return web.json_response({"ok": True})


class CalendarEventRsvpsView(BaseView):
    """``GET /api/calendars/events/{id}/rsvps`` — list RSVPs for an event.

    Accepts ``?occurrence_at=<iso>`` to scope to a single occurrence
    of a recurring event. Without it, returns RSVPs across all
    occurrences (each row carries its own ``occurrence_at`` so callers
    can group client-side).

    A personal-calendar event reads like the event itself (household
    trust, §23.60): on the organiser's household every invitee's answer,
    on an invitee's copy their own — in the app's words.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        event_id = self.match("id")
        occurrence_at = self.request.query.get("occurrence_at")
        space_cal_svc = self.svc(K.space_cal_service_key)
        if await space_cal_svc.resolve_space_id(event_id) is None:
            cal_svc = self.svc(calendar_service_key)
            await cal_svc.get_event(event_id)  # 404 for an unknown id
            answers = [
                r
                for r in await cal_svc.list_rsvps(event_id)
                if r.status in ANSWER_FOR_INVITE_STATUS
            ]
            return web.json_response(
                {
                    "rsvps": [
                        {
                            "user_id": r.user_id,
                            "status": ANSWER_FOR_INVITE_STATUS[r.status],
                            "updated_at": r.updated_at,
                            "occurrence_at": r.occurrence_at,
                        }
                        for r in answers
                    ],
                }
            )
        # Who RSVP'd is space content — members of the event's own
        # space only (same gate as the event read).
        await event_access(self, event_id, ctx.user_id)
        rsvps = await space_cal_svc.list_rsvps(
            event_id,
            occurrence_at=occurrence_at,
        )
        return web.json_response(
            {
                "rsvps": [
                    {
                        "user_id": r.user_id,
                        "status": r.status,
                        "updated_at": r.updated_at,
                        "occurrence_at": r.occurrence_at,
                    }
                    for r in rsvps
                ],
            }
        )
