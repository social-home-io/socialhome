"""Tests for :mod:`socialhome.routes.calendar_ics` helpers (the routes
themselves are exercised in ``tests/routes/test_calendar.py``)."""

from __future__ import annotations

import pytest

from socialhome.routes.calendar_ics import ics_filename


@pytest.mark.parametrize(
    ("summary", "name"),
    [
        ("Picnic", "Picnic.ics"),
        ("Grillfest im Garten", "Grillfest im Garten.ics"),
        ("Café à Zürich", "Café à Zürich.ics"),
        # Path separators and control characters never reach the header
        # or the disk.
        ("../../etc/passwd", "etc passwd.ics"),
        ("a\\b", "a b.ics"),
        ("Line\r\nBreak\tTab", "Line Break Tab.ics"),
        # Nothing left: a neutral name.
        ("", "event.ics"),
        ("  ..  ", "event.ics"),
        ("\x00\x1f", "event.ics"),
    ],
)
def test_the_file_is_named_after_the_event(summary, name):
    assert ics_filename(summary) == name


def test_a_long_title_is_capped():
    assert ics_filename("x" * 500) == "x" * 80 + ".ics"
