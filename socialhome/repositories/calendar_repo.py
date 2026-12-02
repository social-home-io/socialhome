"""Calendar repository — personal calendars + space calendars + RSVPs.

Two DB-level concepts:

* Personal calendars (``calendars`` + ``calendar_events``) — one per user.
* Space calendars (``space_calendar_events`` + ``space_calendar_rsvps``) —
  one per space, rows scoped by ``space_id``.

Exposed as two repo classes to mirror the table split; helpers are shared.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Protocol, runtime_checkable

from ..auth import sha256_token_hash
from ..db import AsyncDatabase
from ..domain.calendar import (
    MAX_REMINDERS_PER_OCCURRENCE,
    OCCURRENCE_ID_SEPARATOR,
    Calendar,
    CalendarEvent,
    CalendarEventCopy,
    CalendarRSVP,
    EventReminder,
    RSVPStatus,
    RsvpWrite,
    answer_stamp,
    answer_supersedes,
    series_answer_key,
)
from ..domain.space_item import stored_stamp
from ..domain.tombstone import SpaceRowTombstone
from ..utils.rrule import expand_rrule
from .base import (
    bool_col,
    changed_since_sql,
    dump_json,
    load_json,
    row_to_dict,
    rows_to_dicts,
    sync_page_cursor,
)
from .user_repo import active_user_sql


def _expand_window(
    events: list[CalendarEvent],
    *,
    start: datetime,
    end: datetime,
) -> list[CalendarEvent]:
    """Expand recurring events into their virtual occurrences.

    Non-recurring events are returned as-is (one per row). Recurring
    events are cloned per-occurrence with adjusted ``start`` / ``end``;
    the ``id`` is suffixed with ``@<iso>`` so consumers can tell
    virtuals apart from stored rows.

    When ``ev.tz`` is set, recurrence expansion happens in the event's
    wall-clock zone so DST transitions don't drift the recurring
    occurrences by an hour (see :func:`expand_rrule`). UTC stays the
    storage shape; the conversion is only used internally during the
    expansion step.
    """
    out: list[CalendarEvent] = []
    for ev in events:
        if not ev.rrule:
            out.append(ev)
            continue
        occs = expand_rrule(
            ev.start,
            ev.end,
            ev.rrule,
            window_start=start,
            window_end=end,
            tz=ev.tz,
        )
        for s, e in occs:
            if s == ev.start and e == ev.end:
                out.append(ev)
            else:
                out.append(
                    replace(
                        ev,
                        start=s,
                        end=e,
                        id=f"{ev.id}{OCCURRENCE_ID_SEPARATOR}{s.isoformat()}",
                    )
                )
    out.sort(key=lambda x: x.start)
    return out


# ─── Shared helpers ───────────────────────────────────────────────────────


def _iso(value) -> str | None:
    """A bound in the ``start_dt`` / ``end_dt`` column shape.

    The producer side of the column's invariant (migration 0100's triggers
    refuse anything else): a naive datetime is UTC (the codebase-wide rule)
    and is stamped ``+00:00`` before it is written; an explicit offset is
    kept as given.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _parse(value: str | None) -> datetime | None:
    """Read a stored bound. The column holds only tz-aware values
    (migration 0100 repaired the rest and its triggers refuse new ones);
    ``''`` is a tombstone stub's blank bound."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


#: The most RSVPs buffered for one person on one event
#: (``pending_federated_rsvps``): answers that arrived before their event,
#: or before the rule edit that adds their date. A real person answers a
#: handful of dates ahead; anything beyond is dropped, so a household
#: cannot grow one event's buffer (or its flush's work) without bound.
_MAX_BUFFERED_PER_PERSON = 16

#: The longest ``occurrence_at`` buffered: an ISO-8601 instant fits well
#: inside (``2026-06-24T18:00:00.000000+00:00`` is 32).
_MAX_OCCURRENCE_CHARS = 64

#: How long a buffered answer the event still refuses waits for the rule
#: edit that would add its date; an overtaken edit arrives within minutes.
_REFUSED_KEPT_FOR = timedelta(days=1)

#: Sorts an unstamped (or unparsable) buffered answer before every stamped one.
_NO_STAMP = datetime.min.replace(tzinfo=UTC)

#: SQLite's default ``SQLITE_MAX_VARIABLE_NUMBER`` is 999 host
#: parameters per statement; 500 leaves headroom for any extra bound
#: values a caller adds around the ``IN`` list.
_MAX_SQL_PARAMS = 500

#: The ``occurrence_at`` an RSVP to event ``e`` is read or stored under, for
#: the occurrence the caller named (one ``?``): a space series keeps the
#: named date; a one-off event has one occurrence, its start — so an answer
#: sent before a move and delivered after it lands on the moved start. (A
#: personal invite's answer is always stored under its start, series or
#: not.) The triggers of migrations 0161 / 0164 (space) and 0162 / 0164
#: (personal) re-key the held rows the same way when the start moves.
_OCCURRENCE_KEY = "CASE WHEN COALESCE(e.rrule, '') = '' THEN e.start_dt ELSE ? END"

#: Whether RSVP row ``r`` answers its event ``e`` (``LEFT JOIN``ed, so
#: ``e.id IS NULL`` when the event is gone): every row of a series, and of
#: a one-off event only the one under its start. A row left under another
#: date (an older move's stray, a dropped series rule's dates) is no answer
#: to a one-off event, so no reader counts, exports, syncs or drops one.
_ANSWERS_EVENT = (
    "(e.id IS NULL OR COALESCE(e.rrule, '') <> '' OR r.occurrence_at = e.start_dt)"
)


log = logging.getLogger(__name__)


def _names_a_series_date(event: CalendarEvent, occurrence_at: str) -> bool:
    """Does an answer to space series *event* name one of its dates, spelt
    as the range read spells it (:func:`series_answer_key`)? Anything else
    — a date off the rule, another spelling of a date, no date at all — is
    not stored, so a household cannot pile rows under its people. Reads,
    withdrawals and the sync's clean-up keep using the stored key as is."""
    if series_answer_key(event, occurrence_at) == occurrence_at:
        return True
    # DEBUG: the caller decides what a refusal means (buffered, skipped).
    log.debug(
        "RSVP for event %s names %.64r, not a date of the series — not stored",
        event.id,
        occurrence_at,
    )
    return False


def _buffer_key(occurrence_at: str) -> str:
    """The key an answer waits under in ``pending_federated_rsvps``: a dated
    instant in UTC (``2026-06-24T18:00:00+00:00``), so every spelling of one
    instant — milliseconds, another offset, ``Z`` — is one key and a
    withdrawal clears the answer it withdraws however either is spelt.
    Anything that names no instant (no time, no offset, not a date) stays as
    it is; the flush refuses it. The flush stores a series' answer under the
    series' own spelling (:func:`series_answer_key`); a one-off event's is
    its start whatever the key (``_OCCURRENCE_KEY``)."""
    try:
        instant = datetime.fromisoformat(occurrence_at)
        if instant.tzinfo is None:
            return occurrence_at
        return instant.astimezone(UTC).isoformat()
    except ValueError, OverflowError:
        return occurrence_at


def _space_answer_key(
    conn: sqlite3.Connection, event_id: str, occurrence_at: str, *, space_id: str
) -> str | None:
    """The ``occurrence_at`` an answer to space event ``event_id`` is stored
    under (``_OCCURRENCE_KEY``), read on the writer's connection inside a
    transaction; ``None`` when ``space_id`` holds no live event of that id."""
    row = conn.execute(
        f"SELECT {_OCCURRENCE_KEY} FROM space_calendar_events e"
        " WHERE e.id=? AND e.space_id=? AND e.deleted_at IS NULL",
        (occurrence_at, event_id, space_id),
    ).fetchone()
    return None if row is None else str(row[0])


def _chunks(items: Sequence[str], size: int = _MAX_SQL_PARAMS) -> Iterator[list[str]]:
    """Yield ``items`` in slices of at most ``size`` elements.

    Used to keep an ``IN (...)`` placeholder list under SQLite's
    host-parameter ceiling without degrading into an N+1 query.
    """
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


# ─── Personal calendars ───────────────────────────────────────────────────


@runtime_checkable
class AbstractCalendarRepo(Protocol):
    async def save_calendar(self, calendar: Calendar) -> Calendar: ...
    async def get_calendar(self, calendar_id: str) -> Calendar | None: ...
    async def list_calendars_for_user(self, username: str) -> list[Calendar]: ...
    async def list_all_calendars(self) -> list[Calendar]: ...
    async def delete_calendar(self, calendar_id: str) -> None: ...

    async def save_event(self, event: CalendarEvent) -> CalendarEvent: ...
    async def get_event(self, event_id: str) -> CalendarEvent | None: ...
    async def list_events_in_range(
        self,
        calendar_id: str,
        *,
        start: datetime,
        end: datetime,
    ) -> list[CalendarEvent]: ...
    async def list_events_for_user_in_range(
        self,
        username: str,
        *,
        start: datetime,
        end: datetime,
    ) -> list[CalendarEvent]: ...
    async def delete_event(self, event_id: str) -> None: ...
    # Personal-calendar RSVPs (cross-household invites only). Local
    # household members never RSVP — invitee scope is enforced at the
    # service layer.
    # Both say whether a row changed (an open view is told only then).
    async def upsert_rsvp(self, rsvp: CalendarRSVP) -> bool: ...
    async def remove_rsvp(
        self,
        event_id: str,
        user_id: str,
        *,
        occurrence_at: str | None = None,
        updated_at: str | None = None,
    ) -> bool: ...
    async def list_rsvps(
        self,
        event_id: str,
        *,
        occurrence_at: str | None = None,
    ) -> list[CalendarRSVP]: ...
    async def get_event_by_remote(
        self,
        *,
        remote_instance_id: str,
        remote_event_id: str,
    ) -> CalendarEvent | None: ...
    # Find personal-calendar rows that mirror a given source event
    # (e.g. a space calendar event whose RSVP was accepted by the
    # owner). Used by :class:`SpaceRsvpMirrorBridge` to refresh /
    # delete mirrors when the source changes.
    async def list_mirrors_of(
        self,
        source_event_id: str,
    ) -> list[CalendarEvent]: ...
    # Another household's invites on ``owner_username``'s calendars that
    # ``organiser_user_id`` organised — a guardian block on that organiser
    # takes them off a protected account's calendar (§CP.F2).
    async def list_invites_from(
        self,
        *,
        owner_username: str,
        organiser_user_id: str,
    ) -> list[CalendarEvent]: ...
    # ``organiser_user_id``'s own events (never an inbound invite copy)
    # that ``answerer_user_id`` answered — a guardian block on that
    # answerer clears their answers off a protected organiser's events.
    async def list_events_answered_by(
        self,
        *,
        organiser_user_id: str,
        answerer_user_id: str,
    ) -> list[CalendarEvent]: ...
    # Resolve the full sibling set of a household fan-out by its
    # client-minted ``client_event_uuid`` — the server is the authority
    # on which rows belong to a shared event.
    async def list_copies_for_client_event_uuids(
        self,
        uuids: Sequence[str],
    ) -> dict[str, list[CalendarEventCopy]]: ...
    async def find_by_client_event_uuid(
        self,
        calendar_id: str,
        client_event_uuid: str,
    ) -> CalendarEvent | None: ...


class SqliteCalendarRepo:
    """SQLite-backed :class:`AbstractCalendarRepo`."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    # ── Calendars ──────────────────────────────────────────────────────

    async def save_calendar(self, calendar: Calendar) -> Calendar:
        await self._db.enqueue(
            """
            INSERT INTO calendars(id, name, color, owner_username, calendar_type)
            VALUES(?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                color=excluded.color,
                calendar_type=excluded.calendar_type
            """,
            (
                calendar.id,
                calendar.name,
                calendar.color,
                calendar.owner_username,
                calendar.calendar_type,
            ),
        )
        return calendar

    async def get_calendar(self, calendar_id: str) -> Calendar | None:
        row = await self._db.fetchone(
            "SELECT * FROM calendars WHERE id=?",
            (calendar_id,),
        )
        return _row_to_calendar(row_to_dict(row))

    async def list_calendars_for_user(self, username: str) -> list[Calendar]:
        rows = await self._db.fetchall(
            "SELECT * FROM calendars WHERE owner_username=? ORDER BY name",
            (username,),
        )
        return [c for c in (_row_to_calendar(d) for d in rows_to_dicts(rows)) if c]

    async def list_all_calendars(self) -> list[Calendar]:
        """Every personal calendar on the instance, ordered owner-then-name.

        Used by the household-wide calendar picker in the SPA so a
        member can switch between their own calendar and another
        member's. The household = the instance, so an unfiltered
        ``SELECT`` is the right scope.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM calendars ORDER BY owner_username, name",
        )
        return [c for c in (_row_to_calendar(d) for d in rows_to_dicts(rows)) if c]

    async def delete_calendar(self, calendar_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM calendars WHERE id=?",
            (calendar_id,),
        )

    # ── Events ─────────────────────────────────────────────────────────

    async def save_event(self, event: CalendarEvent) -> CalendarEvent:
        await self._db.enqueue(
            """
            INSERT INTO calendar_events(
                id, calendar_id, summary, description, start_dt, end_dt,
                all_day, attendees_json, mirrored_from, rrule,
                rsvp_enabled, cover_url, location, tz, origin,
                remote_event_id, remote_instance_id, created_by,
                client_event_uuid,
                created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                     COALESCE(?, datetime('now')),
                     COALESCE(?, datetime('now')))
            ON CONFLICT(id) DO UPDATE SET
                summary=excluded.summary,
                description=excluded.description,
                start_dt=excluded.start_dt,
                end_dt=excluded.end_dt,
                all_day=excluded.all_day,
                attendees_json=excluded.attendees_json,
                mirrored_from=excluded.mirrored_from,
                rrule=excluded.rrule,
                rsvp_enabled=excluded.rsvp_enabled,
                cover_url=excluded.cover_url,
                location=excluded.location,
                tz=excluded.tz,
                origin=excluded.origin,
                remote_event_id=excluded.remote_event_id,
                remote_instance_id=excluded.remote_instance_id,
                client_event_uuid=excluded.client_event_uuid,
                updated_at=datetime('now')
            """,
            (
                event.id,
                event.calendar_id,
                event.summary,
                event.description,
                _iso(event.start),
                _iso(event.end),
                int(event.all_day),
                dump_json(list(event.attendees)),
                event.mirrored_from,
                event.rrule,
                int(event.rsvp_enabled),
                event.cover_url,
                event.location,
                event.tz,
                event.origin,
                event.remote_event_id,
                event.remote_instance_id,
                event.created_by,
                event.client_event_uuid,
                None,
                None,
            ),
        )
        return event

    async def get_event(self, event_id: str) -> CalendarEvent | None:
        row = await self._db.fetchone(
            "SELECT * FROM calendar_events WHERE id=?",
            (event_id,),
        )
        return _row_to_event(row_to_dict(row))

    async def list_events_in_range(
        self,
        calendar_id: str,
        *,
        start: datetime,
        end: datetime,
    ) -> list[CalendarEvent]:
        # Pull one-off events that overlap the window, plus every
        # recurring event whose seed starts before ``end`` — recurring
        # instances inside the window may originate from a seed that
        # started years ago, so the seed itself doesn't need to overlap.
        rows = await self._db.fetchall(
            """
            SELECT * FROM calendar_events
             WHERE calendar_id=?
               AND (
                    (rrule IS NULL AND start_dt < ? AND end_dt > ?)
                 OR (rrule IS NOT NULL AND start_dt < ?)
               )
             ORDER BY start_dt
            """,
            (calendar_id, _iso(end), _iso(start), _iso(end)),
        )
        events = [e for e in (_row_to_event(d) for d in rows_to_dicts(rows)) if e]
        return _expand_window(events, start=start, end=end)

    async def list_events_for_user_in_range(
        self,
        username: str,
        *,
        start: datetime,
        end: datetime,
    ) -> list[CalendarEvent]:
        rows = await self._db.fetchall(
            """
            SELECT e.* FROM calendar_events e
              JOIN calendars c ON c.id = e.calendar_id
             WHERE c.owner_username=?
               AND (
                    (e.rrule IS NULL AND e.start_dt < ? AND e.end_dt > ?)
                 OR (e.rrule IS NOT NULL AND e.start_dt < ?)
               )
             ORDER BY e.start_dt
            """,
            (username, _iso(end), _iso(start), _iso(end)),
        )
        events = [e for e in (_row_to_event(d) for d in rows_to_dicts(rows)) if e]
        return _expand_window(events, start=start, end=end)

    async def delete_event(self, event_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM calendar_events WHERE id=?",
            (event_id,),
        )

    # ── Personal-calendar RSVPs ───────────────────────────────────────

    async def upsert_rsvp(self, rsvp: CalendarRSVP) -> bool:
        """Store a person's answer to an invite. An invite takes one answer
        per person, a series included: under the event's start (whatever
        occurrence the answer named, so one sent before a move and
        delivered after it lands on the moved start), replacing any other
        row that person held for it — an answer under a start the event
        has since moved from, or a date a peer named. No row for an event
        this household doesn't hold.

        Last writer wins by the answer's own stamp
        (:func:`~socialhome.domain.calendar.answer_supersedes`), against
        every row the person holds for the event: a delayed older answer
        changes nothing. Stored as one UTC instant; a stamp naming none is
        the answer's arrival (:func:`~socialhome.domain.calendar.answer_stamp`).
        Read, compared and written in one transaction, so no other write to
        the key lands in between.

        ``True`` when a row changed — a re-delivered answer (same status,
        same stamp) and an older one rewrite nothing and are ``False``."""
        if not rsvp.occurrence_at:
            raise ValueError("CalendarRSVP.occurrence_at must be set")
        stamp = answer_stamp(rsvp.updated_at)

        def _tx(conn: sqlite3.Connection) -> bool:
            event = conn.execute(
                "SELECT start_dt FROM calendar_events WHERE id=?", (rsvp.event_id,)
            ).fetchone()
            if event is None:
                return False
            held = conn.execute(
                "SELECT occurrence_at, status, updated_at FROM calendar_event_rsvps"
                " WHERE event_id=? AND user_id=?",
                (rsvp.event_id, rsvp.user_id),
            ).fetchall()
            if not all(answer_supersedes(stamp, h[2]) for h in held):
                return False
            key = event[0]
            same = any(
                h[0] == key and h[1] == rsvp.status and h[2] == stamp for h in held
            )
            written = 0
            if not same:
                conn.execute(
                    """
                    INSERT INTO calendar_event_rsvps(
                        event_id, user_id, occurrence_at, status, updated_at
                    ) VALUES(?,?,?,?,?)
                    ON CONFLICT(event_id, user_id, occurrence_at) DO UPDATE SET
                        status=excluded.status,
                        updated_at=excluded.updated_at
                    """,
                    (rsvp.event_id, rsvp.user_id, key, rsvp.status, stamp),
                )
                written = 1
            dropped = conn.execute(
                "DELETE FROM calendar_event_rsvps"
                " WHERE event_id=? AND user_id=? AND occurrence_at <> ?",
                (rsvp.event_id, rsvp.user_id, key),
            ).rowcount
            return written + dropped > 0

        return bool(await self._db.transact(_tx))

    async def remove_rsvp(
        self,
        event_id: str,
        user_id: str,
        *,
        occurrence_at: str | None = None,
        updated_at: str | None = None,
    ) -> bool:
        """Withdraw a person's answer to an invite — their one answer,
        whatever occurrence the withdrawal names (a late one naming the
        start before a move included). ``updated_at`` is a peer's
        withdrawal stamp: it removes only an answer it supersedes
        (:func:`~socialhome.domain.calendar.answer_supersedes` — a delayed
        withdrawal never removes a newer answer); ``None`` removes
        unconditionally (this household's own withdrawal, a guardian
        block). ``True`` when one was removed."""
        del occurrence_at  # one answer per person: the named date can't matter
        stamp = None if updated_at is None else answer_stamp(updated_at)

        def _tx(conn: sqlite3.Connection) -> int:
            if stamp is not None:
                held = conn.execute(
                    "SELECT updated_at FROM calendar_event_rsvps"
                    " WHERE event_id=? AND user_id=?",
                    (event_id, user_id),
                ).fetchall()
                if not all(answer_supersedes(stamp, h[0]) for h in held):
                    return 0
            return conn.execute(
                "DELETE FROM calendar_event_rsvps WHERE event_id=? AND user_id=?",
                (event_id, user_id),
            ).rowcount

        return await self._db.transact(_tx) > 0

    async def list_rsvps(
        self,
        event_id: str,
        *,
        occurrence_at: str | None = None,
    ) -> list[CalendarRSVP]:
        if occurrence_at is None:
            # Of a one-off event only the answer under its start
            # (``_ANSWERS_EVENT``).
            rows = await self._db.fetchall(
                f"""
                SELECT r.* FROM calendar_event_rsvps r
                  LEFT JOIN calendar_events e ON e.id = r.event_id
                 WHERE r.event_id=? AND {_ANSWERS_EVENT}
                 ORDER BY r.occurrence_at, r.updated_at
                """,
                (event_id,),
            )
        else:
            # A one-off event's key is its start, whichever start is named.
            rows = await self._db.fetchall(
                f"""
                SELECT * FROM calendar_event_rsvps
                 WHERE event_id=?
                   AND occurrence_at = COALESCE(
                       (SELECT {_OCCURRENCE_KEY} FROM calendar_events e
                         WHERE e.id=?),
                       ?
                   )
                 ORDER BY updated_at
                """,
                (event_id, occurrence_at, event_id, occurrence_at),
            )
        return [
            CalendarRSVP(
                event_id=r["event_id"],
                user_id=r["user_id"],
                status=r["status"],
                updated_at=r["updated_at"],
                occurrence_at=r["occurrence_at"] or "",
            )
            for r in rows_to_dicts(rows)
        ]

    async def get_event_by_remote(
        self,
        *,
        remote_instance_id: str,
        remote_event_id: str,
    ) -> CalendarEvent | None:
        """Find a previously-mirrored remote invite. Used by inbound
        federation to apply UPDATED / DELETED to the existing row."""
        row = await self._db.fetchone(
            "SELECT * FROM calendar_events "
            "WHERE remote_instance_id=? AND remote_event_id=?",
            (remote_instance_id, remote_event_id),
        )
        return _row_to_event(row_to_dict(row))

    async def list_mirrors_of(
        self,
        source_event_id: str,
    ) -> list[CalendarEvent]:
        """List personal-calendar rows mirroring a given source event.

        Used by :class:`SpaceRsvpMirrorBridge` when a space event is
        edited or deleted — every personal mirror with
        ``mirrored_from = source_event_id`` is refreshed or dropped.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM calendar_events WHERE mirrored_from=?",
            (source_event_id,),
        )
        return [e for e in (_row_to_event(d) for d in rows_to_dicts(rows)) if e]

    async def list_invites_from(
        self,
        *,
        owner_username: str,
        organiser_user_id: str,
    ) -> list[CalendarEvent]:
        """Inbound invites (``origin='remote_invite'``) on
        ``owner_username``'s calendars whose organiser is
        ``organiser_user_id``."""
        rows = await self._db.fetchall(
            "SELECT e.* FROM calendar_events e"
            " JOIN calendars c ON c.id = e.calendar_id"
            " WHERE c.owner_username=? AND e.origin='remote_invite'"
            " AND e.created_by=?",
            (owner_username, organiser_user_id),
        )
        return [e for e in (_row_to_event(d) for d in rows_to_dicts(rows)) if e]

    async def list_events_answered_by(
        self,
        *,
        organiser_user_id: str,
        answerer_user_id: str,
    ) -> list[CalendarEvent]:
        """Events ``organiser_user_id`` made on this household (not
        ``origin='remote_invite'`` copies) holding an answer from
        ``answerer_user_id``."""
        rows = await self._db.fetchall(
            "SELECT e.* FROM calendar_events e"
            " WHERE e.created_by=? AND e.origin<>'remote_invite'"
            " AND EXISTS (SELECT 1 FROM calendar_event_rsvps r"
            " WHERE r.event_id = e.id AND r.user_id=?)",
            (organiser_user_id, answerer_user_id),
        )
        return [e for e in (_row_to_event(d) for d in rows_to_dicts(rows)) if e]

    async def list_copies_for_client_event_uuids(
        self,
        uuids: Sequence[str],
    ) -> dict[str, list[CalendarEventCopy]]:
        """Resolve every local sibling row of a household fan-out.

        A household event shared with N members is stored as one
        ``calendar_events`` row per member's personal calendar, all
        stamped with the same client-minted ``client_event_uuid``. The
        server is the authority on that set — a caller must never
        reconstruct it from whichever calendars happen to be visible.

        The ``origin='local' AND mirrored_from IS NULL AND
        c.calendar_type='personal'`` filter is required, not defensive:
        :mod:`socialhome.services.federation_inbound.personal_calendar`
        persists inbound peer events carrying the *peer's*
        ``client_event_uuid`` with ``origin='remote_invite'``. Those
        rows are not ours to edit or delete, and neither are mirrors of
        a source event (``mirrored_from``) or space-calendar rows.

        This reader is DELIBERATELY NARROWER than the shared
        ``client_event_uuid IS NOT NULL AND origin='local' AND
        mirrored_from IS NULL`` predicate that scopes 0047's de-dup,
        the ``ux_calendar_events_fanout`` index and
        :meth:`find_by_client_event_uuid`: it adds
        ``c.calendar_type='personal'`` on the JOINed ``calendars`` row.
        That is not a lock-step violation — narrower is the safe
        direction. A partial index cannot carry a predicate on another
        table, so the constraint could not express it even if we wanted
        it to; and a "copy" is a household personal-calendar fan-out by
        definition, so a row on a non-personal calendar is not one and
        must never be offered to the SPA as a PATCH target. The
        dangerous direction is the opposite one — a row the DB
        constrains but no reader can see — and that stays impossible.

        Rows are ordered by ``created_at, id`` so the fan-out's copy
        list is deterministic. There is at most one local copy per
        calendar — that invariant is enforced in the schema by the
        partial unique index ``ux_calendar_events_fanout``
        (``0047_calendar_fanout_dedupe.sql``), not by this ordering.

        Queries are chunked at :data:`_MAX_SQL_PARAMS` uuids per
        statement (SQLite host-parameter ceiling); one statement per
        chunk, never one per uuid.
        """
        wanted = list(dict.fromkeys(u.strip() for u in uuids if u and u.strip()))
        if not wanted:
            return {}
        out: dict[str, list[CalendarEventCopy]] = {}
        for chunk in _chunks(wanted):
            placeholders = ",".join("?" for _ in chunk)
            rows = await self._db.fetchall(
                f"""
                SELECT e.id, e.calendar_id, e.client_event_uuid, c.owner_username
                  FROM calendar_events e
                  JOIN calendars c ON c.id = e.calendar_id
                 WHERE e.client_event_uuid IN ({placeholders})
                   AND e.origin = 'local'
                   AND e.mirrored_from IS NULL
                   AND c.calendar_type = 'personal'
                 ORDER BY e.created_at, e.id
                """,
                tuple(chunk),
            )
            for row in rows_to_dicts(rows):
                out.setdefault(row["client_event_uuid"], []).append(
                    CalendarEventCopy(
                        event_id=row["id"],
                        calendar_id=row["calendar_id"],
                        owner_username=row["owner_username"],
                    )
                )
        return out

    async def find_by_client_event_uuid(
        self,
        calendar_id: str,
        client_event_uuid: str,
    ) -> CalendarEvent | None:
        """Find the local row on ``calendar_id`` for a fan-out uuid.

        At most one such row exists: the partial unique index
        ``ux_calendar_events_fanout``
        (``0047_calendar_fanout_dedupe.sql``) enforces one local copy
        per ``(calendar_id, client_event_uuid)``. The
        ``ORDER BY created_at, id LIMIT 1`` costs nothing and keeps the
        answer deterministic should that guard ever be absent (e.g. a
        restored pre-0047 backup). ``remote_invite`` rows are excluded:
        they carry the *peer's* uuid and are not ours to edit. So are
        ``mirrored_from``-bearing rows — the personal mirror of a space
        event (``SpaceRsvpMirrorBridge``) is ``origin='local'`` but is
        not a fan-out copy, and a PATCH can stamp a uuid onto it.

        The predicate here, the ``ux_calendar_events_fanout`` index
        predicate and 0047's de-dup scope are deliberately identical
        (``client_event_uuid IS NOT NULL AND origin='local' AND
        mirrored_from IS NULL``) and must stay in lock-step — see the
        header of ``0047_calendar_fanout_dedupe.sql``.
        :meth:`list_copies_for_client_event_uuids` is the one
        deliberate exception: it adds ``calendar_type='personal'`` on
        the joined calendar row, which is narrower — see its docstring
        for why that direction is safe.
        """
        row = await self._db.fetchone(
            "SELECT * FROM calendar_events "
            "WHERE calendar_id=? AND client_event_uuid=? AND origin='local' "
            "AND mirrored_from IS NULL "
            "ORDER BY created_at, id LIMIT 1",
            (calendar_id, client_event_uuid),
        )
        return _row_to_event(row_to_dict(row))


# ─── Space calendars ──────────────────────────────────────────────────────


@runtime_checkable
class AbstractSpaceCalendarRepo(Protocol):
    async def save_event(
        self,
        event: CalendarEvent,
        *,
        space_id: str,
    ) -> bool: ...
    async def get_event(
        self,
        event_id: str,
    ) -> tuple[str, CalendarEvent] | None: ...
    async def list_events_in_range(
        self,
        space_id: str,
        *,
        start: datetime,
        end: datetime,
        since: int | None = None,
    ) -> list[CalendarEvent]:
        """The space's live events overlapping ``[start, end)`` (recurring
        ones expanded). ``since``: only those whose change stamp is above it
        (the record set a §25.6 requester below v_56 is streamed)."""
        ...

    async def list_events_sync_page(
        self,
        space_id: str,
        *,
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[CalendarEvent], int | None]:
        """One page of the space's live events **as stored** for a §25.6
        sync — a recurring event once, with its rule (never expanded into
        occurrences), whatever its date: nothing prunes calendar events, so
        a window would hide rows the space still shows. ``since``: only
        those whose change stamp is above it (migration 0086). ``(rows,
        next_cursor)`` paging, keyset on the row id."""
        ...

    async def list_events_since(
        self,
        space_id: str,
        since: str,
        *,
        limit: int = 500,
    ) -> list[CalendarEvent]: ...
    async def delete_event(
        self, event_id: str, *, space_id: str, deleted_by: str = ""
    ) -> bool: ...
    async def is_event_deleted(self, event_id: str, *, space_id: str) -> bool: ...
    async def tombstone_event(
        self,
        event_id: str,
        *,
        space_id: str,
        created_by: str,
        created_at: str = "",
        deleted_by: str = "",
    ) -> bool: ...
    async def list_event_tombstones_page(
        self,
        space_id: str,
        *,
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[SpaceRowTombstone], int | None]:
        """One page of the space's event tombstones for the §25.6
        ``calendar_deleted`` resource, keyset on the row id."""
        ...

    async def upsert_rsvp(self, rsvp: CalendarRSVP, *, space_id: str) -> RsvpWrite: ...
    async def remove_rsvp(
        self,
        event_id: str,
        user_id: str,
        *,
        occurrence_at: str,
        space_id: str,
        updated_at: str | None = None,
    ) -> bool: ...
    async def list_rsvps(
        self,
        event_id: str,
        *,
        occurrence_at: str | None = None,
    ) -> list[CalendarRSVP]: ...

    # ── Federation buffer (§Phase A out-of-order RSVPs) ───────────────
    async def buffer_pending_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        status: str,
        updated_at: str,
        space_id: str,
    ) -> None: ...
    async def drop_pending_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        space_id: str,
        updated_at: str,
    ) -> None: ...
    async def flush_pending_rsvps(
        self,
        event_id: str,
        *,
        space_id: str,
    ) -> list[CalendarRSVP]: ...
    async def gc_pending_rsvps(self, *, received_before: datetime) -> int: ...

    # ── Phase D: reminders ─────────────────────────────────────────────
    async def upsert_reminder(self, reminder: EventReminder) -> bool: ...
    async def remove_reminder(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        minutes_before: int,
    ) -> None: ...
    async def list_reminders(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str | None = None,
    ) -> list[EventReminder]: ...
    async def list_due_reminders(
        self,
        *,
        now_iso: str,
        limit: int = 100,
    ) -> list[EventReminder]: ...
    async def mark_reminder_sent(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        minutes_before: int,
        sent_at: str,
    ) -> None: ...

    # ── Phase F: iCal feed tokens ─────────────────────────────────────
    async def upsert_feed_token(
        self,
        *,
        user_id: str,
        space_id: str,
        token: str,
    ) -> None: ...
    async def get_feed_token(
        self,
        *,
        user_id: str,
        space_id: str,
    ) -> str | None: ...
    async def get_user_for_feed_token(
        self,
        token: str,
    ) -> tuple[str, str] | None: ...
    async def revoke_feed_token(
        self,
        *,
        user_id: str,
        space_id: str,
    ) -> None: ...


class SqliteSpaceCalendarRepo:
    """SQLite-backed :class:`AbstractSpaceCalendarRepo`."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def save_event(
        self,
        event: CalendarEvent,
        *,
        space_id: str,
    ) -> bool:
        """Upsert a space calendar event into ``space_id``.

        ``space_id`` is authoritative (§24.11): a conflict on an id
        that already belongs to another space is refused and reported
        as ``False`` — the gated space decides where the write lands,
        never the bare row id in the payload.
        """
        n = await self._db.enqueue_rowcount(
            """
            INSERT INTO space_calendar_events(
                id, space_id, summary, description, start_dt, end_dt,
                all_day, attendees_json, rrule, capacity, cover_url,
                location, tz, announce_in_feed, created_by, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                     COALESCE(?, datetime('now')),
                     COALESCE(?, datetime('now')))
            ON CONFLICT(id) DO UPDATE SET
                summary=excluded.summary,
                description=excluded.description,
                start_dt=excluded.start_dt,
                end_dt=excluded.end_dt,
                all_day=excluded.all_day,
                attendees_json=excluded.attendees_json,
                rrule=excluded.rrule,
                capacity=excluded.capacity,
                cover_url=excluded.cover_url,
                location=excluded.location,
                tz=excluded.tz,
                announce_in_feed=excluded.announce_in_feed,
                updated_at=datetime('now')
            WHERE space_calendar_events.space_id = excluded.space_id
              AND space_calendar_events.deleted_at IS NULL
            """,
            (
                event.id,
                space_id,
                event.summary,
                event.description,
                _iso(event.start),
                _iso(event.end),
                int(event.all_day),
                dump_json(list(event.attendees)),
                event.rrule,
                event.capacity,
                event.cover_url,
                event.location,
                event.tz,
                int(event.announce_in_feed),
                event.created_by,
                None,
                None,
            ),
        )
        return n > 0

    async def get_event(
        self,
        event_id: str,
    ) -> tuple[str, CalendarEvent] | None:
        row = await self._db.fetchone(
            "SELECT * FROM space_calendar_events WHERE id=? AND deleted_at IS NULL",
            (event_id,),
        )
        d = row_to_dict(row)
        if d is None:
            return None
        return d["space_id"], _row_to_space_event(d)

    async def list_events_in_range(
        self,
        space_id: str,
        *,
        start: datetime,
        end: datetime,
        since: int | None = None,
    ) -> list[CalendarEvent]:
        changed, changed_params = changed_since_sql("sync_seq", since)
        rows = await self._db.fetchall(
            "SELECT * FROM space_calendar_events"
            " WHERE space_id=? AND deleted_at IS NULL"
            " AND ((rrule IS NULL AND start_dt < ? AND end_dt > ?)"
            " OR (rrule IS NOT NULL AND start_dt < ?))"
            + changed
            + " ORDER BY start_dt",
            (space_id, _iso(end), _iso(start), _iso(end), *changed_params),
        )
        events = [_row_to_space_event(d) for d in rows_to_dicts(rows)]
        return _expand_window(events, start=start, end=end)

    async def list_events_sync_page(
        self,
        space_id: str,
        *,
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[CalendarEvent], int | None]:
        changed, changed_params = changed_since_sql("sync_seq", since)
        rows = rows_to_dicts(
            await self._db.fetchall(
                "SELECT rowid AS sync_rowid, * FROM space_calendar_events"
                " WHERE space_id=? AND deleted_at IS NULL"
                + changed
                + " AND rowid > ? ORDER BY rowid LIMIT ?",
                (space_id, *changed_params, cursor or 0, int(limit)),
            )
        )
        return [_row_to_space_event(r) for r in rows], sync_page_cursor(rows, limit)

    async def list_events_since(
        self,
        space_id: str,
        since: str,
        *,
        limit: int = 500,
    ) -> list[CalendarEvent]:
        """Calendar events with ``updated_at > since``, oldest-first.

        Used by ``SpaceSyncResumeProvider`` to replay missed
        ``SPACE_CALENDAR_EVENT_*`` events on long-offline catch-up.
        Recurring events are emitted once with their RRULE — the
        receiver's existing inbound handler stores them as a single row
        and the per-occurrence expansion runs on read.

        Shape invariant: ``space_calendar_events.updated_at`` is always
        SQLite's naive ``datetime('now')`` (``save_event`` never passes a
        Python value through its ``COALESCE``), and the only ``since``
        supplied today is the epoch cursor. A caller mixing in a tz-aware
        ISO cursor must wrap both sides in ``datetime()`` — a raw TEXT
        compare sorts "T" (0x54) above " " (0x20) and would skip same-day
        rows on resume.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM space_calendar_events "
            "WHERE space_id=? AND datetime(updated_at) > datetime(?)"
            " AND deleted_at IS NULL "
            "ORDER BY updated_at ASC LIMIT ?",
            (space_id, since, int(limit)),
        )
        return [_row_to_space_event(d) for d in rows_to_dicts(rows)]

    async def delete_event(
        self, event_id: str, *, space_id: str, deleted_by: str = ""
    ) -> bool:
        """Delete an event of ``space_id``. ``False`` = not live there.

        The row stays as a tombstone (migration 0085): content blanked,
        ``deleted_at`` / ``deleted_by`` set — the §25.6 ``calendar_deleted``
        resource streams it to a household that missed the delete, and no
        upsert brings the id back. Its RSVPs and reminders go with it (the
        0085 trigger).
        """
        n = await self._db.enqueue_rowcount(
            """
            UPDATE space_calendar_events
               SET deleted_at=datetime('now'), deleted_by=?,
                   summary='', description=NULL, start_dt='', end_dt='',
                   attendees_json='[]', rrule=NULL, capacity=NULL,
                   notify_before_minutes=NULL, cover_url=NULL, location=NULL
             WHERE id=? AND space_id=? AND deleted_at IS NULL
            """,
            (deleted_by or None, event_id, space_id),
        )
        return n > 0

    async def is_event_deleted(self, event_id: str, *, space_id: str) -> bool:
        row = await self._db.fetchone(
            "SELECT 1 FROM space_calendar_events WHERE id=? AND space_id=?"
            " AND deleted_at IS NOT NULL",
            (event_id, space_id),
        )
        return row is not None

    async def tombstone_event(
        self,
        event_id: str,
        *,
        space_id: str,
        created_by: str,
        created_at: str = "",
        deleted_by: str = "",
    ) -> bool:
        """Record a delete of an event never held here: a content-free stub
        row, so a stale copy streamed later cannot create it.

        Insert-only — an id held already (live or tombstoned, any space) is
        never touched; ``False`` says nothing was written. The caller must
        have proven the id is this space's (owner-bound to ``created_by`` in
        ``space_id``): event ids are global.
        """
        n = await self._db.enqueue_rowcount(
            "INSERT INTO space_calendar_events(id, space_id, summary, start_dt,"
            " end_dt, created_by, created_at, deleted_at, deleted_by)"
            " VALUES(?, ?, '', '', '', ?, COALESCE(NULLIF(?, ''), datetime('now')),"
            " datetime('now'), ?)"
            " ON CONFLICT(id) DO NOTHING",
            (event_id, space_id, created_by, created_at, deleted_by or None),
        )
        return n > 0

    async def list_event_tombstones_page(
        self,
        space_id: str,
        *,
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[SpaceRowTombstone], int | None]:
        changed, changed_params = changed_since_sql("sync_seq", since)
        rows = rows_to_dicts(
            await self._db.fetchall(
                "SELECT rowid AS sync_rowid, id, created_by, created_at,"
                " deleted_at, deleted_by FROM space_calendar_events"
                " WHERE space_id=? AND deleted_at IS NOT NULL"
                + changed
                + " AND rowid > ? ORDER BY rowid LIMIT ?",
                (space_id, *changed_params, cursor or 0, int(limit)),
            )
        )
        return [
            SpaceRowTombstone(
                id=r["id"],
                owner=r["created_by"],
                created_at=r["created_at"] or "",
                deleted_at=r["deleted_at"],
                deleted_by=r["deleted_by"] or "",
            )
            for r in rows
        ], sync_page_cursor(rows, limit)

    # ── RSVPs ──────────────────────────────────────────────────────────

    async def upsert_rsvp(self, rsvp: CalendarRSVP, *, space_id: str) -> RsvpWrite:
        """Upsert an RSVP, scoped through its parent event (§24.11).

        ``space_calendar_rsvps`` carries no ``space_id`` of its own, so
        the parent event is resolved *inside* the same transaction: the
        row is written only if ``rsvp.event_id`` names an event in
        ``space_id`` (else :attr:`RsvpWrite.REFUSED` — never pre-read the
        parent in the caller). A series takes only one of its dates.

        Last writer wins by the answer's own stamp
        (:func:`~socialhome.domain.calendar.answer_supersedes`): an answer
        older than the one held for that person and date is
        :attr:`RsvpWrite.STALE` and changes nothing — on every path, live,
        flushed from the buffer or synced. The stored stamp is one UTC
        instant; a stamp naming none is the answer's arrival
        (:func:`~socialhome.domain.calendar.answer_stamp`). Read, compared
        and written in one transaction, so no other write to the key lands
        in between (a flush racing a live answer).
        """
        if rsvp.status not in RSVPStatus.ALL:
            raise ValueError(f"invalid RSVP status {rsvp.status!r}")
        if not rsvp.occurrence_at:
            raise ValueError("CalendarRSVP.occurrence_at must be set")
        held = await self.get_event(rsvp.event_id)
        if (
            held is not None
            and held[0] == space_id
            and held[1].rrule
            and not _names_a_series_date(held[1], rsvp.occurrence_at)
        ):
            return RsvpWrite.REFUSED
        stamp = answer_stamp(rsvp.updated_at)

        def _tx(conn: sqlite3.Connection) -> RsvpWrite:
            key = _space_answer_key(
                conn, rsvp.event_id, rsvp.occurrence_at, space_id=space_id
            )
            if key is None:
                return RsvpWrite.REFUSED
            stored = conn.execute(
                "SELECT updated_at FROM space_calendar_rsvps"
                " WHERE event_id=? AND user_id=? AND occurrence_at=?",
                (rsvp.event_id, rsvp.user_id, key),
            ).fetchone()
            if stored is not None and not answer_supersedes(stamp, stored[0]):
                return RsvpWrite.STALE
            conn.execute(
                """
                INSERT INTO space_calendar_rsvps(
                    event_id, user_id, occurrence_at, status, updated_at
                ) VALUES(?,?,?,?,?)
                ON CONFLICT(event_id, user_id, occurrence_at) DO UPDATE SET
                    status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                (
                    rsvp.event_id,
                    rsvp.user_id,
                    key,
                    rsvp.status,
                    stamp,
                ),
            )
            return RsvpWrite.STORED

        return RsvpWrite(await self._db.transact(_tx))

    async def remove_rsvp(
        self,
        event_id: str,
        user_id: str,
        *,
        occurrence_at: str,
        space_id: str,
        updated_at: str | None = None,
    ) -> bool:
        """Delete an RSVP, scoped through its parent event (§24.11).

        The occurrence is resolved like :meth:`upsert_rsvp`'s.
        ``updated_at`` is a peer's (or a buffered) withdrawal stamp: it
        removes only an answer it supersedes
        (:func:`~socialhome.domain.calendar.answer_supersedes`); ``None``
        removes unconditionally (this household's own withdrawal). ``True``
        when a row went."""
        stamp = None if updated_at is None else answer_stamp(updated_at)

        def _tx(conn: sqlite3.Connection) -> int:
            key = _space_answer_key(conn, event_id, occurrence_at, space_id=space_id)
            if key is None:
                return 0
            if stamp is not None:
                stored = conn.execute(
                    "SELECT updated_at FROM space_calendar_rsvps"
                    " WHERE event_id=? AND user_id=? AND occurrence_at=?",
                    (event_id, user_id, key),
                ).fetchone()
                if stored is not None and not answer_supersedes(stamp, stored[0]):
                    return 0
            return conn.execute(
                "DELETE FROM space_calendar_rsvps"
                " WHERE event_id=? AND user_id=? AND occurrence_at=?",
                (event_id, user_id, key),
            ).rowcount

        return await self._db.transact(_tx) > 0

    async def list_rsvps(
        self,
        event_id: str,
        *,
        occurrence_at: str | None = None,
    ) -> list[CalendarRSVP]:
        if occurrence_at is None:
            # Every occurrence's answers — of a one-off event the one under
            # its start (``_ANSWERS_EVENT``).
            rows = await self._db.fetchall(
                f"""
                SELECT r.* FROM space_calendar_rsvps r
                  LEFT JOIN space_calendar_events e
                    ON e.id = r.event_id AND e.deleted_at IS NULL
                 WHERE r.event_id=? AND {_ANSWERS_EVENT}
                 ORDER BY r.occurrence_at, r.updated_at
                """,
                (event_id,),
            )
        else:
            # A one-off event's key is its start, whichever start the
            # caller names (one read before a move, the answer after it).
            rows = await self._db.fetchall(
                f"""
                SELECT * FROM space_calendar_rsvps
                 WHERE event_id=?
                   AND occurrence_at = COALESCE(
                       (SELECT {_OCCURRENCE_KEY} FROM space_calendar_events e
                         WHERE e.id=? AND e.deleted_at IS NULL),
                       ?
                   )
                 ORDER BY updated_at
                """,
                (event_id, occurrence_at, event_id, occurrence_at),
            )
        return [
            CalendarRSVP(
                event_id=r["event_id"],
                user_id=r["user_id"],
                status=r["status"],
                updated_at=r["updated_at"],
                occurrence_at=r["occurrence_at"],
            )
            for r in rows
        ]

    # ── Federation out-of-order buffer ─────────────────────────────────

    async def buffer_pending_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        status: str,
        updated_at: str,
        space_id: str,
    ) -> None:
        """Buffer an inbound RSVP whose event hasn't propagated yet.

        Idempotent: last-write-wins on (event_id, user_id, occurrence_at,
        space_id), the date keyed as one UTC instant (:func:`_buffer_key`). Status
        ``"removed"`` represents a DELETE that arrived before its event — so
        when the event lands and we flush, the deletion is
        honoured (rather than the buffer resurrecting a stale RSVP). Also
        holds an answer a held series refuses until the rule edit adding
        its date arrives. Bounded: no ``occurrence_at`` over 64
        characters, at most ``_MAX_BUFFERED_PER_PERSON`` keys per person,
        event and space, and ``updated_at`` stored as one UTC instant
        (:func:`~socialhome.domain.calendar.answer_stamp`; its arrival when
        it names none). Within a key the newer stamp wins, not the later
        arrival.

        ``space_id`` is the space the §24.11 pipeline gated the sender
        on and is part of the key (migration 0166), so the buffer cannot
        launder a cross-space write: :meth:`flush_pending_rsvps` only
        drains rows buffered under the same space as the event that
        landed. A row another space's household buffered for the same
        person, event and date — or the rows it buffered up to the bound —
        never holds or uses up this space's key; it ages out through
        :meth:`gc_pending_rsvps`.
        """
        # No date is spelt in more than 64 characters; and at most
        # ``_MAX_BUFFERED_PER_PERSON`` buffered answers per person, event
        # and space: a new key beyond it is dropped, a held key is updated.
        if len(occurrence_at) > _MAX_OCCURRENCE_CHARS:
            return
        occurrence_at = _buffer_key(occurrence_at)
        # The stamp is kept as one UTC instant (its arrival when it names
        # none, or names one outside the UTC range —
        # ``0001-01-01T00:00:00+01:00`` overflows ``astimezone``, as in
        # :func:`_buffer_key`): bounded in size, and one order for the flush
        # however it was spelt (``answer_stamp``).
        updated_at = answer_stamp(updated_at)
        await self._db.enqueue(
            """
            INSERT INTO pending_federated_rsvps(
                event_id, user_id, occurrence_at, status, updated_at, space_id
            )
            SELECT ?, ?, ?, ?, ?, ?
             WHERE (SELECT COUNT(*) FROM pending_federated_rsvps
                     WHERE event_id=? AND user_id=? AND space_id=?) < ?
                OR EXISTS (SELECT 1 FROM pending_federated_rsvps
                            WHERE event_id=? AND user_id=? AND occurrence_at=?
                              AND space_id=?)
            ON CONFLICT(event_id, user_id, occurrence_at, space_id) DO UPDATE SET
                status=excluded.status,
                updated_at=excluded.updated_at,
                received_at=datetime('now')
             -- Last writer wins by stamp, not arrival (``answer_supersedes``):
             -- both sides are one UTC ISO instant here (``answer_stamp``), so
             -- they compare as strings; equal stamps apply.
             WHERE excluded.updated_at >= pending_federated_rsvps.updated_at
            """,
            (
                event_id,
                user_id,
                occurrence_at,
                status,
                updated_at,
                space_id,
                event_id,
                user_id,
                space_id,
                _MAX_BUFFERED_PER_PERSON,
                event_id,
                user_id,
                occurrence_at,
                space_id,
            ),
        )

    async def drop_pending_rsvp(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        space_id: str,
        updated_at: str,
    ) -> None:
        """Forget what waited under one key and is not newer than a live
        answer or withdrawal stamped ``updated_at`` for it — the buffer's
        side of :func:`~socialhome.domain.calendar.answer_supersedes` (the
        buffer holds one UTC instant per row, ``answer_stamp``, so they
        compare as strings). The key is the instant however it is spelt
        (:func:`_buffer_key`); the raw spelling is matched too, for a row
        buffered before keys were instants."""
        await self._db.enqueue(
            "DELETE FROM pending_federated_rsvps"
            " WHERE event_id=? AND user_id=? AND occurrence_at IN (?, ?)"
            " AND space_id=? AND updated_at <= ?",
            (
                event_id,
                user_id,
                _buffer_key(occurrence_at),
                occurrence_at,
                space_id,
                answer_stamp(updated_at),
            ),
        )

    async def flush_pending_rsvps(
        self,
        event_id: str,
        *,
        space_id: str,
    ) -> list[CalendarRSVP]:
        """Drain buffered RSVPs for ``event_id`` and apply them.

        Called when an event lands or changes here (a live
        ``SPACE_CALENDAR_EVENT_*`` or a §25.6 sync record). Returns the
        RSVPs applied. A buffered row is cleared once applied (or, for
        ``removed``, once its delete ran); one the event still refuses — an
        answer for a date of a series that the rule edit adding it has not
        brought here yet — stays for the next flush, for at most
        ``_REFUSED_KEPT_FOR`` after it arrived, then is dropped. A buffered
        row older than the answer already stored for that person and date
        (say a sync stored a newer one first) is dropped without being
        applied — the writes' own stamp rule (:meth:`upsert_rsvp`,
        :meth:`remove_rsvp`), checked in the same transaction as each write,
        so a live answer landing mid-flush is never overwritten by an older
        buffered one. A series' answer is stored under
        the series' own spelling of the buffered instant.

        Only rows buffered under ``space_id`` are drained (§24.11) — a
        row buffered for another space stays put and ages out through
        :meth:`gc_pending_rsvps`, so the buffer can't be used to write
        into a space the sender was never gated on.
        """
        fetched = await self._db.fetchall(
            "SELECT * FROM pending_federated_rsvps WHERE event_id=? AND space_id=?"
            " ORDER BY received_at",
            (event_id, space_id),
        )
        # Oldest instant first (unstamped first, then by arrival): two
        # buffered answers of one person can resolve to the same occurrence
        # of a one-off event, and the newer must win. Compared as instants
        # (every row holds one UTC instant since 0166; parsing keeps any
        # older spelling in order too).
        rows = sorted(
            fetched,
            key=lambda r: (
                stored_stamp(r["updated_at"]) or _NO_STAMP,
                str(r["received_at"]),
            ),
        )
        if not rows:
            return []
        held = await self.get_event(event_id)
        series = (
            held[1]
            if held is not None and held[0] == space_id and held[1].rrule
            else None
        )
        applied: list[CalendarRSVP] = []
        keep_since = (datetime.now(UTC) - _REFUSED_KEPT_FOR).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        for r in rows:
            status = r["status"]
            buffered_key = r["occurrence_at"]
            # The buffer keys a date as a UTC instant; a series stores it
            # under its own spelling. (A one-off event's key is its start.)
            occurrence_at = (
                series_answer_key(series, buffered_key) if series is not None else None
            ) or buffered_key
            # Both writes take the one stamp rule: a row older than the
            # answer stored (say a sync stored a newer one first) is dropped,
            # not applied.
            if status == "removed":
                await self.remove_rsvp(
                    event_id,
                    r["user_id"],
                    occurrence_at=occurrence_at,
                    space_id=space_id,
                    updated_at=r["updated_at"],
                )
            elif status in RSVPStatus.ALL:
                rsvp = CalendarRSVP(
                    event_id=event_id,
                    user_id=r["user_id"],
                    status=status,
                    updated_at=r["updated_at"],
                    occurrence_at=occurrence_at,
                )
                written = await self.upsert_rsvp(rsvp, space_id=space_id)
                if written is RsvpWrite.STORED:
                    applied.append(rsvp)
                elif (
                    written is RsvpWrite.REFUSED and str(r["received_at"]) >= keep_since
                ):
                    continue  # still refused: waits for the next flush
            # Only the row read above: one a live answer re-buffered under
            # the same key meanwhile (newer) waits for the next flush.
            await self._db.enqueue(
                "DELETE FROM pending_federated_rsvps"
                " WHERE event_id=? AND user_id=? AND occurrence_at=? AND space_id=?"
                " AND status=? AND updated_at=?",
                (
                    event_id,
                    r["user_id"],
                    buffered_key,
                    space_id,
                    r["status"],
                    r["updated_at"],
                ),
            )
        return applied

    async def gc_pending_rsvps(self, *, received_before: datetime) -> int:
        """Drop buffered RSVPs received before ``received_before`` and
        return how many went: the bound for an answer whose event never
        arrives here (or one buffered under another space, which no flush
        drains). Run hourly by
        :class:`~socialhome.services.space_calendar_reminder_scheduler.SpaceCalendarReminderScheduler`.

        ``received_at`` is SQLite ``datetime('now')`` (naive UTC
        ``YYYY-MM-DD HH:MM:SS``), so the cut-off is spelt the same way
        here — an ISO ``T…+00:00`` string would sort every row of the
        cut-off's day before it. A naive ``received_before`` is UTC.
        """
        if received_before.tzinfo is None:
            received_before = received_before.replace(tzinfo=UTC)
        cutoff = received_before.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        return await self._db.enqueue_rowcount(
            "DELETE FROM pending_federated_rsvps WHERE received_at<?",
            (cutoff,),
        )

    # ── Phase D: reminders ─────────────────────────────────────────────

    async def upsert_reminder(self, reminder: EventReminder) -> bool:
        """Store or update one reminder; ``False`` when it is a new offset
        and the person already holds :data:`MAX_REMINDERS_PER_OCCURRENCE`
        on this occurrence (nothing written). A held offset is always
        updated."""
        if reminder.minutes_before < 0:
            raise ValueError("minutes_before must be >= 0")
        minutes = int(reminder.minutes_before)
        key = (reminder.event_id, reminder.user_id, reminder.occurrence_at)
        n = await self._db.enqueue_rowcount(
            """
            INSERT INTO space_calendar_rsvp_reminders(
                event_id, user_id, occurrence_at, minutes_before, fire_at, sent_at
            )
            SELECT ?, ?, ?, ?, ?, ?
             WHERE (SELECT COUNT(*) FROM space_calendar_rsvp_reminders
                     WHERE event_id=? AND user_id=? AND occurrence_at=?) < ?
                OR EXISTS (SELECT 1 FROM space_calendar_rsvp_reminders
                            WHERE event_id=? AND user_id=? AND occurrence_at=?
                              AND minutes_before=?)
            ON CONFLICT(event_id, user_id, occurrence_at, minutes_before) DO UPDATE SET
                fire_at=excluded.fire_at,
                sent_at=excluded.sent_at
            """,
            (
                *key,
                minutes,
                reminder.fire_at,
                reminder.sent_at,
                *key,
                MAX_REMINDERS_PER_OCCURRENCE,
                *key,
                minutes,
            ),
        )
        return n > 0

    async def remove_reminder(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        minutes_before: int,
    ) -> None:
        await self._db.enqueue(
            """
            DELETE FROM space_calendar_rsvp_reminders
             WHERE event_id=? AND user_id=? AND occurrence_at=? AND minutes_before=?
            """,
            (event_id, user_id, occurrence_at, int(minutes_before)),
        )

    async def list_reminders(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str | None = None,
    ) -> list[EventReminder]:
        if occurrence_at is None:
            rows = await self._db.fetchall(
                "SELECT * FROM space_calendar_rsvp_reminders "
                "WHERE event_id=? AND user_id=? "
                "ORDER BY occurrence_at, minutes_before",
                (event_id, user_id),
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM space_calendar_rsvp_reminders "
                "WHERE event_id=? AND user_id=? AND occurrence_at=? "
                "ORDER BY minutes_before",
                (event_id, user_id, occurrence_at),
            )
        return [
            EventReminder(
                event_id=r["event_id"],
                user_id=r["user_id"],
                occurrence_at=r["occurrence_at"],
                minutes_before=int(r["minutes_before"]),
                fire_at=r["fire_at"],
                sent_at=r["sent_at"],
            )
            for r in rows
        ]

    async def list_due_reminders(
        self,
        *,
        now_iso: str,
        limit: int = 100,
    ) -> list[EventReminder]:
        """Reminders whose ``fire_at <= now`` and not yet sent.

        Used by :class:`CalendarReminderScheduler` to drain a small
        batch each tick (default 30 s).
        """
        rows = await self._db.fetchall(
            """
            SELECT * FROM space_calendar_rsvp_reminders
             WHERE sent_at IS NULL AND fire_at <= ?
             ORDER BY fire_at ASC
             LIMIT ?
            """,
            (now_iso, int(limit)),
        )
        return [
            EventReminder(
                event_id=r["event_id"],
                user_id=r["user_id"],
                occurrence_at=r["occurrence_at"],
                minutes_before=int(r["minutes_before"]),
                fire_at=r["fire_at"],
                sent_at=r["sent_at"],
            )
            for r in rows
        ]

    async def mark_reminder_sent(
        self,
        *,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        minutes_before: int,
        sent_at: str,
    ) -> None:
        await self._db.enqueue(
            """
            UPDATE space_calendar_rsvp_reminders
               SET sent_at=?
             WHERE event_id=? AND user_id=? AND occurrence_at=? AND minutes_before=?
            """,
            (sent_at, event_id, user_id, occurrence_at, int(minutes_before)),
        )

    # ── Phase F: iCal feed tokens ─────────────────────────────────────

    async def upsert_feed_token(
        self,
        *,
        user_id: str,
        space_id: str,
        token: str,
    ) -> None:
        """Persist a feed token. Idempotent: a regenerate replaces the
        previous (user, space) row, also clearing any prior revoke.

        The raw token is SHA-256 hashed before storage — server-side dumps
        of ``space_calendar_feed_tokens`` no longer disclose live feed
        URLs. The raw token is still returned to the user at generation
        time (only the persisted form changes)."""
        await self._db.enqueue(
            """
            INSERT INTO space_calendar_feed_tokens(user_id, space_id, token_hash)
            VALUES(?, ?, ?)
            ON CONFLICT(user_id, space_id) DO UPDATE SET
                token_hash=excluded.token_hash,
                created_at=datetime('now'),
                revoked_at=NULL
            """,
            (user_id, space_id, sha256_token_hash(token)),
        )

    async def get_feed_token(
        self,
        *,
        user_id: str,
        space_id: str,
    ) -> str | None:
        """Return the *hashed* feed token, or ``None`` if absent / revoked.

        Note: the raw token is no longer recoverable from storage. This
        accessor exists for tests and existence checks only — to mint a
        fresh raw token, call :meth:`upsert_feed_token` again."""
        row = await self._db.fetchone(
            "SELECT token_hash FROM space_calendar_feed_tokens "
            "WHERE user_id=? AND space_id=? AND revoked_at IS NULL",
            (user_id, space_id),
        )
        d = row_to_dict(row)
        return d["token_hash"] if d else None

    async def get_user_for_feed_token(
        self,
        token: str,
    ) -> tuple[str, str] | None:
        """Resolve a *raw* feed token to ``(user_id, space_id)``, or
        ``None`` if the token is unknown or revoked. The lookup hashes
        the token first because storage holds only the hash."""
        # Only an active person's link: a feed ends with its owner's
        # deprovision, as their sign-in does.
        row = await self._db.fetchone(
            "SELECT t.user_id, t.space_id FROM space_calendar_feed_tokens t"
            " JOIN users u ON u.user_id = t.user_id"
            f" WHERE t.token_hash=? AND t.revoked_at IS NULL AND {active_user_sql('u')}",
            (sha256_token_hash(token),),
        )
        d = row_to_dict(row)
        if d is None:
            return None
        return d["user_id"], d["space_id"]

    async def revoke_feed_token(
        self,
        *,
        user_id: str,
        space_id: str,
    ) -> None:
        await self._db.enqueue(
            "UPDATE space_calendar_feed_tokens "
            "SET revoked_at=datetime('now') "
            "WHERE user_id=? AND space_id=? AND revoked_at IS NULL",
            (user_id, space_id),
        )


# ─── Row → domain ─────────────────────────────────────────────────────────


def _row_to_calendar(row: dict | None) -> Calendar | None:
    if row is None:
        return None
    return Calendar(
        id=row["id"],
        name=row["name"],
        color=row.get("color", "#4A90E2"),
        owner_username=row["owner_username"],
        calendar_type=row.get("calendar_type", "personal"),
    )


def _row_to_event(row: dict | None) -> CalendarEvent | None:
    if row is None:
        return None
    return CalendarEvent(
        id=row["id"],
        calendar_id=row["calendar_id"],
        summary=row["summary"],
        start=_parse(row["start_dt"]) or datetime.now(UTC),
        end=_parse(row["end_dt"]) or datetime.now(UTC),
        created_by=row["created_by"],
        description=row.get("description"),
        all_day=bool_col(row.get("all_day", 0)),
        attendees=tuple(load_json(row.get("attendees_json"), [])),
        mirrored_from=row.get("mirrored_from"),
        rrule=row.get("rrule"),
        rsvp_enabled=bool_col(row.get("rsvp_enabled", 0)),
        cover_url=row.get("cover_url"),
        location=row.get("location"),
        origin=row.get("origin") or "local",
        remote_event_id=row.get("remote_event_id"),
        remote_instance_id=row.get("remote_instance_id"),
        tz=row.get("tz") or "UTC",
        client_event_uuid=row.get("client_event_uuid"),
    )


def _row_to_space_event(row: dict) -> CalendarEvent:
    # Space events have no calendar_id column — use space_id as the
    # effective container so the domain object is still populated.
    cap = row.get("capacity")
    return CalendarEvent(
        id=row["id"],
        calendar_id=row["space_id"],
        summary=row["summary"],
        start=_parse(row["start_dt"]) or datetime.now(UTC),
        end=_parse(row["end_dt"]) or datetime.now(UTC),
        created_by=row["created_by"],
        description=row.get("description"),
        all_day=bool_col(row.get("all_day", 0)),
        attendees=tuple(load_json(row.get("attendees_json"), [])),
        rrule=row.get("rrule"),
        capacity=int(cap) if cap is not None else None,
        cover_url=row.get("cover_url"),
        location=row.get("location"),
        tz=row.get("tz") or "UTC",
        announce_in_feed=bool_col(row.get("announce_in_feed", 0)),
    )
