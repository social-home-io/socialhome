"""Tests for socialhome.domain.calendar — Calendar, CalendarEvent, and related types."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from socialhome.domain.calendar import (
    LOCATION_MAX_CHARS,
    MAX_EVENT_ATTENDEES,
    Calendar,
    CalendarEvent,
    CalendarEventCopy,
    CalendarEventCreate,
    CalendarEventUpdate,
    CalendarRSVP,
    DaySpan,
    RSVPStatus,
    all_day_covers,
    answer_stamp,
    answer_stamp_after,
    answer_stamp_settling,
    answer_supersedes,
    calendar_event_to_wire_dict,
    calendar_record,
    clean_attendees,
    clean_location,
    is_occurrence_id,
    material_changes,
    series_answer_key,
)
from socialhome.domain.errors import CalendarAttendeesInvalidError


def test_calendar_construction():
    """Calendar can be constructed with all required fields."""
    cal = Calendar(
        id="cal-1",
        name="My Calendar",
        color="#4a90e2",
        owner_username="alice",
    )
    assert cal.id == "cal-1"
    assert cal.name == "My Calendar"
    assert cal.color == "#4a90e2"
    assert cal.owner_username == "alice"
    assert cal.calendar_type == "personal"


def test_calendar_space_type():
    """Calendar calendar_type can be set to 'space'."""
    cal = Calendar(
        id="cal-2",
        name="Space Calendar",
        color="#ff0000",
        owner_username="space-owner",
        calendar_type="space",
    )
    assert cal.calendar_type == "space"


def test_calendar_is_frozen():
    """Calendar is immutable (frozen=True)."""
    cal = Calendar(id="c", name="n", color="#fff", owner_username="u")
    with pytest.raises((AttributeError, TypeError)):
        cal.name = "changed"  # type: ignore[misc]


def test_calendar_event_construction():
    """CalendarEvent can be constructed with required fields and defaults."""
    now = datetime.now(UTC)
    evt = CalendarEvent(
        id="evt-1",
        calendar_id="cal-1",
        summary="Meeting",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    assert evt.id == "evt-1"
    assert evt.summary == "Meeting"
    assert evt.description is None
    assert evt.all_day is False
    assert evt.attendees == ()
    assert evt.mirrored_from is None


def test_calendar_event_with_optional_fields():
    """CalendarEvent accepts optional fields like description, attendees, mirrored_from."""
    now = datetime.now(UTC)
    evt = CalendarEvent(
        id="evt-2",
        calendar_id="cal-1",
        summary="All-Day",
        start=now,
        end=now,
        created_by="uid-bob",
        description="desc",
        all_day=True,
        attendees=("uid-a", "uid-b"),
        mirrored_from="evt-orig",
    )
    assert evt.all_day is True
    assert evt.attendees == ("uid-a", "uid-b")
    assert evt.mirrored_from == "evt-orig"


def test_calendar_event_create_defaults():
    """CalendarEventCreate has sensible defaults for optional fields."""
    now = datetime.now(UTC)
    create = CalendarEventCreate(summary="New", start=now, end=now)
    assert create.all_day is False
    assert create.description is None
    assert create.attendees == ()


def test_calendar_event_update_all_none():
    """CalendarEventUpdate with no arguments leaves all fields as None."""
    update = CalendarEventUpdate()
    assert update.summary is None
    assert update.description is None
    assert update.start is None
    assert update.end is None
    assert update.all_day is None
    assert update.attendees is None


def test_calendar_event_update_partial():
    """CalendarEventUpdate carries only the fields provided."""
    now = datetime.now(UTC)
    update = CalendarEventUpdate(summary="Updated", start=now)
    assert update.summary == "Updated"
    assert update.start == now
    assert update.end is None


def test_rsvp_status_constants():
    """RSVPStatus exposes the user-settable trio + the host-driven
    REQUESTED / WAITLIST states (Phase C). USER_SETTABLE is the subset
    a member can choose directly; ALL includes everything the schema
    accepts.
    """
    assert RSVPStatus.GOING == "going"
    assert RSVPStatus.MAYBE == "maybe"
    assert RSVPStatus.DECLINED == "declined"
    assert RSVPStatus.REQUESTED == "requested"
    assert RSVPStatus.WAITLIST == "waitlist"
    assert RSVPStatus.USER_SETTABLE == frozenset({"going", "maybe", "declined"})
    assert RSVPStatus.ALL == frozenset(
        {"going", "maybe", "declined", "requested", "waitlist"}
    )


def test_calendar_rsvp_construction():
    """CalendarRSVP can be constructed and fields are accessible."""
    rsvp = CalendarRSVP(
        event_id="evt-1",
        user_id="uid-alice",
        status=RSVPStatus.GOING,
        updated_at="2025-01-01T00:00:00",
    )
    assert rsvp.event_id == "evt-1"
    assert rsvp.status == "going"


def test_calendar_event_copy_construction():
    """CalendarEventCopy carries the sibling row identity triple."""
    copy = CalendarEventCopy(
        event_id="evt-1",
        calendar_id="cal-1",
        owner_username="alice",
    )
    assert copy.event_id == "evt-1"
    assert copy.calendar_id == "cal-1"
    assert copy.owner_username == "alice"


def test_calendar_event_copy_is_frozen():
    """CalendarEventCopy is immutable like every other domain type."""
    copy = CalendarEventCopy(
        event_id="evt-1",
        calendar_id="cal-1",
        owner_username="alice",
    )
    with pytest.raises((AttributeError, TypeError)):
        copy.event_id = "evt-2"  # type: ignore[misc]


# ─── all_day_covers ──────────────────────────────────────────────────────


def _all_day(start: str, end: str, tz: str = "UTC") -> CalendarEvent:
    return CalendarEvent(
        id="e",
        calendar_id="c",
        summary="x",
        start=datetime.fromisoformat(start),
        end=datetime.fromisoformat(end),
        created_by="u",
        all_day=True,
        tz=tz,
    )


def test_all_day_yesterday_ics_event_is_not_today_in_berlin():
    # ICS all-day for 29 Sep: 00:00Z … 00:00Z next day (exclusive end).
    ev = _all_day("2026-09-29T00:00:00+00:00", "2026-09-30T00:00:00+00:00")
    assert all_day_covers(ev, date(2026, 9, 30), "Europe/Berlin") is False
    assert all_day_covers(ev, date(2026, 9, 29), "Europe/Berlin") is True


def test_all_day_tomorrow_is_not_today_west_of_utc():
    ev = _all_day("2026-10-01T00:00:00+00:00", "2026-10-02T00:00:00+00:00")
    assert all_day_covers(ev, date(2026, 9, 30), "America/Bogota") is False
    assert all_day_covers(ev, date(2026, 10, 1), "America/Bogota") is True


def test_all_day_multi_day_covers_every_day_in_its_own_zone():
    # SPA shape: 00:00 … 23:59 Berlin, 28 Sep – 2 Oct.
    ev = _all_day(
        "2026-09-27T22:00:00+00:00", "2026-10-02T21:59:00+00:00", "Europe/Berlin"
    )
    assert [all_day_covers(ev, date(2026, 9, d), "UTC") for d in (27, 28, 30)] == [
        False,
        True,
        True,
    ]
    assert all_day_covers(ev, date(2026, 10, 2), "UTC") is True
    assert all_day_covers(ev, date(2026, 10, 3), "UTC") is False


def test_all_day_without_a_zone_uses_the_fallback():
    ev = _all_day("2026-09-29T22:00:00+00:00", "2026-09-30T21:59:00+00:00", tz="")
    assert all_day_covers(ev, date(2026, 9, 30), "Europe/Berlin") is True
    assert all_day_covers(ev, date(2026, 9, 29), "Europe/Berlin") is False
    assert all_day_covers(ev, date(2026, 9, 29), "UTC") is True


def test_all_day_degenerate_end_is_the_start_day():
    ev = _all_day("2026-09-30T00:00:00+00:00", "2026-09-30T00:00:00+00:00")
    assert all_day_covers(ev, date(2026, 9, 30), "UTC") is True


def test_is_occurrence_id_matches_only_the_expanded_shape():
    start = "2026-10-14T09:20:24+00:00"
    assert is_occurrence_id(f"abc@{start}", start)
    assert not is_occurrence_id("meeting@calendar.example.org", start)
    assert not is_occurrence_id(f"abc@{start}", "2026-10-15T09:20:24+00:00")
    assert not is_occurrence_id(f"@{start}", start)
    assert not is_occurrence_id("abc@", "")


def test_day_span_counts_and_covers_whole_days():
    span = DaySpan(date(2026, 10, 26), date(2026, 10, 31))
    assert span.day_count == 6
    assert span.covers(date(2026, 10, 26)) and span.covers(date(2026, 10, 31))
    assert not span.covers(date(2026, 11, 1))
    assert DaySpan(date(2026, 10, 26), date(2026, 10, 26)).day_count == 1


def _ev(**kw) -> CalendarEvent:
    base = {
        "id": "e",
        "calendar_id": "sp",
        "summary": "Flea market",
        "start": datetime(2026, 5, 1, 10, tzinfo=UTC),
        "end": datetime(2026, 5, 1, 11, tzinfo=UTC),
        "created_by": "u",
        "capacity": 10,
    }
    return CalendarEvent(**{**base, **kw})


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ({}, ()),
        ({"description": "bring cash", "location": "Hall"}, ()),
        ({"capacity": 20}, ()),
        ({"capacity": None}, ()),
        ({"capacity": 5}, ("capacity_down",)),
        ({"summary": "Bake sale"}, ("summary",)),
        (
            {
                "start": datetime(2026, 5, 2, 10, tzinfo=UTC),
                "end": datetime(2026, 5, 2, 11, tzinfo=UTC),
            },
            ("start", "end"),
        ),
    ],
)
def test_material_changes_are_what_people_coming_must_hear(after, expected):
    assert material_changes(_ev(), _ev(**after)) == expected


def test_still_coming_is_every_answer_but_declined():
    assert RSVPStatus.STILL_COMING == RSVPStatus.ALL - {RSVPStatus.DECLINED}


def test_clean_attendees_keeps_each_id_once_in_order():
    assert clean_attendees(["b", " a ", "b"]) == ("b", "a")
    assert clean_attendees(None) == ()
    assert clean_attendees(()) == ()


@pytest.mark.parametrize(
    "bad",
    ["u-1", b"u-1", {"u": 1}, [""], ["  "], [7], [None]],
)
def test_clean_attendees_refuses_where_a_person_saves(bad):
    with pytest.raises(ValueError):
        clean_attendees(bad)


def test_clean_attendees_cap():
    ids = [str(n) for n in range(MAX_EVENT_ATTENDEES)]
    assert len(clean_attendees(ids)) == MAX_EVENT_ATTENDEES
    with pytest.raises(CalendarAttendeesInvalidError):
        clean_attendees([*ids, "one more"])
    # Where a household receives: cut, not refused.
    assert len(clean_attendees([*ids, "x"], strict=False)) == MAX_EVENT_ATTENDEES


def test_clean_attendees_on_receive_drops_bad_entries():
    assert clean_attendees(["", "u", 7, "u", "  "], strict=False) == ("u",)
    assert clean_attendees("u-1", strict=False) == ()


def test_clean_location():
    assert clean_location("  Hall  ") == "Hall"
    assert clean_location("   ") is None
    assert clean_location(None) is None
    assert clean_location(5) is None
    assert clean_location("x" * (LOCATION_MAX_CHARS + 9)) == "x" * LOCATION_MAX_CHARS


def test_calendar_record_is_every_field_as_it_travels():
    event = CalendarEvent(
        id="e",
        calendar_id="s",
        summary="S",
        start=datetime(2027, 4, 1, 10, tzinfo=UTC),
        end=datetime(2027, 4, 1, 11, tzinfo=UTC),
        created_by="u",
        attendees=("a", "b"),
        rrule="FREQ=DAILY",
        location="L",
    )
    record = calendar_record(event)
    assert record["start"] == "2027-04-01T10:00:00+00:00"
    assert record["attendees"] == ["a", "b"]
    assert {"rrule", "location", "cover_url", "tz", "capacity"} <= set(record)


def test_calendar_event_to_wire_dict_is_the_whole_event():
    """The one ``SPACE_CALENDAR_EVENT_CREATED`` / ``_UPDATED`` shape — the
    live fan-out and a ``SPACE_SYNC_RESUME`` replay. A receiver defaults an
    absent ``announce_in_feed`` to True and an absent ``tz`` to UTC, so
    every field goes out, set or not."""
    event = CalendarEvent(
        id="ev-1",
        calendar_id="sp-1",
        summary="Dinner",
        start=datetime(2026, 4, 1, 18, tzinfo=UTC),
        end=datetime(2026, 4, 1, 20, tzinfo=UTC),
        created_by="alice",
        attendees=("bob",),
        tz="Europe/Berlin",
    )
    assert calendar_event_to_wire_dict(event, "sp-1") == {
        "space_id": "sp-1",
        "event_id": "ev-1",
        "calendar_id": "sp-1",
        "summary": "Dinner",
        "description": None,
        "start": "2026-04-01T18:00:00+00:00",
        "end": "2026-04-01T20:00:00+00:00",
        "all_day": False,
        "attendees": ["bob"],
        "created_by": "alice",
        "rrule": None,
        "cover_url": None,
        "location": None,
        "tz": "Europe/Berlin",
        "announce_in_feed": False,
        "capacity": None,
    }


# ── series_answer_key: an answer to a series names one of its dates ──────


def _series(rrule: str, *, tz: str = "Europe/Berlin") -> CalendarEvent:
    start = datetime(2099, 6, 10, 16, 0, tzinfo=UTC)  # a Wednesday, 18:00 Berlin
    return CalendarEvent(
        id="ev-s",
        calendar_id="cal",
        summary="Choir",
        start=start,
        end=start + timedelta(hours=2),
        created_by="u-a",
        rrule=rrule,
        tz=tz,
    )


def test_a_series_date_is_keyed_as_the_range_read_spells_it():
    ev = _series("FREQ=WEEKLY")
    week3 = ev.start + timedelta(weeks=3)
    assert series_answer_key(ev, week3.isoformat()) == week3.isoformat()
    # The same instant in another offset is the same date, one key.
    other = week3.astimezone(timezone(timedelta(hours=-7))).isoformat()
    assert series_answer_key(ev, other) == week3.isoformat()


def test_the_series_start_is_always_one_of_its_dates():
    """RFC 5545: DTSTART is the first instance — here a Wednesday start
    on a Monday rule, which the expansion itself never emits. A personal
    invite's one answer for the whole series is keyed there."""
    ev = _series("FREQ=WEEKLY;BYDAY=MO")
    assert series_answer_key(ev, ev.start.isoformat()) == ev.start.isoformat()


def test_a_date_the_series_does_not_have_is_no_key():
    ev = _series("FREQ=WEEKLY;COUNT=3")
    for occ in (
        ev.start + timedelta(days=1),  # off the rule
        ev.start + timedelta(weeks=1, minutes=1),  # off the time
        ev.start - timedelta(weeks=1),  # before the series
        ev.start + timedelta(weeks=3),  # after its COUNT
    ):
        assert series_answer_key(ev, occ.isoformat()) is None


def test_a_dst_shift_keeps_the_wall_clock_date():
    """Weekly 18:00 Berlin: after the October change the date is 17:00Z."""
    ev = _series("FREQ=WEEKLY")
    winter = datetime(2099, 11, 4, 17, 0, tzinfo=UTC)
    assert series_answer_key(ev, winter.isoformat()) == winter.isoformat()
    assert series_answer_key(ev, winter.replace(hour=16).isoformat()) is None


@pytest.mark.parametrize(
    "bad", ["", "soon", "2099-06-17", "2099-06-17T16:00:00", "x" * 5000]
)
def test_what_is_no_instant_is_no_key(bad):
    """A date without a time, a time without an offset, or no date at all
    names no instant of the series."""
    assert series_answer_key(_series("FREQ=DAILY"), bad) is None


@pytest.mark.parametrize(
    ("rrule", "occ"),
    [
        ("FREQ=WEEKLY", "9999-12-31T23:59:59+00:00"),
        ("FREQ=WEEKLY", "0001-01-01T00:00:00+00:00"),
        ("FREQ=WEEKLY", "9999-12-31T23:59:59-14:00"),
        ("FREQ=YEARLY;INTERVAL=10000", "2100-06-10T16:00:00+00:00"),
        ("FREQ=DAILY;INTERVAL=9999999", "2100-06-10T16:00:00+00:00"),
        ("FREQ=DAILY;INTERVAL=99999999999", "2100-06-10T16:00:00+00:00"),
    ],
)
def test_a_peers_rule_or_date_never_raises(rrule, occ):
    """Answers and rules come from other households: a date or a rule at
    the edge of the calendar is no date of the series, never an error that
    stops a sync stream or a flush."""
    assert series_answer_key(_series(rrule), occ) is None


def test_an_unknown_zone_is_no_date():
    assert (
        series_answer_key(
            _series("FREQ=DAILY", tz="Mars/Olympus"), "2099-06-11T16:00:00+00:00"
        )
        is None
    )


def test_two_spellings_of_one_start_each_keep_their_own_key():
    """The cache must not hand one event's spelling of its start to another
    event whose start is the same instant spelt in another offset (round-2
    review: a twin event in any space could make the first date refused)."""
    utc = _series("FREQ=WEEKLY")
    plus2 = CalendarEvent(
        id="ev-twin",
        calendar_id="cal",
        summary="Twin",
        start=utc.start.astimezone(timezone(timedelta(hours=2))),
        end=utc.end.astimezone(timezone(timedelta(hours=2))),
        created_by="u-b",
        rrule="FREQ=WEEKLY",
        tz=utc.tz,
    )
    assert series_answer_key(plus2, utc.start.isoformat()) == plus2.start.isoformat()
    assert series_answer_key(utc, utc.start.isoformat()) == utc.start.isoformat()


# ─── The one last-writer-wins rule for answers ────────────────────────────

_NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("incoming", "held", "applies"),
    [
        # Compared as instants: naive is UTC, offsets are honoured.
        ("2026-12-02T11:00:00+00:00", "2026-12-02T10:00:00+00:00", True),
        ("2026-12-02T10:00:00+00:00", "2026-12-02T11:00:00+00:00", False),
        ("2026-12-02T12:30:00+02:00", "2026-12-02 11:00:00", False),
        ("2026-12-02 11:00:01", "2026-12-02T12:00:00+01:00", True),
        # Equal stamps apply (arrival order).
        ("2026-12-02T10:00:00+00:00", "2026-12-02T10:00:00Z", True),
        # A held answer without a usable stamp always yields...
        ("2026-12-02T10:00:00+00:00", "", True),
        ("2026-12-02T10:00:00+00:00", "not a time", True),
        ("2026-12-02T10:00:00+00:00", "2026-12-02T12:05:01+00:00", True),
        # ...and an incoming one without one yields to a stamped held one,
        # a stamp past the ±300 s clock-skew limit included.
        ("", "2026-12-02T10:00:00+00:00", False),
        (None, "2026-12-02T10:00:00+00:00", False),
        ("2026-12-02T12:05:01+00:00", "2026-12-02T10:00:00+00:00", False),
        ("2026-12-02T12:04:59+00:00", "2026-12-02T10:00:00+00:00", True),
        # Neither stamped: the incoming one applies.
        ("", None, True),
    ],
)
def test_answer_supersedes(incoming, held, applies):
    assert answer_supersedes(incoming, held, now=_NOW) is applies


@pytest.mark.parametrize(
    ("held", "stamp"),
    [
        (None, "2026-12-02T12:00:00+00:00"),
        ("2026-12-02T11:00:00+00:00", "2026-12-02T12:00:00+00:00"),
        # A held stamp at or ahead of this clock (another household's, within
        # the skew limit): the new answer is stamped strictly after it, so
        # every household takes it over the old one whatever the arrival
        # order (an equal stamp would apply in arrival order).
        ("2026-12-02T12:03:00+00:00", "2026-12-02T12:03:00.000001+00:00"),
        ("2026-12-02T13:03:00+01:00", "2026-12-02T12:03:00.000001+00:00"),
        ("2026-12-02T12:00:00+00:00", "2026-12-02T12:00:00.000001+00:00"),
        # Past the limit it is no stamp: now.
        ("2026-12-02T12:05:01+00:00", "2026-12-02T12:00:00+00:00"),
    ],
)
def test_answer_stamp_after(held, stamp):
    out = answer_stamp_after(held, now=_NOW)
    assert out == stamp
    assert answer_supersedes(out, held, now=_NOW)
    # ...and the old answer, re-delivered late, never takes it back.
    if held is not None and stamp != "2026-12-02T12:00:00+00:00":
        assert not answer_supersedes(held, out, now=_NOW)


@pytest.mark.parametrize(
    ("raw", "stamp"),
    [
        ("2026-12-02T13:00:00+01:00", "2026-12-02T12:00:00+00:00"),
        ("2026-12-02 11:00:00", "2026-12-02T11:00:00+00:00"),
        # No instant, or past the skew limit: the arrival.
        ("", "2026-12-02T12:00:00+00:00"),
        (None, "2026-12-02T12:00:00+00:00"),
        ("soon", "2026-12-02T12:00:00+00:00"),
        ("2026-12-02T12:05:01+00:00", "2026-12-02T12:00:00+00:00"),
        ("0001-01-01T00:00:00+01:00", "2026-12-02T12:00:00+00:00"),
    ],
)
def test_answer_stamp(raw, stamp):
    assert answer_stamp(raw, now=_NOW) == stamp


@pytest.mark.parametrize(
    ("held", "stamp"),
    [
        ("2026-12-02T11:00:00+00:00", "2026-12-02T11:00:00.000001+00:00"),
        ("2026-12-02T13:03:00+01:00", "2026-12-02T12:03:00.000001+00:00"),
        # No usable held stamp: now.
        (None, "2026-12-02T12:00:00+00:00"),
        ("2026-12-02T12:05:01+00:00", "2026-12-02T12:00:00+00:00"),
    ],
)
def test_answer_stamp_settling(held, stamp):
    """A write another household makes on a person's answer is stamped one
    microsecond after the answer it settles — the same on every household,
    whatever its clock."""
    assert answer_stamp_settling(held, now=_NOW) == stamp
