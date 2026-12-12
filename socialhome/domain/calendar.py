"""Calendar-related domain types (§5.2).

A :class:`Calendar` is a named collection of :class:`CalendarEvent` records
owned either by a user (``calendar_type='personal'``) or by a space
(``'space'``). Events may be "mirrored" — a copy of an event on another
calendar — in which case ``mirrored_from`` points to the source event id.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Any

from ..utils.rrule import expand_rrule
from ..utils.timezones import is_valid_tz, local_date, zone_of
from .errors import CalendarAttendeesInvalidError, CodedError
from .space_item import stored_stamp, stored_stamp_iso

#: Joins a recurring event's id and an occurrence's start in the id of a
#: virtual occurrence (``<event id>@<start iso>``) — what reading a range
#: expands a series into. Never a stored row's id: the §25.6 sync streams
#: and stores the series row, and refuses an occurrence id.
OCCURRENCE_ID_SEPARATOR: str = "@"

#: The largest capacity kept: a signed 64-bit integer (what SQLite stores
#: and nbjson writes).
CAPACITY_MAX: int = 2**63 - 1


#: The most attendee ids one space calendar event names. Measured with the
#: event too (the whole item counts, :func:`calendar_record`); this cap
#: only keeps the list sane.
MAX_EVENT_ATTENDEES: int = 1000

#: The longest location text kept (characters; longer is cut).
LOCATION_MAX_CHARS: int = 500

#: The most RSVPs one §25.6 ``calendar`` record carries (a long-running
#: series with many members): the latest occurrences' first. RSVPs are
#: added by other people after the event was saved, so they are held out
#: of the event's measured size under this cap — in count and, per entry,
#: :data:`RSVP_RECORD_MAX_BYTES` — and reserved next to it
#: (``domain/relay_media_frame.py``).
MAX_RSVPS_PER_EVENT: int = 500

#: The most bytes one RSVP entry of a ``calendar`` record takes (as JSON):
#: ``{user_id, occurrence_at, status, updated_at}``, ~180 bytes for a real
#: one. A held RSVP larger than this is left out of the record.
RSVP_RECORD_MAX_BYTES: int = 256


def clean_attendees(value: object, *, strict: bool = True) -> tuple[str, ...]:
    """The attendee ids of a space calendar event: non-empty strings, each
    kept once (in order), at most :data:`MAX_EVENT_ATTENDEES`. ``None`` is
    no attendees.

    *strict* (where a person saves): anything else raises
    :class:`ValueError` (422). Not strict (where a household receives):
    an event saved before these checks stays deliverable — a bad entry is
    dropped and the list cut at the cap; its size is the whole item's
    business."""
    if value is None:
        return ()
    listed = (
        value
        if isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes))
        else None
    )
    if listed is None:
        if strict:
            raise CalendarAttendeesInvalidError(MAX_EVENT_ATTENDEES)
        return ()
    ids: dict[str, None] = {}
    for raw in listed:
        if not isinstance(raw, str) or not raw.strip():
            if strict:
                raise CalendarAttendeesInvalidError(MAX_EVENT_ATTENDEES)
            continue
        ids[raw.strip()] = None
    if len(ids) > MAX_EVENT_ATTENDEES:
        if strict:
            raise CalendarAttendeesInvalidError(MAX_EVENT_ATTENDEES)
        return tuple(ids)[:MAX_EVENT_ATTENDEES]
    return tuple(ids)


def clean_location(value: object) -> str | None:
    """A location text: trimmed, blank → ``None``, cut at
    :data:`LOCATION_MAX_CHARS` characters; anything but a string → ``None``."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed[:LOCATION_MAX_CHARS] if trimmed else None


def calendar_record(event: CalendarEvent) -> dict[str, Any]:
    """A space calendar event as it travels: its §25.6 ``calendar`` record
    (before the provider adds RSVPs). What its size is measured on — every
    field, so none can grow it unseen."""
    d = asdict(event)
    for name in ("start", "end"):
        v = d.get(name)
        if v is not None and not isinstance(v, str):
            d[name] = v.isoformat()
    d["attendees"] = list(d.get("attendees") or ())
    return d


def coerce_capacity(value: object) -> int | None:
    """A peer-supplied per-occurrence ``capacity``: a non-negative integer,
    else ``None`` (no cap)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= CAPACITY_MAX
    ):
        return None
    return value


def validate_capacity(value: object) -> int | None:
    """A per-occurrence ``capacity`` a user (or a queue item) asked for:
    ``None`` (no cap / no change) or a non-negative integer — never a bool
    (an ``int`` to Python), a float or a string, which the moderation rule
    and the receiving households would read differently. Raises
    :class:`ValueError`."""
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= CAPACITY_MAX
    ):
        raise ValueError("capacity must be a non-negative integer")
    return value


def is_occurrence_id(event_id: str, start_iso: str) -> bool:
    """Is ``event_id`` a virtual occurrence's id — ``<series id>@<start>``
    where ``<start>`` is the occurrence's own start (``start_iso``)? The
    exact shape the expansion mints, so an id that merely contains ``@``
    (an ICS-style ``uid@host`` a legacy peer might use) is not one. The
    database refuses the same shape (migration 0089)."""
    suffix = f"{OCCURRENCE_ID_SEPARATOR}{start_iso}"
    return bool(start_iso) and len(event_id) > len(suffix) and event_id.endswith(suffix)


@dataclass(slots=True, frozen=True)
class Calendar:
    id: str
    name: str
    color: str  # hex, e.g. "#4a90e2"
    owner_username: str
    calendar_type: str = "personal"  # "personal" | "space"


@dataclass(slots=True, frozen=True)
class CalendarEvent:
    id: str
    calendar_id: str
    summary: str
    start: datetime
    end: datetime
    created_by: str  # user_id

    description: str | None = None
    all_day: bool = False
    attendees: tuple[str, ...] = ()  # user_ids
    mirrored_from: str | None = None  # source event id if this is a mirror

    #: RFC 5545 ``RRULE`` string (e.g. ``FREQ=WEEKLY;BYDAY=MO,WE``).
    #: ``None`` for one-off events. When set, ``start`` / ``end`` define
    #: the first occurrence's window; ``list_events_in_range`` expands
    #: additional virtual occurrences on the fly (§17.2).
    rrule: str | None = None
    #: Phase C: per-occurrence "going" capacity. ``None`` = no cap (the
    #: original three-state RSVP flow). ``int`` = max ``going`` RSVPs
    #: per occurrence; further requests become ``REQUESTED`` (pending
    #: approval) or ``WAITLIST``.
    capacity: int | None = None
    #: Whether the event invites a yes/no/maybe response from the
    #: ``attendees``. The host calendar (a personal household
    #: calendar) sets this when the event represents an obligation
    #: that needs confirmation; defaults to ``False`` so an event
    #: created on someone else's calendar is just "this is on your
    #: calendar" — no RSVP buttons surfaced. Space events that set
    #: ``capacity`` always behave as if RSVP is enabled (§Phase C).
    rsvp_enabled: bool = False
    #: Optional cover image (relative ``/api/media/{filename}`` URL).
    #: Surfaces at the top of the EventPostCard on the feed and as a
    #: thumbnail in the calendar list view. ``None`` means "no cover";
    #: the post + list-row fall back to the icon placeholder.
    cover_url: str | None = None
    #: Free-form location text — venue, address, room, conference URL.
    #: Surfaced under the event title on the card and emitted as the
    #: ``LOCATION:`` line on ICS export. ``None`` means "no location";
    #: the post / list row omit the line. No structured parsing — the
    #: line is rendered verbatim, so it accepts whatever the host
    #: typed (multilingual, multi-line via ``\n``, URL).
    location: str | None = None

    #: Origin of this event row. ``"local"`` = authored on this
    #: instance. ``"remote_invite"`` = mirror of an event on a paired
    #: peer instance, materialised in our DB so the recipient can see
    #: it on their personal calendar and RSVP. RSVP responses on
    #: remote_invite rows propagate back to the organiser's instance.
    origin: str = "local"
    #: For ``remote_invite`` rows: the original event id on the
    #: organiser's instance. RSVP outbound carries this so the organiser
    #: can match the response to their local event row.
    remote_event_id: str | None = None
    #: For ``remote_invite`` rows: the organiser's instance_id (a
    #: confirmed peer).
    remote_instance_id: str | None = None

    #: IANA timezone name (``"Europe/Berlin"``) that anchors the
    #: event's wall clock. ``start`` / ``end`` stay UTC tz-aware (the
    #: storage shape); ``tz`` is the *display* and *recurrence-expansion*
    #: anchor so that "every Tuesday 19:00 Berlin" stays at 19:00 Berlin
    #: across DST transitions. Defaults to ``"UTC"`` — the service layer
    #: resolves the right value at *create time* by inheriting from the
    #: parent space (space events) or the household (personal events),
    #: so by the time a row exists this field is always a concrete
    #: IANA name (the column has ``NOT NULL DEFAULT 'UTC'`` so reads
    #: never see NULL either).
    tz: str = "UTC"

    #: Client-stamped grouping key. The SPA's composer mints a single
    #: UUID before the multi-target fan-out (one ``POST`` per picked
    #: household calendar) and includes it on every request in the
    #: batch — every resulting row carries the same ``client_event_uuid``.
    #: The agenda's :func:`groupSharedEvents` uses this to merge same-
    #: event rows into one card without relying on the content
    #: heuristic. ``None`` for legacy / externally-imported events; the
    #: SPA falls back to the content key in that case.
    client_event_uuid: str | None = None
    #: Opt-in feed announcement (§23.15). Space events live in the
    #: Calendar tab; the auto-mirrored ``PostType.EVENT`` feed post is
    #: created by :class:`CalendarFeedBridge` only when this is True.
    #: Defaults False so the feed stays opt-in, matching the Bazaar tab.
    #: Federated on the calendar event so member households' bridges make
    #: the same decision. Meaningful for space events only.
    announce_in_feed: bool = False


def calendar_event_to_wire_dict(event: CalendarEvent, space_id: str) -> dict[str, Any]:
    """The ``SPACE_CALENDAR_EVENT_CREATED`` / ``_UPDATED`` payload of a
    space event — what the receiver's ``_on_calendar_saved`` reads.

    ONE shape for every sender: the live fan-out (``SpaceCalendarService``,
    which adds who made the write, a moderation release and the file
    hashes) and a ``SPACE_SYNC_RESUME`` replay. A receiver upserts an event
    it holds and reads an absent ``announce_in_feed`` as True and an absent
    ``tz`` as UTC, so a sender that left a field out would mint a feed card
    nobody asked for and move the event's wall clock."""
    return {
        # The space this write belongs to, in the payload as well as the
        # routing field. A mesh-relayed envelope (SPACE_ROUTED) carries no
        # plaintext routing ``space_id`` — a relay must not learn which
        # space is being served — so the payload's copy is the only thing
        # the receiver's §24.11 space-writer gate can read there.
        "space_id": space_id,
        "event_id": event.id,
        "calendar_id": event.calendar_id,
        "summary": event.summary,
        "description": event.description,
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "all_day": event.all_day,
        "attendees": list(event.attendees),
        "created_by": event.created_by,
        "rrule": event.rrule,
        "cover_url": event.cover_url,
        "location": event.location,
        # IANA wall-clock anchor.
        "tz": event.tz,
        # §23.15 opt-in feed mirror. The receiver's CalendarFeedBridge
        # reads this to decide whether to mint a feed post. Absent on an
        # older sender → the receiver defaults to True (the historic
        # always-mirror behaviour) so events still surface there.
        "announce_in_feed": event.announce_in_feed,
        # The per-occurrence cap (Phase C) — members enforce it on RSVPs.
        # A receiver keeps its held value when it is absent.
        "capacity": event.capacity,
    }


@dataclass(slots=True, frozen=True)
class CalendarEventCopy:
    """One sibling row of a household fan-out, resolved by
    ``client_event_uuid``.

    Server-authoritative: the SPA must NOT reconstruct this from
    whichever calendars happen to be visible in the agenda — that was
    the bug this type exists to close.
    """

    event_id: str
    calendar_id: str
    owner_username: str


@dataclass(slots=True, frozen=True)
class CalendarEventCreate:
    """Input payload for ``POST /api/calendars/{id}/events``."""

    summary: str
    start: datetime
    end: datetime
    all_day: bool = False
    description: str | None = None
    attendees: tuple[str, ...] = field(default_factory=tuple)
    rrule: str | None = None
    rsvp_enabled: bool = False
    cover_url: str | None = None
    location: str | None = None
    #: IANA wall-clock anchor for the parsed bounds, when the source
    #: pins one. ``None`` = "no opinion", so the service resolves the
    #: usual chain (creator tz → household tz → UTC). An all-day ICS
    #: import sets ``"UTC"`` because a bare ``DATE`` is floating and
    #: the parsed bounds are UTC-anchored by construction.
    tz: str | None = None
    #: Stable grouping / idempotency key. An ICS import derives it from
    #: the VEVENT's ``UID`` + ``RECURRENCE-ID`` (see
    #: ``calendar_import_service.ics_import_key``) so re-importing the
    #: same file updates its rows instead of duplicating them. ``None``
    #: (no ``UID``) keeps the legacy always-insert behaviour.
    client_event_uuid: str | None = None


# Sentinel for ``CalendarEventUpdate.cover_url`` to distinguish
# "no change" (UNSET) from "remove the cover" (explicit ``None``).
# Other fields use ``None`` as "no change" because they have no
# meaningful empty value at the wire level — cover_url's
# clear-vs-keep ambiguity needs the extra signal.
_UNSET = object()


@dataclass(slots=True, frozen=True)
class CalendarEventUpdate:
    """Partial update payload for ``PATCH /api/calendars/events/{id}``.

    ``None`` for a field means "no change", *except* for ``cover_url``
    where the route uses the :data:`UNSET_COVER` sentinel for "no
    change" so an explicit ``None`` on the wire can still clear the
    cover.
    """

    summary: str | None = None
    description: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    all_day: bool | None = None
    attendees: tuple[str, ...] | None = None
    rrule: str | None = None
    rsvp_enabled: bool | None = None
    #: ``UNSET_COVER`` (default) = leave cover as-is. ``None`` =
    #: clear it. ``str`` = set it to that URL.
    cover_url: object = _UNSET
    #: ``UNSET_LOCATION`` (default) = leave location as-is. ``None`` =
    #: clear it. ``str`` = set it to that text. Same clear-vs-keep
    #: distinction as ``cover_url`` because an explicit empty/null value
    #: on the wire has to be able to wipe the field.
    location: object = _UNSET


#: Public alias of the cover-clearing sentinel — exported so route
#: handlers can construct an update without touching the cover field.
UNSET_COVER = _UNSET
#: Public alias of the location-clearing sentinel. Same shape as
#: :data:`UNSET_COVER` — route handlers use it as the "no change"
#: default for ``location`` so an explicit ``None`` on the wire still
#: clears the field.
UNSET_LOCATION = _UNSET


class RSVPStatus:
    """Canonical RSVP status strings.

    ``GOING`` / ``MAYBE`` / ``DECLINED`` are the self-reported responses
    from the original three-state model. ``REQUESTED`` and ``WAITLIST``
    are added for capacity-limited events: when an event has
    ``capacity is not None`` the host approves requests, and overflow
    RSVPs land on the waitlist with auto-promotion when seats free up.
    """

    GOING = "going"
    MAYBE = "maybe"
    DECLINED = "declined"
    REQUESTED = "requested"
    WAITLIST = "waitlist"

    ALL = frozenset({GOING, MAYBE, DECLINED, REQUESTED, WAITLIST})

    #: Statuses a member can choose directly (the rest are host-driven
    #: transitions on capped events).
    USER_SETTABLE = frozenset({GOING, MAYBE, DECLINED})

    #: Answers that still plan to come — or might: the people told when the
    #: event moves or is cancelled. ``DECLINED`` is not among them.
    STILL_COMING = frozenset({GOING, MAYBE, REQUESTED, WAITLIST})


#: A personal-calendar invite's answer on the wire
#: (``PERSONAL_CALENDAR_RSVP_UPDATED``) and in ``calendar_event_rsvps``, by
#: the answer a person gives in the app — the same three words as a space
#: event's (:class:`RSVPStatus`), so the app has one set of RSVP buttons.
INVITE_STATUS_FOR_ANSWER: dict[str, str] = {
    RSVPStatus.GOING: "accepted",
    RSVPStatus.MAYBE: "tentative",
    RSVPStatus.DECLINED: "declined",
}

#: The answer an invite's stored status reads as in the app.
ANSWER_FOR_INVITE_STATUS: dict[str, str] = {
    status: answer for answer, status in INVITE_STATUS_FOR_ANSWER.items()
}


def series_answer_key(event: CalendarEvent, occurrence_at: str) -> str | None:
    """The spelling of the date of series *event* that *occurrence_at*
    names — as the range read spells it, so the app's per-date reads find
    it — or ``None`` when it names no date of the series: off the rule,
    before the start, past its COUNT / UNTIL or the expansion cap, out of
    range, or no instant at all (no time, no offset, over 64 characters).

    The series' own start is always one (RFC 5545: DTSTART is the first
    instance), even when the rule itself would not emit it. Total: a rule
    or date a peer chose never raises here. Cached, so a sync stream that
    re-sends the same answers costs one expansion per answer once — keyed
    on the spelt bounds, since two spellings of one instant are equal
    datetimes but spell the start differently.
    """
    return _series_answer_key(
        event.start.isoformat(),
        event.end.isoformat(),
        event.rrule or "",
        event.tz,
        occurrence_at,
    )


@lru_cache(maxsize=4096)
def _series_answer_key(
    start_iso: str, end_iso: str, rrule: str, tz: str, occurrence_at: str
) -> str | None:
    if len(occurrence_at) > 64 or "T" not in occurrence_at:
        return None
    try:
        start = datetime.fromisoformat(start_iso)
        end = datetime.fromisoformat(end_iso)
        occ = datetime.fromisoformat(occurrence_at)
        if occ.tzinfo is None or occ < start:
            return None
        if occ == start:
            return start_iso
        for s, _e in expand_rrule(
            start,
            end,
            rrule,
            # A second either side: the expansion keeps an occurrence only
            # when it ends after the window opens, and an event may last 0 s.
            window_start=occ - timedelta(seconds=1),
            window_end=occ + timedelta(seconds=1),
            tz=tz,
        ):
            if s == occ:
                return s.isoformat()
    # KeyError: an unknown zone; TypeError: a start without an offset.
    except OverflowError, ValueError, KeyError, TypeError:
        return None
    return None


def material_changes(before: CalendarEvent, after: CalendarEvent) -> tuple[str, ...]:
    """The changes from *before* to *after* that people coming must hear of.

    ``summary``, ``start`` and ``end``, plus ``capacity_down`` when a cap
    shrinks (it can push people onto the waitlist). A raised cap promotes on
    its own and the other fields (description, attendees, rrule, all-day,
    cover, location) are cosmetic: an empty tuple means nobody is told.
    """
    changes: list[str] = []
    if before.summary != after.summary:
        changes.append("summary")
    if before.start != after.start:
        changes.append("start")
    if before.end != after.end:
        changes.append("end")
    if (
        before.capacity is not None
        and after.capacity is not None
        and after.capacity < before.capacity
    ):
        changes.append("capacity_down")
    return tuple(changes)


class RsvpWrite(StrEnum):
    """What a space RSVP write did. Truthy only for :attr:`STORED`, so
    ``if await repo.upsert_rsvp(...)`` still reads "was it stored"."""

    #: Stored (or rewritten).
    STORED = "stored"
    #: Not stored: the answer held for that person and date is newer
    #: (:func:`answer_supersedes`). Nothing to retry — a later answer only.
    STALE = "stale"
    #: Not stored: the event refuses it — not held in that space, deleted,
    #: or no date of the series (yet).
    REFUSED = "refused"

    def __bool__(self) -> bool:
        return self is RsvpWrite.STORED


def answer_supersedes(
    incoming: object, held: object, *, now: datetime | None = None
) -> bool:
    """The one last-writer-wins rule for a person's answer to an event — a
    space RSVP or a personal invite's answer, its withdrawal, and a
    buffered one: may an answer stamped ``incoming`` (its sender's stamp)
    replace the one held here stamped ``held``?

    Compared as instants (:func:`~socialhome.domain.space_item.stored_stamp`:
    a naive stamp is UTC, one more than the ±300 s clock-skew limit ahead
    of ``now`` counts as none). Equal stamps apply, in arrival order. So a
    delayed older answer never overwrites a newer one, on any path (live,
    buffered, synced). A withdrawal deletes its row and leaves no stamp
    behind, so an answer older than it but delivered after it is stored
    again (no tombstone; the host's full sync heals members). The writers stamp an answer whose stamp names no
    instant with its arrival (:func:`answer_stamp`) before asking; here a
    held answer without a usable stamp always yields, and an incoming one
    without one yields to a stamped held one."""
    than = stored_stamp(held, now=now)
    if than is None:
        return True
    stamp = stored_stamp(incoming, now=now)
    return stamp is not None and stamp >= than


def answer_stamp(raw: object, *, now: datetime | None = None) -> str:
    """An answer's stamp as it is stored and compared: the sender's, as one
    UTC ISO instant — or, when it names none (missing, unreadable, more than
    the clock-skew limit ahead), the answer's arrival here."""
    at = now or datetime.now(UTC)
    return stored_stamp_iso(raw, now=at) or at.astimezone(UTC).isoformat()


def answer_stamp_settling(held: object, *, now: datetime | None = None) -> str:
    """The stamp for a write another household makes on a person's answer —
    an organiser settling a request (approve / waitlist / deny), a household
    promoting a waitlist: exactly one microsecond after the answer it
    settles, whatever any clock says. Sender and every receiver compute the
    same stamp from the same held answer, so every household stores it
    alike: it wins over the answer it settles, can't pin the answer ahead of
    the person's next one (the person stamps after it), and a settle of an
    older answer stays older than a newer one. ``now`` when ``held`` has no
    usable stamp. One UTC ISO instant."""
    at = now or datetime.now(UTC)
    than = stored_stamp(held, now=at)
    if than is None:
        return at.astimezone(UTC).isoformat()
    return (than + timedelta(microseconds=1)).astimezone(UTC).isoformat()


def answer_stamp_after(held: object, *, now: datetime | None = None) -> str:
    """The stamp for an answer this household writes over one stamped
    ``held``: now — or, when ``held`` is not before now (another household's
    clock may run ahead of ours within the skew limit), one microsecond
    after it. Strictly later, never equal: an organiser's approval or a
    waitlist promotion must win over the answer it settles on every
    household that holds it, whatever order the two arrive in there (equal
    stamps apply in arrival order, :func:`answer_supersedes`). One UTC ISO
    instant."""
    at = now or datetime.now(UTC)
    than = stored_stamp(held, now=at)
    if than is not None and than >= at:
        # (A held stamp exactly at the +300 s limit ends up 1 µs past it,
        # and a receiver with our clock reads it as unstamped: a 1 µs edge.)
        at = than + timedelta(microseconds=1)
    return at.astimezone(UTC).isoformat()


@dataclass(slots=True, frozen=True)
class CalendarRSVP:
    """A single RSVP row for a (event, user, occurrence) triple.

    For non-recurring events ``occurrence_at`` equals ``event.start``;
    for recurring events it's the specific instance's start datetime.
    """

    event_id: str
    user_id: str
    status: str  # one of RSVPStatus.ALL
    updated_at: str  # ISO-8601
    occurrence_at: str = ""  # ISO-8601; empty only on legacy in-memory test fakes


#: The furthest a reminder may sit before its occurrence: one year.
MAX_REMINDER_MINUTES = 525_600

#: The most reminders one person holds on one occurrence of an event.
MAX_REMINDERS_PER_OCCURRENCE = 10


@dataclass(slots=True, frozen=True)
class EventReminder:
    """Phase D: per-user reminder for a specific occurrence of an event.

    ``fire_at`` is the precomputed UTC ISO instant the scheduler should
    deliver the push notification. ``minutes_before`` is the user's
    chosen offset (e.g. 60 = "1 hour before"); 0 means at start.
    ``sent_at`` is filled in after the scheduler emits the notification
    — un-sent rows with ``fire_at <= now()`` are the scheduler's
    work-queue.
    """

    event_id: str
    user_id: str
    occurrence_at: str
    minutes_before: int
    fire_at: str
    sent_at: str | None = None


@dataclass(slots=True, frozen=True)
class DaySpan:
    """The calendar days an event covers (both inclusive)."""

    first: date
    last: date

    @property
    def day_count(self) -> int:
        return (self.last - self.first).days + 1

    def covers(self, day: date) -> bool:
        return self.first <= day <= self.last


def event_day_span(
    start: datetime,
    end: datetime | None,
    *,
    all_day: bool,
    event_tz: str | None,
    viewer_tz: str,
) -> DaySpan:
    """The days an event covers — the same rules every SPA calendar view
    places events by (``eventDaySpan`` in ``client/src/utils/calendar.ts``;
    ``tests/fixtures/calendar_span_cases.json`` holds the cases both
    sides are tested against):

    * **All-day → the event's own tz, timed → the viewer's.** An all-day
      row is read in ``event_tz`` — ``UTC`` when it has none or an unknown
      one (the server default, and the zone legacy rows were stored in).
      A timed event is a wall-clock event for whoever looks: ``viewer_tz``
      (the household's, on the dashboard).
    * **A midnight end is exclusive** — ``22:00 → 00:00`` is one evening;
      an ICS-style ``00:00`` end of an all-day event ends the day before.
    * **Degenerate ends fail soft** — a missing or not-later ``end`` is a
      one-day event on the start day.
    """
    if all_day:
        zone = event_tz if event_tz and is_valid_tz(event_tz) else "UTC"
    else:
        zone = viewer_tz
    first = local_date(start, zone)
    last = first
    if end is not None and end > start:
        local_end = end.astimezone(zone_of(zone))
        candidate = local_end.date()
        if (local_end.hour, local_end.minute) == (0, 0):
            candidate -= timedelta(days=1)
        last = max(first, candidate)
    return DaySpan(first=first, last=last)


def all_day_covers(event: CalendarEvent, day: date, fallback_tz: str) -> bool:
    """Whether the all-day ``event`` covers the local date ``day``.

    The event's dates are read in its own ``tz`` (``fallback_tz`` — the
    household's — when it has none): from the start date to the date of
    the last inclusive moment, ``end − 1 s``, so an ICS-style exclusive
    midnight end doesn't spill into the next day. The backend twin of the
    SPA's ``lastInclusiveMoment`` rule (``client/src/utils/calendar.ts``).
    """
    tz = event.tz if event.tz and is_valid_tz(event.tz) else fallback_tz
    first = local_date(event.start, tz)
    last = (
        local_date(event.end - timedelta(seconds=1), tz)
        if event.end > event.start
        else first
    )
    return first <= day <= max(first, last)


class RsvpPastError(CodedError):
    """An RSVP to an occurrence that has already ended."""

    status = 422
    code = "RSVP_PAST"
    detail = "cannot RSVP to an occurrence that has already ended"
