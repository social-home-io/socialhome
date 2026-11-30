"""Tests for :mod:`socialhome.domain.content_row_id` — the one answer to
"which row does this space content event write"."""

from __future__ import annotations

import pytest

from socialhome.domain.content_row_id import (
    ROW_ID_KEYS,
    content_row_id,
    row_id_from_keys,
)
from socialhome.domain.federation import FederationEventType
from socialhome.federation.moderation_approval import FEATURE_OF_EVENT

FET = FederationEventType

#: One event per resource kind, with the alias its senders fill.
_KINDS = [
    (FET.SPACE_POST_CREATED, "post_id"),
    (FET.SPACE_POST_UPDATED, "post_id"),
    (FET.SPACE_POST_DELETED, "post_id"),
    (FET.SPACE_CALENDAR_EVENT_CREATED, "event_id"),
    (FET.SPACE_CALENDAR_EVENT_UPDATED, "event_id"),
    (FET.SPACE_PAGE_UPDATED, "page_id"),
    (FET.SPACE_TASK_UPDATED, "task_id"),
    (FET.SPACE_TASK_LIST_DELETED, "list_id"),
    (FET.SPACE_STICKY_DELETED, "sticky_id"),
    (FET.SPACE_GALLERY_ITEM_CREATED, "item_id"),
    (FET.SPACE_COMMENT_UPDATED, "comment_id"),
]


@pytest.mark.parametrize(("event_type", "alias"), _KINDS)
def test_either_key_or_both_agreeing_name_the_row(event_type, alias):
    assert content_row_id(event_type, {"id": "r-1"}) == "r-1"
    assert content_row_id(event_type, {alias: "r-1"}) == "r-1"
    assert content_row_id(event_type, {"id": "r-1", alias: "r-1"}) == "r-1"
    # Empty / null keys count as absent, as the handlers always read them.
    assert content_row_id(event_type, {"id": "", alias: "r-1"}) == "r-1"
    assert content_row_id(event_type, {"id": "r-1", alias: None}) == "r-1"


@pytest.mark.parametrize(("event_type", "alias"), _KINDS)
def test_keys_naming_two_rows_name_none(event_type, alias):
    """A host releasing item X while its event writes row Y."""
    assert content_row_id(event_type, {"id": "r-Y", alias: "r-X"}) == ""
    assert content_row_id(event_type, {"id": "r-X", alias: "r-Y"}) == ""


@pytest.mark.parametrize(("event_type", "alias"), _KINDS)
@pytest.mark.parametrize("bad", [7, 7.5, True, ["r-1"], {"id": "r-1"}, b"r-1"])
def test_a_non_string_id_names_no_row(event_type, alias, bad):
    """A handler used to ``str()`` it while the release check skipped it."""
    assert content_row_id(event_type, {"id": bad, alias: "r-1"}) == ""
    assert content_row_id(event_type, {"id": "r-1", alias: bad}) == ""
    assert content_row_id(event_type, {"id": bad}) == ""


@pytest.mark.parametrize(
    "event_type",
    [FET.SPACE_POLL_CREATED, FET.SPACE_SCHEDULE_CREATED, FET.BAZAAR_LISTING_CREATED],
)
def test_attached_items_are_named_by_their_wrapper_post_only(event_type):
    """A poll, schedule or bazaar listing writes its wrapper post's row:
    ``post_id`` alone — an ``id`` there is the item's own field, never the
    row."""
    assert content_row_id(event_type, {"post_id": "p-1"}) == "p-1"
    assert content_row_id(event_type, {"post_id": "p-1", "id": "x"}) == "p-1"
    assert content_row_id(event_type, {"id": "p-1"}) == ""
    assert content_row_id(event_type, {"post_id": 7}) == ""


def test_a_task_events_list_id_is_its_list_not_its_row():
    payload = {"id": "t-1", "list_id": "l-1"}
    assert content_row_id(FET.SPACE_TASK_DELETED, payload) == "t-1"
    assert content_row_id(FET.SPACE_TASK_LIST_DELETED, {"list_id": "l-1"}) == "l-1"


def test_an_event_that_writes_no_content_row_names_none():
    assert content_row_id(FET.SPACE_RSVP_UPDATED, {"event_id": "e-1"}) == ""
    assert content_row_id(FET.SPACE_POST_REACTION, {"id": "p-1"}) == ""


def test_every_reviewable_event_has_its_row_keys():
    """The release check (``item_matches_event``) reads the row through the
    same table as the handlers, so every reviewable event is in it."""
    assert set(FEATURE_OF_EVENT) <= set(ROW_ID_KEYS)


def test_row_id_from_keys_reads_only_the_given_keys():
    assert row_id_from_keys({"a": "x", "b": "y"}, ("a",)) == "x"
    assert row_id_from_keys({}, ("a", "b")) == ""
