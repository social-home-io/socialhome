"""Tiny subset of RFC 5545 RRULE expansion (§17.2).

Supports the four frequencies that account for ~95% of calendar
recurrences in practice:

* ``FREQ=DAILY;INTERVAL=N``
* ``FREQ=WEEKLY[;INTERVAL=N][;BYDAY=MO,TU,…]``
* ``FREQ=MONTHLY[;INTERVAL=N]``  (same day-of-month as the seed)
* ``FREQ=YEARLY[;INTERVAL=N]``   (same month+day as the seed)

Terminators: ``COUNT=N`` (inclusive of the seed) or ``UNTIL=YYYYMMDDTHHMMSSZ``.
Unrecognised rules emit a single seed occurrence so the event is never
lost — callers treat a non-recurring event the same way.

Keeping the parser deliberately tiny avoids the ~200 kB ``python-dateutil``
dependency and mirrors the ICS-import spirit (accept, then round-trip).

DST correctness
---------------

When :func:`expand_rrule` is called with a ``tz`` IANA name, the seed,
window, and ``UNTIL`` are all converted into the event's local wall
clock for the duration of the expansion. ``timedelta`` arithmetic then
preserves the *wall clock* (e.g. "every Tuesday 19:00 Berlin" stays at
19:00 Berlin even after the spring-forward DST shift). Each emitted
occurrence is re-localised back to UTC before return, matching the
"DB stores UTC" rule in CLAUDE.md. Without ``tz`` the expander
operates on whatever shape the inputs already carry (tz-aware UTC or
naive); this is the legacy behaviour kept for ICS round-trip code.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ..domain.errors import CalendarRuleInvalidError

_WEEKDAYS = {
    "MO": 0,
    "TU": 1,
    "WE": 2,
    "TH": 3,
    "FR": 4,
    "SA": 5,
    "SU": 6,
}


def _parse_until(value: str) -> datetime | None:
    """Accepts ``YYYYMMDDTHHMMSSZ``, ``YYYYMMDD``, or ISO-8601."""
    v = value.strip()
    if not v:
        return None
    # Compact RFC 5545 form: ``20260515T080000Z``
    if "T" in v and v.endswith("Z") and "-" not in v:
        try:
            return datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=UTC,
            )
        except ValueError:
            return None
    if len(v) == 8 and v.isdigit():
        try:
            return datetime.strptime(v, "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def parse_rrule(rrule: str) -> dict:
    """Return a dict of ``{FREQ, INTERVAL, BYDAY, COUNT, UNTIL}``.

    All keys are present so callers don't have to ``.get(...)`` defaults.
    Unknown tokens are silently dropped; a malformed string yields
    ``{"FREQ": None}`` and the expander degenerates to "seed only".
    """
    out: dict = {
        "FREQ": None,
        "INTERVAL": 1,
        "BYDAY": [],
        "COUNT": None,
        "UNTIL": None,
    }
    if not rrule:
        return out
    for chunk in rrule.split(";"):
        if "=" not in chunk:
            continue
        k, _, v = chunk.partition("=")
        k = k.strip().upper()
        v = v.strip()
        if k == "FREQ":
            out["FREQ"] = (
                v.upper()
                if v.upper()
                in (
                    "DAILY",
                    "WEEKLY",
                    "MONTHLY",
                    "YEARLY",
                )
                else None
            )
        elif k == "INTERVAL":
            try:
                out["INTERVAL"] = max(1, int(v))
            except ValueError:
                pass
        elif k == "BYDAY":
            days = []
            for d in v.split(","):
                d = d.strip().upper()
                # Each weekday once: a repeated day adds nothing but work
                # (a 512-character rule could list one day ~100 times).
                if d in _WEEKDAYS and d not in days:
                    days.append(d)
            out["BYDAY"] = days
        elif k == "COUNT":
            try:
                out["COUNT"] = max(0, int(v))
            except ValueError:
                pass
        elif k == "UNTIL":
            parsed = _parse_until(v)
            if parsed is not None:
                out["UNTIL"] = parsed
    return out


#: The longest recurrence rule a space calendar event takes. A real rule
#: (``FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE,FR;UNTIL=20271231T235959Z``) is
#: well under 100 characters.
MAX_RRULE_CHARS: int = 512

_RRULE_TEXT = re.compile(r"[A-Za-z0-9=;,+\-]+")


def is_rrule_text(rule: str) -> bool:
    """Whether *rule* holds only what an RFC 5545 RECUR value can (§3.3.10:
    ``NAME=VALUE`` parts joined by ``;``, list items by ``,``; values are
    letters, digits and a ``+`` / ``-`` sign) — never a line break or a
    ``:`` that would start another iCalendar property."""
    return _RRULE_TEXT.fullmatch(rule) is not None


def clean_rrule(value: object, *, strict: bool = True) -> str | None:
    """A recurrence rule as a space calendar event stores it: ``None`` /
    blank → no rule; else at most :data:`MAX_RRULE_CHARS` characters of
    RECUR text (:func:`is_rrule_text`) whose ``FREQ`` this parser knows
    (:func:`parse_rrule`). Anything else raises
    :class:`~socialhome.domain.errors.CalendarRuleInvalidError` (a
    ``ValueError``; 422 where a person saves).

    Not *strict* (where a household receives): a rule saved before these
    checks whose ``FREQ`` this parser does not know is kept as it is (it
    expands to its first occurrence, as it always did); a non-string is
    no rule. The length cap and the RECUR text hold either way — the
    event is then not stored."""
    if value is None:
        return None
    rule = value.strip() if isinstance(value, str) else None
    if rule is None:
        if not strict:
            return None
        raise CalendarRuleInvalidError(MAX_RRULE_CHARS)
    if not rule:
        return None
    if len(rule) > MAX_RRULE_CHARS or not is_rrule_text(rule):
        raise CalendarRuleInvalidError(MAX_RRULE_CHARS)
    if strict and parse_rrule(rule)["FREQ"] is None:
        raise CalendarRuleInvalidError(MAX_RRULE_CHARS)
    return rule


def expand_rrule(
    seed_start: datetime,
    seed_end: datetime,
    rrule: str | None,
    *,
    window_start: datetime,
    window_end: datetime,
    tz: str | None = None,
    safety_cap: int = 1000,
) -> list[tuple[datetime, datetime]]:
    """Expand a recurring event into a list of ``(start, end)`` pairs
    that intersect ``[window_start, window_end)``.

    Seeds are always considered (even when not in window) so a one-off
    event is returned verbatim. ``safety_cap`` prevents runaway loops
    on pathological rules.

    ``tz`` (optional) is an IANA timezone name such as
    ``"Europe/Berlin"``. When set, expansion happens in the event's
    *wall clock* (so "weekly 19:00 Berlin" survives DST) and each
    emitted ``(start, end)`` pair is returned as tz-aware UTC. Seed
    and window must be tz-aware (typically UTC) so the conversion is
    well-defined; legacy callers that pass naive datetimes leave
    ``tz=None`` and get the historical pre-DST-fix behaviour.
    """
    zone: ZoneInfo | None = None
    if tz is not None:
        zone = ZoneInfo(tz)
        # Move everything into the event's wall-clock zone, then strip
        # tzinfo so timedelta arithmetic preserves the wall clock instead
        # of the underlying UTC instant. Re-localised at emit time below.
        seed_start = seed_start.astimezone(zone).replace(tzinfo=None)
        seed_end = seed_end.astimezone(zone).replace(tzinfo=None)
        window_start = window_start.astimezone(zone).replace(tzinfo=None)
        window_end = window_end.astimezone(zone).replace(tzinfo=None)
    duration = seed_end - seed_start
    rule = parse_rrule(rrule or "")
    if zone is not None and rule["UNTIL"] is not None:
        rule["UNTIL"] = rule["UNTIL"].astimezone(zone).replace(tzinfo=None)
    freq = rule["FREQ"]
    interval = rule["INTERVAL"]
    count = rule["COUNT"]
    until = rule["UNTIL"]
    byday = rule["BYDAY"]

    def _localise_out(s: datetime, e: datetime) -> tuple[datetime, datetime]:
        """Re-attach the event's tz and convert to UTC for the output."""
        if zone is None:
            return s, e
        return (
            s.replace(tzinfo=zone).astimezone(UTC),
            e.replace(tzinfo=zone).astimezone(UTC),
        )

    if freq is None:
        # No recurrence — single occurrence.
        if seed_start < window_end and seed_end > window_start:
            return [_localise_out(seed_start, seed_end)]
        return []

    occurrences: list[tuple[datetime, datetime]] = []
    emitted = 0

    def _push(s: datetime) -> bool:
        nonlocal emitted
        e = s + duration
        if s >= window_end:
            return False
        if e > window_start:
            occurrences.append(_localise_out(s, e))
        emitted += 1
        return True

    def _terminator_hit(s: datetime) -> bool:
        if count is not None and emitted >= count:
            return True
        return bool(until is not None and s > until)

    if freq == "DAILY":
        step = timedelta(days=interval)
        cur = seed_start
        for _ in range(safety_cap):
            if _terminator_hit(cur):
                break
            if not _push(cur):
                break
            cur = cur + step
    elif freq == "WEEKLY":
        step = timedelta(weeks=interval)
        if not byday:
            byday_idx = [seed_start.weekday()]
        else:
            byday_idx = [_WEEKDAYS[d] for d in byday]
        # Advance week-by-week, emitting each matching day-of-week.
        week_start = seed_start - timedelta(days=seed_start.weekday())
        for _ in range(safety_cap):
            for dow in sorted(byday_idx):
                candidate = week_start + timedelta(days=dow)
                # Align time-of-day with the seed.
                candidate = candidate.replace(
                    hour=seed_start.hour,
                    minute=seed_start.minute,
                    second=seed_start.second,
                    microsecond=seed_start.microsecond,
                )
                if candidate < seed_start:
                    continue
                if _terminator_hit(candidate):
                    return occurrences
                if not _push(candidate):
                    return occurrences
            week_start += step
    elif freq == "MONTHLY":
        cur = seed_start
        month_step = interval
        for _ in range(safety_cap):
            if _terminator_hit(cur):
                break
            if not _push(cur):
                break
            m = cur.month - 1 + month_step
            y = cur.year + m // 12
            new_month = m % 12 + 1
            # Guard end-of-month edge cases (e.g. Jan 31 → Feb has no 31).
            try:
                cur = cur.replace(year=y, month=new_month)
            except ValueError:
                # Skip months that don't contain the seed day.
                # Find the nearest valid day <= seed day.
                for fallback in range(cur.day - 1, 27, -1):
                    try:
                        cur = cur.replace(
                            year=y,
                            month=new_month,
                            day=fallback,
                        )
                        break
                    except ValueError:
                        continue
                else:
                    break
    elif freq == "YEARLY":
        cur = seed_start
        year_step = interval
        for _ in range(safety_cap):
            if _terminator_hit(cur):
                break
            if not _push(cur):
                break
            try:
                cur = cur.replace(year=cur.year + year_step)
            except ValueError:  # Feb 29 on a non-leap year
                cur = cur.replace(year=cur.year + year_step, day=28)

    return occurrences
