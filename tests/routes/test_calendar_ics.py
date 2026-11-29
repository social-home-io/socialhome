"""Tests for :mod:`socialhome.routes.calendar_ics` helpers (the routes
themselves are exercised in ``tests/routes/test_calendar.py``)."""

from __future__ import annotations

import pytest

from socialhome.routes.calendar_ics import ics_filename
from socialhome.services.gallery_download import content_disposition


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


@pytest.mark.parametrize(
    "summary",
    [
        "a filename*=UTF-8''pwn.html;z",
        "x filename*=utf-8''run%2Ebat;",
        "x filename*=UTF-8''a%E2%80%AEsci.exe;",
        'x"; filename="evil.html',
        "a\u202esci.exe",
    ],
)
def test_a_remote_title_cannot_name_another_file(summary):
    """Any member of a space, on any household, names its events. A title
    shaped like a header parameter must not become one: the name keeps no
    reserved character a ``Content-Disposition`` parser reads (``* = ' ;
    % "``), no bidi override, and always ends in ``.ics``."""
    name = ics_filename(summary)
    assert name.endswith(".ics")
    assert not set(name) & set("*='\";%/\\:<>|?")
    assert "\u202e" not in name
    header = content_disposition(name)
    # Exactly one filename and one filename* parameter.
    assert header.count("filename=") == 1
    assert header.count("filename*=") == 1


def test_joiners_are_content_not_controls():
    assert ics_filename("👨\u200d👩\u200d👧 Fest") == "👨\u200d👩\u200d👧 Fest.ics"
    assert ics_filename("a\u2028b") == "a b.ics"


def test_a_long_title_is_capped():
    assert ics_filename("x" * 500) == "x" * 80 + ".ics"
