"""Which row a space content event writes — ONE answer for every reader.

A content event names its row under one or two keys: the generic ``id``
and a per-kind alias (``event_id``, ``page_id``, ``task_id``, …), or only
``post_id`` for the items that hang off a wrapper post. The moderation
release check (``federation.moderation_approval.item_matches_event``), the
release's file naming (``SpaceAuthorship.released_files``) and the live
inbound handlers that write the row — reviewable or not (gallery items,
comments, post edits and deletes too) — all read it through
:func:`content_row_id`, so they can never disagree about which row an
event writes: a release judged for item X can only ever write row X. (The
§25.6 sync receivers read their records' own ``id``; a record is no event
and carries no release.)

The rule is strict on purpose. Each alias key the event carries (``None``
and ``""`` count as absent) must be a non-empty string, and all of them
must name the same row; otherwise the event names no row (``""``) and
every reader drops it. An honest sender always sends one string, the same
under every key it fills (``page_federation_outbound``, ``task_to_wire_dict``
…), so only a forged or broken event loses anything.
"""

from __future__ import annotations

from collections.abc import Mapping

from .federation import FederationEventType

FET = FederationEventType

POST_KEYS: tuple[str, ...] = ("id", "post_id")
WRAPPER_POST_KEYS: tuple[str, ...] = ("post_id",)
PAGE_KEYS: tuple[str, ...] = ("id", "page_id")
TASK_KEYS: tuple[str, ...] = ("id", "task_id")
TASK_LIST_KEYS: tuple[str, ...] = ("id", "list_id")
STICKY_KEYS: tuple[str, ...] = ("id", "sticky_id")
CALENDAR_EVENT_KEYS: tuple[str, ...] = ("id", "event_id")
GALLERY_ITEM_KEYS: tuple[str, ...] = ("id", "item_id")
GALLERY_ALBUM_KEYS: tuple[str, ...] = ("id",)
COMMENT_KEYS: tuple[str, ...] = ("id", "comment_id")

#: Per content event, the keys that name the row it writes.
ROW_ID_KEYS: Mapping[FederationEventType, tuple[str, ...]] = {
    FET.SPACE_POST_CREATED: POST_KEYS,
    FET.SPACE_POST_UPDATED: POST_KEYS,
    FET.SPACE_POST_DELETED: POST_KEYS,
    FET.SPACE_POLL_CREATED: WRAPPER_POST_KEYS,
    FET.SPACE_SCHEDULE_CREATED: WRAPPER_POST_KEYS,
    FET.BAZAAR_LISTING_CREATED: WRAPPER_POST_KEYS,
    FET.BAZAAR_LISTING_UPDATED: WRAPPER_POST_KEYS,
    FET.SPACE_PAGE_CREATED: PAGE_KEYS,
    FET.SPACE_PAGE_UPDATED: PAGE_KEYS,
    FET.SPACE_PAGE_DELETED: PAGE_KEYS,
    FET.SPACE_TASK_CREATED: TASK_KEYS,
    FET.SPACE_TASK_UPDATED: TASK_KEYS,
    FET.SPACE_TASK_DELETED: TASK_KEYS,
    FET.SPACE_TASK_LIST_CREATED: TASK_LIST_KEYS,
    FET.SPACE_TASK_LIST_UPDATED: TASK_LIST_KEYS,
    FET.SPACE_TASK_LIST_DELETED: TASK_LIST_KEYS,
    FET.SPACE_STICKY_CREATED: STICKY_KEYS,
    FET.SPACE_STICKY_UPDATED: STICKY_KEYS,
    FET.SPACE_STICKY_DELETED: STICKY_KEYS,
    FET.SPACE_CALENDAR_EVENT_CREATED: CALENDAR_EVENT_KEYS,
    FET.SPACE_CALENDAR_EVENT_UPDATED: CALENDAR_EVENT_KEYS,
    FET.SPACE_CALENDAR_EVENT_DELETED: CALENDAR_EVENT_KEYS,
    FET.SPACE_GALLERY_ITEM_CREATED: GALLERY_ITEM_KEYS,
    FET.SPACE_GALLERY_ITEM_UPDATED: GALLERY_ITEM_KEYS,
    FET.SPACE_GALLERY_ITEM_DELETED: GALLERY_ITEM_KEYS,
    FET.SPACE_GALLERY_ALBUM_CREATED: GALLERY_ALBUM_KEYS,
    FET.SPACE_GALLERY_ALBUM_UPDATED: GALLERY_ALBUM_KEYS,
    FET.SPACE_GALLERY_ALBUM_DELETED: GALLERY_ALBUM_KEYS,
    FET.SPACE_COMMENT_CREATED: COMMENT_KEYS,
    FET.SPACE_COMMENT_UPDATED: COMMENT_KEYS,
    FET.SPACE_COMMENT_DELETED: COMMENT_KEYS,
}


def row_id_from_keys(payload: Mapping, keys: tuple[str, ...]) -> str:
    """The row *payload* names under *keys*: the one non-empty string every
    filled key carries; ``""`` when none is filled, one is not a string, or
    two name different rows."""
    found = ""
    for key in keys:
        value = payload.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or (found and value != found):
            return ""
        found = value
    return found


def content_row_id(event_type: FederationEventType, payload: Mapping) -> str:
    """The id of the row a *event_type* content event writes (``""``: it
    names none, or names two — :func:`row_id_from_keys`)."""
    keys = ROW_ID_KEYS.get(event_type)
    return row_id_from_keys(payload, keys) if keys else ""
