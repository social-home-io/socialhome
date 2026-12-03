"""Calendar service — thin orchestration wrapper around calendar repos.

Provides service-layer entry points for personal calendars and space
calendar events. Route handlers call these methods; no SQL in routes.

Raises the usual domain exceptions:

* ``KeyError``   → 404 (calendar or event not found)
* ``ValueError`` → 422 (validation failure)
"""

from __future__ import annotations

import logging
import pathlib
import secrets
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..domain.calendar import (
    ANSWER_FOR_INVITE_STATUS,
    INVITE_STATUS_FOR_ANSWER,
    MAX_REMINDER_MINUTES,
    MAX_REMINDERS_PER_OCCURRENCE,
    OCCURRENCE_ID_SEPARATOR,
    Calendar,
    CalendarEvent,
    CalendarEventCopy,
    CalendarEventCreate,
    CalendarRSVP,
    EventReminder,
    RsvpPastError,
    RSVPStatus,
    RsvpWrite,
    answer_stamp_after,
    answer_stamp_settling,
    calendar_event_to_wire_dict,
    calendar_record,
    clean_attendees,
    clean_location,
    material_changes,
    series_answer_key,
    validate_capacity,
)
from ..domain.child_protection import ProtectedCapability
from ..domain.errors import (
    CodedError,
    InviteAnswerNeedsGuardianError,
    InviteAnswerRefusedError,
    InviteNeedsGuardianError,
    NotFoundError,
    WrongTypeError,
)
from ..domain.events import (
    CalendarEventCreated,
    CalendarEventDeleted,
    CalendarEventUpdated,
    CalendarInviteAnswersChanged,
    SpaceMemberLeft,
    SpaceRsvpChanged,
    UserProvisioned,
)
from ..domain.federation import FederationEventType
from ..domain.federation_capabilities import FederationCapability
from ..domain.relay_media_frame import (
    SPACE_CALENDAR_ITEM_MAX_BYTES,
    require_space_item_fits,
    space_item_bytes,
    space_item_too_large,
)
from ..domain.space import (
    MODERATION_BLOCK_KEY,
    AccessDecision,
    ContentAction,
    HostTooOldError,
    ModerationQueueFullError,
    ModerationTargetGoneError,
    Space,
    SpaceArchivedError,
    SpaceModerationItem,
    SpacePermissionError,
)
from ..domain.space_media_fields import item_media_urls
from ..federation.owner_bound_id import (
    SPACE_CALENDAR_EVENT_KIND,
    SPACE_POST_KIND,
    mint_owner_bound_id,
)
from ..infrastructure.event_bus import EventBus
from ..media.cleanup import unlink_space_item_media
from ..media_signer import strip_signature_query
from ..repositories.calendar_repo import AbstractCalendarRepo, AbstractSpaceCalendarRepo
from ..repositories.space_repo import AbstractSpaceRepo
from ..utils.datetime import as_utc
from ..utils.rrule import clean_rrule
from ..utils.timezones import is_valid_tz, parse_all_day_bound, parse_event_bound
from .bus_publisher import BusPublisherMixin
from .content_access import ContentAccessMixin
from .file_hashes_sender import FileHashesMixin
from .inbound_media_store import require_local_media_ref
from .media_ref_guard import MediaRefGuardedMixin
from .moderation_release import with_release
from .protection_gate import ProtectionGateMixin
from .space_media_refs import SpaceMediaRefsMixin
from .space_moderation_service import ApplyResult, item_payload_snapshot
from .space_service import SpaceService

if TYPE_CHECKING:
    from ..repositories.federation_repo import AbstractFederationRepo
    from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
    from ..repositories.user_repo import AbstractUserRepo
    from .space_media_sync_service import SpaceMediaSyncService
    from .space_moderation_service import ModerationSubmitter

log = logging.getLogger(__name__)


# Sentinel used by ``update_event(... cover_url=...)`` to distinguish
# "no change" from "explicit clear". Other update fields use
# ``None``/``"no change"`` because they have no meaningful empty
# value at the wire level — cover_url's clear-vs-keep ambiguity
# needs the extra signal.
_UNSET: object = object()

#: Signature of a ``ux_calendar_events_fanout`` violation
#: (``0047_calendar_fanout_dedupe.sql`` — one local fan-out copy per
#: ``(calendar_id, client_event_uuid)``) inside an ``IntegrityError``
#: message. SQLite names the INDEXED COLUMNS, not the index, in a
#: UNIQUE-constraint message ("UNIQUE constraint failed: t.a, t.b"),
#: so the column pair is the only discriminator available — and it is
#: exact, since no other index on ``calendar_events`` covers that pair.
#: ``update_event`` uses it to tell a client-caused uuid collision
#: (→ 422) from any other integrity failure on the same statement
#: (→ propagate unchanged, 500).
_FANOUT_UNIQUE_VIOLATION = (
    "UNIQUE constraint failed: "
    "calendar_events.calendar_id, calendar_events.client_event_uuid"
)


# Public alias for routes that need to express "leave the cover_url
# field as-is" when invoking ``update_event``. Resolves to the same
# sentinel object so identity comparison (``is _UNSET``) works.
UNSET_COVER: object = _UNSET
#: Same shape as ``UNSET_COVER`` for the ``location`` field. The
#: route layer hands this in when the request body omits ``location``
#: so the service knows "leave the existing value alone" — an explicit
#: ``None`` from the client still clears it.
UNSET_LOCATION: object = _UNSET


def _clean_cover_url(value: str | None) -> str | None:
    """Normalise a cover URL coming from the client.

    Empty strings collapse to ``None`` so the column stays NULL when
    the user picked a file then "Removed" it before saving. Signed
    URLs round-trip through ``strip_signature_query`` so the stored
    value is the canonical ``/api/media/{filename}`` form — the
    media-signer re-signs on every read.
    """
    if not value:
        return None
    # Local uploads only (docs/principles.md "No third-party fetches").
    return require_local_media_ref(strip_signature_query(value), field="cover_url")


class _CoverGuard(MediaRefGuardedMixin):
    """The cover check both calendar services share: a cover is a media
    reference, so its writer must be able to open the file."""

    __slots__ = ()

    async def _openable_cover(self, cover: str | None, *, user_id: str) -> str | None:
        await self._require_openable_media((cover,), user_id=user_id, field="cover_url")
        return cover


def _updated_cover_url(value: str | None, stored: str | None) -> str | None:
    """:func:`_clean_cover_url` for an edit.

    A value equal to the stored cover is kept unchanged even when it
    predates the local-only rule: the read path serves such a cover as
    ``null``, but an older client may still echo the stored value back on
    every save, and a title / time edit must not 422 because of it. Any
    *other* value is a new cover and must be a local upload.
    """
    if value and value == stored:
        return stored
    return _clean_cover_url(value)


def calendar_event_too_large(
    event: CalendarEvent, *, was: CalendarEvent | None = None
) -> bool:
    """Whether a space calendar event — measured whole: its record as it
    travels (:func:`~socialhome.domain.calendar.calendar_record`, every
    field) — is over the limit every space has
    (``SPACE_CALENDAR_ITEM_MAX_BYTES``) and larger than *was*, the event as
    held now: an edit that makes an event stored before the limit no
    larger is not too large."""
    return space_item_too_large(
        calendar_record(event),
        limit=SPACE_CALENDAR_ITEM_MAX_BYTES,
        was=calendar_record(was) if was is not None else None,
    )


def require_calendar_event_fits(
    event: CalendarEvent, *, was: CalendarEvent | None = None
) -> None:
    """413 (``SPACE_ITEM_TOO_LARGE``) for :func:`calendar_event_too_large`."""
    require_space_item_fits(
        calendar_record(event),
        limit=SPACE_CALENDAR_ITEM_MAX_BYTES,
        was=calendar_record(was) if was is not None else None,
    )


def log_calendar_event_not_stored(what: str, event: CalendarEvent, source: str) -> None:
    """The WARNING a receiver writes when it does not store a calendar
    event over the limit (larger than its copy)."""
    log.warning(
        "%s from %s: calendar event %s is over the limit of its kind (%d of "
        "%d bytes) and larger than the copy held — not stored",
        what,
        source,
        event.id,
        space_item_bytes(calendar_record(event)),
        SPACE_CALENDAR_ITEM_MAX_BYTES,
    )


def _event_bound(
    value: str, *, tz: str, is_end: bool, all_day: bool, tz_given: bool
) -> datetime:
    """An API ``start`` / ``end`` → the stored UTC instant.

    An all-day event sent without a ``tz`` names the day written in the
    value (:func:`parse_all_day_bound`), anchored to the resolved ``tz``;
    everything else — a timed event, or an all-day one whose request
    carried the zone its instants were computed in (the SPA) — keeps its
    instant (:func:`parse_event_bound`).
    """
    if all_day and not tz_given:
        return parse_all_day_bound(value, tz=tz, is_end=is_end)
    return parse_event_bound(value, tz=tz, is_end=is_end)


def _clean_client_event_uuid(value: str | None) -> str | None:
    """Normalise the client-stamped grouping uuid.

    The SPA's composer mints a v4 UUID before a multi-target fan-out
    and ships it as ``client_event_uuid`` on every ``POST`` in the
    batch — same UUID on every resulting row so the agenda's grouper
    can merge by intent (see issue #327).

    We accept lowercase hex with optional dashes, trim whitespace, and
    cap the length so a malicious / mis-wired client can't pump
    arbitrary bytes into the column. ``None`` / empty / overlong /
    garbage shapes collapse to ``None`` — the content-key fallback
    in :func:`groupSharedEvents` picks up the slack.
    """
    if value is None:
        return None
    trimmed = value.strip().lower()
    if not trimmed:
        return None
    # UUID hex with optional dashes — 32 chars without, 36 with the
    # canonical 8-4-4-4-12 shape. Anything else is rejected (the
    # column is wide enough for either shape; we just don't want a
    # client jamming a 1 KiB string in here).
    if len(trimmed) not in (32, 36):
        return None
    allowed = set("0123456789abcdef-")
    if any(c not in allowed for c in trimmed):
        return None
    return trimmed


#: Default colours for freshly-created household calendars. The
#: service walks this list in order and picks the first hue not yet
#: taken by an existing calendar so members get visually distinct
#: chips on the first overlay-on moment. The hex values mirror the
#: SPA's chip palette (``_CAL_HUES`` in
#: ``client/src/features/calendar/CalendarPage.tsx``); the first four
#: are the SH design tokens (``--sh-primary`` / ``--sh-success`` /
#: ``--sh-warning`` / ``--sh-danger``) flattened to literal hex so a
#: backend caller can persist them without a CSS context.
_DEFAULT_CALENDAR_PALETTE: tuple[str, ...] = (
    "#D2542A",  # terracotta — --sh-primary
    "#1F4438",  # moss      — --sh-success
    "#C8902F",  # honey     — --sh-warning
    "#EF4444",  # red       — --sh-danger
    "#7B5BA8",  # plum
    "#3F7B8C",  # dusty teal
    "#A89344",  # ochre
    "#5C7B5A",  # sage
    "#9B5B3F",  # cinnamon
    "#34688D",  # navy
    "#7C9D5F",  # olive
    "#B57E47",  # amber
    "#5B8E8E",  # slate teal
    "#8C5777",  # rose-plum
    "#46735A",  # pine
    "#BC6C68",  # brick rose
)


class CalendarService(_CoverGuard, BusPublisherMixin, ProtectionGateMixin):
    """Personal calendar operations."""

    __slots__ = (
        "_bus",
        "_child_protection",
        "_fed_repo",
        "_federation",
        "_household",
        "_media_guard",
        "_repo",
        "_user_repo",
    )

    def __init__(
        self,
        calendar_repo: AbstractCalendarRepo,
        bus: EventBus | None = None,
    ) -> None:
        self._repo = calendar_repo
        self._bus = bus
        self._household = None
        self._federation = None
        self._fed_repo: AbstractFederationRepo | None = None
        self._user_repo: AbstractUserRepo | None = None
        self._child_protection = None

    def attach_household_features(self, svc) -> None:
        """Wire :class:`PreferencesService` for toggle enforcement (§18)."""
        self._household = svc

    def attach_federation(
        self,
        federation_service,
        *,
        federation_repo: AbstractFederationRepo,
        user_repo: AbstractUserRepo,
    ) -> None:
        """Wire cross-household invite delivery.

        Personal calendar events that name remote attendees fan out to
        each attendee's home instance via
        :meth:`FederationService.send_event`. Local-only events
        (no attendees, or attendees that resolve to the local instance —
        rejected at validate-time) never produce envelopes. The
        ``federation_repo`` is needed to confirm the peer is paired
        before we route to it; ``user_repo`` resolves user → instance.
        """
        self._federation = federation_service
        self._fed_repo = federation_repo
        self._user_repo = user_repo

    async def _require_calendar_enabled(self) -> None:
        if self._household is not None:
            await self._household.require_enabled("calendar")

    async def _resolve_personal_tz(
        self,
        explicit: str | None,
        *,
        owner_username: str,
    ) -> str:
        """Pick the IANA tz for a new personal calendar event.

        Chain: explicit (from the request) → owner's ``users.tz`` →
        household ``tz`` → ``"UTC"``. Each layer always returns a
        concrete IANA name thanks to ``NOT NULL DEFAULT 'UTC'`` in
        ``0002_calendar_timezone.sql``; once an admin / the user / the
        SPA has touched the relevant row the resolution prefers the
        more specific value over the household fallback.

        Validation is best-effort (:func:`is_valid_tz`): an unknown
        IANA name from the request falls back to the next layer rather
        than 400'ing — the SPA always sends a value detected by
        ``Intl`` so this is a safety belt for hand-written API clients.
        """
        if explicit:
            if is_valid_tz(explicit):
                return explicit
            log.warning(
                "calendar create_event got unknown tz %r — falling "
                "back to owner / household",
                explicit,
            )
        if self._user_repo is not None:
            owner = await self._user_repo.get(owner_username)
            if owner is not None and owner.tz and owner.tz != "UTC":
                return owner.tz
        if self._household is not None:
            household = await self._household.get_household()
            return household.tz
        return "UTC"

    async def _validate_attendees(
        self,
        attendees: list[str] | tuple[str, ...] | None,
        *,
        organiser: str,
        calendar: Calendar,
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Reject local user_ids; return (cleaned, instance_for_user).

        An invite is a message from ``organiser`` to each attendee, and it
        names the *calendar*'s owner and the calendar (review C2), so it
        goes only to people the one sending rule lets both reach
        (:meth:`_may_reach_from`: the DM rule, no guardian block) — refused
        here with 403 ``INVITE_NEEDS_GUARDIAN``; nothing is sent.

        Personal-calendar invites are reserved for confirmed paired-
        instance users. Coordinating with a household member is done by
        writing directly to that member's calendar (handled via the
        dialog's calendar selector), not via the invite list — so a
        local user_id appearing here is a mis-wired client and we
        reject it with 422 rather than silently accept.

        ``instance_for_user`` maps each accepted attendee user_id to its
        home instance so the federation outbound knows where to send
        the envelope without re-querying.
        """
        items = tuple(attendees or ())
        if not items:
            return (), {}
        if self._user_repo is None or self._fed_repo is None:
            # Standalone / unit-test mode: skip federation routing but
            # still reject obvious garbage. Tests that exercise the
            # federation path attach the repos.
            return items, {}
        local_id = await self._fed_repo.get_local_identity()
        local_instance_id = (local_id or {}).get("instance_id")
        # §D2b: social surface — a ``space_session`` row (a household we
        # only share a space with, via an invite link) is not a social
        # peer, so read the social list, not every CONFIRMED row.
        confirmed_ids = {
            inst.id for inst in await self._fed_repo.list_social_instances()
        }
        instance_for_user: dict[str, str] = {}
        for uid in items:
            home = await self._user_repo.get_instance_for_user(uid)
            if home is None:
                raise ValueError(
                    f"unknown attendee {uid!r} — not a household member or "
                    "paired-instance user",
                )
            if home == local_instance_id:
                raise ValueError(
                    f"attendee {uid!r} is a household member; add the event "
                    "to their personal calendar directly instead of inviting "
                    "them",
                )
            if home not in confirmed_ids:
                raise ValueError(
                    f"attendee {uid!r} is not on a confirmed paired instance",
                )
            if not await self._may_reach_from(organiser, calendar, uid, home):
                raise InviteNeedsGuardianError()
            instance_for_user[uid] = home
        return items, instance_for_user

    # ── Calendars ────────────────────────────────────────────────────────

    async def create_calendar(
        self,
        *,
        name: str,
        owner_username: str,
        color: str | None = None,
    ) -> Calendar:
        await self._require_calendar_enabled()
        name = name.strip()
        if not name:
            raise ValueError("calendar name must not be empty")
        if color is None:
            color = await self._next_default_color()
        calendar = Calendar(
            id=uuid.uuid4().hex,
            name=name,
            owner_username=owner_username,
            color=color,
        )
        return await self._repo.save_calendar(calendar)

    async def _next_default_color(self) -> str:
        """Pick the next default colour for a freshly-created calendar.

        Cycles through :data:`_DEFAULT_CALENDAR_PALETTE` so each
        household member's calendar picks a distinct hue on first
        creation. When a hue is still free, it wins; once the palette
        is exhausted the choice falls back to ``count % palette_len``
        so colours wrap predictably rather than collide with the most
        recent pick. The previous default (``#4A90E2`` blue) painted
        every fresh calendar with the same cold chip, which made the
        first "overlay everyone" moment feel generic — a documented
        family complaint in the UX review.
        """
        existing = await self._repo.list_all_calendars()
        used = {c.color for c in existing}
        for hue in _DEFAULT_CALENDAR_PALETTE:
            if hue not in used:
                return hue
        # Palette wrap — at most one collision per cycle past the first 16.
        return _DEFAULT_CALENDAR_PALETTE[len(existing) % len(_DEFAULT_CALENDAR_PALETTE)]

    async def get_calendar(self, calendar_id: str) -> Calendar:
        result = await self._repo.get_calendar(calendar_id)
        if result is None:
            raise NotFoundError(f"calendar {calendar_id!r} not found")
        return result

    async def list_calendars(
        self,
        username: str,
        *,
        scope: str = "user",
    ) -> list[Calendar]:
        """List calendars visible to *username*.

        ``scope='user'`` (default) returns only the caller's own
        calendars — the historical behaviour. ``scope='household'``
        returns every calendar on the instance so the SPA's calendar
        picker can let a member peek at another member's calendar.
        """
        if scope == "household":
            return await self._repo.list_all_calendars()
        return await self._repo.list_calendars_for_user(username)

    async def delete_calendar(self, calendar_id: str) -> None:
        result = await self._repo.get_calendar(calendar_id)
        if result is None:
            raise NotFoundError(f"calendar {calendar_id!r} not found")
        await self._repo.delete_calendar(calendar_id)

    # ── Default-calendar seeding ─────────────────────────────────────────
    #
    # The household-calendar surface in the SPA gates its member filter
    # strip on ``cards.length >= 2`` distinct calendar owners. Calendars
    # were historically lazy-created on the first "+ New event" click, so
    # a freshly-provisioned member showed up with zero calendar rows and
    # the strip stayed hidden until they manually created one. Seeding a
    # default calendar at the moment the user row is born removes that
    # footgun: every household member is represented in the strip as
    # soon as they exist.

    async def seed_default_calendar_for(
        self,
        username: str,
        *,
        name: str = "Calendar",
    ) -> Calendar:
        """Ensure ``username`` has at least one calendar row.

        Idempotent — returns the user's first existing calendar if any,
        otherwise creates a new "Calendar" with the next palette hue.
        Bypasses :meth:`_require_calendar_enabled` deliberately: if the
        household later turns the calendar feature on, every member
        already has a calendar to overlay. A user provisioned while the
        feature is off should not have to wait for someone to flip it
        before their first row exists.
        """
        existing = await self._repo.list_calendars_for_user(username)
        if existing:
            return existing[0]
        calendar = Calendar(
            id=uuid.uuid4().hex,
            name=name.strip() or "Calendar",
            owner_username=username,
            color=await self._next_default_color(),
        )
        return await self._repo.save_calendar(calendar)

    async def backfill_default_calendars(
        self,
        usernames: list[str] | tuple[str, ...],
    ) -> int:
        """Seed a default calendar for each user that doesn't have one.

        Returns the number of NEW calendars created — zero on the steady
        state, non-zero on the boot after an upgrade past this change or
        whenever a user was provisioned through a path that bypasses the
        :class:`UserProvisioned` event (the bootstrap admin paths).
        Called from :func:`app.on_startup` after the platform adapter's
        own ``on_startup`` so headless admin provisioning is covered in
        the same pass.
        """
        created = 0
        for username in usernames:
            existing = await self._repo.list_calendars_for_user(username)
            if existing:
                continue
            await self.seed_default_calendar_for(username)
            created += 1
        return created

    def wire(self) -> None:
        """Subscribe to :class:`UserProvisioned` for live seeding.

        Idempotent in the production wiring (called once at app
        startup). A no-op when the service was constructed without a
        bus — unit tests that don't exercise the seeding path skip
        wiring entirely.
        """
        if self._bus is None:
            return
        self._bus.subscribe(UserProvisioned, self._on_user_provisioned)

    async def _on_user_provisioned(self, event: UserProvisioned) -> None:
        await self.seed_default_calendar_for(event.username)

    # ── Events ────────────────────────────────────────────────────────────

    async def create_event(
        self,
        *,
        calendar_id: str,
        summary: str,
        start: str,
        end: str,
        created_by: str,
        all_day: bool = False,
        description: str | None = None,
        attendees: list[str] | None = None,
        rrule: str | None = None,
        rsvp_enabled: bool = False,
        cover_url: str | None = None,
        location: str | None = None,
        tz: str | None = None,
        client_event_uuid: str | None = None,
    ) -> CalendarEvent:
        event, _created = await self._create_or_update_event(
            calendar_id=calendar_id,
            summary=summary,
            start=start,
            end=end,
            created_by=created_by,
            all_day=all_day,
            description=description,
            attendees=attendees,
            rrule=rrule,
            rsvp_enabled=rsvp_enabled,
            cover_url=cover_url,
            location=location,
            tz=tz,
            client_event_uuid=client_event_uuid,
        )
        return event

    async def import_event(
        self,
        *,
        calendar_id: str,
        created_by: str,
        event: CalendarEventCreate,
    ) -> tuple[CalendarEvent, bool]:
        """Persist one parsed import (ICS / AI) onto ``calendar_id``.

        Same create-or-update path as :meth:`create_event` — and so the
        same authorization as creating or editing an event on that
        calendar. An ``event.client_event_uuid`` already present on the
        calendar (a re-import of the same ICS ``UID``) overwrites that
        row with the file's fields instead of inserting a duplicate;
        fields a file cannot carry (attendees, RSVP toggle, cover) keep
        their stored values.
        Returns ``(event, created)`` so the caller can report
        added / updated counts.
        """
        return await self._create_or_update_event(
            calendar_id=calendar_id,
            summary=event.summary,
            start=event.start.isoformat(),
            end=event.end.isoformat(),
            created_by=created_by,
            all_day=event.all_day,
            description=event.description,
            rrule=event.rrule,
            location=event.location,
            # ``None`` for timed events → the usual creator / household
            # chain. All-day imports pin ``"UTC"`` (``_vevent_to_create``).
            tz=event.tz,
            client_event_uuid=event.client_event_uuid,
            keep_app_fields=True,
        )

    async def _create_or_update_event(
        self,
        *,
        calendar_id: str,
        summary: str,
        start: str,
        end: str,
        created_by: str,
        all_day: bool = False,
        description: str | None = None,
        attendees: list[str] | None = None,
        rrule: str | None = None,
        rsvp_enabled: bool = False,
        cover_url: str | None = None,
        location: str | None = None,
        tz: str | None = None,
        client_event_uuid: str | None = None,
        keep_app_fields: bool = False,
    ) -> tuple[CalendarEvent, bool]:
        """Body of :meth:`create_event`; also reports ``created``
        (``False`` when an existing ``(calendar_id, client_event_uuid)``
        row was updated in place). ``keep_app_fields`` — see
        :meth:`_apply_create_as_update`."""
        await self._require_calendar_enabled()
        summary = summary.strip()
        if not summary:
            raise ValueError("event summary must not be empty")

        # Validate calendar exists
        cal = await self._repo.get_calendar(calendar_id)
        if cal is None:
            raise NotFoundError(f"calendar {calendar_id!r} not found")

        # The tz first: a date-only bound names a day in the event's zone.
        event_tz = await self._resolve_personal_tz(
            tz, owner_username=cal.owner_username
        )
        # ``tz`` counts only when it was used (a valid explicit zone).
        given = event_tz == tz
        start_dt = _event_bound(
            start, tz=event_tz, is_end=False, all_day=all_day, tz_given=given
        )
        end_dt = _event_bound(
            end, tz=event_tz, is_end=True, all_day=all_day, tz_given=given
        )
        if end_dt < start_dt:
            raise ValueError("event end must not be before start")

        attendee_tuple, instance_for_user = await self._validate_attendees(
            attendees, organiser=created_by, calendar=cal
        )

        group_uuid = _clean_client_event_uuid(client_event_uuid)

        fields = {
            "summary": summary,
            "start": start_dt,
            "end": end_dt,
            "all_day": all_day,
            "description": description,
            "attendees": attendee_tuple,
            "rrule": rrule,
            "rsvp_enabled": rsvp_enabled,
            "cover_url": await self._openable_cover(
                _clean_cover_url(cover_url), user_id=created_by
            ),
            "location": clean_location(location),
            "tz": event_tz,
        }

        # Idempotent fan-out: the SPA mints one ``client_event_uuid`` per
        # shared event and POSTs once per target calendar. A re-POST of
        # the same ``(calendar_id, client_event_uuid)`` pair — a retried
        # request, or an edit the SPA sent as a create — must update the
        # existing row rather than mint a second copy of the same event
        # on the same calendar (``ux_calendar_events_fanout``).
        if group_uuid is not None:
            prior = await self._repo.find_by_client_event_uuid(
                calendar_id,
                group_uuid,
            )
            if prior is not None:
                updated = await self._apply_create_as_update(
                    prior=prior,
                    calendar=cal,
                    instance_for_user=instance_for_user,
                    fields=fields,
                    keep_app_fields=keep_app_fields,
                    actor_user_id=created_by,
                )
                return updated, False

        event = CalendarEvent(
            id=uuid.uuid4().hex,
            calendar_id=calendar_id,
            created_by=created_by,
            client_event_uuid=group_uuid,
            **fields,  # type: ignore[arg-type]
        )
        try:
            saved = await self._repo.save_event(event)
        except sqlite3.IntegrityError:
            # The lookup above and this INSERT are not atomic, so a
            # genuinely concurrent double-submit can land the sibling row
            # in between and trip ``ux_calendar_events_fanout``. Retry
            # once down the resolve-to-update path so the loser of the
            # race still sees its edit applied instead of a 500.
            prior = (
                await self._repo.find_by_client_event_uuid(calendar_id, group_uuid)
                if group_uuid is not None
                else None
            )
            if prior is None:
                raise
            updated = await self._apply_create_as_update(
                prior=prior,
                calendar=cal,
                instance_for_user=instance_for_user,
                fields=fields,
                keep_app_fields=keep_app_fields,
                actor_user_id=created_by,
            )
            return updated, False
        await self._emit(CalendarEventCreated(event=saved))
        await self._publish_federation_event(
            event=saved,
            calendar=cal,
            instance_for_user=instance_for_user,
            event_type=FederationEventType.PERSONAL_CALENDAR_EVENT_CREATED,
        )
        return saved, True

    async def _apply_create_as_update(
        self,
        *,
        prior: CalendarEvent,
        calendar: Calendar,
        instance_for_user: dict[str, str],
        fields: dict,
        keep_app_fields: bool = False,
        actor_user_id: str,
    ) -> CalendarEvent:
        """Apply a create payload onto an existing fan-out sibling.

        Identity and provenance stay with the stored row (``id``,
        ``created_by``, ``origin``, ``mirrored_from``, ``remote_*``,
        ``client_event_uuid``); everything the caller supplied is
        overwritten verbatim.

        This deliberately does NOT delegate to :meth:`update_event`:
        that method reads ``None`` as "no change", so a create that
        omits ``description`` / ``rrule`` (meaning "this event has
        none") would silently inherit the stored value instead of
        clearing it. Create semantics are full-replacement — hence the
        inline ``replace(...)`` tail.

        ``keep_app_fields`` (the import path) exempts the fields an
        imported file never carries — ``attendees``, ``rsvp_enabled``,
        ``cover_url`` — so a re-import does not silently un-invite a
        remote attendee or drop a cover the household set in the app.
        The stored attendees were validated when they were set, so they
        resolve best-effort like an :meth:`update_event` that leaves
        them alone.
        """
        if keep_app_fields:
            fields = {
                **fields,
                "attendees": prior.attendees,
                "rsvp_enabled": prior.rsvp_enabled,
                "cover_url": prior.cover_url,
            }
            instance_for_user = await self._resolve_attendee_instances(
                prior.attendees,
            )
        await self._require_actor_may_send(actor_user_id, instance_for_user)
        updated = replace(prior, **fields)
        await self._repo.save_event(updated)
        await self._emit(CalendarEventUpdated(event=updated))
        await self._publish_federation_event(
            event=updated,
            calendar=calendar,
            instance_for_user=instance_for_user,
            event_type=FederationEventType.PERSONAL_CALENDAR_EVENT_UPDATED,
        )
        return updated

    async def list_event_copies(
        self,
        events: Sequence[CalendarEvent],
    ) -> dict[str, tuple[CalendarEventCopy, ...]]:
        """Resolve the authoritative sibling set of each shared event.

        A household event shared with N members is one row per member's
        personal calendar, all carrying the same client-minted
        ``client_event_uuid``. Callers must never infer that set from
        whichever calendars they happen to have loaded — the server
        owns it, and the answer is independent of the caller's
        visibility.

        Returns ``uuid -> copies``. Events without a
        ``client_event_uuid`` (legacy / ICS-imported rows) contribute
        nothing, and an input with no uuids at all short-circuits
        without touching the repo. The distinct uuids go out in ONE
        batched repo call — never one call per event.
        """
        uuids = list(
            dict.fromkeys(e.client_event_uuid for e in events if e.client_event_uuid),
        )
        if not uuids:
            return {}
        groups = await self._repo.list_copies_for_client_event_uuids(uuids)
        return {key: tuple(copies) for key, copies in groups.items()}

    async def get_event(self, event_id: str) -> CalendarEvent:
        result = await self._repo.get_event(event_id)
        if result is None:
            raise NotFoundError(f"calendar event {event_id!r} not found")
        return result

    async def get_event_or_series(self, event_id: str) -> CalendarEvent:
        """The stored event ``event_id`` names: the row itself, or — for the
        id a range read gives a later occurrence of a series,
        ``<series id>@<its start>`` — that series (rule and all). Anything
        else, an ``@`` id of a one-off event included, is
        :class:`NotFoundError`."""
        held = await self._repo.get_event(event_id)
        if held is not None:
            return held
        series_id, sep, at = event_id.rpartition(OCCURRENCE_ID_SEPARATOR)
        if sep and series_id:
            series = await self._repo.get_event(series_id)
            if series is not None and series.rrule and _is_instant(at):
                return series
        raise NotFoundError(f"calendar event {event_id!r} not found")

    async def list_events_in_range(
        self,
        calendar_id: str,
        *,
        start: str,
        end: str,
    ) -> list[CalendarEvent]:
        return await self._repo.list_events_in_range(
            calendar_id,
            start=_parse_window_bound(start),
            end=_parse_window_bound(end),
        )

    async def delete_event(self, event_id: str) -> None:
        existing = await self._repo.get_event(event_id)
        if existing is None:
            raise NotFoundError(f"calendar event {event_id!r} not found")
        cal = await self._repo.get_calendar(existing.calendar_id)
        await self._repo.delete_event(event_id)
        await self._emit(CalendarEventDeleted(event_id=event_id))
        # Federate a deletion to peers that previously received the
        # event. Re-resolves attendee → instance because the event row
        # is gone now; we tolerate stragglers (a user removed from the
        # paired-instance side mid-flight is just a no-op).
        if existing.attendees and cal is not None:
            instance_for_user = await self._resolve_attendee_instances(
                existing.attendees,
            )
            await self._publish_federation_event(
                event=existing,
                calendar=cal,
                instance_for_user=instance_for_user,
                event_type=FederationEventType.PERSONAL_CALENDAR_EVENT_DELETED,
            )

    async def update_event(
        self,
        event_id: str,
        *,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        all_day: bool | None = None,
        description: str | None = None,
        attendees: list[str] | None = None,
        rrule: str | None = None,
        rsvp_enabled: bool | None = None,
        cover_url: object = _UNSET,
        location: object = _UNSET,
        tz: str | None = None,
        client_event_uuid: str | None = None,
        actor_user_id: str,
    ) -> CalendarEvent:
        """Partial-update an existing event. Only fields the caller
        supplies are overwritten; the rest retain their current values.

        ``actor_user_id`` (the editor) is required: the change goes to the
        event's attendees, so the editor is sending too and the
        protected-editor check (:meth:`_require_actor_may_send`) always
        runs — no caller can skip it by leaving the editor out.

        ``client_event_uuid`` promotes a legacy event into a shared
        group; never clears an existing group id (``None`` = no change).
        Promoting into a group that another local row on the *same*
        calendar already occupies raises :class:`ValueError` (→ 422):
        ``ux_calendar_events_fanout`` allows one local copy per
        ``(calendar_id, client_event_uuid)``, and two indistinguishable
        copies of one shared event on one calendar is a client error.

        ``cover_url`` and ``location`` use the ``_UNSET`` sentinel for
        "no change" so an explicit ``None`` from the client still clears
        the field. The other fields use ``None``/``"no change"`` directly
        because none of them have an ambiguous-clear shape.

        ``tz`` is validated via :func:`is_valid_tz` and only overwrites the
        existing event tz when explicitly passed — leaving it absent
        preserves the wall-clock anchor stamped at create time.
        """
        existing = await self._repo.get_event(event_id)
        if existing is None:
            raise NotFoundError(f"calendar event {event_id!r} not found")
        new_summary = (summary or existing.summary).strip()
        if not new_summary:
            raise ValueError("event summary must not be empty")
        # The tz first: a date-only bound names a day in the event's zone.
        if tz is not None:
            if not is_valid_tz(tz):
                raise ValueError(f"unknown IANA timezone {tz!r}")
            new_tz = tz
        else:
            new_tz = existing.tz
        new_all_day = bool(all_day) if all_day is not None else existing.all_day
        new_start = (
            _event_bound(
                start,
                tz=new_tz,
                is_end=False,
                all_day=new_all_day,
                tz_given=tz is not None,
            )
            if start
            else existing.start
        )
        new_end = (
            _event_bound(
                end,
                tz=new_tz,
                is_end=True,
                all_day=new_all_day,
                tz_given=tz is not None,
            )
            if end
            else existing.end
        )
        if new_end < new_start:
            raise ValueError("event end must not be before start")
        if cover_url is _UNSET:
            new_cover = existing.cover_url
        else:
            # mypy can't narrow ``object`` past the ``is _UNSET`` guard,
            # but the route layer only ever passes ``str | None`` when
            # the field is present in the body — assert + cast here.
            assert cover_url is None or isinstance(cover_url, str)
            new_cover = _updated_cover_url(cover_url, existing.cover_url)
            if new_cover != existing.cover_url:
                new_cover = await self._openable_cover(new_cover, user_id=actor_user_id)
        if location is _UNSET:
            new_location = existing.location
        else:
            assert location is None or isinstance(location, str)
            new_location = clean_location(location)
        if attendees is not None:
            cal = await self._repo.get_calendar(existing.calendar_id)
            if cal is None:
                raise NotFoundError(f"calendar {existing.calendar_id!r} not found")
            attendee_tuple, instance_for_user = await self._validate_attendees(
                attendees, organiser=existing.created_by, calendar=cal
            )
        else:
            attendee_tuple = existing.attendees
            instance_for_user = await self._resolve_attendee_instances(
                existing.attendees,
            )
        await self._require_actor_may_send(actor_user_id, instance_for_user)
        updated = replace(
            existing,
            summary=new_summary,
            start=new_start,
            end=new_end,
            all_day=bool(all_day) if all_day is not None else existing.all_day,
            description=description
            if description is not None
            else existing.description,
            attendees=attendee_tuple,
            rrule=rrule if rrule is not None else existing.rrule,
            rsvp_enabled=(
                rsvp_enabled if rsvp_enabled is not None else existing.rsvp_enabled
            ),
            cover_url=new_cover,
            location=new_location,
            tz=new_tz,
            # Only overwrite when a *valid* uuid is supplied — a malformed
            # one (cleans to None) falls through to "no change" rather than
            # silently clearing an existing group, per the docstring.
            client_event_uuid=(
                _clean_client_event_uuid(client_event_uuid)
                or existing.client_event_uuid
            ),
        )
        try:
            await self._repo.save_event(updated)
        except sqlite3.IntegrityError as exc:
            # ``ux_calendar_events_fanout`` (0047) keeps at most one local
            # row per ``(calendar_id, client_event_uuid)``. Landing there
            # means the caller tried to promote this event into a group
            # another row on the same calendar already occupies — the two
            # would be indistinguishable copies of one shared event on one
            # calendar, which is a client-side race or a stale retry, not
            # something to paper over. Surface it as a validation error
            # (422) rather than a 500; a silent no-op would leave the
            # client believing the promotion stuck.
            #
            # Match the specific violation rather than relabelling every
            # integrity failure on this statement. That index is the only
            # one reachable here today, but a future CHECK or FK on
            # ``calendar_events`` would be a genuine server-side fault,
            # and reporting it to the client as "your uuid is taken"
            # (422) would send them chasing a field they never sent.
            if _FANOUT_UNIQUE_VIOLATION not in str(exc):
                raise
            raise ValueError(
                "client_event_uuid is already used by another event on this "
                "calendar (ux_calendar_events_fanout)",
            ) from exc
        await self._emit(CalendarEventUpdated(event=updated))
        cal = await self._repo.get_calendar(updated.calendar_id)
        if cal is not None:
            await self._publish_federation_event(
                event=updated,
                calendar=cal,
                instance_for_user=instance_for_user,
                event_type=FederationEventType.PERSONAL_CALENDAR_EVENT_UPDATED,
            )
        return updated

    # ── RSVP (cross-household personal calendar invites) ────────────────

    async def set_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        status: str,
    ) -> None:
        """Set the local user's RSVP on an inbound invite.

        Only valid for events with ``origin='remote_invite'`` — events
        authored on this instance don't carry RSVPs (organisers know
        they're attending). The status propagates back to the
        organising instance via PERSONAL_CALENDAR_RSVP_UPDATED so the
        organiser's UI reflects the response.
        """
        await self._require_calendar_enabled()
        if status not in ("accepted", "declined", "tentative"):
            raise ValueError(
                "RSVP status must be one of accepted/declined/tentative",
            )
        existing = await self._repo.get_event(event_id)
        if existing is None:
            raise NotFoundError(f"calendar event {event_id!r} not found")
        if existing.origin != "remote_invite":
            raise ValueError(
                "RSVPs only apply to inbound invites — local events have "
                "no organiser to reply to",
            )
        await self._require_invitee(existing, user_id)
        _refuse_if_ended(existing)
        now_iso = await self._invite_answer_stamp(event_id, user_id)
        if await self._repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event_id,
                user_id=user_id,
                status=status,
                updated_at=now_iso,
                occurrence_at=existing.start.isoformat(),
            )
        ):
            await self._answers_changed(existing)
        await self._publish_rsvp(
            event=existing,
            user_id=user_id,
            status=status,
            updated_at=now_iso,
        )

    async def clear_rsvp(self, *, event_id: str, user_id: str) -> None:
        await self._require_calendar_enabled()
        existing = await self._repo.get_event(event_id)
        if existing is None:
            return
        if existing.origin != "remote_invite":
            raise ValueError(
                "RSVPs only apply to inbound invites",
            )
        await self._require_invitee(existing, user_id)
        _refuse_if_ended(existing)
        stamp = await self._invite_answer_stamp(event_id, user_id)
        if await self._repo.remove_rsvp(
            event_id,
            user_id,
            occurrence_at=existing.start.isoformat(),
        ):
            await self._answers_changed(existing)
        await self._publish_rsvp(
            event=existing,
            user_id=user_id,
            status=None,
            updated_at=stamp,
        )

    async def _invite_answer_stamp(self, event_id: str, user_id: str) -> str:
        """The stamp for the invitee's own answer or withdrawal: now, but
        strictly after the answer it replaces
        (:func:`~socialhome.domain.calendar.answer_stamp_after`), so a clock
        stepped back never leaves the organiser's side with the older one."""
        held = next(
            (
                r.updated_at
                for r in await self._repo.list_rsvps(event_id)
                if r.user_id == user_id
            ),
            None,
        )
        return answer_stamp_after(held)

    # ── Invite answers in the app's words (going / maybe / declined) ────

    async def answer_invite(self, *, event_id: str, user_id: str, answer: str) -> None:
        """:meth:`set_rsvp` with the app's answer (the space RSVP words),
        stored and sent as the invite's own status."""
        status = INVITE_STATUS_FOR_ANSWER.get(answer)
        if status is None:
            raise ValueError("Answer going, maybe or declined.")
        await self.set_rsvp(event_id=event_id, user_id=user_id, status=status)

    async def withdraw_invite_answer(self, *, event_id: str, user_id: str) -> None:
        """:meth:`clear_rsvp`, but an unknown event is a 404."""
        await self.get_event(event_id)
        await self.clear_rsvp(event_id=event_id, user_id=user_id)

    async def invite_answers(self, event_id: str) -> list[CalendarRSVP]:
        """Who answered a personal event, in the app's words: on the
        organiser's household every invitee's answer, on an invitee's copy
        their own. Readable like the event itself (household trust)."""
        await self._require_calendar_enabled()
        await self.get_event(event_id)
        return [
            replace(r, status=ANSWER_FOR_INVITE_STATUS[r.status])
            for r in await self._repo.list_rsvps(event_id)
            if r.status in ANSWER_FOR_INVITE_STATUS
        ]

    async def invite_answer_refusal(self, event_id: str, user_id: str) -> str | None:
        """Why ``user_id`` can't answer (or withdraw an answer to) the
        personal event ``event_id`` — the refusal's error code — or
        ``None`` when they can. The SPA's answer buttons read it
        (``can_answer``) instead of re-deriving the rule; it runs the
        very check an answer runs (:meth:`_require_invitee`). An ended
        invite is the SPA's own call (it shows "has ended")."""
        event = await self.get_event(event_id)
        if event.origin != "remote_invite":
            return InviteAnswerRefusedError.code
        try:
            await self._require_invitee(event, user_id)
        except CodedError as exc:
            return exc.code
        return None

    async def _require_invitee(self, invite: CalendarEvent, user_id: str) -> None:
        """Refuse an answer ``user_id`` can't give to ``invite``.

        The answer reaches the organiser in ``user_id``'s name, so it is
        theirs alone to give: the invite asks for answers, names them, and
        is their own copy (each invitee's copy sits on their own calendar,
        :mod:`~socialhome.services.federation_inbound.personal_calendar`).
        Household trust — any member may read or write another's calendar
        (§23.60) — stops here. Fails closed without a user directory. An
        answer is a message to the organiser, so a guardian block between
        the two refuses it as it refuses a DM (§CP.F2), and a protected
        account answers only a household the DM rule lets it message
        (§CP.F3, owner 2026-12-01: one rule for sending — the same
        :meth:`_may_message_household` DMs and app invites ask). That one
        is checked last, so nobody else learns the invitee is protected.
        """
        refused = (
            not invite.rsvp_enabled
            or user_id not in invite.attendees
            or await self._guardian_blocked(user_id, invite.created_by)
        )
        if not refused:
            user = (
                await self._user_repo.get_by_user_id(user_id)
                if self._user_repo is not None
                else None
            )
            cal = await self._repo.get_calendar(invite.calendar_id)
            refused = user is None or cal is None or cal.owner_username != user.username
        if refused:
            raise InviteAnswerRefusedError()
        # A copy that names no household (the inbound handler never
        # stores one) fails closed for a protected account: the DM rule
        # refuses an empty (unknown) household.
        if not await self._may_message_household(
            user_id, invite.remote_instance_id or ""
        ):
            raise InviteAnswerNeedsGuardianError()

    async def on_guardian_block(self, minor_user_id: str, blocked_user_id: str) -> None:
        """§CP.F2: a guardian blocked someone for a protected account —
        their invites leave the account's calendar, as a new one from them
        never lands
        (:mod:`~socialhome.services.federation_inbound.personal_calendar`),
        and their answers leave the events the account organised. Nothing
        is sent: the blocked household is never told."""
        if not await self._is_protected(minor_user_id):
            return
        await self._drop_from(minor_user_id, {blocked_user_id})

    async def on_account_protected(self, user_id: str) -> None:
        """§CP.F2: blocks a guardian set while the account was unprotected
        start counting now — their organisers' invites leave too, and so do
        their answers on the account's own events."""
        counterparts = await self._guardian_block_counterparts(user_id)
        await self._drop_from(user_id, counterparts)

    async def _drop_from(
        self, minor_user_id: str, counterparts: set[str] | frozenset[str]
    ) -> None:
        """Both §CP.F2 drops, each independent of the other: a failing one
        is logged at WARNING and the other still runs; the first failure is
        then raised so the protection gate runner reports it and the admin
        retries (both drops are idempotent)."""
        failure: Exception | None = None
        for drop in (self._drop_invites_from, self._drop_answers_from):
            try:
                await drop(minor_user_id, counterparts)
            except Exception as exc:  # noqa: BLE001 — re-raised after both run
                log.warning(
                    "§CP calendar %s failed for %s: %s",
                    drop.__name__,
                    minor_user_id,
                    exc,
                )
                failure = failure or exc
        if failure is not None:
            raise failure

    async def _drop_answers_from(
        self, minor_user_id: str, answerers: set[str] | frozenset[str]
    ) -> None:
        """Remove the answers ``answerers`` stored on the events
        ``minor_user_id`` organised — as a new one from them is not stored
        (:mod:`~socialhome.services.federation_inbound.personal_calendar`).
        Nothing is sent; an open answers list is told (ids only)."""
        for answerer in sorted(answerers):
            for event in await self._repo.list_events_answered_by(
                organiser_user_id=minor_user_id, answerer_user_id=answerer
            ):
                if await self._repo.remove_rsvp(event.id, answerer):
                    await self._answers_changed(event)

    async def _drop_invites_from(
        self, minor_user_id: str, organisers: set[str] | frozenset[str]
    ) -> None:
        """Remove the invites ``organisers`` sent ``minor_user_id``."""
        if self._user_repo is None or not organisers:
            return
        minor = await self._user_repo.get_by_user_id(minor_user_id)
        if minor is None:
            return
        for organiser in sorted(organisers):
            for invite in await self._repo.list_invites_from(
                owner_username=minor.username, organiser_user_id=organiser
            ):
                await self._repo.delete_event(invite.id)
                # Open calendars drop it now, not on the next reload.
                await self._emit(
                    CalendarEventDeleted(event_id=invite.id, summary=invite.summary)
                )

    async def _answers_changed(self, event: CalendarEvent) -> None:
        """The household's open views of ``event`` refetch its answers
        (``calendar.rsvp_updated``, ids only, this household alone)."""
        await self._emit(
            CalendarInviteAnswersChanged(
                event_id=event.id, calendar_id=event.calendar_id
            )
        )

    # ── Federation helpers ──────────────────────────────────────────────

    async def _require_actor_may_send(
        self, actor_user_id: str, instance_for_user: dict[str, str]
    ) -> None:
        """Household trust lets a member edit another member's event, but
        the change then goes to its attendees: the editor is sending too,
        so a protected editor may change it only while the one sending rule
        (:meth:`_may_exchange`) lets them reach every attendee it goes to
        (Fable review N1). Refused with 403 ``INVITE_NEEDS_GUARDIAN``
        before anything is stored. Every caller names the editor."""
        for uid, home in instance_for_user.items():
            if not await self._may_exchange(actor_user_id, uid, home):
                raise InviteNeedsGuardianError()

    async def _may_reach_from(
        self, organiser: str, calendar: Calendar, uid: str, home: str
    ) -> bool:
        """Whether an event by *organiser* on *calendar* may reach attendee
        *uid* of *home*: the one sending rule (:meth:`_may_exchange`) for
        the organiser and — the payload names her and her calendar — for
        the calendar's owner too (review C2: an adult's event on a
        protected account's calendar reaches no household she may not)."""
        if not await self._may_exchange(organiser, uid, home):
            return False
        owner = (
            await self._user_repo.get(calendar.owner_username)
            if self._user_repo is not None
            else None
        )
        if owner is None or owner.user_id == organiser:
            return True
        return await self._may_exchange(owner.user_id, uid, home)

    async def _resolve_attendee_instances(
        self,
        attendees: tuple[str, ...] | list[str],
    ) -> dict[str, str]:
        """Best-effort lookup user_id → home instance_id.

        Used on update / delete where the attendees were already
        validated at create-time. Missing rows (user moved off the
        peer between create and now) silently drop out — the outbound
        becomes a no-op for that user.
        """
        if not attendees or self._user_repo is None:
            return {}
        out: dict[str, str] = {}
        for uid in attendees:
            home = await self._user_repo.get_instance_for_user(uid)
            if home is not None:
                out[uid] = home
        return out

    async def _publish_federation_event(
        self,
        *,
        event: CalendarEvent,
        calendar: Calendar,
        instance_for_user: dict[str, str],
        event_type: FederationEventType,
    ) -> None:
        """Send a personal-calendar envelope to each attendee's instance.

        No-op when:
        * federation isn't wired (unit tests, standalone mode); or
        * the event has no attendees (purely-local rows never federate); or
        * the event is itself an inbound mirror (``origin='remote_invite'``)
          — the organiser's instance already knows; we don't echo back.
        """
        if self._federation is None or not instance_for_user:
            return
        if event.origin == "remote_invite":
            return
        # One envelope per receiving instance — multiple attendees on
        # the same peer share a single delivery.
        targets: dict[str, list[str]] = {}
        for uid, inst_id in instance_for_user.items():
            # An event stored before its organiser was protected (or a
            # block was set) keeps its attendees, but a change reaches only
            # those the one sending rule still allows; a deletion only
            # removes, so it goes to everyone.
            if (
                event_type is not FederationEventType.PERSONAL_CALENDAR_EVENT_DELETED
                and not await self._may_reach_from(
                    event.created_by, calendar, uid, inst_id
                )
            ):
                continue
            targets.setdefault(inst_id, []).append(uid)
        # A deletion only removes: it carries the id, never the content
        # (the receiver reads nothing else), so it may go to every
        # attendee without the content reaching anyone the rule refuses.
        payload_base = (
            {"event_id": event.id}
            if event_type is FederationEventType.PERSONAL_CALENDAR_EVENT_DELETED
            else _personal_event_payload(event, calendar)
        )
        for inst_id, uids in targets.items():
            payload = dict(payload_base)
            payload["attendee_user_ids"] = sorted(uids)
            try:
                await self._federation.send_event(
                    to_instance_id=inst_id,
                    event_type=event_type,
                    payload=payload,
                )
            except Exception:
                # Don't fail the whole create on a transient peer
                # outage — the outbox retry loop will redeliver.
                log.exception(
                    "personal calendar federation outbound failed: %s → %s",
                    event_type,
                    inst_id,
                )

    async def _publish_rsvp(
        self,
        *,
        event: CalendarEvent,
        user_id: str,
        status: str | None,
        updated_at: str,
    ) -> None:
        if self._federation is None:
            return
        if not event.remote_instance_id or not event.remote_event_id:
            return
        evt_type = (
            FederationEventType.PERSONAL_CALENDAR_RSVP_UPDATED
            if status is not None
            else FederationEventType.PERSONAL_CALENDAR_RSVP_DELETED
        )
        payload: dict = {
            "event_id": event.remote_event_id,
            "user_id": user_id,
            "occurrence_at": event.start.isoformat(),
            "updated_at": updated_at,
        }
        if status is not None:
            payload["status"] = status
        try:
            await self._federation.send_event(
                to_instance_id=event.remote_instance_id,
                event_type=evt_type,
                payload=payload,
            )
        except Exception:
            log.exception(
                "personal calendar RSVP outbound failed: %s → %s",
                evt_type,
                event.remote_instance_id,
            )


def _is_instant(value: str) -> bool:
    """Does ``value`` spell a tz-aware ISO-8601 instant (an occurrence's
    start, as an occurrence id carries it)?"""
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _refuse_if_ended(invite: CalendarEvent) -> None:
    """An answer to an ended one-off invite is history: refused like a
    space event's (``RSVP_PAST``). A series takes one answer for the whole
    series, so it stays open."""
    if not invite.rrule and invite.end < datetime.now(UTC):
        raise RsvpPastError()


def _personal_event_payload(event: CalendarEvent, calendar: Calendar) -> dict:
    """Wire-shape for PERSONAL_CALENDAR_EVENT_*. Encryption-first
    (§25.8.21): every field rides inside the encrypted payload — only
    the envelope's routing fields stay plaintext."""
    return {
        "event_id": event.id,
        "calendar_id": event.calendar_id,
        "calendar_name": calendar.name,
        "calendar_color": calendar.color,
        "organizer_user_id": event.created_by,
        "organizer_username": calendar.owner_username,
        "summary": event.summary,
        "description": event.description,
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "all_day": event.all_day,
        "rrule": event.rrule,
        "rsvp_enabled": event.rsvp_enabled,
        "cover_url": event.cover_url,
        "location": event.location,
        # IANA wall-clock anchor — old peers without this field ignore
        # it on the inbound side (their importer uses ``dict.get("tz")``
        # with a ``"UTC"`` fallback), so the field is additive.
        "tz": event.tz,
        # Client-stamped grouping uuid (issue #327). Optional on the
        # wire: receivers that ignore unknown payload keys just
        # persist ``NULL`` and the SPA's content-key fallback covers
        # the legacy case. When both sides carry it the agenda's
        # grouper merges by intent across the household boundary.
        "client_event_uuid": event.client_event_uuid,
    }


class SpaceCalendarService(
    _CoverGuard,
    BusPublisherMixin,
    ProtectionGateMixin,
    ContentAccessMixin,
    SpaceMediaRefsMixin,
    FileHashesMixin,
):
    """Space calendar event operations.

    Event create / edit / delete pass the space's ``calendar`` access level
    (§4.3, :class:`ContentAccessMixin`) for the acting user; RSVPs and
    reminders are never gated. Under ``MODERATED`` a member's new event,
    and their edit / delete of somebody else's, waits in the space
    moderation queue (:class:`CalendarModerationHandler` replays it on
    approval, gated as the approver via ``approved_by``).
    """

    __slots__ = (
        "_bus",
        "_child_protection",
        "_federation",
        "_file_hasher",
        "_household",
        "_media_dir",
        "_media_gfs",
        "_media_guard",
        "_media_refs",
        "_media_sync",
        "_moderation",
        "_repo",
        "_space_repo",
    )

    def __init__(
        self,
        space_calendar_repo: AbstractSpaceCalendarRepo,
        bus: EventBus | None = None,
        *,
        media_dir: pathlib.Path | None = None,
        media_refs: AbstractMediaReferenceRepo | None = None,
    ) -> None:
        self._repo = space_calendar_repo
        self._bus = bus
        #: A deleted event's cover goes unless another row names it
        #: (``unlink_space_item_media``). ``None``: the orphan sweep's.
        self._media_dir = media_dir
        self._media_refs = media_refs
        self._federation = None
        # Optional helpers used solely for the tz resolution chain at
        # event create time. Tests that don't touch tz can skip both.
        self._space_repo: AbstractSpaceRepo | None = None
        self._household = None
        self._child_protection = None
        self._moderation: ModerationSubmitter | None = None
        self._media_sync: SpaceMediaSyncService | None = None
        #: v_80 — a new cover's ``media_refs`` for link-joined members.
        self._media_gfs = None
        #: v_85 — the cover rides with its SHA-256.
        self._file_hasher = None

    # ── Subscription feed tokens (Phase F) ───────────────────────────────

    async def issue_feed_token(self, *, user_id: str, space_id: str) -> str:
        """Mint (or replace) *user_id*'s subscription token for *space_id*.

        Returns the raw token; storage keeps only its hash. The caller has
        already checked space membership. §CP.R: a protected account gets
        no subscription link — the URL is its own credential and exposes
        the account's schedule to whoever holds it.
        """
        await self._require_unrestricted(user_id, ProtectedCapability.CALENDAR_FEEDS)
        token = secrets.token_urlsafe(32)
        await self._repo.upsert_feed_token(
            user_id=user_id, space_id=space_id, token=token
        )
        return token

    async def resolve_feed_token(self, token: str) -> tuple[str, str] | None:
        """``(user_id, space_id)`` for a live feed token, else ``None``.

        A token minted before its account was protected stops serving
        (§CP.R at use time) without being deleted, so lifting protection
        restores the subscription.
        """
        owner = await self._repo.get_user_for_feed_token(token)
        if owner is None:
            return None
        if await self._is_restricted(owner[0], ProtectedCapability.CALENDAR_FEEDS):
            return None
        return owner

    def attach_federation(self, federation_service) -> None:
        """Wire outbound federation for RSVPs.

        ``federation_service`` is the :class:`FederationService`. RSVP
        propagation rides
        :meth:`FederationService.broadcast_to_space_members` so we
        automatically reach every peer co-hosting the space.
        """
        self._federation = federation_service

    def attach_household_features(self, svc) -> None:
        """Wire :class:`PreferencesService` so newly-created
        space events fall back to the household tz when neither the
        request nor the space row carries one."""
        self._household = svc

    def attach_media_sync(self, media_sync: SpaceMediaSyncService) -> None:
        """Wire the space media outbox, so an event's cover FILE reaches
        the other member households — the event carries only its
        ``api/media/…`` reference, which 404s on a household without the
        bytes. The same ``SPACE_MEDIA_BLOB`` path post pictures ride."""
        self._media_sync = media_sync

    def attach_space_repo(self, space_repo: AbstractSpaceRepo) -> None:
        """Wire the space repo so event creation can read ``space.tz``
        as the natural fallback before the household tz."""
        self._space_repo = space_repo

    async def _resolve_space_event_tz(
        self,
        explicit: str | None,
        *,
        space_id: str,
    ) -> str:
        """Pick the IANA tz for a new space calendar event.

        Chain: explicit → ``space.tz`` → household ``tz`` → ``"UTC"``.
        An unknown explicit IANA name falls back to the next layer and
        logs a warning — the SPA always sends a value detected by
        ``Intl`` so a malformed string here is a hand-rolled API
        client's fault, not a normal flow.
        """
        if explicit:
            if is_valid_tz(explicit):
                return explicit
            log.warning(
                "space calendar create_event got unknown tz %r — falling "
                "back to space / household",
                explicit,
            )
        if self._space_repo is not None:
            space = await self._space_repo.get(space_id)
            if space is not None and space.tz and space.tz != "UTC":
                return space.tz
        if self._household is not None:
            household = await self._household.get_household()
            return household.tz
        return "UTC"

    def wire(self) -> None:
        """Phase E: subscribe to SpaceMemberLeft so a user leaving a
        space cleans up their RSVPs on its events.

        Idempotent. Call once at app startup; the bus de-duplicates
        subscribers internally."""
        if self._bus is None:
            return
        self._bus.subscribe(SpaceMemberLeft, self._on_member_left)

    async def _on_member_left(self, event: SpaceMemberLeft) -> None:
        """When a member leaves a space, drop their RSVPs on its events.

        We list the space's events for the next-year window (matches the
        lifetime of typical space content) and remove the user's RSVP
        for each. RSVPs on far-future recurring events outside the
        window are left in place — they expire naturally via
        ``ON DELETE CASCADE`` when the event is eventually deleted.
        """
        events = await self._repo.list_events_in_range(
            event.space_id,
            start=datetime.now(UTC) - timedelta(days=1),
            end=datetime.now(UTC) + timedelta(days=365),
        )
        # `list_events_in_range` may return virtual occurrences (id
        # suffixed with ``@<iso>``) for recurring events; canonical
        # rows only here.
        seen: set[str] = set()
        for ev in events:
            base_id = ev.id.split("@", 1)[0]
            if base_id in seen:
                continue
            seen.add(base_id)
            # Drop every per-occurrence row for this user — fetch their
            # rows for the event and delete each.
            user_rows = [
                r
                for r in await self._repo.list_rsvps(base_id)
                if r.user_id == event.user_id
            ]
            for r in user_rows:
                await self._repo.remove_rsvp(
                    base_id,
                    event.user_id,
                    occurrence_at=r.occurrence_at,
                    space_id=event.space_id,
                )
                await self._publish_rsvp_changed(
                    space_id=event.space_id,
                    event_id=base_id,
                    user_id=event.user_id,
                    occurrence_at=r.occurrence_at,
                    status=None,
                )

    async def list_events_in_range(
        self,
        space_id: str,
        *,
        start: str,
        end: str,
    ) -> list[CalendarEvent]:
        return await self._repo.list_events_in_range(
            space_id,
            start=_parse_window_bound(start),
            end=_parse_window_bound(end),
        )

    async def create_event(
        self,
        *,
        space_id: str,
        summary: str,
        start: str,
        end: str,
        created_by: str,
        description: str | None = None,
        all_day: bool = False,
        attendees: Sequence[str] | None = (),
        rrule: str | None = None,
        capacity: int | None = None,
        cover_url: str | None = None,
        location: str | None = None,
        tz: str | None = None,
        announce_in_feed: bool = False,
        event_id: str | None = None,
        approved_by: str | None = None,
    ) -> CalendarEvent:
        """Create a space-scoped calendar event.

        ``capacity`` (Phase C): when set, "going" RSVPs require host
        approval and overflow lands on a waitlist. The creator is
        auto-RSVP'd as ``going`` for the first occurrence and counts
        toward capacity.

        ``announce_in_feed`` (§23.15): when False (default) the event
        lives only in the Calendar tab; when True the bridge also mirrors
        it as a ``PostType.EVENT`` post in the feed.
        """
        summary = (summary or "").strip()
        if not summary:
            raise ValueError("summary must not be empty")
        capacity = validate_capacity(capacity)
        # The tz first: a date-only bound names a day in the event's zone.
        event_tz = await self._resolve_space_event_tz(tz, space_id=space_id)
        # ``tz`` counts only when it was used (a valid explicit zone).
        given = event_tz == tz
        start_dt = _event_bound(
            start, tz=event_tz, is_end=False, all_day=all_day, tz_given=given
        )
        end_dt = _event_bound(
            end, tz=event_tz, is_end=True, all_day=all_day, tz_given=given
        )
        if end_dt < start_dt:
            raise ValueError("end must be at or after start")
        decision = await self._gate(
            space_id,
            approved_by or created_by,
            "calendar",
            ContentAction.CREATE,
            approved_by is None,
        )
        # After the gate: a person without the right gets their 403 first.
        attendees = clean_attendees(attendees)
        rrule = clean_rrule(rrule)
        clean_cover = await self._openable_cover(
            _clean_cover_url(cover_url), user_id=created_by
        )
        # v_97 (2A) — a cover named elsewhere too: a copy of its own here.
        clean_cover = (
            await self._space_media_copies((clean_cover,), space_id=space_id)
        )(clean_cover)
        where = clean_location(location)
        event = CalendarEvent(
            # Owner-bound (v_36): no other household can announce this id
            # first as its own user's event.
            id=event_id or _mint_event_id(space_id, created_by),
            calendar_id=space_id,  # space-scoped events use space_id as calendar_id
            summary=summary,
            description=description,
            start=start_dt,
            end=end_dt,
            all_day=all_day,
            attendees=attendees,
            created_by=created_by,
            rrule=rrule,
            capacity=capacity,
            cover_url=clean_cover,
            location=where,
            tz=event_tz,
            # The longer spelling, so the check holds for either outcome.
            announce_in_feed=False,
        )
        # After the gate above, before anything is stored or queued: the
        # event, measured whole, within the limit every space has.
        require_calendar_event_fits(event)
        if decision is AccessDecision.QUEUE:
            await self._submit_for_review(
                space_id,
                created_by,
                "calendar",
                ContentAction.CREATE,
                payload={
                    "entity": "event",
                    "target_id": _mint_event_id(space_id, created_by),
                    "summary": summary,
                    "start": start_dt.isoformat(),
                    "end": end_dt.isoformat(),
                    "description": description,
                    "all_day": bool(all_day),
                    "attendees": list(attendees),
                    "rrule": rrule,
                    "capacity": capacity,
                    "cover_url": clean_cover,
                    "location": where,
                    "tz": tz,
                    "announce_in_feed": bool(announce_in_feed),
                },
            )
        queue_announce = False
        # A release of a REMOTE member's event (an approver household that is
        # not the creator's, v_43) cannot speak for the creator: no announce
        # card is queued in their name and no "going" RSVP is recorded for
        # them — their own household could accept neither.
        speaks_for_creator = (
            approved_by is None
            or await self._spaces_or_raise().get_member(space_id, created_by)
            is not None
        )
        if announce_in_feed and not speaks_for_creator:
            announce_in_feed = False
        if announce_in_feed:
            refusal = await self.announce_refusal(space_id, created_by)
            if refusal:
                # The feed mirror is a post: a creator the ``posts`` level
                # keeps from posting straight away keeps the event, never
                # the announcement. Dropped at the source so the flag
                # federates as the household meant it; every receiver's
                # ``CalendarFeedBridge`` re-checks it anyway. Under
                # MODERATED the card is queued for review as a post linked
                # to the event instead (below); the route tells the creator.
                announce_in_feed = False
                queue_announce = refusal == "moderated"
        event = replace(event, announce_in_feed=announce_in_feed)
        if not await self._repo.save_event(event, space_id=space_id):
            # An integrity refusal, not a missing resource: the id is owned
            # by another space (a submitted id, a collision). 404 for the
            # caller; an operator line here.
            log.warning(
                "calendar: event %s exists in another space — not saved in %s",
                event.id,
                space_id,
            )
            raise NotFoundError(f"calendar event {event.id!r} exists in another space")
        saved = event
        await self._emit(CalendarEventCreated(event=saved))
        if queue_announce:
            await self._queue_announce_card(space_id, saved)
        await self._publish_federation_event_saved(
            space_id=space_id,
            event=saved,
            evt_type=FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            actor_user_id=created_by,
            previous_cover=None,
        )
        await self._ship_cover(space_id, saved, previous_cover=None)
        # Phase C: auto-RSVP the creator as going for the first
        # occurrence — they're implicitly going, even on a capped event
        # (skips the approval flow for self). Publish SpaceRsvpChanged
        # too so the personal-calendar mirror appears for the creator
        # without them having to RSVP again.
        if not speaks_for_creator:
            return saved
        auto_at = datetime.now(UTC).isoformat()
        await self._repo.upsert_rsvp(
            CalendarRSVP(
                event_id=saved.id,
                user_id=created_by,
                status=RSVPStatus.GOING,
                updated_at=auto_at,
                occurrence_at=start_dt.isoformat(),
            ),
            space_id=space_id,
        )
        # Like any RSVP, the member households hear it — after the event
        # itself, above. Kept here only, the creator was missing from every
        # other household's "going" (and a capped event's free seats were
        # counted wrong there) until a §25.6 sync.
        await self._publish_federation_rsvp(
            space_id=space_id,
            event_id=saved.id,
            user_id=created_by,
            occurrence_at=start_dt.isoformat(),
            status=RSVPStatus.GOING,
            updated_at=auto_at,
        )
        await self._publish_rsvp_changed(
            space_id=space_id,
            event_id=saved.id,
            user_id=created_by,
            occurrence_at=start_dt.isoformat(),
            status=RSVPStatus.GOING,
        )
        return saved

    # ── Writer gate + scope guard ────────────────────────────────────────

    def _access_space_repo(self) -> AbstractSpaceRepo:
        """The :class:`ContentAccessMixin` gate fails closed without it."""
        return self._spaces_or_raise()

    async def announce_refusal(self, space_id: str, user_id: str) -> str | None:
        """Why ``user_id``'s event can't be announced in the feed: the
        ``posts`` level (``"admin_only"`` / ``"moderated"``) that keeps them
        from posting straight away, else ``None``. The feed mirror of an
        announced event is a post that never queues (``CalendarFeedBridge``
        applies the same rule on every household)."""
        try:
            decision = await self._gate(
                space_id, user_id, "posts", ContentAction.CREATE, True
            )
        except SpacePermissionError:
            decision = AccessDecision.DENY
        if decision is AccessDecision.PROCEED:
            return None
        space = await self._spaces_or_raise().get(space_id)
        return space.features.access_level("posts").value if space else None

    async def _queue_announce_card(self, space_id: str, event: CalendarEvent) -> None:
        """Queue the feed card of an event whose creator's posts are
        reviewed: a ``posts`` CREATE item linked to the event. The event
        itself is already saved; approving the item makes the card appear.
        Where the card can't queue (a household that doesn't hold the
        queue, a full queue) it is dropped, as before."""
        if self._moderation is None:
            return
        space = await self._spaces_or_raise().get(space_id)
        if space is None:
            return
        try:
            await self._moderation.submit(
                space,
                feature="posts",
                action=ContentAction.CREATE,
                submitted_by=event.created_by,
                payload={
                    "entity": "post",
                    # Owner-bound (v_36) to the event's creator, like any
                    # member post: the card stays theirs when approved.
                    "target_id": mint_owner_bound_id(
                        SPACE_POST_KIND,
                        space_id=space_id,
                        owner_user_id=event.created_by,
                    ),
                    "post_id": None,
                    "type": "event",
                    "content": event.summary,
                    "linked_event_id": event.id,
                },
            )
        except (
            HostTooOldError,
            ModerationQueueFullError,
            SpacePermissionError,
        ) as exc:
            log.info("calendar: announce card for %s not queued: %s", event.id, exc)

    async def can_edit_event(
        self, space_id: str, user_id: str, event: CalendarEvent
    ) -> bool:
        """Whether :meth:`update_event` would let ``user_id`` change
        ``event`` — a UI hint (the edit control); the write re-checks."""
        (allowed,) = await self.can_edit_events(space_id, user_id, [event])
        return allowed

    async def can_edit_events(
        self, space_id: str, user_id: str, events: Sequence[CalendarEvent]
    ) -> list[bool]:
        """:meth:`can_edit_event` for each of ``events``, in order — the
        edit / delete hint of a whole listing. One writer check and at most
        two access-level checks (the caller's own events, and everybody
        else's): the decision only depends on ownership. A held-for-review
        change (§4.3 "Reviewed") counts as allowed — the write queues."""
        if not events or not await self.can_write(space_id, user_id):
            return [False] * len(events)
        by_ownership: dict[bool, bool] = {}
        hints: list[bool] = []
        for event in events:
            own = event.created_by == user_id
            if own not in by_ownership:
                try:
                    await self._gate(
                        space_id, user_id, "calendar", ContentAction.EDIT, own
                    )
                    by_ownership[own] = True
                except SpacePermissionError:
                    by_ownership[own] = False
            hints.append(by_ownership[own])
        return hints

    def _spaces_or_raise(self) -> AbstractSpaceRepo:
        # Fail closed: a write gate without the space repo can't decide.
        if self._space_repo is None:
            raise RuntimeError("SpaceCalendarService: space repo not attached")
        return self._space_repo

    async def require_writable_space(self, space_id: str) -> Space:
        """The space, unless it is unknown / dissolved (:class:`KeyError`)
        or archived (read-only → :class:`SpacePermissionError`).

        The space half of :meth:`require_writer`; used alone for the
        legacy remote-invite RSVP path that has no local member row.
        """
        space = await self._spaces_or_raise().get(space_id)
        if space is None or space.dissolved:
            raise NotFoundError(f"space {space_id!r} not found")
        if space.archived:
            raise SpaceArchivedError()
        return space

    async def require_writer(
        self, space_id: str, user_id: str, *, action: str = "edit the calendar"
    ) -> None:
        """Raise unless ``user_id`` may write this space's calendar.

        ``action`` names the write in the subscriber refusal message
        (e.g. ``"RSVP to events"``).

        * unknown / dissolved space → :class:`KeyError` (404);
        * archived space (read-only) → :class:`SpacePermissionError`;
        * not a member, or a read-only subscriber →
          :class:`SpacePermissionError` (403), via the uniform
          :meth:`SpaceService.assert_writable_member` rule.

        Covers event create / edit / delete, RSVPs and host approvals —
        every write that lands in ``space_calendar_*`` and federates.
        Fails closed when the space repo was never attached.
        """
        space = await self.require_writable_space(space_id)
        member = await self._spaces_or_raise().get_member(space_id, user_id)
        if member is None:
            raise SpacePermissionError("not a member of this space")
        SpaceService.assert_writable_member(member, action=action, space=space)

    async def can_write(self, space_id: str, user_id: str) -> bool:
        """Whether :meth:`require_writer` would let ``user_id`` write —
        a UI hint (e.g. hide RSVP controls for subscribers / archived
        spaces), never the authority: every write still calls
        :meth:`require_writer`."""
        try:
            await self.require_writer(space_id, user_id)
        except KeyError, SpacePermissionError:
            return False
        return True

    async def get_event_in_space(
        self, event_id: str, *, space_id: str
    ) -> CalendarEvent:
        """The event ``event_id`` of space ``space_id``.

        An event id says nothing about its space, so every by-id
        operation under ``/api/spaces/{id}/calendar`` takes the PATH
        space and refuses a row living in another one (§24.11) —
        :class:`KeyError` (→ 404), never 403, so the response doesn't
        confirm the id exists elsewhere.
        """
        result = await self._repo.get_event(event_id)
        if result is None or result[0] != space_id:
            raise NotFoundError(
                f"space calendar event {event_id!r} not found in this space"
            )
        return result[1]

    async def delete_event(
        self,
        event_id: str,
        *,
        space_id: str,
        actor_user_id: str,
        approved_by: str | None = None,
    ) -> None:
        """Delete ``event_id`` from ``space_id`` — :class:`KeyError` when
        the event isn't in that space."""
        existing = await self.get_event_in_space(event_id, space_id=space_id)
        decision = await self._gate(
            space_id,
            approved_by or actor_user_id,
            "calendar",
            ContentAction.DELETE,
            approved_by is None and existing.created_by == actor_user_id,
        )
        if decision is AccessDecision.QUEUE:
            await self._submit_for_review(
                space_id,
                actor_user_id,
                "calendar",
                ContentAction.DELETE,
                payload={"entity": "event", "target_id": existing.id},
                snapshot=_event_dict(existing),
            )
        # Snapshot the event + the cohort of "still attending"-ish RSVPs
        # before deletion so the push handler can produce a meaningful
        # title and reach affected members. The RSVP rows themselves
        # CASCADE-delete with the event.
        rsvps = await self._repo.list_rsvps(event_id)
        notify = tuple(
            dict.fromkeys(
                r.user_id for r in rsvps if r.status in RSVPStatus.STILL_COMING
            )
        )
        # The event keeps a tombstone naming who authorised the delete (the
        # approver of a reviewed one) — §25.6 ``calendar_deleted``.
        if not await self._repo.delete_event(
            event_id, space_id=space_id, deleted_by=approved_by or actor_user_id
        ):
            raise NotFoundError(
                f"space calendar event {event_id!r} not found in this space"
            )
        await self._emit(
            CalendarEventDeleted(
                event_id=event_id,
                summary=existing.summary,
                space_id=space_id,
                notify_user_ids=notify,
                actor_user_id=actor_user_id,
            )
        )
        await self._publish_federation_event_deleted(
            space_id=space_id,
            event_id=event_id,
            actor_user_id=actor_user_id,
        )
        await unlink_space_item_media(
            self._media_dir, self._media_refs, space_id, "calendar", existing
        )

    async def resolve_space_id(self, event_id: str) -> str | None:
        """Return the ``space_id`` that owns ``event_id`` or None.

        Used by the RSVP route to gate voters on space membership and
        to scope WS broadcasts to co-members.
        """
        result = await self._repo.get_event(event_id)
        if result is None:
            return None
        space_id, _event = result
        return space_id

    async def update_event(
        self,
        event_id: str,
        *,
        space_id: str,
        actor_user_id: str,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        all_day: bool | None = None,
        description: str | None = None,
        attendees: Sequence[str] | None = None,
        rrule: str | None = None,
        capacity: int | None = None,
        clear_capacity: bool = False,
        cover_url: object = _UNSET,
        location: object = _UNSET,
        tz: str | None = None,
        approved_by: str | None = None,
    ) -> CalendarEvent:
        """Partial-update a space event. Emits CalendarEventUpdated.

        ``cover_url`` and ``location`` follow the same sentinel
        discipline as the personal calendar's ``update_event``: ``_UNSET``
        = no change, explicit ``None`` clears the field, a string sets it.
        ``tz`` is validated against the IANA database and only overwrites
        the existing event tz when explicitly passed.

        ``space_id`` is the caller's (path) space: an event living in
        another space is :class:`KeyError` (→ 404) and nothing changes.
        """
        existing = await self.get_event_in_space(event_id, space_id=space_id)
        decision = await self._gate(
            space_id,
            approved_by or actor_user_id,
            "calendar",
            ContentAction.EDIT,
            approved_by is None and existing.created_by == actor_user_id,
        )

        new_summary = (summary if summary is not None else existing.summary).strip()
        if not new_summary:
            raise ValueError("event summary must not be empty")
        if attendees is not None:
            attendees = clean_attendees(attendees)
        if rrule is not None:
            # A blank rule clears it, as before (stored blank).
            rrule = clean_rrule(rrule) or ""
        # The tz first: a date-only bound names a day in the event's zone.
        if tz is not None:
            if not is_valid_tz(tz):
                raise ValueError(f"unknown IANA timezone {tz!r}")
            new_tz = tz
        else:
            new_tz = existing.tz
        new_all_day = bool(all_day) if all_day is not None else existing.all_day
        new_start = (
            _event_bound(
                start,
                tz=new_tz,
                is_end=False,
                all_day=new_all_day,
                tz_given=tz is not None,
            )
            if start
            else existing.start
        )
        new_end = (
            _event_bound(
                end,
                tz=new_tz,
                is_end=True,
                all_day=new_all_day,
                tz_given=tz is not None,
            )
            if end
            else existing.end
        )
        if new_end < new_start:
            raise ValueError("event end must not be before start")

        capacity = validate_capacity(capacity)
        new_capacity = (
            None
            if clear_capacity
            else (capacity if capacity is not None else existing.capacity)
        )
        if cover_url is _UNSET:
            new_cover = existing.cover_url
        else:
            # mypy can't narrow ``object`` past the ``is _UNSET`` guard,
            # but the route layer only ever passes ``str | None`` when
            # the field is present in the body — assert + cast here.
            assert cover_url is None or isinstance(cover_url, str)
            new_cover = _updated_cover_url(cover_url, existing.cover_url)
            if new_cover != existing.cover_url:
                new_cover = await self._openable_cover(new_cover, user_id=actor_user_id)
                # v_97 (2A, review H3e) — a cover named elsewhere too: a
                # copy of its own here, as on create.
                new_cover = (
                    await self._space_media_copies((new_cover,), space_id=space_id)
                )(new_cover)
        if location is _UNSET:
            new_location = existing.location
        else:
            assert location is None or isinstance(location, str)
            new_location = clean_location(location)
        updated = replace(
            existing,
            summary=new_summary,
            start=new_start,
            end=new_end,
            all_day=bool(all_day) if all_day is not None else existing.all_day,
            description=description
            if description is not None
            else existing.description,
            attendees=tuple(attendees) if attendees is not None else existing.attendees,
            rrule=rrule if rrule is not None else existing.rrule,
            capacity=new_capacity,
            cover_url=new_cover,
            location=new_location,
            tz=new_tz,
        )
        # After the gate above, before anything is stored or queued: the
        # event as it would be, measured whole. One stored before the limit
        # can still be saved no larger.
        require_calendar_event_fits(updated, was=existing)
        if decision is AccessDecision.QUEUE:
            # Validated above; the patch carries exactly what was sent.
            sent: dict[str, Any] = {
                k: v
                for k, v in (
                    ("summary", summary),
                    ("start", start),
                    ("end", end),
                    ("all_day", all_day),
                    ("description", description),
                    ("attendees", list(attendees) if attendees is not None else None),
                    ("rrule", rrule),
                    ("capacity", capacity),
                    ("tz", tz),
                )
                if v is not None
            }
            if clear_capacity:
                sent["clear_capacity"] = True
            if cover_url is not _UNSET:
                sent["cover_url"] = new_cover
            if location is not _UNSET:
                sent["location"] = new_location
            if not sent:
                raise ValueError("an edit needs at least one field")
            after = _event_dict(updated)
            before = _event_dict(existing)
            shown = [k for k in sent if k in before] + (
                ["capacity"] if clear_capacity else []
            )
            await self._submit_for_review(
                space_id,
                actor_user_id,
                "calendar",
                ContentAction.EDIT,
                payload={
                    "entity": "event",
                    "target_id": existing.id,
                    "patch": sent,
                    "proposed": {k: after[k] for k in shown},
                },
                snapshot={k: before[k] for k in shown},
            )
        if not await self._repo.save_event(updated, space_id=space_id):
            # Read in this space a moment ago, refused by the space-scoped
            # save now: the row moved or went — an integrity line.
            log.warning(
                "calendar: repo refused to save event %s in space %s",
                updated.id,
                space_id,
            )
            raise NotFoundError(
                f"calendar event {updated.id!r} not found in this space"
            )
        await self._publish_federation_event_saved(
            space_id=space_id,
            event=updated,
            evt_type=FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            actor_user_id=actor_user_id,
            previous_cover=existing.cover_url,
        )
        await self._ship_cover(space_id, updated, previous_cover=existing.cover_url)
        # Phase D: only *material* changes (start / end / summary /
        # capacity-down) tell the people coming; cosmetic ones are silent.
        await self._emit(
            CalendarEventUpdated(
                event=updated,
                material_changes=material_changes(existing, updated),
                actor_user_id=actor_user_id,
            )
        )
        # Capacity raised — promote from waitlist to fill new seats.
        if (
            existing.capacity is not None
            and new_capacity is not None
            and new_capacity > existing.capacity
        ):
            await self._auto_promote_waitlist(
                space_id=space_id,
                event=updated,
                occ_iso=updated.start.isoformat(),
            )
        return updated

    async def rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        status: str,
        occurrence_at: datetime | str | None = None,
    ) -> None:
        """Set ``user_id``'s RSVP for an occurrence of ``event_id``.

        For non-recurring events, ``occurrence_at`` may be omitted —
        defaults to ``event.start``. For recurring events
        (``rrule != None``) it must be provided and must reach a real
        occurrence under the event's rrule (validated via
        :func:`expand_rrule`).
        """
        if status not in RSVPStatus.USER_SETTABLE:
            raise ValueError(
                f"RSVP status must be one of {sorted(RSVPStatus.USER_SETTABLE)}, "
                f"got {status!r}"
            )
        result = await self._repo.get_event(event_id)
        if result is None:
            raise NotFoundError(f"event {event_id!r} not found")
        space_id, event = result
        occ_dt = self._resolve_occurrence(event, occurrence_at)
        # Phase E: past-event RSVP lock. Once an occurrence has *ended*
        # (its window is fully in the past), responding to it is a
        # write into the past — reject. We compare against
        # ``occurrence_end = occ_dt + (event.end - event.start)`` so
        # recurring events get the correct per-occurrence window.
        # The creator's auto-RSVP at create_event time goes through a
        # different code path so this guard doesn't block it.
        duration = event.end - event.start
        if occ_dt + duration < datetime.now(UTC):
            raise RsvpPastError()
        occ_iso = occ_dt.isoformat()
        now_iso = await self._answer_stamp(event_id, user_id, occ_iso)
        # Phase C: capacity-aware "going" routing. Only "going" is
        # affected — "maybe" never counts toward capacity, "declined"
        # frees a slot (which then auto-promotes the waitlist below).
        effective_status = status
        if (
            event.capacity is not None
            and status == RSVPStatus.GOING
            and user_id != event.created_by
        ):
            existing = await self._existing_rsvp(event_id, user_id, occ_iso)
            if existing != RSVPStatus.GOING:
                effective_status = await self._route_capped_going(
                    event=event,
                    user_id=user_id,
                    occ_iso=occ_iso,
                )
        written = await self._repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event_id,
                user_id=user_id,
                status=effective_status,
                updated_at=now_iso,
                occurrence_at=occ_iso,
            ),
            space_id=space_id,
        )
        if written is RsvpWrite.STALE:
            # A newer answer landed between the stamp and the write: nothing
            # changed, nothing to tell.
            return
        if not written:
            # The event went (or its rule changed) since it was read above.
            raise NotFoundError(f"event {event_id!r} not found")
        await self._publish_federation_rsvp(
            space_id=space_id,
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
            status=effective_status,
            updated_at=now_iso,
        )
        await self._publish_rsvp_changed(
            space_id=space_id,
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
            status=effective_status,
        )
        # If this RSVP frees a seat (declined / maybe replacing a
        # previous "going"), promote the oldest waitlist row.
        if status != RSVPStatus.GOING and event.capacity is not None:
            await self._auto_promote_waitlist(
                space_id=space_id,
                event=event,
                occ_iso=occ_iso,
            )

    async def remove_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: datetime | str | None = None,
        settle_stamp: str | None = None,
    ) -> None:
        """Clear ``user_id``'s RSVP for an occurrence of ``event_id``.
        ``settle_stamp``: another person's request is denied, stamped just
        after the request the caller checked (``answer_stamp_settling``) —
        the delete then takes only that request, never a newer answer that
        landed since (404); without it the owner withdraws their own."""
        result = await self._repo.get_event(event_id)
        if result is None:
            return
        space_id, event = result
        occ_dt = self._resolve_occurrence(event, occurrence_at)
        occ_iso = occ_dt.isoformat()
        stamp = settle_stamp or await self._answer_stamp(event_id, user_id, occ_iso)
        if (
            not await self._repo.remove_rsvp(
                event_id,
                user_id,
                occurrence_at=occ_iso,
                space_id=space_id,
                updated_at=settle_stamp,
            )
            and settle_stamp is not None
        ):
            raise NotFoundError(
                f"no pending request for user {user_id!r} on this occurrence",
            )
        await self._publish_federation_rsvp(
            space_id=space_id,
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
            status=None,  # signals delete
            updated_at=stamp,
        )
        await self._publish_rsvp_changed(
            space_id=space_id,
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
            status=None,
        )
        # Removing a "going" RSVP frees a seat — promote from waitlist.
        if event.capacity is not None:
            await self._auto_promote_waitlist(
                space_id=space_id,
                event=event,
                occ_iso=occ_iso,
            )

    async def list_rsvps(
        self,
        event_id: str,
        *,
        occurrence_at: datetime | str | None = None,
    ) -> list[CalendarRSVP]:
        """List RSVPs for ``event_id``.

        If ``occurrence_at`` is provided, returns only the RSVPs for
        that single occurrence. Otherwise returns the rows across all
        occurrences (callers wanting per-occurrence aggregates should
        group on ``rsvp.occurrence_at``).
        """
        if occurrence_at is None:
            return await self._repo.list_rsvps(event_id)
        occ_iso = (
            occurrence_at.isoformat()
            if isinstance(occurrence_at, datetime)
            else str(occurrence_at)
        )
        return await self._repo.list_rsvps(event_id, occurrence_at=occ_iso)

    # ── Reminders (Phase D) ──────────────────────────────────────────────

    async def add_reminder(
        self,
        *,
        event_id: str,
        user_id: str,
        minutes_before: int,
        occurrence_at: datetime | str | None = None,
    ) -> EventReminder:
        """Schedule a reminder for ``user_id`` on a specific occurrence.

        ``minutes_before`` is the offset; ``fire_at`` is computed as
        ``occurrence - minutes_before``. The reminder lives in the
        scheduler's queue until either delivered or removed.

        Bounded: ``0 <= minutes_before <=`` :data:`MAX_REMINDER_MINUTES`
        (a year), and at most :data:`MAX_REMINDERS_PER_OCCURRENCE`
        reminders per person and occurrence — a new offset beyond it is
        refused (``ValueError``), a held one is updated.
        """
        if not 0 <= minutes_before <= MAX_REMINDER_MINUTES:
            raise ValueError(
                f"minutes_before must be between 0 and {MAX_REMINDER_MINUTES}"
            )
        result = await self._repo.get_event(event_id)
        if result is None:
            raise NotFoundError(f"event {event_id!r} not found")
        _space_id, event = result
        occ_dt = self._resolve_occurrence(event, occurrence_at)
        fire_at_dt = occ_dt - timedelta(minutes=minutes_before)
        reminder = EventReminder(
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_dt.isoformat(),
            minutes_before=int(minutes_before),
            fire_at=fire_at_dt.isoformat(),
        )
        if not await self._repo.upsert_reminder(reminder):
            raise ValueError(
                f"at most {MAX_REMINDERS_PER_OCCURRENCE} reminders per occurrence"
            )
        return reminder

    async def remove_reminder(
        self,
        *,
        event_id: str,
        user_id: str,
        minutes_before: int,
        occurrence_at: datetime | str | None = None,
    ) -> None:
        if not 0 <= minutes_before <= MAX_REMINDER_MINUTES:
            return  # no reminder can have that offset
        result = await self._repo.get_event(event_id)
        if result is None:
            return
        _space_id, event = result
        occ_dt = self._resolve_occurrence(event, occurrence_at)
        await self._repo.remove_reminder(
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_dt.isoformat(),
            minutes_before=int(minutes_before),
        )

    async def list_reminders(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: datetime | str | None = None,
    ) -> list[EventReminder]:
        occ_iso: str | None
        if occurrence_at is None:
            occ_iso = None
        else:
            result = await self._repo.get_event(event_id)
            if result is None:
                return []
            _space_id, event = result
            occ_dt = self._resolve_occurrence(event, occurrence_at)
            occ_iso = occ_dt.isoformat()
        return await self._repo.list_reminders(
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
        )

    # ── Capacity / request-to-join (Phase C) ─────────────────────────────

    async def list_pending(
        self,
        event_id: str,
        *,
        occurrence_at: datetime | str | None = None,
    ) -> list[CalendarRSVP]:
        """List `requested` RSVPs awaiting host approval for an event.

        Approver-side helper — the route gates this on actor approver-
        status before invoking. With ``occurrence_at`` returns just that
        instance; without, returns all pending across occurrences.
        """
        rsvps = await self.list_rsvps(event_id, occurrence_at=occurrence_at)
        return [r for r in rsvps if r.status == RSVPStatus.REQUESTED]

    async def approve_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: datetime | str | None = None,
    ) -> str:
        """Approve a pending request-to-join.

        Promotes the user to ``going`` if a seat is free, otherwise to
        ``waitlist``. Returns the resulting status. Raises
        :class:`KeyError` if the event or RSVP doesn't exist.

        The approver gate (event creator OR space admin) is enforced at
        the route layer because it needs the actor's space-membership
        which the calendar service doesn't depend on.
        """
        result = await self._repo.get_event(event_id)
        if result is None:
            raise NotFoundError(f"event {event_id!r} not found")
        space_id, event = result
        occ_dt = self._resolve_occurrence(event, occurrence_at)
        occ_iso = occ_dt.isoformat()
        # One read for the check and the stamp: an answer of theirs landing
        # after it is newer than the stamp, so the write refuses (Fable R1).
        held = await self._held_answer(event_id, user_id, occ_iso)
        if held is None or held.status != RSVPStatus.REQUESTED:
            raise NotFoundError(
                f"no pending request for user {user_id!r} on this occurrence",
            )
        new_status = (
            RSVPStatus.GOING
            if event.capacity is None
            or await self._going_count(event_id, occ_iso) < event.capacity
            else RSVPStatus.WAITLIST
        )
        now_iso = answer_stamp_settling(held.updated_at)
        if not await self._repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event_id,
                user_id=user_id,
                status=new_status,
                updated_at=now_iso,
                occurrence_at=occ_iso,
            ),
            space_id=space_id,
        ):
            # Their newer answer landed meanwhile: no request left to settle.
            raise NotFoundError(
                f"no pending request for user {user_id!r} on this occurrence",
            )
        await self._publish_federation_rsvp(
            space_id=space_id,
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
            status=new_status,
            updated_at=now_iso,
        )
        await self._publish_rsvp_changed(
            space_id=space_id,
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_iso,
            status=new_status,
        )
        return new_status

    async def deny_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: datetime | str | None = None,
    ) -> None:
        """Deny a pending request-to-join — removes the row entirely."""
        result = await self._repo.get_event(event_id)
        if result is None:
            raise NotFoundError(f"event {event_id!r} not found")
        _space_id, event = result
        occ_dt = self._resolve_occurrence(event, occurrence_at)
        occ_iso = occ_dt.isoformat()
        held = await self._held_answer(event_id, user_id, occ_iso)
        if held is None or held.status != RSVPStatus.REQUESTED:
            raise NotFoundError(
                f"no pending request for user {user_id!r} on this occurrence",
            )
        # Reuse remove_rsvp so federation propagation + waitlist
        # promotion (no-op for a denied REQUESTED row) all happen.
        await self.remove_rsvp(
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occ_dt,
            settle_stamp=answer_stamp_settling(held.updated_at),
        )

    async def _existing_rsvp(
        self,
        event_id: str,
        user_id: str,
        occ_iso: str,
    ) -> str | None:
        for r in await self._repo.list_rsvps(
            event_id,
            occurrence_at=occ_iso,
        ):
            if r.user_id == user_id:
                return r.status
        return None

    async def _held_answer(
        self, event_id: str, user_id: str, occ_iso: str
    ) -> CalendarRSVP | None:
        """The answer held here for ``user_id`` on one occurrence."""
        return next(
            (
                r
                for r in await self._repo.list_rsvps(event_id, occurrence_at=occ_iso)
                if r.user_id == user_id
            ),
            None,
        )

    async def _answer_stamp(self, event_id: str, user_id: str, occ_iso: str) -> str:
        """The stamp for the person's own answer on one occurrence: now, but
        strictly after the answer it replaces
        (:func:`~socialhome.domain.calendar.answer_stamp_after`), however far
        within the skew limit the clock that stamped that one runs ahead of
        ours. (A settle of another person's request is stamped
        :func:`~socialhome.domain.calendar.answer_stamp_settling` from the
        very answer it checked.)"""
        held = await self._held_answer(event_id, user_id, occ_iso)
        return answer_stamp_after(held.updated_at if held is not None else None)

    async def _going_count(self, event_id: str, occ_iso: str) -> int:
        return sum(
            1
            for r in await self._repo.list_rsvps(
                event_id,
                occurrence_at=occ_iso,
            )
            if r.status == RSVPStatus.GOING
        )

    async def _route_capped_going(
        self,
        *,
        event: CalendarEvent,
        user_id: str,
        occ_iso: str,
    ) -> str:
        """For a capped event, return the effective status when a member
        attempts to set ``going``: always REQUESTED first (host
        approval). Capacity-vs-waitlist routing happens at approval
        time."""
        return RSVPStatus.REQUESTED

    async def _auto_promote_waitlist(
        self,
        *,
        space_id: str,
        event: CalendarEvent,
        occ_iso: str,
    ) -> None:
        """If an occurrence has free capacity, promote the oldest
        ``waitlist`` row to ``going``."""
        if event.capacity is None:
            return
        going = await self._going_count(event.id, occ_iso)
        if going >= event.capacity:
            return
        rows = await self._repo.list_rsvps(event.id, occurrence_at=occ_iso)
        candidates = [r for r in rows if r.status == RSVPStatus.WAITLIST]
        if not candidates:
            return
        candidates.sort(key=lambda r: r.updated_at)
        promoted = candidates[0]
        now_iso = answer_stamp_settling(promoted.updated_at)
        if not await self._repo.upsert_rsvp(
            CalendarRSVP(
                event_id=promoted.event_id,
                user_id=promoted.user_id,
                status=RSVPStatus.GOING,
                updated_at=now_iso,
                occurrence_at=occ_iso,
            ),
            space_id=space_id,
        ):
            return  # their newer answer landed meanwhile

        await self._publish_federation_rsvp(
            space_id=space_id,
            event_id=promoted.event_id,
            user_id=promoted.user_id,
            occurrence_at=occ_iso,
            status=RSVPStatus.GOING,
            updated_at=now_iso,
        )
        await self._publish_rsvp_changed(
            space_id=space_id,
            event_id=promoted.event_id,
            user_id=promoted.user_id,
            occurrence_at=occ_iso,
            status=RSVPStatus.GOING,
        )

    # ── Helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _resolve_occurrence(
        event: CalendarEvent,
        occurrence_at: datetime | str | None,
    ) -> datetime:
        """Validate / default ``occurrence_at`` against ``event``.

        * Non-recurring + omitted → ``event.start``.
        * Non-recurring + given matching ``event.start`` → accepted.
        * Recurring + omitted → :class:`ValueError`.
        * Recurring + given → must be one of the series' dates
          (:func:`series_answer_key`: its start or a date the rule emits
          within the expansion cap); otherwise :class:`ValueError`.
        """
        is_recurring = bool(event.rrule)
        if occurrence_at is None:
            if is_recurring:
                raise ValueError(
                    "recurring events require occurrence_at on RSVP",
                )
            return event.start
        occ_dt = (
            occurrence_at
            if isinstance(occurrence_at, datetime)
            else datetime.fromisoformat(str(occurrence_at))
        )
        if not is_recurring:
            if occ_dt != event.start:
                raise ValueError(
                    "non-recurring events: occurrence_at must equal event.start",
                )
            # The same instant in the event's own spelling: the key its
            # answers and reminders are stored and moved under (0161).
            return event.start
        # Recurring — one of the series' own dates, keyed as the range read
        # spells it (the rule every writer of an answer goes through).
        key = series_answer_key(event, occ_dt.isoformat())
        if key is None:
            raise ValueError(
                f"occurrence_at {occ_dt.isoformat()} is not a valid occurrence "
                f"of event {event.id}",
            )
        return datetime.fromisoformat(key)

    async def _publish_federation_event_saved(
        self,
        *,
        space_id: str,
        event: CalendarEvent,
        evt_type: FederationEventType,
        actor_user_id: str,
        previous_cover: str | None = None,
    ) -> None:
        """Broadcast a SPACE_CALENDAR_EVENT_CREATED / _UPDATED to peers
        co-hosting this space. No-op when federation isn't wired.

        v_80: a new or changed cover (not *previous_cover*) reaches a member
        household seated from an invite link as a ``media_refs`` descriptor
        in its own copy of the payload, and is uploaded once per GFS."""
        if self._federation is None:
            return
        fresh = _new_event_files(event, previous_cover)
        media_plan = (
            await self._plan_media_refs(
                space_id,
                fresh,
                item_id=event.id,
                followers=False,
                author_user_id=actor_user_id or "",
            )
            if fresh
            else None
        )
        payload: dict = {
            # The event itself in the one shape a resume replays too.
            **calendar_event_to_wire_dict(event, space_id),
            # v_42: who made the write — receivers check it against the
            # space's ``calendar`` access level. Older peers ignore it.
            "actor_user_id": actor_user_id,
        }
        # A write released from the moderation queue names it (v_43).
        payload = with_release(payload)
        payload = await self._with_file_hashes(
            payload, item_media_urls("calendar", event)
        )
        payload = self._with_media_refs(payload, media_plan)
        if MODERATION_BLOCK_KEY not in payload:
            await self._federation.broadcast_to_space_members(
                space_id, evt_type, payload
            )
            await self._upload_media(media_plan, author_user_id=actor_user_id or "")
            return
        # A release is checked field by field and fails closed on a key it
        # does not classify: a household below v_56 (which never knew the
        # cap travelled) gets the release without it.
        await self._federation.broadcast_to_space_members(
            space_id,
            evt_type,
            payload,
            legacy_payload={k: v for k, v in payload.items() if k != "capacity"},
            legacy_below=FederationCapability.MIN_FOR_SYNC_SERIES_ROWS,
        )
        await self._upload_media(media_plan, author_user_id=actor_user_id or "")

    async def _ship_cover(
        self,
        space_id: str,
        event: CalendarEvent,
        *,
        previous_cover: str | None,
    ) -> None:
        """Queue ``event``'s cover file for every other member household —
        only when it is new or changed (an edit that keeps the cover sends
        no bytes). One outbox row per household: N members × one picture
        (≤ the WebP cap) per cover change. Fail-soft: the event itself has
        already gone out."""
        fresh = _new_event_files(event, previous_cover)
        if self._media_sync is None or self._space_repo is None or not fresh:
            return
        own = self._federation.own_instance_id if self._federation is not None else ""
        try:
            members = await self._space_repo.list_member_instances(space_id)
            targets = [iid for iid in members if iid and iid != own]
            if not targets:
                return
            await self._media_sync.enqueue_for_blob(
                space_id=space_id,
                correlation_id=event.id,
                target_instance_ids=targets,
                media_urls=fresh,
            )
        except Exception:
            log.exception(
                "space calendar: cover of event %s in space %s not queued",
                event.id,
                space_id,
            )

    async def _publish_federation_event_deleted(
        self,
        *,
        space_id: str,
        event_id: str,
        actor_user_id: str,
    ) -> None:
        if self._federation is None:
            return
        await self._federation.broadcast_to_space_members(
            space_id,
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            # ``space_id`` rides the payload too — see
            # :meth:`_publish_federation_event_saved`.
            with_release(
                {
                    "event_id": event_id,
                    "space_id": space_id,
                    "actor_user_id": actor_user_id,
                }
            ),
        )

    async def _publish_federation_rsvp(
        self,
        *,
        space_id: str,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        status: str | None,
        updated_at: str,
    ) -> None:
        """Broadcast a SPACE_RSVP_UPDATED (or _DELETED) to every peer
        household co-hosting this space. No-op when federation isn't
        wired (unit tests / standalone mode)."""
        if self._federation is None:
            return
        evt_type = (
            FederationEventType.SPACE_RSVP_UPDATED
            if status is not None
            else FederationEventType.SPACE_RSVP_DELETED
        )
        payload: dict = {
            # ``space_id`` rides the payload too — see
            # :meth:`_publish_federation_event_saved`.
            "space_id": space_id,
            "event_id": event_id,
            "user_id": user_id,
            "occurrence_at": occurrence_at,
            "updated_at": updated_at,
        }
        if status is not None:
            payload["status"] = status
        await self._federation.broadcast_to_space_members(
            space_id,
            evt_type,
            payload,
        )

    async def _publish_rsvp_changed(
        self,
        *,
        space_id: str,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        status: str | None,
    ) -> None:
        """Publish a :class:`SpaceRsvpChanged` domain event so the
        personal-mirror bridge (and any future subscriber) can react.
        No-op when the bus isn't wired."""
        if self._bus is None:
            return
        await self._bus.publish(
            SpaceRsvpChanged(
                event_id=event_id,
                space_id=space_id,
                user_id=user_id,
                occurrence_at=occurrence_at,
                status=status,
            )
        )


def _parse_window_bound(value: str) -> datetime:
    """A list query's ``start`` / ``end`` as a tz-aware instant; a
    date-only or offset-less value is UTC (a naive window bound broke
    recurrence expansion against the stored tz-aware rows)."""
    try:
        return as_utc(datetime.fromisoformat(value))
    except ValueError as exc:
        raise ValueError(f"invalid datetime: {value!r}") from exc


def _mint_event_id(space_id: str, created_by: str) -> str:
    return mint_owner_bound_id(
        SPACE_CALENDAR_EVENT_KIND, space_id=space_id, owner_user_id=created_by
    )


def _event_dict(event: CalendarEvent) -> dict[str, Any]:
    """A space event's reviewable fields in their API form."""
    return {
        "summary": event.summary,
        "description": event.description,
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "all_day": bool(event.all_day),
        "attendees": list(event.attendees),
        "rrule": event.rrule,
        "capacity": event.capacity,
        "cover_url": event.cover_url,
        "location": event.location,
        "tz": event.tz,
        "created_by": event.created_by,
    }


_EVENT_CREATE_FIELDS = (
    "summary",
    "start",
    "end",
    "description",
    "all_day",
    "attendees",
    "rrule",
    "capacity",
    "cover_url",
    "location",
    "tz",
    "announce_in_feed",
)

_EVENT_PATCH_FIELDS = frozenset(
    {
        "summary",
        "start",
        "end",
        "all_day",
        "description",
        "attendees",
        "rrule",
        "capacity",
        "clear_capacity",
        "cover_url",
        "location",
        "tz",
    }
)


def _normalised_capacity_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """An edit's cap fields as :meth:`SpaceCalendarService.update_event`
    applies them — so the queue item (and the release rule that checks
    against it) says what the host will do: ``clear_capacity`` wins over a
    cap, a ``null`` cap is no change, a cap must be a non-negative integer.
    Raises :class:`ValueError`."""
    clear = patch.pop("clear_capacity", False)
    if not isinstance(clear, bool):
        raise WrongTypeError("clear_capacity must be a boolean")
    capacity = validate_capacity(patch.pop("capacity", None))
    if clear:
        patch["clear_capacity"] = True
    elif capacity is not None:
        patch["capacity"] = capacity
    return patch


class CalendarModerationHandler:
    """Queue items of a space calendar (``calendar`` create / edit /
    delete). Applies through :class:`SpaceCalendarService` gated as the
    approver; an edit re-applies only the fields that were sent."""

    __slots__ = ("_svc",)

    def __init__(self, service: SpaceCalendarService) -> None:
        self._svc = service

    def validate(self, space: Space, payload: dict) -> dict:
        if payload.get("entity") != "event" or not isinstance(
            payload.get("target_id"), str
        ):
            raise ValueError("not a calendar submission")
        out: dict[str, Any] = {"entity": "event", "target_id": payload["target_id"]}
        if "patch" in payload:
            raw = payload["patch"]
            if not isinstance(raw, dict) or not raw or set(raw) - _EVENT_PATCH_FIELDS:
                raise ValueError("invalid event edit")
            patch = _normalised_capacity_patch(dict(raw))
            if not patch:
                raise ValueError("invalid event edit")
            out["patch"] = patch
            proposed = payload.get("proposed")
            out["proposed"] = dict(proposed) if isinstance(proposed, dict) else {}
        elif "summary" in payload:
            out.update({k: payload.get(k) for k in _EVENT_CREATE_FIELDS})
            out["capacity"] = validate_capacity(out.get("capacity"))
        return out

    async def snapshot(self, space_id: str, target_id: str) -> dict | None:
        try:
            event = await self._svc.get_event_in_space(target_id, space_id=space_id)
        except KeyError:
            return None
        return _event_dict(event)

    async def held(self, space_id: str, target_id: str) -> dict | None:
        """:meth:`snapshot` plus the fields an edit never changes (the feed
        flag, the mirror origin, the calendar) — what a federated release
        is checked against (v_43)."""
        try:
            event = await self._svc.get_event_in_space(target_id, space_id=space_id)
        except KeyError:
            return None
        return {
            **_event_dict(event),
            "calendar_id": event.calendar_id,
            "mirrored_from": event.mirrored_from,
            "announce_in_feed": event.announce_in_feed,
        }

    async def apply(
        self, item: SpaceModerationItem, *, approved_by: str, force: bool
    ) -> ApplyResult:
        p = item.payload
        target = str(p["target_id"])
        live = await self.snapshot(item.space_id, target)
        match item.action:
            case ContentAction.CREATE.value:
                if live is None:
                    await self._svc.create_event(
                        space_id=item.space_id,
                        summary=p["summary"],
                        start=p["start"],
                        end=p["end"],
                        created_by=item.submitted_by,
                        description=p.get("description"),
                        all_day=bool(p.get("all_day")),
                        attendees=tuple(p.get("attendees") or ()),
                        rrule=p.get("rrule"),
                        capacity=p.get("capacity"),
                        cover_url=p.get("cover_url"),
                        location=p.get("location"),
                        tz=p.get("tz"),
                        announce_in_feed=bool(p.get("announce_in_feed")),
                        event_id=target,
                        approved_by=approved_by,
                    )
            case ContentAction.EDIT.value:
                if live is None:
                    raise ModerationTargetGoneError(target)
                patch = dict(p["patch"])
                extra: dict[str, Any] = {}
                if "cover_url" in patch:
                    extra["cover_url"] = patch.pop("cover_url")
                if "location" in patch:
                    extra["location"] = patch.pop("location")
                if "attendees" in patch:
                    patch["attendees"] = tuple(patch["attendees"])
                await self._svc.update_event(
                    target,
                    space_id=item.space_id,
                    actor_user_id=item.submitted_by,
                    approved_by=approved_by,
                    **patch,
                    **extra,
                )
            case ContentAction.DELETE.value:
                if live is not None:
                    await self._svc.delete_event(
                        target,
                        space_id=item.space_id,
                        actor_user_id=item.submitted_by,
                        approved_by=approved_by,
                    )
        return ApplyResult(target_id=target)

    def preview(self, item: SpaceModerationItem) -> dict:
        p = item.payload
        if item.action == ContentAction.EDIT.value:
            return dict(p.get("proposed") or p.get("patch") or {})
        if item.action == ContentAction.DELETE.value:
            return item_payload_snapshot(item) or {}
        return {k: p.get(k) for k in _EVENT_CREATE_FIELDS}


def _new_event_files(event: CalendarEvent, previous_cover: str | None) -> list[str]:
    """The files a space calendar event shows (the registry's
    ``calendar`` fields — its cover) that its previous version did not
    (*previous_cover*): an edit that keeps the cover ships no bytes."""
    return [u for u in item_media_urls("calendar", event) if u != previous_cover]
