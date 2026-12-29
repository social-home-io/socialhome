"""Tests for :class:`SpaceContentInboundHandlers` (§13)."""

from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from socialhome.crypto import generate_identity_keypair
from socialhome.domain.calendar import (
    CalendarEvent,
    CalendarRSVP,
    RsvpWrite,
    answer_supersedes,
)
from socialhome.domain.events import (
    BazaarBidPlaced,
    BazaarBidWithdrawn,
    BazaarOfferAccepted,
    BazaarOfferRejected,
    CalendarEventCreated,
    CalendarEventDeleted,
    CalendarEventUpdated,
    GalleryAlbumCreated,
    GalleryAlbumDeleted,
    GalleryAlbumUpdated,
    GalleryItemDeleted,
    GalleryItemUpdated,
    GalleryItemUploaded,
    PollClosed,
    PollCreated,
    PollVoted,
    RemoteSchedulePollFinalized,
    SchedulePollFinalized,
    SpaceZoneDeleted,
    SpaceZoneUpserted,
    TaskCreated,
    TaskDeleted,
    TaskListCreated,
    TaskListDeleted,
    TaskListUpdated,
    TaskUpdated,
)
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.gallery import GalleryItem, SpaceItemInsert
from socialhome.domain.page import Page
from socialhome.domain.post import (
    BID_STATES,
    BazaarBid,
    BazaarListing,
    BazaarMode,
    BazaarOffer,
    BazaarStatus,
    bid_rank,
    poll_deadline_passed,
    poll_option_id,
)
from socialhome.domain.space_item import stamp_to_db
from socialhome.domain.space_media_ref import SpaceMediaLocalization
from socialhome.domain.sticky import DEFAULT_STICKY_COLOR, MAX_STICKY_CONTENT_LENGTH
from socialhome.domain.task import Task, TaskList, TaskPriority, TaskStatus
from socialhome.domain.timetable import Timetable, TimetableEntry, to_wire_dict
from socialhome.domain.user import SYSTEM_AUTHOR, User
from socialhome.federation.encoder import FederationEncoder
from socialhome.federation.owner_bound_id import (
    GALLERY_ALBUM_KIND,
    SPACE_TASK_LIST_KIND,
    mint_owner_bound_id,
)
from socialhome.federation.pending_parent_buffer import (
    DEFAULT_MAX_PER_SENDER,
    PendingParentBuffer,
)
from socialhome.federation.sync.space.receiver import SpaceSyncReceiver
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.ws_manager import WebSocketManager
from socialhome.repositories.bazaar_repo import OfferStateError
from socialhome.services.federation_inbound import SpaceContentInboundHandlers
from socialhome.services.federation_inbound.space_content import _deleter
from socialhome.services.gallery_service import (
    ALBUMS_PER_SPACE,
    DESCRIPTION_MAX,
    NAME_MAX,
)
from socialhome.services.inbound_media_store import space_direct_media_name
from socialhome.services.legacy_album_deletes import LegacyAlbumDeletes
from socialhome.services.media_file_hasher import MediaFileHasher
from socialhome.services.realtime_service import RealtimeService
from socialhome.services.space_media_names import SpaceMediaNamer
from tests.federation.sync.space import receiver_fakes
from tests.federation.sync.space.receiver_fakes import (
    _SYNC_REFS,
    _BazaarRepoStub,
    _CalendarRepoStub,
    _FakeCrypto,
    _FakeFedRepo,
    _FakeRepos,
    _make_peer,
    _PageRepoStub,
    _PostRepoStub,
    _send,
    _SpaceRepoStub,
    _StickyRepoStub,
    _TaskRepoStub,
    _ZoneRepoStub,
)


class _FakeRegistry:
    def __init__(self) -> None:
        self.registered = []

    def register(self, t, h):
        self.registered.append((t, h))


class _FakeFederationService:
    def __init__(self) -> None:
        self._event_registry = _FakeRegistry()


class _AllowAuthorship:
    """A :class:`SpaceAuthorship` stand-in that lets every write through.

    These tests are about each handler's own shape (field parsing, space
    scoping, bus events). The authorship rule is covered by
    ``tests/federation/test_space_authorship.py`` and, end to end, by
    ``tests/protocol/test_space_content_authorship.py``; the
    ``_DenyAuthorship`` tests at the bottom prove every handler consults it.
    """

    def __init__(self, answer: bool = True, *, access: bool = True) -> None:
        self.answer = answer
        #: The answer of :meth:`access_admits` (the §4.3 access level).
        self.access = access
        self.calls: list[tuple[str, str, str]] = []
        self.access_calls: list[tuple] = []
        self.access_owners: list[str] = []
        self.refusals: list[str] = []

    async def access_admits(
        self, event, space_id, feature, action, *, actor, row_owner=""
    ):
        self.access_calls.append((space_id, feature, action.value, actor))
        self.access_owners.append(row_owner)
        return self.access

    async def acts_for(self, event, space_id, user_id, *, any_role=False):
        self.calls.append(("acts_for", space_id, user_id))
        return self.answer

    async def may_author(self, event, space_id, user_id, *, subscriber_comment=False):
        self.calls.append(("may_author", space_id, user_id))
        return self.answer

    async def may_mutate(self, event, space_id, owner_user_id, *, settings=False):
        self.calls.append(("may_mutate", space_id, owner_user_id))
        return self.answer

    async def writes_here(self, event, space_id):
        self.calls.append(("writes_here", space_id, ""))
        return self.answer

    #: ``released_files``: the files our own person's released item shows.
    released: tuple[str, ...] = ()

    async def released_files(self, event, space_id, row_id):
        return list(self.released)

    #: The people of THIS household (a bazaar offer's seller / offerer).
    local_users: frozenset[str] = frozenset({"u-seller", "u-buyer"})

    async def is_local_user(self, user_id):
        return user_id in self.local_users

    #: Whether THIS household holds a member seat (False: a follower-only
    #: household, which keeps no member-only data).
    member_household = True

    async def holds_seat(self, space_id):
        return self.member_household

    async def is_admin_household(self, event, space_id):
        self.calls.append(("is_admin_household", space_id, ""))
        return self.answer

    async def has_content_authority(self, event, space_id):
        self.calls.append(("has_content_authority", space_id, ""))
        return self.answer

    async def moderates_as(self, event, space_id, user_id):
        self.calls.append(("moderates_as", space_id, user_id))
        return self.answer

    def log_refusal(self, event, *, space_id, what, row_id, user_id):
        self.refusals.append(row_id)

    async def hold_or_refuse(self, event, *, space_id, what, row_id, user_id):
        self.refusals.append(row_id)


class _FakePostRepo:
    """``get`` for the wrapper-post lookups (polls, schedules, bazaar).
    Posts live in ``sp-1`` by ``u-seller`` unless told otherwise."""

    def __init__(self) -> None:
        self.post_space: dict[str, str] = {}
        self.author: dict[str, str] = {}
        self.missing: set[str] = set()

    async def get(self, post_id):
        if post_id in self.missing:
            return None
        return (
            self.post_space.get(post_id, "sp-1"),
            SimpleNamespace(id=post_id, author=self.author.get(post_id, "u-seller")),
        )


class _ScopedRows:
    """Mimics the repos' §24.11 scoping: a row id belongs to one space."""

    def __init__(self) -> None:
        self.space_of: dict[str, str | None] = {}

    def row(self, row_id):
        """The stored row's scope + attribution, as ``get`` would return."""
        if row_id not in self.space_of:
            return None
        return SimpleNamespace(
            id=row_id,
            space_id=self.space_of[row_id],
            created_by="u-author",
            author="u-author",
            # A sticky's stored words: an inbound edit that changes them is
            # an EDIT, one that leaves them is a LAYOUT move.
            content="stored content",
            color="#FFFFFF",
        )

    def claim(self, row_id, space_id) -> bool:
        """Upsert under ``space_id``; False when the id is another space's."""
        owner = self.space_of.get(row_id, space_id)
        if owner != space_id:
            return False
        self.space_of[row_id] = space_id
        return True

    def drop(self, row_id, space_id) -> bool:
        if self.space_of.get(row_id) != space_id:
            return False
        del self.space_of[row_id]
        return True


class _FakePageRepo:
    def __init__(self) -> None:
        self.saved = []
        self.deleted = []
        self.rows = _ScopedRows()
        self.tombstones: dict[tuple[str, str], str] = {}
        self.versions: dict[tuple[str, str], list] = {}
        self.confirmed: set[tuple[str, str]] = set()

    async def get(self, page_id):
        row = self.rows.row(page_id)
        if row is None:
            return None
        # A real row: the receiver measures it (the page size rule).
        return Page(
            id=row.id,
            title="T",
            content=row.content,
            created_by=row.created_by,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
            space_id=row.space_id,
        )

    async def save(self, page, *, space_id):
        if not self.rows.claim(page.id, space_id):
            return False
        self.saved.append(page)
        return True

    async def delete(self, page_id, *, space_id, deleted_by="", confirmed=True):
        if not self.rows.drop(page_id, space_id):
            return False
        self.deleted.append(page_id)
        self.tombstones[(page_id, space_id)] = deleted_by
        if confirmed:
            self.confirmed.add((page_id, space_id))
        return True

    async def confirm_delete(self, page_id, *, space_id):
        key = (page_id, space_id)
        if key not in self.tombstones or key in self.confirmed:
            return False
        self.confirmed.add(key)
        return True

    async def is_page_deleted(self, page_id, *, space_id):
        return (page_id, space_id) in self.tombstones

    async def list_versions(self, page_id, *, space_id):
        return list(self.versions.get((page_id, space_id), ()))

    async def tombstone(self, page_id, *, space_id, created_by, deleted_by=""):
        if self.rows.row(page_id) is not None or any(
            pid == page_id for pid, _sid in self.tombstones
        ):
            return False
        self.tombstones[(page_id, space_id)] = deleted_by
        return True


class _FakeStickyRepo:
    def __init__(self) -> None:
        self.saved = []
        self.deleted = []
        self.deleted_by: list[str] = []
        self.rows = _ScopedRows()
        #: ``(sticky_id, space_id)`` of the tombstones held here (0085).
        self.tombstones: set[tuple[str, str]] = set()

    async def get(self, sticky_id):
        return self.rows.row(sticky_id)

    async def is_deleted(self, sticky_id, *, space_id):
        return (sticky_id, space_id) in self.tombstones

    async def save(self, sticky, *, space_id):
        if not self.rows.claim(sticky.id, space_id):
            return False
        self.saved.append(sticky)
        return True

    async def delete(self, sticky_id, *, space_id, deleted_by=""):
        if not self.rows.drop(sticky_id, space_id):
            return False
        self.deleted.append(sticky_id)
        self.deleted_by.append(deleted_by)
        return True


def _held_task(task_id: str, **kw) -> Task:
    """A task row as the repo would hand it back (``created_by`` matches
    :class:`_ScopedRows`)."""
    now = datetime(2026, 9, 1, tzinfo=UTC)
    base = {
        "id": task_id,
        "list_id": "list-1",
        "title": "held",
        "status": TaskStatus.TODO,
        "position": 0,
        "created_by": "u-author",
        "created_at": now,
        "updated_at": now,
    }
    base.update(kw)
    return Task(**base)


class _FakeSpaceTaskRepo:
    def __init__(self) -> None:
        self.saved = []
        self.deleted = []
        self.rows = _ScopedRows()
        self.tasks: dict[str, Task] = {}
        self.lists: dict[str, tuple[str, TaskList]] = {}
        self.saved_lists: list = []
        self.deleted_lists: list = []
        self.tombstoned: set[str] = set()
        self.tombstoned_tasks: set[str] = set()
        self.deleted_by: dict[str, str] = {}

    def hold(self, task: Task, space_id: str) -> None:
        self.rows.claim(task.id, space_id)
        self.tasks[task.id] = task

    async def get(self, task_id):
        row = self.rows.row(task_id)
        if row is None:
            return None
        return row.space_id, self.tasks.get(task_id) or _held_task(task_id)

    async def save(self, task, *, space_id):
        if not self.rows.claim(task.id, space_id):
            return False
        self.saved.append((space_id, task))
        self.tasks[task.id] = task
        return True

    async def delete(self, task_id, *, space_id, deleted_by=""):
        if not self.rows.drop(task_id, space_id):
            return False
        self.deleted.append(task_id)
        self.deleted_by[task_id] = deleted_by
        self.tombstoned_tasks.add(task_id)
        return True

    async def is_task_deleted(self, task_id, *, space_id):
        return task_id in self.tombstoned_tasks

    # ── Lists (v_40) ──
    async def get_list(self, list_id):
        held = self.lists.get(list_id)
        return None if held is None else held

    async def save_list(self, lst, *, space_id):
        held = self.lists.get(lst.id)
        if held is not None and held[0] != space_id:
            return False
        self.lists[lst.id] = (space_id, lst)
        self.saved_lists.append((space_id, lst))
        return True

    async def delete_list(self, list_id, *, space_id, deleted_by=""):
        held = self.lists.get(list_id)
        if held is None or held[0] != space_id:
            return False
        del self.lists[list_id]
        self.deleted_lists.append(list_id)
        self.tombstoned.add(list_id)
        return True

    async def is_list_deleted(self, list_id, *, space_id):
        return list_id in self.tombstoned


class _FakeSpaceCalendarRepo:
    def __init__(self) -> None:
        self.saved = []
        self.deleted = []
        self.deleted_by: list[str] = []
        # Per-event store keyed by event_id → (space_id, event)
        self._events: dict = {}
        # In-memory RSVP store keyed by (event_id, user_id, occurrence_at)
        self.rsvps: dict = {}
        # Buffer keyed the same way; status="removed" means apply-as-delete on flush.
        self.buffer: dict = {}
        self.flush_calls: list[str] = []
        self.dropped: list[str] = []
        #: ``(event_id, space_id)`` of the tombstones held here (0085).
        self.tombstones: set[tuple[str, str]] = set()

    async def is_event_deleted(self, event_id, *, space_id):
        return (event_id, space_id) in self.tombstones

    async def save_event(self, event, *, space_id):
        owner = self._events.get(event.id)
        if owner is not None and owner[0] != space_id:
            return False
        self.saved.append((space_id, event))
        self._events[event.id] = (space_id, event)
        return True

    async def get_event(self, event_id):
        return self._events.get(event_id)

    async def delete_event(self, event_id, *, space_id, deleted_by=""):
        owner = self._events.get(event_id)
        if owner is None or owner[0] != space_id:
            return False
        self.deleted.append(event_id)
        self.deleted_by.append(deleted_by)
        self._events.pop(event_id, None)
        return True

    async def list_rsvps(self, event_id, *, occurrence_at=None):
        return [
            r
            for (ev, _u, occ), r in self.rsvps.items()
            if ev == event_id and (occurrence_at is None or occ == occurrence_at)
        ]

    async def upsert_rsvp(self, rsvp, *, space_id):
        owner = self._events.get(rsvp.event_id)
        if owner is None or owner[0] != space_id:
            return RsvpWrite.REFUSED
        key = (rsvp.event_id, rsvp.user_id, rsvp.occurrence_at)
        held = self.rsvps.get(key)
        if held is not None and not answer_supersedes(
            rsvp.updated_at, getattr(held, "updated_at", None)
        ):
            return RsvpWrite.STALE
        self.rsvps[key] = rsvp
        return RsvpWrite.STORED

    async def remove_rsvp(
        self, event_id, user_id, *, occurrence_at, space_id, updated_at=None
    ):
        owner = self._events.get(event_id)
        if owner is None or owner[0] != space_id:
            return False
        held = self.rsvps.get((event_id, user_id, occurrence_at))
        if (
            updated_at is not None
            and held is not None
            and not answer_supersedes(updated_at, getattr(held, "updated_at", None))
        ):
            return False
        self.rsvps.pop((event_id, user_id, occurrence_at), None)
        return True

    async def drop_pending_rsvp(
        self, *, event_id, user_id, occurrence_at, space_id, updated_at
    ):
        self.dropped.append(updated_at)
        self.buffer.pop((event_id, user_id, occurrence_at), None)

    async def buffer_pending_rsvp(
        self,
        *,
        event_id,
        user_id,
        occurrence_at,
        status,
        updated_at,
        space_id,
    ):
        self.buffer[(event_id, user_id, occurrence_at)] = {
            "status": status,
            "updated_at": updated_at,
            "space_id": space_id,
        }

    async def flush_pending_rsvps(self, event_id, *, space_id):
        self.flush_calls.append(event_id)
        applied = []
        from socialhome.domain.calendar import CalendarRSVP, RSVPStatus

        keys_to_drop = [
            k
            for k in self.buffer
            if k[0] == event_id and self.buffer[k].get("space_id") == space_id
        ]
        for key in keys_to_drop:
            entry = self.buffer.pop(key)
            _, user_id, occ = key
            status = entry["status"]
            if status == "removed":
                self.rsvps.pop(key, None)
            elif status in RSVPStatus.ALL:
                rsvp = CalendarRSVP(
                    event_id=event_id,
                    user_id=user_id,
                    status=status,
                    updated_at=entry["updated_at"],
                    occurrence_at=occ,
                )
                self.rsvps[key] = rsvp
                applied.append(rsvp)
        return applied


def _opts(post_id: str) -> list[dict]:
    """A well-formed poll's options: the ids are bound to its post."""
    return [
        {"id": poll_option_id(post_id, i), "text": text}
        for i, text in enumerate(("Yes", "No"))
    ]


class _FakePollRepo:
    """Space-scoped poll surface. Posts / slots live in ``sp-1`` unless
    ``post_space`` / ``slot_space`` say otherwise."""

    def __init__(self) -> None:
        self.valid_options: set[tuple[str, str]] = set()
        self.post_space: dict[str, str] = {}
        self.slot_space: dict[str, str] = {}
        self.cleared: list[tuple[str, str]] = []
        self.inserted: list[tuple[str, str]] = []
        self.closed: list[str] = []
        #: The stamp of every vote the handler handed over.
        self.vote_stamps_seen: list[str] = []
        #: Set to ``"kept"`` to answer a vote as a re-delivery / older one.
        self.vote_outcome: str | None = None
        self.scheduled: list[dict] = []
        self.responses: dict[tuple[str, str], str] = {}
        self.finalized: list[tuple[str, str]] = []
        self.fail_create_schedule = False
        #: post_id → poll meta (``get_meta``); any other post holds an
        #: open poll unless it is in ``no_poll``.
        self.meta: dict[str, dict] = {}
        self.no_poll: set[str] = set()
        self.created: list[dict] = []
        #: post_id → schedule meta (``get_schedule_meta``).
        self.schedule_meta: dict[str, dict] = {}

    def _post_in(self, post_id, space_id) -> bool:
        return self.post_space.get(post_id, "sp-1") == space_id

    def _slot_in(self, slot_id, space_id) -> bool:
        return self.slot_space.get(slot_id, "sp-1") == space_id

    async def set_votes_in_space(
        self, *, space_id, post_id, option_ids, voter_user_id, stamp
    ):
        """The real repo's outcomes: ``refused`` (not this space's poll /
        option), ``late`` (the poll here is closed or past its deadline),
        ``kept`` (``vote_outcome``), else ``applied``."""
        self.vote_stamps_seen.append(stamp)
        if not self._post_in(post_id, space_id):
            return "refused"
        if any((post_id, o) not in self.valid_options for o in option_ids):
            return "refused"
        meta = self.meta.get(post_id, {})
        if meta.get("closed") or poll_deadline_passed(
            meta.get("closes_at"), datetime.now(UTC)
        ):
            return "late"
        if self.vote_outcome is not None:
            return self.vote_outcome
        self.cleared.append((post_id, voter_user_id))
        self.inserted.extend((o, voter_user_id) for o in option_ids)
        return "applied"

    async def create_poll_in_space(
        self, *, space_id, post_id, question, closes_at, allow_multiple, options
    ):
        if not self._post_in(post_id, space_id):
            return None
        if post_id not in self.no_poll:
            return False
        self.no_poll.discard(post_id)
        self.created.append(
            {
                "post_id": post_id,
                "question": question,
                "closes_at": closes_at,
                "allow_multiple": allow_multiple,
                "options": options,
            }
        )
        return True

    async def close_in_space(self, post_id, *, space_id):
        if not self._post_in(post_id, space_id):
            return False
        self.closed.append(post_id)
        if post_id in self.meta:
            self.meta[post_id]["closed"] = True
        return True

    async def get_meta(self, post_id):
        if post_id in self.no_poll:
            return None
        meta = self.meta.get(post_id, {"closed": False, "closes_at": None})
        return dict(meta)

    async def get_schedule_meta(self, post_id):
        meta = self.schedule_meta.get(post_id)
        return dict(meta) if meta is not None else None

    async def get_post_author(self, post_id):
        return "u-seller"

    async def create_schedule_poll_in_space(
        self, *, space_id, post_id, title, deadline, slots
    ):
        if self.fail_create_schedule:
            raise RuntimeError("malformed slot simulated")
        if not self._post_in(post_id, space_id):
            return False
        self.scheduled.append(
            {
                "post_id": post_id,
                "title": title,
                "deadline": deadline,
                "slots": list(slots),
            },
        )
        return True

    async def upsert_schedule_response_in_space(
        self, *, space_id, slot_id, user_id, response
    ):
        if not self._slot_in(slot_id, space_id):
            return False
        self.responses[(slot_id, user_id)] = response
        return True

    async def delete_schedule_response_in_space(self, *, space_id, slot_id, user_id):
        if not self._slot_in(slot_id, space_id):
            return False
        return self.responses.pop((slot_id, user_id), None) is not None

    async def finalize_schedule_poll_in_space(self, *, space_id, post_id, slot_id):
        if not self._post_in(post_id, space_id) or not self._slot_in(slot_id, space_id):
            return False
        self.finalized.append((post_id, slot_id))
        self.schedule_meta[post_id] = {"finalized_slot_id": slot_id, "closed": True}
        return True


def _here(name: str, space_id: str = "sp-1", sender: str = "peer-a") -> str:
    """The reference a file ``sender`` delivers takes here
    (``SpaceMediaNamer``): bound to that household."""
    return f"api/media/{space_direct_media_name(space_id, sender, name)}"


def _event(event_type, payload, *, from_instance="peer-a", space_id=None):
    return FederationEvent(
        msg_id="m",
        event_type=event_type,
        from_instance=from_instance,
        to_instance="self",
        timestamp=datetime.now(UTC).isoformat(),
        payload=payload,
        space_id=space_id,
    )


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def repos():
    return {
        "page": _FakePageRepo(),
        "sticky": _FakeStickyRepo(),
        "task": _FakeSpaceTaskRepo(),
        "calendar": _FakeSpaceCalendarRepo(),
        "poll": _FakePollRepo(),
        "post": _FakePostRepo(),
        "auth": _AllowAuthorship(),
    }


@pytest.fixture
def handlers(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        poll_repo=repos["poll"],
    )
    h.attach_to(_FakeFederationService())
    return h


async def test_attach_registers_all_content_event_types(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        poll_repo=repos["poll"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    # 15 events total: 3 task + 3 page + 3 sticky + 3 calendar + 3 poll.
    for t in (
        FederationEventType.SPACE_TASK_CREATED,
        FederationEventType.SPACE_TASK_UPDATED,
        FederationEventType.SPACE_TASK_DELETED,
        FederationEventType.SPACE_PAGE_CREATED,
        FederationEventType.SPACE_PAGE_UPDATED,
        FederationEventType.SPACE_PAGE_DELETED,
        FederationEventType.SPACE_STICKY_CREATED,
        FederationEventType.SPACE_STICKY_UPDATED,
        FederationEventType.SPACE_STICKY_DELETED,
        FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
        FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
        FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
        FederationEventType.SPACE_RSVP_UPDATED,
        FederationEventType.SPACE_RSVP_DELETED,
        FederationEventType.SPACE_POLL_CREATED,
        FederationEventType.SPACE_POLL_VOTE_CAST,
        FederationEventType.SPACE_POLL_CLOSED,
    ):
        assert t in types


# ─── Tasks ──────────────────────────────────────────────────────────


async def test_task_saved_happy_path(repos, handlers):
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_CREATED,
            {
                "id": "t-1",
                "list_id": "list-1",
                "title": "Fix the sink",
                "status": "todo",
                "created_by": "u-1",
                "assignees": ["u-2"],
            },
            space_id="sp-1",
        )
    )
    assert len(repos["task"].saved) == 1
    sp, task = repos["task"].saved[0]
    assert sp == "sp-1"
    assert task.id == "t-1"
    assert task.assignees == ("u-2",)


async def test_task_saved_missing_fields_drops(repos, handlers):
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_CREATED,
            {},
            space_id="sp-1",
        )
    )
    assert repos["task"].saved == []


async def test_task_deleted(repos, handlers):
    repos["task"].rows.claim("t-1", "sp-1")
    await handlers._on_task_deleted(
        _event(
            FederationEventType.SPACE_TASK_DELETED,
            {"id": "t-1"},
            space_id="sp-1",
        )
    )
    assert repos["task"].deleted == ["t-1"]


async def test_task_deleted_records_the_deleter(repos, handlers):
    """The tombstone's ``deleted_by`` is the payload's actor, so the
    resume replay / ``tasks_deleted`` stream can name it (migration 0071)."""
    repos["task"].rows.claim("t-1", "sp-1")
    await handlers._on_task_deleted(
        _event(
            FederationEventType.SPACE_TASK_DELETED,
            {"id": "t-1", "actor_user_id": "u-del"},
            space_id="sp-1",
        )
    )
    assert repos["task"].deleted_by == {"t-1": "u-del"}


@pytest.mark.parametrize(
    "event_type",
    [FederationEventType.SPACE_TASK_CREATED, FederationEventType.SPACE_TASK_UPDATED],
)
async def test_a_task_deleted_here_is_not_recreated(
    repos, handlers, caplog, event_type
):
    repos["task"].tombstoned_tasks.add("t-1")
    with caplog.at_level("DEBUG"):
        await handlers._on_task_saved(
            _event(
                event_type,
                {
                    "id": "t-1",
                    "list_id": "list-1",
                    "title": "Back from the dead",
                    "created_by": "u-1",
                },
                space_id="sp-1",
            )
        )
    assert repos["task"].saved == []
    assert "deleted here" in caplog.text


def _record(bus, *types):
    seen: list = []

    async def _on(ev):
        seen.append(ev)

    for t in types:
        bus.subscribe(t, _on)
    return seen


async def test_task_saved_keeps_due_date_priority_labels(repos, handlers):
    """The handler used to hard-code ``due_date=None``."""
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_CREATED,
            {
                "id": "t-1",
                "list_id": "list-1",
                "title": "Pay rent",
                "created_by": "u-1",
                "due_date": "2026-10-03",
                "archived_at": None,
                "priority": "high",
                "labels": ["Bills"],
            },
            space_id="sp-1",
        )
    )
    _, task = repos["task"].saved[0]
    assert task.due_date == date(2026, 10, 3)
    assert task.priority is TaskPriority.HIGH
    assert task.labels == ("Bills",)


async def test_task_update_from_v39_peer_does_not_wipe(repos, handlers):
    """A v39 payload (no ``priority`` key) sends ``due_date: null`` because
    its own inbound dropped the date — that null must not wipe ours."""
    repos["task"].hold(
        _held_task(
            "t-1",
            due_date=date(2026, 10, 3),
            priority=TaskPriority.URGENT,
            labels=("Bills",),
        ),
        "sp-1",
    )
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_UPDATED,
            {
                "id": "t-1",
                "list_id": "list-1",
                "title": "Renamed on v39",
                "status": "done",
                "created_by": "u-author",
                "due_date": None,
            },
            space_id="sp-1",
        )
    )
    _, task = repos["task"].saved[-1]
    assert task.title == "Renamed on v39"
    assert task.status is TaskStatus.DONE
    assert task.due_date == date(2026, 10, 3)
    assert task.priority is TaskPriority.URGENT
    assert task.labels == ("Bills",)


async def test_task_update_from_current_peer_clears_with_null(repos, handlers):
    repos["task"].hold(
        _held_task("t-1", due_date=date(2026, 10, 3), priority=TaskPriority.LOW),
        "sp-1",
    )
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_UPDATED,
            {
                "id": "t-1",
                "list_id": "list-1",
                "title": "held",
                "due_date": None,
                "priority": None,
                "labels": [],
            },
            space_id="sp-1",
        )
    )
    _, task = repos["task"].saved[-1]
    assert task.due_date is None
    assert task.priority is None


async def test_task_saved_publishes_with_origin(bus, repos, handlers):
    seen = _record(bus, TaskCreated, TaskUpdated)
    payload = {"id": "t-1", "list_id": "list-1", "title": "x", "priority": None}
    await handlers._on_task_saved(
        _event(FederationEventType.SPACE_TASK_CREATED, payload, space_id="sp-1")
    )
    await handlers._on_task_saved(
        _event(FederationEventType.SPACE_TASK_UPDATED, payload, space_id="sp-1")
    )
    assert [type(e) for e in seen] == [TaskCreated, TaskUpdated]
    assert all(e.origin_instance_id == "peer-a" for e in seen)
    assert all(e.space_id == "sp-1" for e in seen)


async def test_task_deleted_publishes_with_origin(bus, repos, handlers):
    seen = _record(bus, TaskDeleted)
    repos["task"].hold(_held_task("t-1", list_id="list-7"), "sp-1")
    await handlers._on_task_deleted(
        _event(FederationEventType.SPACE_TASK_DELETED, {"id": "t-1"}, space_id="sp-1")
    )
    assert len(seen) == 1
    assert seen[0].list_id == "list-7"
    assert seen[0].origin_instance_id == "peer-a"


# ─── Task lists (v_40) ──────────────────────────────────────────────


async def test_attach_registers_the_task_list_events(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert {
        FederationEventType.SPACE_TASK_LIST_CREATED,
        FederationEventType.SPACE_TASK_LIST_UPDATED,
        FederationEventType.SPACE_TASK_LIST_DELETED,
    } <= types


async def test_task_list_created_lands_and_publishes(bus, repos, handlers):
    seen = _record(bus, TaskListCreated, TaskListUpdated)
    lid = mint_owner_bound_id(
        SPACE_TASK_LIST_KIND, space_id="sp-1", owner_user_id="u-1"
    )
    ev = _event(
        FederationEventType.SPACE_TASK_LIST_CREATED,
        {"id": lid, "name": " Chores ", "created_by": "u-1"},
        space_id="sp-1",
    )
    await handlers._on_task_list_created(ev)
    assert repos["task"].lists[lid][0] == "sp-1"
    assert repos["task"].lists[lid][1].name == "Chores"
    # A redelivery is a rename-in-place, published as an update.
    await handlers._on_task_list_created(ev)
    assert [type(e) for e in seen] == [TaskListCreated, TaskListUpdated]
    assert seen[0].created_by == "u-1"
    assert all(e.origin_instance_id == "peer-a" for e in seen)


async def test_task_list_created_with_a_bound_id_for_another_owner_is_refused(
    repos, handlers
):
    lid = mint_owner_bound_id(
        SPACE_TASK_LIST_KIND, space_id="sp-1", owner_user_id="u-x"
    )
    await handlers._on_task_list_created(
        _event(
            FederationEventType.SPACE_TASK_LIST_CREATED,
            {"id": lid, "name": "L", "created_by": "u-1"},
            space_id="sp-1",
        )
    )
    assert repos["task"].lists == {}


@pytest.mark.parametrize(
    "payload",
    [{"id": "l-1", "name": "L"}, {"id": "l-1", "name": "  "}, {"name": "L"}],
)
async def test_task_list_created_malformed_is_dropped(repos, handlers, payload):
    await handlers._on_task_list_created(
        _event(FederationEventType.SPACE_TASK_LIST_CREATED, payload, space_id="sp-1")
    )
    assert repos["task"].lists == {}


async def test_task_list_created_cross_space_is_refused(repos, handlers):
    repos["task"].lists["l-b"] = ("sp-b", TaskList(id="l-b", name="B", created_by="u"))
    await handlers._on_task_list_created(
        _event(
            FederationEventType.SPACE_TASK_LIST_CREATED,
            {"id": "l-b", "name": "pwned", "created_by": "u"},
            space_id="sp-1",
        )
    )
    assert repos["task"].lists["l-b"][1].name == "B"


async def test_task_list_renamed_keeps_its_creator(bus, repos, handlers):
    seen = _record(bus, TaskListUpdated)
    repos["task"].lists["l-1"] = ("sp-1", TaskList(id="l-1", name="A", created_by="u"))
    await handlers._on_task_list_updated(
        _event(
            FederationEventType.SPACE_TASK_LIST_UPDATED,
            {"id": "l-1", "name": "Renamed", "created_by": "u-evil"},
            space_id="sp-1",
        )
    )
    held = repos["task"].lists["l-1"][1]
    assert (held.name, held.created_by) == ("Renamed", "u")
    assert seen[0].origin_instance_id == "peer-a"


async def test_task_list_rename_of_an_unknown_or_foreign_list_is_ignored(
    repos, handlers
):
    repos["task"].lists["l-b"] = ("sp-b", TaskList(id="l-b", name="B", created_by="u"))
    for lid in ("l-none", "l-b"):
        await handlers._on_task_list_updated(
            _event(
                FederationEventType.SPACE_TASK_LIST_UPDATED,
                {"id": lid, "name": "x"},
                space_id="sp-1",
            )
        )
    await handlers._on_task_list_updated(
        _event(
            FederationEventType.SPACE_TASK_LIST_UPDATED, {"id": "l-b"}, space_id="sp-1"
        )
    )
    assert repos["task"].saved_lists == []


async def test_task_list_deleted_publishes(bus, repos, handlers):
    seen = _record(bus, TaskListDeleted)
    repos["task"].lists["l-1"] = ("sp-1", TaskList(id="l-1", name="A", created_by="u"))
    repos["task"].lists["l-b"] = ("sp-b", TaskList(id="l-b", name="B", created_by="u"))
    for lid in ("l-1", "l-b", "l-none", ""):
        await handlers._on_task_list_deleted(
            _event(
                FederationEventType.SPACE_TASK_LIST_DELETED,
                {"id": lid},
                space_id="sp-1",
            )
        )
    assert repos["task"].deleted_lists == ["l-1"]
    assert "l-b" in repos["task"].lists
    assert len(seen) == 1 and seen[0].origin_instance_id == "peer-a"


async def test_refused_task_save_publishes_nothing(bus, repos, handlers):
    seen = _record(bus, TaskCreated, TaskUpdated)
    repos["task"].rows.claim("t-1", "sp-other")
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_UPDATED,
            {"id": "t-1", "list_id": "list-1", "title": "x"},
            space_id="sp-1",
        )
    )
    assert seen == []


# ─── Pages ──────────────────────────────────────────────────────────


async def test_page_saved_happy_path(repos, handlers):
    await handlers._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_CREATED,
            {
                "id": "p-1",
                "title": "Shopping tips",
                "content": "Buy local",
                "created_by": "u-1",
                "created_at": "2026-04-18T00:00:00+00:00",
                "updated_at": "2026-04-18T00:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    assert len(repos["page"].saved) == 1
    assert repos["page"].saved[0].id == "p-1"
    assert repos["page"].saved[0].space_id == "sp-1"


async def test_page_saved_missing_title_drops(repos, handlers):
    await handlers._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_CREATED,
            {"id": "p-1"},
            space_id="sp-1",
        )
    )
    assert repos["page"].saved == []


class _FakeConflicts:
    """The v_48 engine, recording what the handler asked of it."""

    def __init__(self, mode: str = "member", host: str = "host-iid") -> None:
        from socialhome.services.page_conflict_service import PageMode

        self.mode_ = PageMode(mode)
        self.host = host
        self.sequenced: list[dict] = []
        self.mirrored: list[dict] = []
        self.refused: list[dict] = []
        self.legacy: list[tuple] = []
        self.page_repo = None
        self.page_repo_deletes: list[tuple[str, str]] = []

    async def mode(self, space_id):
        return self.mode_, self.host

    async def sequence(self, **kwargs):
        self.sequenced.append(kwargs)

    async def mirror(self, **kwargs):
        self.mirrored.append(kwargs)

    async def refuse(self, **kwargs):
        self.refused.append(kwargs)

    async def sides(self, space_id, page_id):
        return list(getattr(self, "sides_", ()))

    async def legacy_apply(self, page, incoming, *, space_id):
        self.legacy.append((page.id, incoming.content))

    async def delete_page(self, space_id, page_id, *, deleted_by="", from_instance=""):
        self.page_repo_deletes.append((page_id, deleted_by))
        return await self.page_repo.delete(
            page_id,
            space_id=space_id,
            deleted_by=deleted_by,
            confirmed=from_instance == self.host,
        )


def _page_handlers(bus, repos, conflicts, *, auth=None):
    return SpaceContentInboundHandlers(
        bus=bus,
        authorship=auth or repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        page_conflicts=conflicts,
    )


def _async_value(value):
    async def _get(*_a, **_kw):
        return value

    return _get


def _held(repos, page_id="p-1"):
    """Hold ``page_id`` as a real Page row (the handler reads ``created_by``)."""
    repos["page"].rows.claim(page_id, "sp-1")


_H = "sha256:" + "a" * 64


async def test_the_host_sequences_a_members_proposal(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": "new",
                "actor_user_id": "u-ed",
                "base_seq": 2,
                "base_hash": _H,
            },
            space_id="sp-1",
        )
    )
    (call,) = engine.sequenced
    assert call["proposer_instance"] == "peer-a"
    assert (call["proposal"].base_seq, call["proposal"].base_hash) == (2, _H)
    assert repos["page"].saved == []


async def test_the_host_names_a_proposals_new_files_after_its_household(bus, repos):
    """v_82: a file a proposal adds takes the proposer household's name
    (only it, or the host, can fill that name — never a file of ours it
    learned); the page's own files — current, an open side, a version in
    its history — keep theirs; a reserved name is dropped. The answer names
    the proposal as sent, so the proposer settles its draft."""
    from socialhome.domain.page import PageVersion
    from socialhome.services.inbound_media_store import space_direct_media_name
    from socialhome.services.page_conflict_service import Proposal

    engine = _FakeConflicts("host", host="self")
    engine.sides_ = [
        SimpleNamespace(content="![s](api/media/side.webp)", cover_image_url=None)
    ]
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    held_row = repos["page"].rows.row("p-1")
    held_row.content = "![k](api/media/k.webp)"
    held_row.cover_image_url = "api/media/cover.webp"
    repos["page"].get = _async_value(held_row)
    repos["page"].versions[("p-1", "sp-1")] = [
        PageVersion(
            id="v1",
            page_id="p-1",
            version=1,
            title="T",
            content="![o](api/media/old.webp)",
            edited_by="u",
            edited_at="2026-01-01",
        )
    ]
    sent = (
        "![k](api/media/k.webp) ![s](api/media/side.webp) "
        "![o](/api/media/old.webp) ![n](api/media/n.webp) "
        "![d](api/media/dm-x.webp)"
    )
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": sent,
                "cover_image_url": "api/media/cover.webp",
                "actor_user_id": "u-ed",
                "base_seq": 2,
            },
            space_id="sp-1",
        )
    )
    (call,) = engine.sequenced
    proposal = call["proposal"]
    n = space_direct_media_name("sp-1", "peer-a", "n.webp")
    assert proposal.content == (
        "![k](api/media/k.webp) ![s](api/media/side.webp) "
        f"![o](/api/media/old.webp) ![n](api/media/{n}) ![d]()"
    )
    assert proposal.cover_image_url == "api/media/cover.webp"
    as_sent = Proposal(
        title="T",
        content=sent,
        cover_image_url="api/media/cover.webp",
        actor_user_id="u-ed",
        base_seq=2,
    )
    assert proposal.answers == as_sent.hash


class _ProposalSink:
    """The GFS fetcher as the host uses it for a proposal's files."""

    def __init__(self) -> None:
        self.proposed: list[tuple] = []
        self.kept = 0

    def localize_proposal(self, space_id, raw_refs, added, *, item_id, origin):
        self.proposed.append((space_id, raw_refs, dict(added), item_id, origin))
        return SpaceMediaLocalization(refs=(object(),))

    async def keep(self, loc, *, prefetch=True):
        self.kept += 1
        return []


def _link_joined_host(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    sink = _ProposalSink()
    h.attach_gfs_media(sink)  # type: ignore[arg-type]
    _held(repos)
    held_row = repos["page"].rows.row("p-1")
    held_row.content = "![k](api/media/k.webp)"
    held_row.cover_image_url = None
    repos["page"].get = _async_value(held_row)
    return h, engine, sink


_PROPOSED = "![k](api/media/k.webp) ![a](api/media/a.webp) ![b](api/media/b.webp)"
_DESCRIBED = {
    name: {"blob_id": c * 64, "suite": "s", "epoch": 1, "size": 9}
    for name, c in (("a.webp", "a"), ("b.webp", "b"), ("k.webp", "c"))
}


def _proposal_payload(*, refs=None, **over):
    return {
        "id": "p-1",
        "title": "T",
        "content": _PROPOSED,
        "actor_user_id": "u-ed",
        "base_seq": 2,
        "media_refs": refs or _DESCRIBED,
        **over,
    }


async def test_a_link_joined_proposers_new_files_are_fetched_by_the_host(bus, repos):
    """v_82 (members equal): a proposer reached only through a GFS can't
    push bytes; the descriptor inside its envelope-signed proposal makes the
    host fetch each file it ADDS under the proposer's own name — the name
    the renamed page shows — bound to the authenticated sender. The page's
    own file (k) is not fetched."""
    from socialhome.services.inbound_media_store import space_direct_media_name

    h, engine, sink = _link_joined_host(bus, repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            _proposal_payload(),
            space_id="sp-1",
        )
    )
    (call,) = engine.sequenced
    a = space_direct_media_name("sp-1", "peer-a", "a.webp")
    b = space_direct_media_name("sp-1", "peer-a", "b.webp")
    assert f"api/media/{a}" in call["proposal"].content
    assert sink.proposed == [
        ("sp-1", _DESCRIBED, {"a.webp": a, "b.webp": b}, "p-1", "peer-a")
    ]
    assert sink.kept == 1


async def test_a_descriptor_naming_another_households_file_fetches_nothing(bus, repos):
    """A proposal repeating a file the page shows (another household's
    ``sd-`` file) and describing it: that file is the page's own — never
    fetched, never refilled from the proposer's blob."""
    from socialhome.services.inbound_media_store import space_direct_media_name

    h, _engine, sink = _link_joined_host(bus, repos)
    theirs = space_direct_media_name("sp-1", "peer-b", "f.webp")
    held_row = await repos["page"].get("p-1")
    held_row.content = f"![f](api/media/{theirs})"
    content = f"![f](api/media/{theirs})"
    refs = {theirs: {"blob_id": "e" * 64, "suite": "s", "epoch": 1, "size": 9}}
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            _proposal_payload(content=content, refs=refs),
            space_id="sp-1",
        )
    )
    assert sink.proposed == []


async def test_the_host_refuses_a_proposal_over_the_page_file_cap(bus, repos):
    """Every household ships and describes a whole version: a proposal
    showing more than MAX_PAGE_FILES files (only a pre-v_82 editor sends
    one) is refused, never sequenced."""
    from socialhome.domain.space_media_ref import MAX_PAGE_FILES

    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    many = " ".join(f"![p](api/media/p{i}.webp)" for i in range(MAX_PAGE_FILES + 1))
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": many,
                "actor_user_id": "u-ed",
                "base_seq": 2,
            },
            space_id="sp-1",
        )
    )
    assert engine.sequenced == []
    (refusal,) = engine.refused
    assert refusal["reason"] == "access"


async def test_a_proposal_without_new_files_is_sequenced_as_sent(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_CREATED,
            {
                "id": "p-new",
                "title": "T",
                "content": "words only",
                "actor_user_id": "u-ed",
                "created_by": "u-ed",
                "base_seq": 0,
            },
            space_id="sp-1",
        )
    )
    for call in engine.sequenced:
        assert call["proposal"].answers == ""


async def test_the_host_refuses_an_access_refused_proposal(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine, auth=_AllowAuthorship(access=False))
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-1", "title": "T", "content": "x", "base_seq": 1},
            space_id="sp-1",
        )
    )
    assert engine.sequenced == []
    (refusal,) = engine.refused
    assert refusal["reason"] == "access" and refusal["proposer_instance"] == "peer-a"


async def test_the_host_answers_gone_for_an_unknown_page(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-9", "title": "T", "content": "x", "base_seq": 3},
            space_id="sp-1",
        )
    )
    assert [r["reason"] for r in engine.refused] == ["gone"]


@pytest.mark.parametrize(
    "bad", [{"base_seq": -1}, {"base_seq": 1, "base_hash": "nope"}, {"resolves": "x"}]
)
async def test_the_host_refuses_a_malformed_proposal_bad_base(bus, repos, bad):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-1", "title": "T", "content": "x", **bad},
            space_id="sp-1",
        )
    )
    assert engine.sequenced == []
    assert [r["reason"] for r in engine.refused] == ["bad_base"]


async def test_the_host_ignores_a_replay_of_a_held_page(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    for et, extra in (
        (FederationEventType.SPACE_PAGE_CREATED, {}),
        (FederationEventType.SPACE_PAGE_UPDATED, {"seq": 3}),
    ):
        await h._on_page_saved(
            _event(
                et,
                {"id": "p-1", "title": "T", "content": "x", **extra},
                space_id="sp-1",
            )
        )
    assert engine.sequenced == [] and engine.refused == []


async def test_the_host_refuses_an_unbound_actor(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine, auth=_AllowAuthorship(answer=False))
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": "x",
                "base_seq": 1,
                "actor_user_id": "u-x",
            },
            space_id="sp-1",
        )
    )
    assert engine.sequenced == []
    assert [r["reason"] for r in engine.refused] == ["access"]


async def test_the_host_sends_no_refusal_for_a_held_write(bus, repos):
    class _Holds(_AllowAuthorship):
        async def hold_or_refuse(self, event, *, space_id, what, row_id, user_id):
            return True

    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine, auth=_Holds(answer=False))
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": "x",
                "base_seq": 1,
                "actor_user_id": "u-new",
            },
            space_id="sp-1",
        )
    )
    assert engine.sequenced == [] and engine.refused == []


async def test_the_host_takes_no_host_version(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "seq": 9,
                "sequenced": {
                    "proposer_instance": "x",
                    "proposal_hash": _H,
                    "outcome": "applied",
                },
            },
            space_id="sp-1",
        )
    )
    assert engine.sequenced == [] and engine.mirrored == []


async def test_a_member_mirrors_the_hosts_version(bus, repos):
    engine = _FakeConflicts("member", host="peer-a")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-1", "title": "T", "content": "x", "seq": 4, "conflict": []},
            space_id="sp-1",
        )
    )
    (call,) = engine.mirrored
    assert call["version"].seq == 4


async def test_a_member_mirrors_a_stateless_refusal(bus, repos):
    engine = _FakeConflicts("member", host="peer-a")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "seq": 0,
                "sequenced": {
                    "proposer_instance": "self",
                    "proposal_hash": _H,
                    "outcome": "refused",
                    "reason": "gone",
                },
            },
            space_id="sp-1",
        )
    )
    (call,) = engine.mirrored
    assert not call["version"].has_state


async def test_a_member_ignores_a_malformed_host_version(bus, repos):
    engine = _FakeConflicts("member", host="peer-a")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-1", "title": "T", "content": "x", "seq": "nine"},
            space_id="sp-1",
        )
    )
    assert engine.mirrored == []


async def test_a_member_ignores_another_members_version_of_a_held_page(bus, repos):
    engine = _FakeConflicts("member", host="host-iid")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-1", "title": "T", "content": "forged", "seq": 99},
            space_id="sp-1",
        )
    )
    assert engine.mirrored == [] and repos["page"].saved == []


async def test_a_member_stores_another_members_new_page_unsequenced(bus, repos):
    engine = _FakeConflicts("member", host="host-iid")
    h = _page_handlers(bus, repos, engine)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_CREATED,
            {"id": "p-9", "title": "T", "content": "x", "created_by": "u-1", "seq": 99},
            space_id="sp-1",
        )
    )
    (saved,) = repos["page"].saved
    assert (saved.id, saved.seq) == ("p-9", 0)
    # … but not an update of a page it never held.
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-8", "title": "T", "content": "x"},
            space_id="sp-1",
        )
    )
    assert len(repos["page"].saved) == 1


async def test_under_a_legacy_host_a_held_page_is_last_write_wins(bus, repos):
    engine = _FakeConflicts("legacy", host="host-iid")
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {"id": "p-1", "title": "T", "content": "lww"},
            space_id="sp-1",
        )
    )
    assert engine.legacy == [("p-1", "lww")]


async def test_the_host_answers_gone_for_a_page_deleted_here(bus, repos):
    engine = _FakeConflicts("host", host="self")
    h = _page_handlers(bus, repos, engine)
    repos["page"].tombstones[("p-9", "sp-1")] = "u-del"
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_CREATED,
            {
                "id": "p-9",
                "title": "T",
                "content": "x",
                "base_seq": 0,
                "created_by": "u-1",
                "actor_user_id": "u-1",
            },
            space_id="sp-1",
        )
    )
    assert engine.sequenced == []
    assert [r["reason"] for r in engine.refused] == ["gone"]


async def test_a_member_never_takes_a_page_deleted_here(bus, repos):
    engine = _FakeConflicts("member", host="host-iid")
    h = _page_handlers(bus, repos, engine)
    repos["page"].tombstones[("p-9", "sp-1")] = ""
    for sender in ("host-iid", "peer-a"):
        await h._on_page_saved(
            _event(
                FederationEventType.SPACE_PAGE_CREATED,
                {"id": "p-9", "title": "T", "content": "x", "created_by": "u-1"},
                from_instance=sender,
                space_id="sp-1",
            )
        )
    assert engine.mirrored == [] and repos["page"].saved == []


async def test_a_page_delete_tombstones_under_the_engine_with_the_deleter(bus, repos):
    engine = _FakeConflicts("member", host="host-iid")
    engine.page_repo = repos["page"]
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_deleted(
        _event(
            FederationEventType.SPACE_PAGE_DELETED,
            {"id": "p-1", "actor_user_id": "u-del"},
            space_id="sp-1",
        )
    )
    assert engine.page_repo_deletes == [("p-1", "u-del")]
    assert repos["page"].tombstones == {("p-1", "sp-1"): "u-del"}


async def test_a_hosts_delete_of_an_unseen_bound_page_leaves_a_stub(bus, repos):
    from socialhome.federation.owner_bound_id import (
        SPACE_PAGE_KIND,
        mint_owner_bound_id,
    )

    engine = _FakeConflicts("member", host="host-iid")
    h = _page_handlers(bus, repos, engine)
    bound = mint_owner_bound_id(SPACE_PAGE_KIND, space_id="sp-1", owner_user_id="u-1")
    payload = {"id": bound, "created_by": "u-1", "actor_user_id": "u-del"}
    # A member's delete of an unseen page, or an unbound id: no stub.
    await h._on_page_deleted(
        _event(FederationEventType.SPACE_PAGE_DELETED, payload, space_id="sp-1")
    )
    await h._on_page_deleted(
        _event(
            FederationEventType.SPACE_PAGE_DELETED,
            {**payload, "id": "legacy"},
            from_instance="host-iid",
            space_id="sp-1",
        )
    )
    assert repos["page"].tombstones == {}
    for _ in range(2):  # the second is a no-op
        await h._on_page_deleted(
            _event(
                FederationEventType.SPACE_PAGE_DELETED,
                payload,
                from_instance="host-iid",
                space_id="sp-1",
            )
        )
    assert repos["page"].tombstones == {(bound, "sp-1"): "u-del"}


async def test_the_host_rebroadcasts_a_member_delete_it_accepts(bus, repos):
    from socialhome.domain.events import PageDeleted

    seen: list = []

    async def _on(e):
        seen.append(e)

    bus.subscribe(PageDeleted, _on)
    engine = _FakeConflicts("host", host="self")
    engine.page_repo = repos["page"]
    h = _page_handlers(bus, repos, engine)
    _held(repos)
    await h._on_page_deleted(
        _event(
            FederationEventType.SPACE_PAGE_DELETED,
            {"id": "p-1", "actor_user_id": "u-del"},
            space_id="sp-1",
        )
    )
    assert [(e.page_id, e.actor_user_id) for e in seen] == [("p-1", "u-del")]


async def test_a_members_delete_from_the_host_skips_the_gates_and_is_final(bus, repos):
    engine = _FakeConflicts("member", host="host-iid")
    engine.page_repo = repos["page"]
    h = _page_handlers(bus, repos, engine, auth=_AllowAuthorship(access=False))
    _held(repos)
    await h._on_page_deleted(
        _event(
            FederationEventType.SPACE_PAGE_DELETED,
            {"id": "p-1", "actor_user_id": "u-elsewhere"},
            from_instance="host-iid",
            space_id="sp-1",
        )
    )
    assert repos["page"].confirmed == {("p-1", "sp-1")}


async def test_page_deleted(repos, handlers):
    repos["page"].rows.claim("p-1", "sp-1")
    await handlers._on_page_deleted(
        _event(
            FederationEventType.SPACE_PAGE_DELETED,
            {"id": "p-1"},
            space_id="sp-1",
        )
    )
    assert repos["page"].deleted == ["p-1"]


# ─── Stickies ───────────────────────────────────────────────────────


async def test_sticky_saved_happy_path(repos, handlers):
    await handlers._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_CREATED,
            {
                "id": "s-1",
                "author": "u-1",
                "content": "Remember to water plants",
                "color": "pink",
                "position_x": 100.0,
                "position_y": 50.0,
            },
            space_id="sp-1",
        )
    )
    assert len(repos["sticky"].saved) == 1
    assert repos["sticky"].saved[0].id == "s-1"


async def test_sticky_saved_missing_content_drops(repos, handlers):
    await handlers._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_CREATED,
            {"id": "s-1", "author": "u-1"},
            space_id="sp-1",
        )
    )
    assert repos["sticky"].saved == []


async def test_sticky_deleted(repos, handlers):
    repos["sticky"].rows.claim("s-1", "sp-1")
    await handlers._on_sticky_deleted(
        _event(
            FederationEventType.SPACE_STICKY_DELETED,
            {"id": "s-1"},
            space_id="sp-1",
        )
    )
    assert repos["sticky"].deleted == ["s-1"]


async def test_sticky_saved_non_hex_color_falls_back_to_default(repos, handlers):
    """A peer's ``color`` is rendered as CSS — never store ``url(...)``."""
    for i, color in enumerate(
        ("url(https://evil.example/t.png)", "red;x:y", "yellow", 5, None)
    ):
        await handlers._on_sticky_saved(
            _event(
                FederationEventType.SPACE_STICKY_CREATED,
                {"id": f"s-c{i}", "author": "u-1", "content": "x", "color": color},
                space_id="sp-1",
            )
        )
    assert [s.color for s in repos["sticky"].saved] == [DEFAULT_STICKY_COLOR] * 5


async def test_sticky_saved_valid_hex_round_trips(repos, handlers):
    await handlers._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_CREATED,
            {"id": "s-h", "author": "u-1", "content": "x", "color": "#ffd6e0"},
            space_id="sp-1",
        )
    )
    assert repos["sticky"].saved[0].color == "#FFD6E0"


async def test_sticky_saved_coordinates_clamped_and_overflow_safe(repos, handlers):
    await handlers._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_CREATED,
            {
                "id": "s-p",
                "author": "u-1",
                "content": "x",
                "position_x": 10**400,
                "position_y": 9999.0,
            },
            space_id="sp-1",
        )
    )
    s = repos["sticky"].saved[0]
    assert (s.position_x, s.position_y) == (0.0, 700.0)


async def test_sticky_saved_content_sanitised_and_truncated_with_warning(
    repos, handlers, caplog
):
    with caplog.at_level("WARNING"):
        await handlers._on_sticky_saved(
            _event(
                FederationEventType.SPACE_STICKY_CREATED,
                {"id": "s-l", "author": "u-1", "content": "\u202e" + "y" * 3000},
                space_id="sp-1",
            )
        )
    assert repos["sticky"].saved[0].content == "y" * MAX_STICKY_CONTENT_LENGTH
    assert any("truncat" in r.message for r in caplog.records)


async def test_sticky_saved_invisible_content_drops(repos, handlers):
    await handlers._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_CREATED,
            {"id": "s-i", "author": "u-1", "content": "\u202e\u200b\x00"},
            space_id="sp-1",
        )
    )
    assert repos["sticky"].saved == []


# ─── Calendar events ────────────────────────────────────────────────


async def test_calendar_saved_happy_path(repos, handlers):
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-1",
                "calendar_id": "cal-1",
                "summary": "Weekly sync",
                "created_by": "u-1",
                "start": "2026-04-18T10:00:00+00:00",
                "end": "2026-04-18T11:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    assert len(repos["calendar"].saved) == 1
    sp, ev = repos["calendar"].saved[0]
    assert sp == "sp-1"
    assert ev.id == "e-1"


@pytest.mark.parametrize(
    ("wire", "stored"), [(12, 12), (0, 0), (None, None), (-1, None), ("9", None)]
)
async def test_calendar_saved_keeps_the_capacity(repos, handlers, wire, stored):
    """The per-occurrence cap travels with the event; a member household
    reads it on RSVPs. Anything but a non-negative integer is no cap."""
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-cap",
                "calendar_id": "cal-1",
                "summary": "Workshop",
                "created_by": "u-1",
                "start": "2026-04-18T10:00:00+00:00",
                "end": "2026-04-18T11:00:00+00:00",
                "capacity": wire,
            },
            space_id="sp-1",
        )
    )
    _sp, ev = repos["calendar"].saved[0]
    assert ev.capacity == stored


async def test_calendar_saved_without_a_capacity_keeps_the_held_one(repos, handlers):
    """An older sender — or a moderation release, which carries no cap —
    leaves the held cap alone instead of clearing it."""
    base = {
        "id": "e-keep",
        "calendar_id": "cal-1",
        "summary": "Workshop",
        "created_by": "u-1",
        "start": "2026-04-18T10:00:00+00:00",
        "end": "2026-04-18T11:00:00+00:00",
    }
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {**base, "capacity": 8},
            space_id="sp-1",
        )
    )
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            {**base, "summary": "Workshop II"},
            space_id="sp-1",
        )
    )
    _sp, ev = repos["calendar"].saved[-1]
    assert (ev.summary, ev.capacity) == ("Workshop II", 8)


async def test_calendar_saved_missing_end_drops(repos, handlers):
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-1",
                "calendar_id": "cal-1",
                "summary": "X",
                "created_by": "u-1",
                "start": "2026-04-18T10:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    assert repos["calendar"].saved == []


async def test_calendar_deleted(repos, handlers):
    repos["calendar"]._events["e-1"] = (
        "sp-1",
        SimpleNamespace(created_by="u-author", summary="Picnic", rrule=None),
    )
    await handlers._on_calendar_deleted(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            {"id": "e-1"},
            space_id="sp-1",
        )
    )
    assert repos["calendar"].deleted == ["e-1"]


async def test_calendar_deleted_publishes_space_scoped_bus_event(bus, repos, handlers):
    """The local CalendarEventDeleted carries the space so the WS frame
    fans out to that space's members — never to the whole household."""
    seen: list = []

    async def _capture(evt):
        seen.append(evt)

    bus.subscribe(CalendarEventDeleted, _capture)
    repos["calendar"]._events["e-1"] = (
        "sp-1",
        SimpleNamespace(created_by="u-author", summary="Picnic", rrule=None),
    )
    await handlers._on_calendar_deleted(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            {"id": "e-1"},
            space_id="sp-1",
        )
    )
    assert [(e.event_id, e.space_id) for e in seen] == [("e-1", "sp-1")]


async def test_calendar_inbound_publishes_bus_event(bus, repos, handlers):
    """Inbound SPACE_CALENDAR_EVENT_CREATED publishes CalendarEventCreated
    on the local bus so the calendar→feed bridge fires (Phase B)."""
    from socialhome.domain.events import CalendarEventCreated

    received: list = []

    async def _capture(evt):
        received.append(evt)

    bus.subscribe(CalendarEventCreated, _capture)
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-fed",
                "calendar_id": "cal-1",
                "summary": "Federated event",
                "created_by": "u-remote",
                "start": "2026-09-01T18:00:00+00:00",
                "end": "2026-09-01T20:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    assert len(received) == 1
    assert received[0].event.id == "e-fed"


class _RtUsers:
    """This household's people: u-member sits in sp-1, u-outsider does not."""

    async def list_active(self):
        return [
            User(user_id=uid, username=uid, display_name=uid)
            for uid in ("u-member", "u-outsider")
        ]

    async def list_blockers(self, blocked_user_id):
        return frozenset()


class _RtSpaces:
    async def get(self, space_id):
        return object() if space_id == "sp-1" else None

    async def list_local_member_user_ids(self, space_id):
        return ["u-member"] if space_id == "sp-1" else []


class _RtSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send_text(self, msg):
        self.sent.append(msg.decode())


async def test_a_peer_named_calendar_id_never_widens_the_frame_audience(
    bus, repos, handlers
):
    """A space event's calendar is its space, whatever ``calendar_id`` the
    sender wrote: realtime routes a calendar frame by it and falls back to
    the whole household for an id that is no space, so a writer household
    sending ``calendar_id: "x"`` used to push the event's full wire to this
    household's non-members. Created and updated both reach members only."""
    ws = WebSocketManager()
    RealtimeService(bus, ws, user_repo=_RtUsers(), space_repo=_RtSpaces()).wire()
    member, outsider = _RtSocket(), _RtSocket()
    await ws.register("u-member", member)
    await ws.register("u-outsider", outsider)
    base = {
        "id": "e-leak",
        "calendar_id": "x",
        "summary": "Members only",
        "created_by": "u-remote",
        "actor_user_id": "u-remote",
        "start": "2026-09-01T18:00:00+00:00",
        "end": "2026-09-01T20:00:00+00:00",
    }
    await handlers._on_calendar_saved(
        _event(FederationEventType.SPACE_CALENDAR_EVENT_CREATED, base, space_id="sp-1")
    )
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            {**base, "summary": "Members only, moved"},
            space_id="sp-1",
        )
    )
    assert any("calendar.created" in m for m in member.sent)
    assert any("calendar.updated" in m for m in member.sent)
    assert outsider.sent == []


async def test_calendar_inbound_edit_publishes_updated_with_actor_and_changes(
    bus, repos, handlers
):
    """Regression (live finding #3): an edit made in another household
    published nothing locally, so this household's people who were coming
    never heard the event moved. It now publishes ``CalendarEventUpdated``
    with the material changes and the payload's actor."""
    received: list = []

    async def _capture(evt):
        received.append(evt)

    bus.subscribe(CalendarEventUpdated, _capture)
    base = {
        "id": "e-fed",
        "calendar_id": "sp-1",
        "summary": "Flea market",
        "created_by": "u-remote",
        "actor_user_id": "u-remote",
        "start": "2026-09-01T18:00:00+00:00",
        "end": "2026-09-01T20:00:00+00:00",
    }
    await handlers._on_calendar_saved(
        _event(FederationEventType.SPACE_CALENDAR_EVENT_CREATED, base, space_id="sp-1")
    )
    assert received == []  # a create is CalendarEventCreated, not an update
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            {**base, "start": "2026-09-01T19:00:00+00:00", "description": "cash"},
            space_id="sp-1",
        )
    )
    (updated,) = received
    assert updated.event.id == "e-fed"
    assert updated.material_changes == ("start",)
    assert updated.actor_user_id == "u-remote"


async def test_calendar_inbound_delete_carries_the_still_coming_cohort(
    bus, repos, handlers
):
    """Regression (live finding #3): the inbound cancel published no cohort,
    so nobody here was told. The cohort is captured before the RSVP rows go
    with the event; a declined answer is not in it."""
    seen: list = []

    async def _capture(evt):
        seen.append(evt)

    bus.subscribe(CalendarEventDeleted, _capture)
    repos["calendar"]._events["e-1"] = (
        "sp-1",
        SimpleNamespace(created_by="u-author", summary="Picnic", rrule=None),
    )
    for uid, status in (
        ("u-going", "going"),
        ("u-maybe", "maybe"),
        ("u-no", "declined"),
    ):
        repos["calendar"].rsvps[("e-1", uid, "occ")] = CalendarRSVP(
            event_id="e-1",
            user_id=uid,
            status=status,
            updated_at="2026-09-01T00:00:00+00:00",
            occurrence_at="occ",
        )
    await handlers._on_calendar_deleted(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            {"id": "e-1", "actor_user_id": "u-author"},
            space_id="sp-1",
        )
    )
    (deleted,) = seen
    assert deleted.summary == "Picnic"
    assert deleted.actor_user_id == "u-author"
    assert set(deleted.notify_user_ids) == {"u-going", "u-maybe"}


# ─── RSVP federation (Phase A) ─────────────────────────────────────────


async def test_rsvp_updated_applies_when_event_present(repos, handlers):
    """RSVP arriving after the event lands → applied directly."""
    seed = datetime(2026, 4, 18, 10, 0, tzinfo=UTC)
    repos["calendar"]._events["e-known"] = (
        "sp-1",
        CalendarEvent(
            id="e-known",
            calendar_id="cal-1",
            summary="x",
            start=seed,
            end=seed,
            created_by="u-1",
        ),
    )
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-known",
                "user_id": "u-2",
                "occurrence_at": seed.isoformat(),
                "status": "going",
                "updated_at": "2026-04-15T00:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    key = ("e-known", "u-2", seed.isoformat())
    assert key in repos["calendar"].rsvps
    assert repos["calendar"].rsvps[key].status == "going"


async def test_a_delayed_older_rsvp_never_overwrites_a_newer_one(repos, handlers):
    """Answers apply by their sender's stamp, not by arrival: an older
    answer (or withdrawal) that arrives after a newer one changes nothing,
    and is not buffered to come back later."""
    seed = datetime(2099, 4, 18, 10, 0, tzinfo=UTC)
    repos["calendar"]._events["e-lww"] = (
        "sp-1",
        CalendarEvent(
            id="e-lww",
            calendar_id="sp-1",
            summary="x",
            start=seed,
            end=seed,
            created_by="u-1",
        ),
    )

    def answer(et, status, stamp):
        body = {
            "event_id": "e-lww",
            "user_id": "u-2",
            "occurrence_at": seed.isoformat(),
            "updated_at": stamp,
        }
        if status:
            body["status"] = status
        return _event(et, body, space_id="sp-1")

    await handlers._on_rsvp_updated(
        answer(FederationEventType.SPACE_RSVP_UPDATED, "going", "2026-11-10T12:00:00Z")
    )
    await handlers._on_rsvp_updated(
        answer(
            FederationEventType.SPACE_RSVP_UPDATED, "declined", "2026-11-10T11:00:00Z"
        )
    )
    assert repos["calendar"].buffer == {}
    await handlers._on_rsvp_deleted(
        answer(FederationEventType.SPACE_RSVP_DELETED, None, "2026-11-10T11:30:00Z")
    )
    key = ("e-lww", "u-2", seed.isoformat())
    assert repos["calendar"].rsvps[key].status == "going"
    assert repos["calendar"].buffer == {}
    # The withdrawal's stamp rides to the buffer drop (older rows only).
    assert repos["calendar"].dropped == ["2026-11-10T11:30:00Z"]


async def test_an_organisers_settling_write_cannot_pin_an_answer_ahead(repos, handlers):
    """Fable L1: a write another household makes on a member's answer (here
    the organiser approving a request) is authorised by the transition, not
    by its stamp — a stamp ahead of our clock is capped at now (and kept
    after the request it settles), so the member's own later answer still
    wins. Only the member's own household gets the clock-skew allowance."""
    seed = datetime(2099, 4, 18, 10, 0, tzinfo=UTC)
    repos["calendar"]._events["e-cap"] = (
        "sp-1",
        CalendarEvent(
            id="e-cap",
            calendar_id="sp-1",
            summary="x",
            start=seed,
            end=seed,
            created_by="u-org",
            capacity=3,
        ),
    )
    key = ("e-cap", "u-2", seed.isoformat())
    repos["calendar"].rsvps[key] = CalendarRSVP(
        event_id="e-cap",
        user_id="u-2",
        status="requested",
        updated_at="2026-11-10T12:00:00+00:00",
        occurrence_at=seed.isoformat(),
    )
    auth = repos["auth"]
    own = auth.acts_for

    async def organiser_only(event, space_id, user_id, *, any_role=False):
        await own(event, space_id, user_id, any_role=any_role)
        return user_id == "u-org"

    auth.acts_for = organiser_only
    now = datetime.now(UTC)
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-cap",
                "user_id": "u-2",
                "occurrence_at": seed.isoformat(),
                "status": "going",
                "updated_at": (now + timedelta(seconds=299)).isoformat(),
            },
            space_id="sp-1",
        )
    )
    approved = repos["calendar"].rsvps[key]
    assert approved.status == "going"
    assert datetime.fromisoformat(approved.updated_at) <= datetime.now(UTC)
    # The member's own change of mind a moment later wins.
    auth.acts_for = own
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-cap",
                "user_id": "u-2",
                "occurrence_at": seed.isoformat(),
                "status": "declined",
                "updated_at": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
            },
            space_id="sp-1",
        )
    )
    assert repos["calendar"].rsvps[key].status == "declined"


async def test_rsvp_updated_buffers_when_event_missing(repos, handlers):
    """RSVP arriving before its event → goes to the pending buffer."""
    occ = "2026-05-01T18:00:00+00:00"
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-future",
                "user_id": "u-2",
                "occurrence_at": occ,
                "status": "going",
                "updated_at": "2026-04-30T00:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    # No live RSVP row yet
    assert repos["calendar"].rsvps == {}
    # Buffered
    assert ("e-future", "u-2", occ) in repos["calendar"].buffer


async def test_calendar_event_arrival_flushes_buffer(repos, handlers):
    """When the event finally arrives, _on_calendar_saved flushes its buffer."""
    occ = "2026-05-15T18:00:00+00:00"
    # Buffer an orphan RSVP first.
    await repos["calendar"].buffer_pending_rsvp(
        event_id="e-late",
        user_id="u-9",
        occurrence_at=occ,
        status="going",
        updated_at="2026-05-10T00:00:00+00:00",
        space_id="sp-1",
    )
    # Event arrives.
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-late",
                "calendar_id": "cal-1",
                "summary": "Game night",
                "created_by": "u-1",
                "start": "2026-05-15T18:00:00+00:00",
                "end": "2026-05-15T20:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    # Flush was called and the RSVP applied.
    assert repos["calendar"].flush_calls == ["e-late"]
    assert ("e-late", "u-9", occ) in repos["calendar"].rsvps


async def test_rsvp_deleted_with_event_present(repos, handlers):
    """SPACE_RSVP_DELETED removes the live row when the event is local."""
    from socialhome.domain.calendar import CalendarEvent, CalendarRSVP

    seed = datetime(2026, 5, 20, tzinfo=UTC)
    repos["calendar"]._events["e-rm"] = (
        "sp-1",
        CalendarEvent(
            id="e-rm",
            calendar_id="cal-1",
            summary="Dinner",
            start=seed,
            end=seed,
            created_by="u-1",
        ),
    )
    occ = seed.isoformat()
    repos["calendar"].rsvps[("e-rm", "u-2", occ)] = CalendarRSVP(
        event_id="e-rm",
        user_id="u-2",
        status="going",
        updated_at="2026-05-19T00:00:00+00:00",
        occurrence_at=occ,
    )
    await handlers._on_rsvp_deleted(
        _event(
            FederationEventType.SPACE_RSVP_DELETED,
            {
                "event_id": "e-rm",
                "user_id": "u-2",
                "occurrence_at": occ,
                "updated_at": "2026-05-21T00:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    assert ("e-rm", "u-2", occ) not in repos["calendar"].rsvps


async def test_rsvp_updated_invalid_status_drops(repos, handlers):
    """Unknown status values are ignored — no buffer, no live row."""
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-1",
                "user_id": "u-1",
                "occurrence_at": "2026-04-01T00:00:00+00:00",
                "status": "tentative",  # not in RSVPStatus.ALL
                "updated_at": "now",
            },
        )
    )
    assert repos["calendar"].rsvps == {}
    assert repos["calendar"].buffer == {}


# ─── Polls ──────────────────────────────────────────────────────────


def _poll_created(post_id="p-new", **over):
    return _event(
        FederationEventType.SPACE_POLL_CREATED,
        {
            "post_id": post_id,
            "question": " Which? ",
            "allow_multiple": True,
            "closes_at": "2030-01-01T00:00:00+00:00",
            "options": _opts(post_id),
            **over,
        },
        space_id="sp-1",
    )


async def test_poll_created_stores_the_definition_and_tells_the_spa(
    repos, handlers, bus
):
    seen: list[PollCreated] = []

    async def _keep(event: PollCreated) -> None:
        seen.append(event)

    bus.subscribe(PollCreated, _keep)
    repos["poll"].no_poll.add("p-new")
    await handlers._on_poll_created(_poll_created())
    assert repos["poll"].created == [
        {
            "post_id": "p-new",
            "question": "Which?",
            "closes_at": "2030-01-01T00:00:00+00:00",
            "allow_multiple": True,
            "options": _opts("p-new"),
        }
    ]
    assert [(e.post_id, e.space_id, e.origin_instance_id) for e in seen] == [
        ("p-new", "sp-1", "peer-a")
    ]
    assert seen[0].options == tuple(_opts("p-new"))


async def test_poll_created_for_a_held_poll_changes_nothing(repos, handlers, bus):
    """A re-send / a resume replay: the poll is kept, nobody is told again."""
    seen: list[PollCreated] = []

    async def _keep(event: PollCreated) -> None:
        seen.append(event)

    bus.subscribe(PollCreated, _keep)
    await handlers._on_poll_created(_poll_created("p-1"))
    assert repos["poll"].created == [] and seen == []


@pytest.mark.parametrize(
    "over",
    [
        {"post_id": ""},
        {"question": "  "},
        {"question": "q" * 501},
        {"options": None},
        {"options": _opts("p-new")[:1]},
        # Ids of another post: a poll only ever carries its own post's.
        {"options": _opts("p-other")},
        {"closes_at": 5},
        {"closes_at": "soon"},
        {"closes_at": "2030-01-01T00:00:00+00:00".ljust(41)},
        {"allow_multiple": 1},
    ],
)
async def test_poll_created_without_a_usable_definition_drops(repos, handlers, over):
    """An older sender's event carried no options: nothing to keep."""
    repos["poll"].no_poll.add("p-new")
    await handlers._on_poll_created(_poll_created(**over))
    assert repos["poll"].created == []


@pytest.mark.parametrize(
    ("handler", "payload"),
    [
        ("_on_poll_created", {"question": "q", "options": _opts("p-bot")}),
        ("_on_schedule_created", {"title": "t", "slots": [{"id": "s"}]}),
    ],
)
async def test_nobody_hangs_a_poll_on_a_bot_post(repos, handlers, handler, payload):
    """``may_author`` admits the system author from any household (a bot's
    post is relayed by anyone) — so a system post takes no poll at all."""
    repos["poll"].no_poll.add("p-bot")
    repos["post"].author["p-bot"] = SYSTEM_AUTHOR
    await getattr(handlers, handler)(
        _event(
            FederationEventType.SPACE_POLL_CREATED,
            {"post_id": "p-bot", **payload},
            space_id="sp-1",
        )
    )
    assert repos["poll"].created == [] and repos["poll"].scheduled == []
    assert "p-bot" in repos["auth"].refusals
    assert ("may_author", "sp-1", SYSTEM_AUTHOR) not in repos["auth"].calls


async def test_poll_created_cross_space_is_refused(repos, handlers, caplog):
    repos["poll"].no_poll.add("p-b")
    repos["post"].post_space["p-b"] = "sp-b"
    repos["poll"].post_space["p-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_poll_created(_poll_created("p-b"))
    assert repos["poll"].created == []
    assert "is not in space sp-1" in caplog.text


async def test_poll_created_the_repo_refuses_is_logged(repos, handlers, caplog):
    """The post is this space's by the pre-read, the write disagrees (a
    racing delete, an option id another poll owns): refused, logged."""
    repos["poll"].no_poll.add("p-new")
    repos["poll"].post_space["p-new"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_poll_created(_poll_created())
    assert repos["poll"].created == []
    assert "is not in space sp-1" in caplog.text


async def test_poll_events_ahead_of_their_parent_wait_for_it(repos, bus):
    """The definition waits for its post; a vote and a close wait for the
    post, or — the post held — for its poll. Each replays through
    ``FederationService.replay_held``."""
    held: list[tuple[str, str, str]] = []

    class _Buffer:
        def hold(self, *, space_id, kind, parent_id, replay, **_kw):
            held.append((space_id, kind, parent_id))
            self.replay = replay
            return True

    replayed: list[tuple] = []

    class _Fed(_FakeFederationService):
        async def replay_held(self, event, *, reason):
            replayed.append((event.event_type, reason))

    buffer, fed = _Buffer(), _Fed()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        poll_repo=repos["poll"],
        pending_parents=buffer,
    )
    h.attach_to(fed)
    repos["poll"].no_poll.update({"p-gone", "p-new"})
    repos["post"].missing.add("p-gone")
    vote = {"option_ids": ["o"], "voter_user_id": "u"}
    await h._on_poll_created(_poll_created("p-gone"))
    for post_id in ("p-gone", "p-new"):
        await h._on_poll_vote(
            _event(
                FederationEventType.SPACE_POLL_VOTE_CAST,
                {"post_id": post_id, **vote},
                space_id="sp-1",
            )
        )
        await h._on_poll_closed(
            _event(
                FederationEventType.SPACE_POLL_CLOSED,
                {"post_id": post_id},
                space_id="sp-1",
            )
        )
    assert held == [
        ("sp-1", "post", "p-gone"),
        ("sp-1", "post", "p-gone"),
        ("sp-1", "post", "p-gone"),
        ("sp-1", "poll", "p-new"),
        ("sp-1", "poll", "p-new"),
    ]
    assert repos["poll"].inserted == [] and repos["poll"].closed == []
    # A definition for a poll already held (the stream created it) lets
    # what waited for that poll replay.
    released: list[tuple] = []

    async def _release(*, space_id, kind, parent_id):
        released.append((space_id, kind, parent_id))

    buffer.release = _release
    await h._on_poll_created(_poll_created("p-1"))
    assert released == [("sp-1", "poll", "p-1")]
    await buffer.replay()
    assert replayed == [(FederationEventType.SPACE_POLL_CLOSED, "poll p-new landed")]


async def test_poll_events_ahead_of_their_parent_without_a_buffer_drop(
    repos, handlers, caplog
):
    """No buffer wired (or it is full): not applied, logged, nothing held."""
    repos["poll"].no_poll.update({"p-gone", "p-new"})
    repos["post"].missing.add("p-gone")
    with caplog.at_level("DEBUG"):
        await handlers._on_poll_created(_poll_created("p-gone"))
        await handlers._on_poll_vote(
            _event(
                FederationEventType.SPACE_POLL_VOTE_CAST,
                {"post_id": "p-new", "option_ids": ["o"], "voter_user_id": "u"},
                space_id="sp-1",
            )
        )
    assert repos["poll"].created == [] and repos["poll"].inserted == []
    assert "no such post here" in caplog.text
    assert "no such poll here" in caplog.text


async def test_a_vote_on_a_post_of_another_space_is_never_held(repos, handlers, caplog):
    """A poll-less post in another space is a refusal, not a wait."""
    repos["poll"].no_poll.add("p-b")
    repos["post"].post_space["p-b"] = "sp-b"
    repos["poll"].post_space["p-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_poll_vote(
            _event(
                FederationEventType.SPACE_POLL_VOTE_CAST,
                {"post_id": "p-b", "option_ids": ["o"], "voter_user_id": "u"},
                space_id="sp-1",
            )
        )
    assert "is not in space sp-1" in caplog.text


async def test_poll_vote_retraction_and_selection(repos, handlers, bus):
    """``option_ids`` is the voter's whole selection — empty retracts —
    and the open SPA hears each change (never echoed: it names its origin)."""
    seen: list[PollVoted] = []

    async def _keep(event: PollVoted) -> None:
        seen.append(event)

    bus.subscribe(PollVoted, _keep)
    repos["poll"].valid_options.update({("p-1", "a"), ("p-1", "b")})
    for option_ids in (["a", "b"], []):
        await handlers._on_poll_vote(
            _event(
                FederationEventType.SPACE_POLL_VOTE_CAST,
                {"post_id": "p-1", "option_ids": option_ids, "voter_user_id": "u-1"},
                space_id="sp-1",
            )
        )
    assert repos["poll"].inserted == [("a", "u-1"), ("b", "u-1")]
    assert repos["poll"].cleared == [("p-1", "u-1"), ("p-1", "u-1")]
    assert [(e.option_ids, e.origin_instance_id) for e in seen] == [
        (("a", "b"), "peer-a"),
        ((), "peer-a"),
    ]


async def test_a_vote_on_a_closed_poll_is_not_applied(repos, handlers, caplog):
    """A closed poll's result stands — also one whose deadline passed
    before its author's household said so: the repo answers ``late`` (the
    vote was made after the cutoff) and nothing is applied."""
    repos["poll"].valid_options.update({("p-1", "a"), ("p-2", "a")})
    repos["poll"].meta["p-1"] = {"closed": True, "closes_at": None}
    repos["poll"].meta["p-2"] = {"closed": False, "closes_at": "2000-01-01T00:00:00"}
    with caplog.at_level("DEBUG"):
        for post_id in ("p-1", "p-2"):
            await handlers._on_poll_vote(
                _event(
                    FederationEventType.SPACE_POLL_VOTE_CAST,
                    {"post_id": post_id, "option_ids": ["a"], "voter_user_id": "u"},
                    space_id="sp-1",
                )
            )
    assert repos["poll"].inserted == [] and repos["poll"].cleared == []
    assert "the poll is closed" in caplog.text


async def _vote(handlers, payload=None, **event_kw):
    event = _event(
        FederationEventType.SPACE_POLL_VOTE_CAST,
        {"post_id": "p-1", "option_ids": ["a"], "voter_user_id": "u-1"}
        | (payload or {}),
        space_id="sp-1",
        **event_kw,
    )
    await handlers._on_poll_vote(event)
    return event


async def test_a_votes_stamp_reaches_the_repo_in_the_stored_shape(repos, handlers):
    """The voter's household stamps the vote (``at``, tz-aware on the
    wire); the repo merges by it in the stored shape (naive UTC)."""
    repos["poll"].valid_options.add(("p-1", "a"))
    at = datetime.now(UTC) - timedelta(minutes=5)
    await _vote(handlers, {"at": at.isoformat()})
    assert repos["poll"].vote_stamps_seen == [stamp_to_db(at)]
    assert repos["poll"].inserted == [("a", "u-1")]


async def test_a_vote_without_a_stamp_takes_its_envelopes_timestamp(repos, handlers):
    """An older household sends no ``at``: its vote is merged like any
    other, stamped with the envelope's signed timestamp."""
    repos["poll"].valid_options.add(("p-1", "a"))
    event = await _vote(handlers)
    assert repos["poll"].vote_stamps_seen == [
        stamp_to_db(datetime.fromisoformat(event.timestamp))
    ]
    assert repos["poll"].inserted == [("a", "u-1")]


async def test_a_vote_older_than_the_one_that_stands_publishes_nothing(
    repos, handlers, bus
):
    """``kept``: a re-delivery, or older than the selection held — the
    tally did not change, so nobody is told."""
    seen = _capture(bus, PollVoted)
    repos["poll"].valid_options.add(("p-1", "a"))
    repos["poll"].vote_outcome = "kept"
    await _vote(handlers)
    assert len(repos["poll"].vote_stamps_seen) == 1  # the repo was asked
    assert seen == []


@pytest.mark.parametrize("at", ["an-hour-ahead", "2026-01-01T00:00:00", "soon", 7])
async def test_a_vote_with_a_stamp_ahead_or_malformed_is_not_applied(
    repos, handlers, bus, caplog, at
):
    """A stamp far ahead of our clock would win every later change; a
    naive or non-ISO one is no stamp. Neither reaches the repo."""
    seen = _capture(bus, PollVoted)
    repos["poll"].valid_options.add(("p-1", "a"))
    if at == "an-hour-ahead":
        at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with caplog.at_level("DEBUG"):
        await _vote(handlers, {"at": at})
    assert repos["poll"].vote_stamps_seen == []
    assert repos["poll"].inserted == [] and seen == []
    assert "malformed" in caplog.text


@pytest.mark.parametrize("option_ids", [None, "a", ["a", 1], [""], ["a"] * 21])
async def test_poll_vote_with_a_malformed_selection_drops(repos, handlers, option_ids):
    repos["poll"].valid_options.add(("p-1", "a"))
    await handlers._on_poll_vote(
        _event(
            FederationEventType.SPACE_POLL_VOTE_CAST,
            {"post_id": "p-1", "option_ids": option_ids, "voter_user_id": "u-1"},
            space_id="sp-1",
        )
    )
    assert repos["poll"].inserted == [] and repos["poll"].cleared == []


async def test_poll_vote_clears_and_inserts(repos, handlers):
    """Single-choice invariant — prior vote cleared before new one inserts."""
    repos["poll"].valid_options.add(("p-1", "opt-a"))
    await handlers._on_poll_vote(
        _event(
            FederationEventType.SPACE_POLL_VOTE_CAST,
            {"post_id": "p-1", "option_ids": ["opt-a"], "voter_user_id": "u-1"},
            space_id="sp-1",
        )
    )
    assert repos["poll"].cleared == [("p-1", "u-1")]
    assert repos["poll"].inserted == [("opt-a", "u-1")]


async def test_poll_vote_option_not_on_post_drops(repos, handlers):
    """Can't corrupt a tally with an option id that belongs elsewhere."""
    # No options registered — every lookup returns False.
    await handlers._on_poll_vote(
        _event(
            FederationEventType.SPACE_POLL_VOTE_CAST,
            {"post_id": "p-1", "option_ids": ["stolen"], "voter_user_id": "u-1"},
        )
    )
    assert repos["poll"].inserted == []


async def test_poll_vote_missing_field_drops(repos, handlers):
    await handlers._on_poll_vote(
        _event(
            FederationEventType.SPACE_POLL_VOTE_CAST,
            {"post_id": "p-1"},
        )
    )
    assert repos["poll"].inserted == []


async def test_poll_closed(repos, handlers, bus):
    seen: list[PollClosed] = []

    async def _keep(event: PollClosed) -> None:
        seen.append(event)

    bus.subscribe(PollClosed, _keep)
    await handlers._on_poll_closed(
        _event(
            FederationEventType.SPACE_POLL_CLOSED,
            {"post_id": "p-1"},
            space_id="sp-1",
        )
    )
    assert repos["poll"].closed == ["p-1"]
    # Local voters hear it; the origin keeps the outbound bridge from
    # echoing the peer's own close back.
    (event,) = seen
    assert event.post_id == "p-1"
    assert event.space_id == "sp-1"
    assert event.actor_user_id == "u-seller"
    assert event.origin_instance_id == "peer-a"


async def test_poll_closed_past_its_deadline_says_so(repos, handlers, bus):
    """The author's household closed it at its deadline: its voters here
    hear the poll ended (nobody closed it)."""
    seen: list[PollClosed] = []

    async def _keep(event: PollClosed) -> None:
        seen.append(event)

    bus.subscribe(PollClosed, _keep)
    repos["poll"].meta["p-1"] = {
        "closed": False,
        "closes_at": "2026-01-01T00:00:00.000Z",
    }
    await handlers._on_poll_closed(
        _event(
            FederationEventType.SPACE_POLL_CLOSED, {"post_id": "p-1"}, space_id="sp-1"
        )
    )
    (event,) = seen
    assert event.at_deadline is True


async def test_poll_closed_redelivered_tells_voters_once(repos, handlers, bus):
    seen: list[PollClosed] = []

    async def _keep(event: PollClosed) -> None:
        seen.append(event)

    bus.subscribe(PollClosed, _keep)
    repos["poll"].meta["p-1"] = {"closed": False, "closes_at": None}
    evt = _event(
        FederationEventType.SPACE_POLL_CLOSED, {"post_id": "p-1"}, space_id="sp-1"
    )
    await handlers._on_poll_closed(evt)
    await handlers._on_poll_closed(evt)
    assert repos["poll"].closed == ["p-1", "p-1"]
    (event,) = seen
    assert event.at_deadline is False  # its author closed it


async def test_a_poll_close_takes_no_stamp(repos, handlers, bus):
    """A close only ever turns on and orders nothing: an ``at`` on it (an
    unreleased build sent one as the votes' cutoff) is ignored, so a
    re-sent close with an early stamp can erase no vote."""
    seen = _capture(bus, PollClosed, PollVoted)
    repos["poll"].meta["p-1"] = {"closed": False, "closes_at": None}
    for at in ("2001-01-01T00:00:00+00:00", "not a time", 7):
        await handlers._on_poll_closed(
            _event(
                FederationEventType.SPACE_POLL_CLOSED,
                {"post_id": "p-1", "at": at},
                space_id="sp-1",
            )
        )
    assert repos["poll"].closed == ["p-1", "p-1", "p-1"]
    assert [type(e) for e in seen] == [PollClosed]  # told once, no vote moved


async def test_refused_poll_close_publishes_nothing(repos, handlers, bus):
    seen: list[PollClosed] = []

    async def _keep(event: PollClosed) -> None:
        seen.append(event)

    bus.subscribe(PollClosed, _keep)
    repos["poll"].post_space["p-b"] = "sp-b"
    await handlers._on_poll_closed(
        _event(
            FederationEventType.SPACE_POLL_CLOSED,
            {"post_id": "p-b"},
            space_id="sp-a",
        )
    )
    assert seen == []


async def test_poll_handlers_not_registered_without_poll_repo(bus, repos):
    """Deployments without polls skip those events cleanly."""
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )  # no poll_repo
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.SPACE_POLL_CREATED not in types
    assert FederationEventType.SPACE_POLL_VOTE_CAST not in types
    assert FederationEventType.SPACE_POLL_CLOSED not in types


# ─── Gallery items (§23.119) ────────────────────────────────────────


class _FakeGalleryRepo:
    """Stub matching the slice of ``AbstractGalleryRepo`` the handler uses.
    Albums live in ``sp-1`` unless ``album_space`` says otherwise."""

    def __init__(self) -> None:
        self.created = []
        self.deleted = []
        self.counts: dict[str, int] = {}
        self.items_by_id: dict[str, object] = {}
        self.album_space: dict[str, str | None] = {}
        self.fail_create = False
        self.albums: dict[str, SimpleNamespace] = {}
        self.albums_deleted: list[str] = []
        self.album_patches: list[tuple[str, dict]] = []
        #: Ids no album is held for here (until created).
        self.missing: set[str] = {"alb-new", "alb-late"}
        self.space_album_count = 0
        self.album_media: dict[str, list[str]] = {}
        #: album id → (space_id, deleted_by) of the album tombstones here.
        self.tombstoned_albums: dict[str, tuple[str, str]] = {}
        self.stubbed_albums: list[tuple[str, str]] = []
        self.item_deleted_by: list[str] = []
        self.tombstoned_items: set[str] = set()
        self.item_edits: list[tuple[str, dict, str | None]] = []

    async def is_item_deleted(self, item_id, *, space_id):
        return item_id in self.tombstoned_items

    def _album_in(self, album_id, space_id) -> bool:
        return self.album_space.get(album_id, "sp-1") == space_id

    async def get_item(self, item_id):
        return self.items_by_id.get(item_id)

    async def get_album(self, album_id):
        if album_id in self.albums:
            return self.albums[album_id]
        if album_id in self.albums_deleted or album_id in self.missing:
            return None
        return SimpleNamespace(
            id=album_id,
            space_id=self.album_space.get(album_id, "sp-1"),
            owner_user_id="u-owner",
            is_system=False,
        )

    async def list_albums(self, space_id, *, limit=30, before=None):
        return [SimpleNamespace(id=f"a{n}") for n in range(self.space_album_count)]

    async def list_album_media(self, album_id):
        return list(self.album_media.get(album_id, []))

    async def create_album_in_space(self, album, *, space_id):
        if album.id in self.album_space and self.album_space[album.id] != space_id:
            return False
        held = self.albums.get(album.id)
        if held is not None and held.owner_user_id != album.owner_user_id:
            return False
        self.albums[album.id] = SimpleNamespace(
            id=album.id,
            space_id=space_id,
            owner_user_id=album.owner_user_id,
            name=album.name,
            description=album.description,
            is_system=False,
        )
        return True

    async def update_album_in_space(self, album_id, patch, *, space_id):
        album = await self.get_album(album_id)
        if album is None or album.space_id != space_id or album.is_system:
            return False
        self.album_patches.append((album_id, dict(patch)))
        return True

    async def delete_album_in_space(self, album_id, *, space_id, deleted_by=""):
        album = await self.get_album(album_id)
        if album is None or album.space_id != space_id or album.is_system:
            return False
        self.albums.pop(album_id, None)
        self.albums_deleted.append(album_id)
        self.tombstoned_albums[album_id] = (space_id, deleted_by)
        return True

    async def is_album_deleted(self, album_id, *, space_id):
        held = self.tombstoned_albums.get(album_id)
        return held is not None and held[0] == space_id

    async def tombstone_album(
        self, album_id, *, space_id, owner_user_id, created_at="", deleted_by=""
    ):
        if album_id in self.tombstoned_albums or album_id in self.albums:
            return False
        self.tombstoned_albums[album_id] = (space_id, deleted_by)
        self.stubbed_albums.append((album_id, owner_user_id))
        return True

    async def create_item_in_space(self, item, *, space_id, bump_count=True):
        if self.fail_create:
            raise RuntimeError("fk-violation simulated")
        # As the SQL: the album must be a row of this space (held, live).
        if await self.get_album(item.album_id) is None or not self._album_in(
            item.album_id, space_id
        ):
            return SpaceItemInsert.REFUSED
        if item.id in self.items_by_id:
            return SpaceItemInsert.HELD_ALREADY
        self.created.append(item)
        self.items_by_id[item.id] = item
        if bump_count:
            self.counts[item.album_id] = self.counts.get(item.album_id, 0) + 1
        return SpaceItemInsert.INSERTED

    async def edit_item_in_space(self, item_id, *, space_id, patch, to_album_id=None):
        item = self.items_by_id.get(item_id)
        if item is None or not self._album_in(item.album_id, space_id):
            return None
        if to_album_id and to_album_id != item.album_id:
            target = await self.get_album(to_album_id)
            if target is None or target.space_id != space_id or target.is_system:
                return None
        from_album = item.album_id
        self.items_by_id[item_id] = replace(
            item, **patch, album_id=to_album_id or item.album_id
        )
        self.item_edits.append((item_id, dict(patch), to_album_id))
        return from_album

    async def delete_item_in_space(self, item_id, *, space_id, deleted_by=""):
        item = self.items_by_id.get(item_id)
        if item is None or not self._album_in(item.album_id, space_id):
            return False
        self.deleted.append(item_id)
        self.item_deleted_by.append(deleted_by)
        self.items_by_id.pop(item_id, None)
        self.counts[item.album_id] = self.counts.get(item.album_id, 0) - 1
        return True


@pytest.fixture
def gallery_handlers(bus, repos):
    gallery = _FakeGalleryRepo()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        gallery_repo=gallery,
    )
    h.attach_to(_FakeFederationService())
    return h, gallery


async def test_gallery_item_saved_happy_path(gallery_handlers):
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {
                "id": "gi-1",
                "album_id": "alb-1",
                "uploaded_by": "alice",
                "item_type": "photo",
                "thumbnail_url": "/api/media/t.jpg",
                "width": 800,
                "height": 600,
                "occurred_at": "2026-04-10T12:00:00+00:00",
            },
            space_id="sp-1",
        ),
    )
    assert len(gallery.created) == 1
    assert gallery.created[0].id == "gi-1"
    # Album item count bumped.
    assert gallery.counts == {"alb-1": 1}


async def test_gallery_item_saved_drops_on_repo_error(gallery_handlers):
    """Unknown album / FK failure → log + drop, no count bump."""
    handlers, gallery = gallery_handlers
    gallery.fail_create = True
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {
                "id": "gi-fk",
                "album_id": "missing",
                "uploaded_by": "alice",
                "item_type": "photo",
                "thumbnail_url": "/api/media/t.jpg",
                "width": 1,
                "height": 1,
            },
        ),
    )
    assert gallery.created == []
    assert gallery.counts == {}


async def test_gallery_item_saved_missing_required_fields(gallery_handlers):
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_item_saved(
        _event(FederationEventType.SPACE_GALLERY_ITEM_CREATED, {"id": "gi-x"}),
    )
    assert gallery.created == []


async def test_gallery_item_deleted_decrements_count(gallery_handlers):
    handlers, gallery = gallery_handlers
    # Seed an existing item so delete decrements.
    from socialhome.domain.gallery import GalleryItem

    seeded = GalleryItem(
        id="gi-del",
        album_id="alb-1",
        uploaded_by="alice",
        item_type="photo",
        url="/api/media/x",
        thumbnail_url="/api/media/x-thumb",
        width=1,
        height=1,
    )
    gallery.items_by_id["gi-del"] = seeded
    await handlers._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-del"},
            space_id="sp-1",
        ),
    )
    assert gallery.deleted == ["gi-del"]
    assert gallery.counts == {"alb-1": -1}


async def test_gallery_item_deleted_unknown_is_noop(gallery_handlers):
    """Delete for an item we never had → silent."""
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_item_deleted(
        _event(FederationEventType.SPACE_GALLERY_ITEM_DELETED, {"id": "ghost"}),
    )
    assert gallery.deleted == []
    assert gallery.counts == {}


# ─── Gallery item edits (v_79) ────────────────────────────────────────


def _held_item(gallery, item_id="gi-ed", *, album_id="alb-1", uploaded_by="u-up"):
    gallery.items_by_id[item_id] = GalleryItem(
        id=item_id,
        album_id=album_id,
        uploaded_by=uploaded_by,
        item_type="photo",
        url="/api/media/x",
        thumbnail_url="/api/media/x-thumb",
        width=1,
        height=1,
    )


def _edit(payload, *, space_id="sp-1"):
    return _event(
        FederationEventType.SPACE_GALLERY_ITEM_UPDATED,
        {"id": "gi-ed", "actor_user_id": "u-up", **payload},
        space_id=space_id,
    )


async def test_gallery_item_updated_applies_caption_day_and_move(gallery_handlers, bus):
    handlers, gallery = gallery_handlers
    _held_item(gallery)
    seen: list = []

    async def _grab(e):
        seen.append(e)

    bus.subscribe(GalleryItemUpdated, _grab)
    await handlers._on_gallery_item_updated(
        _edit({"caption": "  Lake ", "taken_at": "2026-07-12", "album_id": "alb-2"})
    )
    item = gallery.items_by_id["gi-ed"]
    assert (item.caption, item.taken_at, item.album_id) == (
        "Lake",
        "2026-07-12",
        "alb-2",
    )
    # The uploader edits their own photo: bound to a seat on the sender.
    assert ("acts_for", "sp-1", "u-up") in handlers._authorship.calls
    assert [
        (e.album_id, e.from_album_id, e.space_id, e.origin_instance_id) for e in seen
    ] == [("alb-2", "alb-1", "sp-1", "peer-a")]


async def test_gallery_item_updated_redelivery_publishes_nothing(gallery_handlers, bus):
    handlers, gallery = gallery_handlers
    _held_item(gallery)
    await handlers._on_gallery_item_updated(_edit({"caption": "Lake"}))
    seen: list = []

    async def _grab(e):
        seen.append(e)

    bus.subscribe(GalleryItemUpdated, _grab)
    await handlers._on_gallery_item_updated(_edit({"caption": "Lake"}))
    assert seen == []


async def test_gallery_item_updated_by_someone_else_needs_content_authority(
    gallery_handlers,
):
    handlers, gallery = gallery_handlers
    _held_item(gallery)
    await handlers._on_gallery_item_updated(
        _edit({"caption": "mod", "actor_user_id": "u-mod"})
    )
    assert ("moderates_as", "sp-1", "u-mod") in handlers._authorship.calls
    assert ("acts_for", "sp-1", "u-mod") not in handlers._authorship.calls
    assert gallery.items_by_id["gi-ed"].caption == "mod"


async def test_gallery_item_updated_refused_without_authority(bus, repos):
    handlers, gallery, deny = _denying_gallery_handlers(bus, repos)
    _held_item(gallery)
    await handlers._on_gallery_item_updated(_edit({"caption": "hijack"}))
    assert gallery.items_by_id["gi-ed"].caption is None
    assert deny.refusals == ["gi-ed"]


async def test_gallery_item_updated_without_an_actor_is_refused(gallery_handlers):
    """Every v_79 producer names the actor; an edit naming nobody is
    nobody's to make."""
    handlers, gallery = gallery_handlers
    _held_item(gallery)
    await handlers._on_gallery_item_updated(
        _edit({"caption": "x", "actor_user_id": None})
    )
    assert gallery.item_edits == []
    assert handlers._authorship.refusals == ["gi-ed"]


@pytest.mark.parametrize(
    "bad",
    [
        {"caption": "x" * 301},
        {"caption": 5},
        {"taken_at": "12.07.2026"},
        {"taken_at": 20260712},
        {"taken_at": "2999-01-01"},
    ],
)
async def test_gallery_item_updated_with_a_bad_value_is_refused(gallery_handlers, bad):
    handlers, gallery = gallery_handlers
    _held_item(gallery)
    await handlers._on_gallery_item_updated(_edit(bad))
    assert gallery.item_edits == []


async def test_gallery_item_updated_stays_in_its_space(gallery_handlers):
    """Another space's item, a move into another space's or a system album,
    an unknown item: nothing changes."""
    handlers, gallery = gallery_handlers
    _held_item(gallery)
    gallery.album_space["alb-other"] = "sp-2"
    gallery.albums["alb-posts"] = SimpleNamespace(
        id="alb-posts", space_id="sp-1", owner_user_id="u-owner", is_system=True
    )
    await handlers._on_gallery_item_updated(_edit({"caption": "x"}, space_id="sp-2"))
    await handlers._on_gallery_item_updated(_edit({"album_id": "alb-other"}))
    await handlers._on_gallery_item_updated(_edit({"album_id": "alb-posts"}))
    await handlers._on_gallery_item_updated(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_UPDATED,
            {"id": "ghost", "actor_user_id": "u-up", "caption": "x"},
            space_id="sp-1",
        )
    )
    assert gallery.item_edits == []
    assert gallery.items_by_id["gi-ed"].album_id == "alb-1"


async def test_a_space_post_mirror_is_not_edited_over_the_wire(gallery_handlers):
    handlers, gallery = gallery_handlers
    _held_item(gallery, album_id="alb-posts")
    gallery.albums["alb-posts"] = SimpleNamespace(
        id="alb-posts", space_id="sp-1", owner_user_id="u-owner", is_system=True
    )
    await handlers._on_gallery_item_updated(_edit({"caption": "x"}))
    assert gallery.item_edits == []


# ─── Gallery albums (v_33) ────────────────────────────────────────────


def _album_payload(**over):
    return {
        "id": "alb-new",
        "owner_user_id": "u-remote",
        "name": "Holiday",
        "description": "from next door",
        "cover_item_id": None,
        "created_at": "2026-09-28T10:00:00+00:00",
        **over,
    }


def _denying_gallery_handlers(bus, repos):
    gallery = _FakeGalleryRepo()
    deny = _AllowAuthorship(answer=False)
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=deny,
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        gallery_repo=gallery,
    )
    return h, gallery, deny


async def test_gallery_album_created_files_it_under_the_gated_space(
    gallery_handlers,
):
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(space_id="sp-1"),
            space_id="sp-1",
        )
    )
    got = gallery.albums["alb-new"]
    assert (got.space_id, got.owner_user_id, got.name, got.description) == (
        "sp-1",
        "u-remote",
        "Holiday",
        "from next door",
    )
    assert ("may_author", "sp-1", "u-remote") in handlers._authorship.calls


async def test_an_album_then_an_item_by_a_remote_member_both_land(
    gallery_handlers,
):
    """The bug: an album made after the others joined never reached them,
    so the item uploaded into it had no album to land in."""
    handlers, gallery = gallery_handlers
    gallery.album_space["alb-new"] = None  # not held here yet
    gallery.missing.discard("alb-new")
    item = {"id": "gi-1", "album_id": "alb-new", "uploaded_by": "u-remote"}
    await handlers._on_gallery_item_saved(
        _event(FederationEventType.SPACE_GALLERY_ITEM_CREATED, item, space_id="sp-1")
    )
    assert gallery.created == []  # no album yet → refused (the old failure)
    gallery.album_space.pop("alb-new")
    await handlers._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(),
            space_id="sp-1",
        )
    )
    gallery.album_space["alb-new"] = "sp-1"
    await handlers._on_gallery_item_saved(
        _event(FederationEventType.SPACE_GALLERY_ITEM_CREATED, item, space_id="sp-1")
    )
    assert [i.uploaded_by for i in gallery.created] == ["u-remote"]


def _album_wait_handlers(bus, repos, buffer=None):
    """Gallery handlers wired to a real parent-wait buffer, whose replay
    re-runs the held event through its handler (as
    ``FederationService.replay_held`` dispatches it)."""
    gallery = _FakeGalleryRepo()
    buffer = buffer if buffer is not None else PendingParentBuffer()
    buffer.attach_bus(bus)
    replayed: list[str] = []

    class _Fed(_FakeFederationService):
        async def replay_held(self, event, *, reason):
            replayed.append(reason)
            match event.event_type:
                case FederationEventType.SPACE_GALLERY_ITEM_UPDATED:
                    await h._on_gallery_item_updated(event)
                case FederationEventType.SPACE_GALLERY_ITEM_DELETED:
                    await h._on_gallery_item_deleted(event)
                case _:
                    await h._on_gallery_item_saved(event)

    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        gallery_repo=gallery,
        pending_parents=buffer,
        legacy_album_deletes=LegacyAlbumDeletes(),
    )
    h.attach_to(_Fed())
    return h, gallery, buffer, replayed


async def test_a_gallery_item_ahead_of_its_album_waits_for_it(bus, repos):
    """F7: the album's create went to the sender's outbox, its item came
    first — the item is held, and lands once the album does."""
    h, gallery, buffer, replayed = _album_wait_handlers(bus, repos)
    item = {"id": "gi-late", "album_id": "alb-late", "uploaded_by": "u-remote"}
    await h._on_gallery_item_saved(
        _event(FederationEventType.SPACE_GALLERY_ITEM_CREATED, item, space_id="sp-1")
    )
    assert gallery.created == [] and len(buffer) == 1
    await h._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(id="alb-late"),
            space_id="sp-1",
        )
    )
    assert replayed == ["album alb-late landed"]
    assert [i.id for i in gallery.created] == ["gi-late"] and len(buffer) == 0


async def test_a_delete_of_a_held_item_waits_with_it(bus, repos):
    """Fable F7 I1: the uploader deletes the photo while its create waits
    for the album. The delete waits for the photo and replays right after
    the create, so the photo does not come back."""
    h, gallery, buffer, replayed = _album_wait_handlers(bus, repos)
    item = {"id": "gi-late", "album_id": "alb-late", "uploaded_by": "u-remote"}
    await h._on_gallery_item_saved(
        _event(FederationEventType.SPACE_GALLERY_ITEM_CREATED, item, space_id="sp-1")
    )
    await h._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-late", "album_id": "alb-late"},
            space_id="sp-1",
        )
    )
    assert len(buffer) == 2
    await h._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(id="alb-late"),
            space_id="sp-1",
        )
    )
    assert len(replayed) == 2 and len(buffer) == 0
    assert gallery.deleted == ["gi-late"] and "gi-late" not in gallery.items_by_id


async def test_a_held_delete_replays_after_the_photos_sync_insert(bus, repos):
    """End to end: a real ``SPACE_GALLERY_ITEM_DELETED`` for a photo not
    held here waits in the real parent-wait buffer; the §25.6 stream that
    then inserts the photo (the real receiver, on the same bus) releases it
    with ``GalleryItemSynced``, the delete replays through the real handler
    (``replay_held``) and the photo is gone — and its described files are
    never kept for the GFS cache (M-3)."""
    h, gallery, buffer, replayed = _album_wait_handlers(bus, repos)

    async def _recount(album_id):
        return 0

    gallery.recount_items = _recount  # type: ignore[attr-defined]
    await h._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-late", "album_id": "alb-1"},
            space_id="sp-1",
        )
    )
    assert len(buffer) == 1 and gallery.deleted == []
    peer_inst, peer_kp = _make_peer()
    collector = _FakeRepos()
    receiver = SpaceSyncReceiver(
        bus=bus,
        encoder=FederationEncoder(generate_identity_keypair().private_key),
        crypto=_FakeCrypto(),
        federation_repo=_FakeFedRepo(peer_inst),
        space_repo=_SpaceRepoStub(collector),
        space_post_repo=_PostRepoStub(collector),
        space_task_repo=_TaskRepoStub(collector),
        page_repo=_PageRepoStub(collector),
        sticky_repo=_StickyRepoStub(collector),
        space_calendar_repo=_CalendarRepoStub(collector),
        gallery_repo=gallery,
        zone_repo=_ZoneRepoStub(collector),
        bazaar_repo=_BazaarRepoStub(collector),
    )
    sink = receiver_fakes._GfsMediaSink()
    receiver.attach_gfs_media(sink)
    await _send(
        receiver,
        peer_kp,
        "gallery",
        [
            {
                "kind": "item",
                "id": "gi-late",
                "album_id": "alb-1",
                "uploaded_by": "u-remote",
                "url": "api/media/a.webp",
                "media_refs": _SYNC_REFS,
            }
        ],
    )
    assert [i.id for i in gallery.created] == ["gi-late"]
    assert len(replayed) == 1
    assert gallery.deleted == ["gi-late"] and "gi-late" not in gallery.items_by_id
    assert len(buffer) == 0
    assert sink.kept == []


def _late_item_create(h, album_id="alb-late", item_id="gi-late"):
    return h._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {"id": item_id, "album_id": album_id, "uploaded_by": "u-remote"},
            space_id="sp-1",
        )
    )


def _late_album(h, album_id):
    return h._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(id=album_id),
            space_id="sp-1",
        )
    )


def _late_move(to_album, item_id="gi-late"):
    return _event(
        FederationEventType.SPACE_GALLERY_ITEM_UPDATED,
        {
            "id": item_id,
            "actor_user_id": "u-remote",
            "caption": "moved",
            "album_id": to_album,
        },
        space_id="sp-1",
    )


async def test_a_move_of_a_held_item_lands_when_the_new_album_comes_first(bus, repos):
    """F7: the photo waits for album A, the edit moves it to album B. B
    lands first — the edit waits for the photo, not for B, so it is not
    replayed (and lost) before the photo exists."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)
    await _late_item_create(h)
    await h._on_gallery_item_updated(_late_move("alb-new"))
    assert len(buffer) == 2
    await _late_album(h, "alb-new")
    assert gallery.item_edits == [] and len(buffer) == 2
    await _late_album(h, "alb-late")
    got = gallery.items_by_id["gi-late"]
    assert (got.album_id, got.caption) == ("alb-new", "moved")
    assert len(buffer) == 0


async def test_a_move_of_a_held_item_lands_when_the_old_album_comes_first(bus, repos):
    """A lands, the photo and its edit replay — B is still missing, so the
    edit waits again for B and the move lands once B does."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)
    await _late_item_create(h)
    await h._on_gallery_item_updated(_late_move("alb-new"))
    await _late_album(h, "alb-late")
    assert gallery.items_by_id["gi-late"].album_id == "alb-late"
    assert gallery.item_edits == [] and len(buffer) == 1
    await _late_album(h, "alb-new")
    got = gallery.items_by_id["gi-late"]
    assert (got.album_id, got.caption) == ("alb-new", "moved")
    assert len(buffer) == 0


async def test_a_move_of_a_held_item_into_an_album_held_here_waits(bus, repos):
    """The edit names an album this household already holds: it still
    waits for the photo (it used to be dropped as "no such item")."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)
    await _late_item_create(h)
    await h._on_gallery_item_updated(_late_move("alb-2"))
    assert len(buffer) == 2
    await _late_album(h, "alb-late")
    got = gallery.items_by_id["gi-late"]
    assert (got.album_id, got.caption) == ("alb-2", "moved")
    assert len(buffer) == 0


async def test_a_delete_waits_for_its_photo_while_the_albums_bucket_is_full(bus, repos):
    """The album's share of the buffer is full (other senders' items): the
    delete waits under the photo instead, so the photo does not come back
    when its album lands."""
    h, gallery, buffer, _ = _album_wait_handlers(
        bus, repos, PendingParentBuffer(max_per_key=1)
    )
    await _late_item_create(h)
    await h._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-late", "album_id": "alb-late"},
            space_id="sp-1",
        )
    )
    assert len(buffer) == 2
    await _late_album(h, "alb-late")
    assert gallery.deleted == ["gi-late"] and "gi-late" not in gallery.items_by_id
    assert len(buffer) == 0


async def test_an_edit_or_delete_of_a_deleted_item_is_not_held(bus, repos):
    """A photo deleted here never comes back, so nothing waits for it."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)
    gallery.tombstoned_items.add("gi-late")
    await h._on_gallery_item_updated(_late_move("alb-late"))
    await h._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-late", "album_id": "alb-late"},
            space_id="sp-1",
        )
    )
    assert len(buffer) == 0


async def test_an_edit_or_delete_naming_an_album_deleted_here_is_not_held(bus, repos):
    """Its create can never land (the album is gone here), so nothing waits
    for the item: refused as before, no slot taken."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)
    gallery.tombstoned_albums["alb-gone"] = ("sp-1", "u-remote")
    await h._on_gallery_item_updated(_late_move("alb-gone"))
    await h._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-late", "album_id": "alb-gone"},
            space_id="sp-1",
        )
    )
    assert len(buffer) == 0


async def test_an_album_of_another_space_releases_nothing(bus, repos):
    """The hold is keyed on the gated space: the same album id landing in
    another space replays nothing."""
    h, gallery, buffer, replayed = _album_wait_handlers(bus, repos)
    item = {"id": "gi-late", "album_id": "alb-late", "uploaded_by": "u-remote"}
    await h._on_gallery_item_saved(
        _event(FederationEventType.SPACE_GALLERY_ITEM_CREATED, item, space_id="sp-1")
    )
    await h._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(id="alb-late"),
            space_id="sp-b",
        )
    )
    assert replayed == [] and gallery.created == [] and len(buffer) == 1


async def test_an_item_for_a_deleted_or_foreign_album_is_never_held(
    bus, repos, caplog, monkeypatch
):
    """Only an absent album is waited for: one deleted here (a tombstone or
    a remembered legacy delete), or held in another space, is a refusal as
    before — and nothing is kept, nor any of its files looked at."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)

    async def _no_files(self, *_a, **_kw):
        raise AssertionError("files looked at for a refused item")

    monkeypatch.setattr(SpaceContentInboundHandlers, "_localize_media", _no_files)
    gallery.tombstoned_albums["alb-new"] = ("sp-1", "u-owner")
    gallery.album_space["alb-b"] = "sp-b"
    h._legacy_album_deletes.record("sp-1", "alb-late")
    with caplog.at_level("WARNING"):
        for album_id in ("alb-new", "alb-b", "alb-late"):
            await h._on_gallery_item_saved(
                _event(
                    FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                    {"id": f"gi-{album_id}", "album_id": album_id, "uploaded_by": "u"},
                    space_id="sp-1",
                )
            )
    assert gallery.created == [] and len(buffer) == 0
    assert "gallery album alb-new is not in space sp-1" in caplog.text
    assert "gallery album alb-b is not in space sp-1" in caplog.text
    assert "gallery album alb-late is not in space sp-1" in caplog.text


async def test_a_flood_of_items_for_a_missing_album_stays_bounded(
    bus, repos, monkeypatch
):
    """A sender naming albums that never come cannot grow memory past its
    share of the buffer, and nothing reaches the database or the media
    store before the album lands."""
    h, gallery, buffer, _ = _album_wait_handlers(bus, repos)
    localized: list[str] = []
    real = SpaceContentInboundHandlers._localize_media

    async def _spy(self, event, space_id, item_id, urls, **kw):
        localized.append(item_id)
        return await real(self, event, space_id, item_id, urls, **kw)

    monkeypatch.setattr(SpaceContentInboundHandlers, "_localize_media", _spy)
    for n in range(DEFAULT_MAX_PER_SENDER + 50):
        gallery.missing.add(f"alb-x{n}")
        await h._on_gallery_item_saved(
            _event(
                FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                {"id": f"gi-{n}", "album_id": f"alb-x{n}", "uploaded_by": "u"},
                space_id="sp-1",
            )
        )
    assert len(buffer) == DEFAULT_MAX_PER_SENDER
    assert gallery.created == [] and localized == []


async def test_an_item_ahead_of_its_album_without_a_buffer_is_refused(
    gallery_handlers, caplog
):
    """No buffer wired (or it is full): refused and logged, as before."""
    handlers, gallery = gallery_handlers
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_item_saved(
            _event(
                FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                {"id": "gi-1", "album_id": "alb-late", "uploaded_by": "u"},
                space_id="sp-1",
            )
        )
    assert gallery.created == []
    assert "gallery album alb-late is not in space sp-1" in caplog.text


async def test_gallery_album_created_needs_an_owner_and_a_name(gallery_handlers):
    handlers, gallery = gallery_handlers
    for bad in (
        _album_payload(id=""),
        _album_payload(owner_user_id=""),
        _album_payload(name="  "),
    ):
        await handlers._on_gallery_album_created(
            _event(
                FederationEventType.SPACE_GALLERY_ALBUM_CREATED, bad, space_id="sp-1"
            )
        )
    assert gallery.albums == {}


async def test_gallery_album_over_the_local_limits_is_dropped(gallery_handlers):
    """The wire gets the limits ``GalleryService`` puts on a local album."""
    handlers, gallery = gallery_handlers
    for bad in (
        _album_payload(name="x" * (NAME_MAX + 1)),
        _album_payload(description="x" * (DESCRIPTION_MAX + 1)),
        _album_payload(description={"not": "text"}),
    ):
        await handlers._on_gallery_album_created(
            _event(
                FederationEventType.SPACE_GALLERY_ALBUM_CREATED, bad, space_id="sp-1"
            )
        )
        await handlers._on_gallery_album_updated(
            _event(
                FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
                dict(bad, id="alb-1"),
                space_id="sp-1",
            )
        )
    assert gallery.albums == {}
    assert gallery.album_patches == []


async def test_gallery_album_created_without_a_space_is_dropped(gallery_handlers):
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_album_created(
        _event(FederationEventType.SPACE_GALLERY_ALBUM_CREATED, _album_payload())
    )
    assert gallery.albums == {}


async def test_gallery_album_created_refused_authorship_holds_or_refuses(bus, repos):
    h, gallery, deny = _denying_gallery_handlers(bus, repos)
    await h._on_gallery_album_created(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
            _album_payload(),
            space_id="sp-1",
        )
    )
    assert gallery.albums == {}
    assert deny.refusals == ["alb-new"]


async def test_gallery_album_created_cross_space_is_refused(gallery_handlers, caplog):
    handlers, gallery = gallery_handlers
    gallery.album_space["alb-new"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_album_created(
            _event(
                FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
                _album_payload(),
                space_id="sp-a",
            )
        )
    assert gallery.albums == {}
    assert "is not in space sp-a" in caplog.text


async def test_gallery_album_updated_binds_the_stored_owner(gallery_handlers):
    """The payload's ``owner_user_id`` is ignored — the album keeps its
    owner, and the mutate rule is judged against the stored one."""
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_album_updated(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
            _album_payload(id="alb-1", owner_user_id="u-evil", cover_item_id="gi-1"),
            space_id="sp-1",
        )
    )
    assert ("may_mutate", "sp-1", "u-owner") in handlers._authorship.calls
    assert gallery.album_patches == [
        (
            "alb-1",
            {
                "name": "Holiday",
                "description": "from next door",
                "cover_item_id": "gi-1",
            },
        )
    ]


async def test_gallery_album_updated_only_patches_what_it_carries(gallery_handlers):
    handlers, gallery = gallery_handlers
    await handlers._on_gallery_album_updated(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
            {"id": "alb-1", "name": "Renamed"},
            space_id="sp-1",
        )
    )
    assert gallery.album_patches == [("alb-1", {"name": "Renamed"})]


async def test_gallery_album_updated_refuses_the_system_album_and_strangers(
    gallery_handlers, caplog
):
    handlers, gallery = gallery_handlers
    gallery.albums["alb-sys"] = SimpleNamespace(
        id="alb-sys", space_id="sp-1", owner_user_id=None, is_system=True
    )
    gallery.album_space["alb-b"] = "sp-b"
    gallery.albums_deleted.append("alb-gone")
    with caplog.at_level("WARNING"):
        for album_id in ("alb-sys", "alb-b", "alb-gone", ""):
            await handlers._on_gallery_album_updated(
                _event(
                    FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
                    {"id": album_id, "name": "Evil"},
                    space_id="sp-1",
                )
            )
    assert gallery.album_patches == []
    assert "is not in space sp-1" in caplog.text


async def test_gallery_album_edit_and_delete_refused_authorship(bus, repos):
    h, gallery, deny = _denying_gallery_handlers(bus, repos)
    await h._on_gallery_album_updated(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
            {"id": "alb-1", "name": "Evil"},
            space_id="sp-1",
        )
    )
    await h._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": "alb-1"},
            space_id="sp-1",
        )
    )
    assert gallery.album_patches == [] and gallery.albums_deleted == []
    assert deny.refusals == ["alb-1", "alb-1"]


async def test_gallery_album_deleted_is_scoped(gallery_handlers, caplog):
    handlers, gallery = gallery_handlers
    gallery.album_space["alb-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_album_deleted(
            _event(
                FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
                {"id": "alb-b"},
                space_id="sp-a",
            )
        )
    assert gallery.albums_deleted == []
    assert "is not in space sp-a" in caplog.text
    await handlers._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": "alb-1"},
            space_id="sp-1",
        )
    )
    assert gallery.albums_deleted == ["alb-1"]
    assert ("may_mutate", "sp-1", "u-owner") in handlers._authorship.calls


async def test_gallery_album_deleted_unknown_is_a_noop(gallery_handlers):
    handlers, gallery = gallery_handlers
    gallery.albums_deleted.append("ghost")
    for payload in ({"id": "ghost"}, {}):
        await handlers._on_gallery_album_deleted(
            _event(
                FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
                payload,
                space_id="sp-1",
            )
        )
    assert gallery.albums_deleted == ["ghost"]


async def test_gallery_album_handlers_are_registered(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        gallery_repo=_FakeGalleryRepo(),
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert {
        FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
        FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
        FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
    } <= types


async def test_gallery_handlers_not_registered_without_repo(bus, repos):
    """No gallery_repo → events not registered."""
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.SPACE_GALLERY_ITEM_CREATED not in types
    assert FederationEventType.SPACE_GALLERY_ITEM_DELETED not in types
    assert FederationEventType.SPACE_GALLERY_ALBUM_CREATED not in types


# ─── Bazaar listings (#PR445) ─────────────────────────────────────────


class _FakeBazaarRepo:
    """Stub matching the slice of ``AbstractBazaarRepo`` the handler uses.
    Wrapper posts live in ``sp-1`` unless ``post_space`` says otherwise."""

    def __init__(self) -> None:
        self.saved: list = []
        self.post_space: dict[str, str] = {}
        self.fail = False

    async def get_listing(self, post_id):
        return None

    async def save_listing(self, listing, *, space_id):
        if self.fail:
            raise RuntimeError("check-violation simulated")
        if self.post_space.get(listing.post_id, "sp-1") != space_id:
            return False
        self.saved.append(listing)
        return True


@pytest.fixture
def bazaar_handlers(bus, repos):
    bazaar = _FakeBazaarRepo()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        bazaar_repo=bazaar,
    )
    h.attach_to(_FakeFederationService())
    return h, bazaar


async def test_a_listing_never_names_a_reserved_media_file(bazaar_handlers):
    """A DM / moment / GFS file (``dm-`` / ``gm-`` / ``sg-``) is never a
    listing photo, like any received space item (``space_media_refs``)."""
    handlers, bazaar = bazaar_handlers
    await handlers._on_bazaar_listing_created(
        _event(
            FederationEventType.BAZAAR_LISTING_CREATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "mode": "fixed",
                "title": "Vintage chair",
                "image_urls": [
                    "api/media/dm-chat.webp",
                    "api/media/sg-cache.webp",
                    "api/media/chair-1.webp",
                ],
                "end_time": "2026-06-01T00:00:00+00:00",
                "currency": "USD",
                "status": "active",
                "price": 4500,
            },
        ),
    )
    assert bazaar.saved[0].image_urls == (_here("chair-1.webp"),)


async def test_bazaar_listing_created_happy_path(bazaar_handlers):
    handlers, bazaar = bazaar_handlers
    await handlers._on_bazaar_listing_created(
        _event(
            FederationEventType.BAZAAR_LISTING_CREATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "mode": "fixed",
                "title": "Vintage chair",
                "description": "Nice.",
                "image_urls": ["api/media/chair-1.webp"],
                "end_time": "2026-06-01T00:00:00+00:00",
                "currency": "USD",
                "status": "active",
                "price": 4500,
                "created_at": "2026-05-23T10:00:00+00:00",
            },
        ),
    )
    assert len(bazaar.saved) == 1
    listing = bazaar.saved[0]
    assert listing.post_id == "bzr-1"
    assert listing.title == "Vintage chair"
    assert listing.mode.value == "fixed"
    assert listing.status.value == "active"
    assert listing.price == 4500
    # The seller's household ships the photos: its name for them here.
    assert listing.image_urls == (_here("chair-1.webp"),)


async def test_bazaar_listing_created_missing_required_drops(bazaar_handlers):
    """Missing post_id / seller / mode means the payload is unusable — log + drop."""
    handlers, bazaar = bazaar_handlers
    await handlers._on_bazaar_listing_created(
        _event(
            FederationEventType.BAZAAR_LISTING_CREATED,
            {
                # post_id missing
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "mode": "fixed",
                "title": "X",
            },
        ),
    )
    assert bazaar.saved == []


async def test_bazaar_listing_created_unknown_mode_drops(bazaar_handlers):
    """Unknown mode/status from a forward-compatible peer → log + drop."""
    handlers, bazaar = bazaar_handlers
    await handlers._on_bazaar_listing_created(
        _event(
            FederationEventType.BAZAAR_LISTING_CREATED,
            {
                "post_id": "bzr-2",
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "mode": "future_mode_unknown",
                "title": "T",
            },
        ),
    )
    assert bazaar.saved == []


async def test_bazaar_listing_created_fk_violation_drops(bazaar_handlers):
    """FK violation (post hasn't landed yet) → log + drop; catch-up
    retries on the next §25.6 sync."""
    handlers, bazaar = bazaar_handlers
    bazaar.fail = True
    await handlers._on_bazaar_listing_created(
        _event(
            FederationEventType.BAZAAR_LISTING_CREATED,
            {
                "post_id": "bzr-3",
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "mode": "fixed",
                "title": "T",
            },
        ),
    )
    assert bazaar.saved == []


async def test_bazaar_handlers_not_registered_without_repo(bus, repos):
    """No bazaar_repo → BAZAAR_LISTING_CREATED not registered."""
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.BAZAAR_LISTING_CREATED not in types


# ─── Bazaar status updates (F8) ──────────────────────────────────────


class _FakeBazaarRepoWithStatus:
    """Stub matching the AbstractBazaarRepo slice the F8 handler uses.
    Listings live in ``sp-1`` unless ``listing_space`` says otherwise."""

    def __init__(self) -> None:
        self.sold: list[tuple[str, str, int]] = []
        self.expired: list[str] = []
        self.cancelled: list[str] = []
        #: The end stamp each ``mark_sold`` / ``mark_cancelled`` stored.
        self.stamps: list[str | None] = []
        self.listing_space: dict[str, str] = {}
        self.fail = False
        #: Pending offers of ours on the listing — ``(id, offerer)``.
        self.pending_offers: list[tuple[str, str]] = []
        self.offer_status: list[tuple[str, str]] = []

    async def list_offers_for_listing(self, listing_post_id, *, status=None):
        return [
            BazaarOffer(
                id=oid,
                listing_post_id=listing_post_id,
                offerer_user_id=who,
                amount=1,
                created_at="",
            )
            for oid, who in self.pending_offers
        ]

    async def update_offer_status(self, offer_id, new_status, *, reason=None):
        if offer_id == "o-gone":
            raise OfferStateError("already answered")
        self.offer_status.append((offer_id, new_status))

    async def get_listing(self, post_id):
        return SimpleNamespace(
            post_id=post_id,
            space_id=self.listing_space.get(post_id, "sp-1"),
            seller_user_id="u-seller",
            status=BazaarStatus.ACTIVE,
        )

    async def mark_sold(
        self, post_id, *, space_id, winner_user_id, winning_price, sold_at=None
    ):
        if self.fail:
            raise ValueError("not active")
        self.sold.append((post_id, winner_user_id, int(winning_price)))
        self.stamps.append(sold_at)

    async def mark_expired(self, post_id, *, space_id):
        if self.fail:
            raise ValueError("not active")
        self.expired.append(post_id)
        return True

    async def mark_cancelled(self, post_id, *, space_id, ended_at=None):
        if self.fail:
            raise ValueError("not active")
        self.cancelled.append(post_id)
        self.stamps.append(ended_at)
        return True


@pytest.fixture
def bazaar_status_handlers(bus, repos):
    bazaar = _FakeBazaarRepoWithStatus()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        bazaar_repo=bazaar,
    )
    h.attach_to(_FakeFederationService())
    return h, bazaar


async def test_bazaar_listing_updated_sold_routes_to_mark_sold(
    bazaar_status_handlers,
):
    handlers, bazaar = bazaar_status_handlers
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "status": "sold",
                "winner_user_id": "u-bidder",
                "winning_price": 4200,
            },
        ),
    )
    assert bazaar.sold == [("bzr-1", "u-bidder", 4200)]
    assert bazaar.expired == []
    assert bazaar.cancelled == []


async def test_a_sale_closes_our_pending_offers_but_the_winners(
    bazaar_status_handlers,
):
    """v_73: the seller's household rejected every other pending offer when
    it accepted one; ours follow (no notice, as there). The winner's own
    offer waits for its ``BAZAAR_OFFER_UPDATED`` accept."""
    handlers, bazaar = bazaar_status_handlers
    bazaar.pending_offers = [
        ("o-win", "u-bidder"),
        ("o-lose", "u-other"),
        ("o-gone", "u-other"),
    ]
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "status": "sold",
                "winner_user_id": "u-bidder",
                "winning_price": 4200,
            },
        ),
    )
    assert bazaar.offer_status == [("o-lose", "rejected")]


async def test_bazaar_listing_updated_expired_routes_to_mark_expired(
    bazaar_status_handlers,
):
    handlers, bazaar = bazaar_status_handlers
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {"post_id": "bzr-1", "space_id": "sp-1", "status": "expired"},
        ),
    )
    assert bazaar.expired == ["bzr-1"]


async def test_bazaar_listing_updated_cancelled_routes_to_mark_cancelled(
    bazaar_status_handlers,
):
    handlers, bazaar = bazaar_status_handlers
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {"post_id": "bzr-1", "space_id": "sp-1", "status": "cancelled"},
        ),
    )
    assert bazaar.cancelled == ["bzr-1"]


async def test_a_withdrawal_ends_the_listing_when_the_seller_said(
    bazaar_status_handlers,
):
    """The announced ``end_time`` (the withdrawal) is stored, so the
    listing's Ask-the-seller threads close here when they close there."""
    handlers, bazaar = bazaar_status_handlers
    ended = datetime.now(UTC) - timedelta(minutes=3)
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "status": "cancelled",
                "end_time": ended.isoformat(),
            },
        ),
    )
    assert bazaar.stamps == [ended.isoformat()]


@pytest.mark.parametrize("end_time", [None, "garbage", "2999-01-01T00:00:00+00:00"])
async def test_a_withdrawal_without_a_usable_stamp_ends_on_arrival(
    bazaar_status_handlers, end_time
):
    """An older seller's household sends no stamp; a future one would hold
    the threads open — both read as the moment the news arrived."""
    handlers, bazaar = bazaar_status_handlers
    before = datetime.now(UTC)
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "status": "cancelled",
                "end_time": end_time,
            },
        ),
    )
    (stamp,) = bazaar.stamps
    assert before <= datetime.fromisoformat(stamp) <= datetime.now(UTC)


async def test_a_sale_keeps_the_sellers_sale_time(bazaar_status_handlers):
    handlers, bazaar = bazaar_status_handlers
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {
                "post_id": "bzr-1",
                "space_id": "sp-1",
                "status": "sold",
                "winner_user_id": "u-bidder",
                "winning_price": 4200,
                "sold_at": "2026-10-30 09:15:00",
            },
        ),
    )
    # Stored in the column's own shape (SQLite ``datetime('now')``).
    assert bazaar.stamps == ["2026-10-30 09:15:00"]


async def test_bazaar_listing_updated_sold_missing_winner_drops(
    bazaar_status_handlers,
):
    """A sold update without winner/price is malformed — drop it."""
    handlers, bazaar = bazaar_status_handlers
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {"post_id": "bzr-1", "space_id": "sp-1", "status": "sold"},
        ),
    )
    assert bazaar.sold == []


async def test_bazaar_listing_updated_replay_against_terminal_state_is_silent(
    bazaar_status_handlers,
):
    """``mark_*`` raises when the row is already in a terminal state
    (gated on ``status='active'``). The handler swallows so an
    out-of-order replay doesn't error."""
    handlers, bazaar = bazaar_status_handlers
    bazaar.fail = True
    await handlers._on_bazaar_listing_updated(
        _event(
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {"post_id": "bzr-1", "space_id": "sp-1", "status": "cancelled"},
        ),
    )
    # No exception bubbled; cancelled list stayed empty.
    assert bazaar.cancelled == []


async def test_bazaar_listing_updated_handler_not_registered_without_repo(
    bus,
    repos,
):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.BAZAAR_LISTING_UPDATED not in types


# ─── Bazaar bids + offer acceptance (F7) ──────────────────────────────


class _FakeBazaarRepoWithBids:
    """Adds bid-handling methods to the F8 stub for F7 coverage."""

    def __init__(self) -> None:
        self.placed: list = []
        self.accepted: list[str] = []
        self.existing_bids: dict[str, object] = {}
        self.listing_space: dict[str, str] = {}
        self.fail_place = False
        self.offers: dict[str, BazaarOffer] = {}
        self.offer_status: list[tuple[str, str]] = []
        self.mode = BazaarMode.NEGOTIABLE
        self.status = BazaarStatus.ACTIVE
        self.end_time = "2026-06-08T00:00:00+00:00"
        self.withdrawn: list[str] = []
        self.advanced: list[tuple[str, str]] = []

    async def get_listing(self, post_id):
        return BazaarListing(
            post_id=post_id,
            space_id=self.listing_space.get(post_id, "sp-1"),
            seller_user_id="u-seller",
            mode=self.mode,
            title="Bike",
            end_time=self.end_time,
            currency="EUR",
            status=self.status,
            created_at="",
        )

    async def get_offer(self, offer_id):
        return self.offers.get(offer_id)

    async def create_offer(self, offer):
        self.offers[offer.id] = offer
        return offer

    async def update_offer_status(self, offer_id, new_status, *, reason=None):
        offer = self.offers.get(offer_id)
        if offer is None:
            raise KeyError(offer_id)
        if offer.status != "pending":
            raise OfferStateError(f"{offer.status} -> {new_status}")
        self.offers[offer_id] = replace(
            offer,
            status=new_status,
            rejection_reason=reason if new_status == "rejected" else None,
        )
        self.offer_status.append((offer_id, new_status))
        return self.offers[offer_id]

    async def reject_other_pending_offers(self, listing_post_id, *, except_offer_id):
        n = 0
        for o in list(self.offers.values()):
            if (
                o.listing_post_id == listing_post_id
                and o.id != except_offer_id
                and o.status == "pending"
            ):
                await self.update_offer_status(o.id, "rejected")
                n += 1
        return n

    async def list_offers_for_listing(self, listing_post_id, *, status=None):
        return [
            o
            for o in self.offers.values()
            if o.listing_post_id == listing_post_id
            and (status is None or o.status == status)
        ]

    async def get_bid(self, bid_id):
        return self.existing_bids.get(bid_id)

    async def place_bid(self, bid, *, space_id):
        if self.fail_place:
            raise ValueError("listing not active")
        self.placed.append(bid)
        self.existing_bids[bid.id] = bid
        return bid

    async def advance_bid(self, bid_id, state, *, space_id, reason=None):
        """A bid only ever advances (``BID_STATES``): ``True`` when its
        state changed. ``accepted`` / ``withdrawn`` list the bids that
        advanced there; ``advanced`` every call."""
        self.advanced.append((bid_id, state))
        bid = self.existing_bids.get(bid_id)
        if bid is None:
            return False
        if self.listing_space.get(bid.listing_post_id, "sp-1") != space_id:
            return False
        held = bid_rank(
            accepted=getattr(bid, "accepted", False),
            rejected=getattr(bid, "rejected", False),
            withdrawn=getattr(bid, "withdrawn", False),
        )
        if BID_STATES.index(state) <= held:
            return False
        flags = {
            "accepted": state == "accepted",
            "rejected": state == "rejected",
            "withdrawn": state == "withdrawn",
            "rejection_reason": reason if state == "rejected" else None,
        }
        self.existing_bids[bid_id] = (
            replace(bid, **flags)
            if isinstance(bid, BazaarBid)
            else SimpleNamespace(**(vars(bid) | flags))
        )
        if state == "accepted":
            self.accepted.append(bid_id)
        if state == "withdrawn":
            self.withdrawn.append(bid_id)
        return True


@pytest.fixture
def bazaar_bids_handlers(bus, repos):
    bazaar = _FakeBazaarRepoWithBids()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        bazaar_repo=bazaar,
    )
    h.attach_to(_FakeFederationService())
    return h, bazaar


async def test_bazaar_bid_placed_persists_bid(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {
                "bid_id": "bid-1",
                "listing_post_id": "bzr-1",
                "bidder_user_id": "u-bidder",
                "amount": 4200,
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "new_end_time": "2026-06-01T00:00:00+00:00",
                "message": "my offer",
            },
        ),
    )
    assert len(bazaar.placed) == 1
    bid = bazaar.placed[0]
    assert bid.id == "bid-1"
    assert bid.amount == 4200
    assert bid.message == "my offer"


async def test_bazaar_bid_placed_ignores_sender_created_at(bazaar_bids_handlers):
    """A sender-chosen timestamp is ignored — it would let a relayed bid
    backdate itself to win a tied amount; the repo stamps arrival time."""
    handlers, bazaar = bazaar_bids_handlers
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {
                "bid_id": "bid-1",
                "listing_post_id": "bzr-1",
                "bidder_user_id": "u-bidder",
                "amount": 4200,
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "created_at": "2026-01-01T00:00:00+00:00",
            },
        ),
    )
    assert not bazaar.placed[0].created_at


async def test_bazaar_bid_placed_missing_created_at_falls_back_to_empty(
    bazaar_bids_handlers,
):
    """No timestamp anywhere in the payload — the handler must NOT invent
    one; it hands the repo a falsy value so the repo's own default (a
    real "now", not the historical literal ``""``) can kick in."""
    handlers, bazaar = bazaar_bids_handlers
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {
                "bid_id": "bid-1",
                "listing_post_id": "bzr-1",
                "bidder_user_id": "u-bidder",
                "amount": 4200,
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
            },
        ),
    )
    assert not bazaar.placed[0].created_at


async def test_bazaar_bid_placed_idempotent_on_replay(bazaar_bids_handlers):
    """Replay or out-of-order delivery — drop silently if bid_id already
    landed."""
    handlers, bazaar = bazaar_bids_handlers
    # Seed an existing bid.
    bazaar.existing_bids["bid-1"] = object()
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {
                "bid_id": "bid-1",
                "listing_post_id": "bzr-1",
                "bidder_user_id": "u-bidder",
                "amount": 4200,
                "space_id": "sp-1",
                "seller_user_id": "u-seller",
                "new_end_time": "2026-06-01T00:00:00+00:00",
            },
        ),
    )
    assert bazaar.placed == []


async def test_bazaar_bid_placed_missing_required_drops(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {"bid_id": "bid-1"},  # missing listing_post_id, bidder, amount
        ),
    )
    assert bazaar.placed == []


async def test_bazaar_offer_accepted_advances_the_bid_to_accepted(
    bazaar_bids_handlers,
):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-winning"] = SimpleNamespace(
        id="bid-winning", listing_post_id="bzr-1", bidder_user_id="u-bidder", amount=1
    )
    await handlers._on_bazaar_offer_accepted(
        _event(
            FederationEventType.BAZAAR_OFFER_ACCEPTED,
            {
                "bid_id": "bid-winning",
                "listing_post_id": "bzr-1",
                "space_id": "sp-1",
                "buyer_user_id": "u-bidder",
                "price": 4500,
            },
        ),
    )
    assert bazaar.advanced == [("bid-winning", "accepted")]
    assert bazaar.accepted == ["bid-winning"]
    assert bazaar.existing_bids["bid-winning"].accepted is True


def _capture(bus, *types) -> list:
    seen: list = []

    async def _keep(evt):
        seen.append(evt)

    for t in types:
        bus.subscribe(t, _keep)
    return seen


async def test_a_remote_bid_is_published_with_its_origin(bus, bazaar_bids_handlers):
    """The seller's household hears of a remote bid (notification + live
    refresh); ``origin_instance_id`` keeps the outbound bridge from
    sending it back."""
    handlers, _bazaar = bazaar_bids_handlers
    seen = _capture(bus, BazaarBidPlaced)
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {
                "bid_id": "bid-1",
                "listing_post_id": "bzr-1",
                "bidder_user_id": "u-bidder",
                "amount": 4200,
                "space_id": "sp-1",
            },
        ),
    )
    [evt] = seen
    assert (evt.bid_id, evt.seller_user_id, evt.origin_instance_id) == (
        "bid-1",
        "u-seller",
        "peer-a",
    )
    assert evt.offer_id == ""


async def test_a_failed_bid_publishes_nothing(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.fail_place = True
    seen = _capture(bus, BazaarBidPlaced)
    await handlers._on_bazaar_bid_placed(
        _event(
            FederationEventType.BAZAAR_BID_PLACED,
            {
                "bid_id": "bid-1",
                "listing_post_id": "bzr-1",
                "bidder_user_id": "u-bidder",
                "amount": 4200,
                "space_id": "sp-1",
            },
        ),
    )
    assert seen == []


async def test_a_remote_bid_acceptance_tells_the_buyer(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-w"] = SimpleNamespace(
        id="bid-w", listing_post_id="bzr-1", bidder_user_id="u-bidder", amount=4500
    )
    seen = _capture(bus, BazaarOfferAccepted)
    await handlers._on_bazaar_offer_accepted(
        _event(
            FederationEventType.BAZAAR_OFFER_ACCEPTED,
            {"bid_id": "bid-w"},
            space_id="sp-1",
        )
    )
    [evt] = seen
    assert (evt.buyer_user_id, evt.price, evt.bid_id, evt.origin_instance_id) == (
        "u-bidder",
        4500,
        "bid-w",
        "peer-a",
    )


async def test_a_replayed_bid_acceptance_publishes_nothing(bus, bazaar_bids_handlers):
    """Accepted here already: the bid does not advance, the buyer is not
    told twice."""
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-w"] = SimpleNamespace(
        id="bid-w",
        listing_post_id="bzr-1",
        bidder_user_id="u-bidder",
        amount=4500,
        accepted=True,
    )
    seen = _capture(bus, BazaarOfferAccepted)
    await handlers._on_bazaar_offer_accepted(
        _event(
            FederationEventType.BAZAAR_OFFER_ACCEPTED,
            {"bid_id": "bid-w"},
            space_id="sp-1",
        )
    )
    assert seen == []


# ─── Bazaar offers (v_73) ────────────────────────────────────────────


def _offer_made(**overrides) -> dict:
    return {
        "offer_id": "o-new",
        "listing_post_id": "bzr-1",
        "offerer_user_id": "u-remote",
        "amount": 9000,
        "message": "hold it for me?",
        "space_id": "sp-1",
        "created_at": "2001-01-01T00:00:00+00:00",
        **overrides,
    }


def _offer(offer_id="o-1", offerer="u-buyer", status="pending", listing="bzr-1"):
    return BazaarOffer(
        id=offer_id,
        listing_post_id=listing,
        offerer_user_id=offerer,
        amount=9000,
        created_at="",
        status=status,
    )


async def test_an_offer_for_our_sellers_listing_is_stored_and_told(
    bus, bazaar_bids_handlers
):
    handlers, bazaar = bazaar_bids_handlers
    seen = _capture(bus, BazaarBidPlaced)
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made())
    )
    stored = bazaar.offers["o-new"]
    assert (stored.offerer_user_id, stored.amount, stored.message, stored.status) == (
        "u-remote",
        9000,
        "hold it for me?",
        "pending",
    )
    # Arrival time, never the sender's clock.
    assert not stored.created_at.startswith("2001")
    [evt] = seen
    assert (evt.offer_id, evt.bid_id, evt.seller_user_id, evt.message) == (
        "o-new",
        "",
        "u-seller",
        "hold it for me?",
    )
    assert evt.origin_instance_id == "peer-a"


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("no offer id", {"offer_id": ""}),
        ("no listing", {"listing_post_id": ""}),
        ("no offerer", {"offerer_user_id": ""}),
        ("amount missing", {"amount": None}),
        ("amount zero", {"amount": 0}),
        ("amount negative", {"amount": -5}),
        ("amount a string", {"amount": "9000"}),
        ("amount a bool", {"amount": True}),
        ("message not text", {"message": 7}),
        ("message too long", {"message": "x" * 281}),
        ("the seller offers on their own listing", {"offerer_user_id": "u-seller"}),
    ],
)
async def test_a_malformed_offer_is_dropped(
    bus, bazaar_bids_handlers, label, overrides
):
    handlers, bazaar = bazaar_bids_handlers
    seen = _capture(bus, BazaarBidPlaced)
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made(**overrides))
    )
    assert bazaar.offers == {}, label
    assert seen == [], label


async def test_an_offer_at_the_message_limit_is_kept(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made(message="x" * 280))
    )
    assert "o-new" in bazaar.offers


async def test_an_offer_on_an_auction_is_dropped(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.mode = BazaarMode.AUCTION
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made())
    )
    assert bazaar.offers == {}


async def test_an_offer_whose_seller_is_not_ours_is_dropped(
    repos, bazaar_bids_handlers, caplog
):
    handlers, bazaar = bazaar_bids_handlers
    repos["auth"].local_users = frozenset()
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_offer_made(
            _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made())
        )
    assert bazaar.offers == {}
    assert "seller is not ours" in caplog.text


async def test_a_replayed_offer_changes_nothing(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-new"] = _offer("o-new", offerer="u-remote", status="withdrawn")
    seen = _capture(bus, BazaarBidPlaced)
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made())
    )
    assert bazaar.offers["o-new"].status == "withdrawn"
    assert seen == []


async def test_an_offer_into_another_space_is_refused(bazaar_bids_handlers, caplog):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.listing_space["bzr-1"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_offer_made(
            _event(
                FederationEventType.BAZAAR_OFFER_MADE,
                _offer_made(space_id="sp-a"),
                space_id="sp-a",
            )
        )
    assert bazaar.offers == {}


async def test_a_failed_offer_insert_publishes_nothing(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers

    async def _boom(offer):
        raise RuntimeError("constraint")

    bazaar.create_offer = _boom
    seen = _capture(bus, BazaarBidPlaced)
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made())
    )
    assert seen == []


async def test_an_accepted_offer_closes_our_other_offers(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    bazaar.offers["o-2"] = _offer("o-2", offerer="u-buyer2")
    bazaar.offers["o-x"] = _offer("o-x", listing="bzr-other")
    seen = _capture(bus, BazaarOfferAccepted)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "accepted", "space_id": "sp-1"},
        )
    )
    assert {k: o.status for k, o in bazaar.offers.items()} == {
        "o-1": "accepted",
        "o-2": "rejected",
        "o-x": "pending",
    }
    [evt] = seen
    assert (evt.offer_id, evt.buyer_user_id, evt.price, evt.origin_instance_id) == (
        "o-1",
        "u-buyer",
        9000,
        "peer-a",
    )


async def test_a_rejected_offer_tells_the_offerer(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    seen = _capture(bus, BazaarOfferRejected)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "rejected", "space_id": "sp-1"},
        )
    )
    assert bazaar.offers["o-1"].status == "rejected"
    [evt] = seen
    assert (evt.offer_id, evt.bid_id, evt.bidder_user_id) == ("o-1", "o-1", "u-buyer")


async def test_a_withdrawn_offer_is_closed_for_our_seller(
    repos, bus, bazaar_bids_handlers
):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1", offerer="u-remote")
    seen = _capture(bus, BazaarBidWithdrawn)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "withdrawn", "space_id": "sp-1"},
        )
    )
    assert bazaar.offers["o-1"].status == "withdrawn"
    assert ("acts_for", "sp-1", "u-remote") in repos["auth"].calls
    [evt] = seen
    assert evt.offer_id == "o-1" and evt.origin_instance_id == "peer-a"


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("no offer id", {"status": "accepted"}),
        ("an unknown status", {"offer_id": "o-1", "status": "pending"}),
        ("an unknown offer", {"offer_id": "o-nope", "status": "accepted"}),
    ],
)
async def test_a_malformed_offer_update_is_dropped(
    bus, bazaar_bids_handlers, label, payload
):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    seen = _capture(bus, BazaarOfferAccepted)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED, {"space_id": "sp-1", **payload}
        )
    )
    assert bazaar.offers["o-1"].status == "pending", label
    assert seen == [], label


async def test_an_answer_for_an_offer_none_of_ours_made_is_dropped(
    repos, bazaar_bids_handlers, caplog
):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1", offerer="u-stranger")
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_offer_updated(
            _event(
                FederationEventType.BAZAAR_OFFER_UPDATED,
                {"offer_id": "o-1", "status": "accepted", "space_id": "sp-1"},
            )
        )
    assert bazaar.offers["o-1"].status == "pending"
    assert "none of ours" in caplog.text


async def test_a_replayed_answer_publishes_nothing(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1", status="accepted")
    seen = _capture(bus, BazaarOfferAccepted)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "accepted", "space_id": "sp-1"},
        )
    )
    assert seen == []


async def test_an_answer_into_another_space_is_refused(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    bazaar.listing_space["bzr-1"] = "sp-b"
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "accepted", "space_id": "sp-a"},
            space_id="sp-a",
        )
    )
    assert bazaar.offers["o-1"].status == "pending"


async def test_offer_handlers_need_a_space(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made(space_id=""))
    )
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "accepted"},
        )
    )
    assert set(bazaar.offers) == {"o-1"}
    assert bazaar.offers["o-1"].status == "pending"


async def test_offer_handlers_registered_with_a_bazaar_repo(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        bazaar_repo=_FakeBazaarRepoWithBids(),
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.BAZAAR_OFFER_MADE in types
    assert FederationEventType.BAZAAR_OFFER_UPDATED in types


async def test_offer_handlers_without_a_repo_do_nothing(handlers):
    await handlers._on_bazaar_offer_made(
        _event(FederationEventType.BAZAAR_OFFER_MADE, _offer_made())
    )
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "accepted", "space_id": "sp-1"},
        )
    )


async def test_bazaar_bid_handlers_not_registered_without_repo(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.BAZAAR_BID_PLACED not in types
    assert FederationEventType.BAZAAR_OFFER_ACCEPTED not in types


# ─── Schedule poll create (F5) ───────────────────────────────────────


@pytest.fixture
def schedule_handlers(bus, repos):
    poll = _FakePollRepo()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        poll_repo=poll,
    )
    h.attach_to(_FakeFederationService())
    return h, poll


async def test_schedule_created_persists_meta_and_slots(schedule_handlers):
    handlers, poll = schedule_handlers
    await handlers._on_schedule_created(
        _event(
            FederationEventType.SPACE_SCHEDULE_CREATED,
            {
                "post_id": "p-sched",
                "title": "Picnic?",
                "deadline": "2026-08-01",
                "space_id": "sp-1",
                "slots": [
                    {
                        "id": "s1",
                        "slot_date": "2026-07-01",
                        "start_time": "14:00",
                        "end_time": "16:00",
                        "position": 0,
                    },
                ],
            },
        ),
    )
    assert len(poll.scheduled) == 1
    assert poll.scheduled[0]["post_id"] == "p-sched"
    assert poll.scheduled[0]["title"] == "Picnic?"


async def test_schedule_created_missing_field_drops(schedule_handlers):
    handlers, poll = schedule_handlers
    await handlers._on_schedule_created(
        _event(
            FederationEventType.SPACE_SCHEDULE_CREATED,
            {"post_id": "p-sched", "title": "Picnic?"},  # missing slots
        ),
    )
    assert poll.scheduled == []


async def test_schedule_created_repo_failure_swallowed(schedule_handlers):
    """FK race (wrapper post not yet landed) — log + drop."""
    handlers, poll = schedule_handlers
    poll.fail_create_schedule = True
    await handlers._on_schedule_created(
        _event(
            FederationEventType.SPACE_SCHEDULE_CREATED,
            {
                "post_id": "p-orphan",
                "title": "X",
                "slots": [{"id": "s1", "slot_date": "2026-07-01"}],
            },
        ),
    )
    assert poll.scheduled == []


async def test_schedule_created_not_registered_without_poll_repo(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    fed = _FakeFederationService()
    h.attach_to(fed)
    types = {t for t, _ in fed._event_registry.registered}
    assert FederationEventType.SPACE_SCHEDULE_CREATED not in types


# ─── peer-supplied tz is validated at the trust boundary ───────────────


@pytest.mark.parametrize(
    ("wire_tz", "expected"),
    [
        ("Foo/Bar", "UTC"),
        ("Europe/Zurich", "Europe/Zurich"),
    ],
)
async def test_calendar_saved_validates_peer_tz(repos, handlers, wire_tz, expected):
    """An unknown IANA name from a peer must not reach the SPA (``Intl``
    raises ``RangeError`` on it, breaking the whole space calendar tab).
    Fail closed on the value, not the event — the row still lands,
    anchored to ``"UTC"``."""
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-tz",
                "calendar_id": "cal-1",
                "summary": "Zone test",
                "created_by": "u-remote",
                "start": "2026-09-10T18:00:00+00:00",
                "end": "2026-09-10T20:00:00+00:00",
                "tz": wire_tz,
            },
            space_id="sp-1",
        )
    )
    _space_id, ev = repos["calendar"]._events["e-tz"]
    assert ev.tz == expected


# ─── §24.11 cross-space refusals ─────────────────────────────
#
# Every handler below is fed an envelope the pipeline gated on space A
# that names a row of space B. The write must not land, a WARNING must
# say so, and no bus event may fire.


def _seed_other_space(repos):
    """Give space ``sp-b`` one row of every kind the handlers mutate."""
    repos["task"].rows.claim("t-b", "sp-b")
    repos["page"].rows.claim("p-b", "sp-b")
    repos["page"].rows.claim("hh-page", None)  # a household (personal) page
    repos["sticky"].rows.claim("s-b", "sp-b")
    repos["calendar"]._events["e-b"] = ("sp-b", SimpleNamespace(created_by="u-author"))


@pytest.fixture
def other_space(repos):
    _seed_other_space(repos)
    return repos


async def test_task_saved_cross_space_is_refused(other_space, handlers, caplog):
    with caplog.at_level("WARNING"):
        await handlers._on_task_saved(
            _event(
                FederationEventType.SPACE_TASK_UPDATED,
                {"id": "t-b", "list_id": "l-b", "title": "stolen"},
                space_id="sp-a",
            )
        )
    assert other_space["task"].saved == []
    assert other_space["task"].rows.space_of["t-b"] == "sp-b"
    assert "is not in space sp-a" in caplog.text


async def test_task_deleted_cross_space_is_refused(other_space, handlers, caplog):
    with caplog.at_level("WARNING"):
        await handlers._on_task_deleted(
            _event(
                FederationEventType.SPACE_TASK_DELETED,
                {"id": "t-b"},
                space_id="sp-a",
            )
        )
    assert other_space["task"].deleted == []
    assert other_space["task"].rows.space_of["t-b"] == "sp-b"
    assert "is not in space sp-a" in caplog.text


async def test_page_saved_cross_space_is_refused(other_space, handlers, caplog):
    with caplog.at_level("WARNING"):
        await handlers._on_page_saved(
            _event(
                FederationEventType.SPACE_PAGE_UPDATED,
                {"id": "p-b", "title": "stolen", "content": "x"},
                space_id="sp-a",
            )
        )
    assert other_space["page"].saved == []
    assert "is not in space sp-a" in caplog.text


async def test_page_deleted_cross_space_is_refused(other_space, handlers, caplog):
    with caplog.at_level("WARNING"):
        await handlers._on_page_deleted(
            _event(
                FederationEventType.SPACE_PAGE_DELETED,
                {"id": "p-b"},
                space_id="sp-a",
            )
        )
    assert other_space["page"].deleted == []
    assert other_space["page"].rows.space_of["p-b"] == "sp-b"
    assert "is not in space sp-a" in caplog.text


async def test_space_page_deleted_cannot_reach_the_personal_pages_table(
    other_space, handlers, caplog
):
    """A SPACE_PAGE_DELETED routed for a space never touches ``pages``.

    The household page id lives in the personal ``pages`` table
    (``space_id IS NULL``). The repo's delete now picks its table from
    the gated space, so a space-routed delete can't reach it — this
    asserts the handler passes that scope through.
    """
    with caplog.at_level("WARNING"):
        await handlers._on_page_deleted(
            _event(
                FederationEventType.SPACE_PAGE_DELETED,
                {"id": "hh-page"},
                space_id="sp-a",
            )
        )
    assert other_space["page"].deleted == []
    assert other_space["page"].rows.space_of["hh-page"] is None
    assert "is not in space sp-a" in caplog.text


async def test_sticky_saved_cross_space_is_refused(other_space, handlers, caplog):
    with caplog.at_level("WARNING"):
        await handlers._on_sticky_saved(
            _event(
                FederationEventType.SPACE_STICKY_UPDATED,
                {"id": "s-b", "author": "u-1", "content": "stolen"},
                space_id="sp-a",
            )
        )
    assert other_space["sticky"].saved == []
    assert "is not in space sp-a" in caplog.text


async def test_sticky_deleted_cross_space_is_refused(other_space, handlers, caplog):
    with caplog.at_level("WARNING"):
        await handlers._on_sticky_deleted(
            _event(
                FederationEventType.SPACE_STICKY_DELETED,
                {"id": "s-b"},
                space_id="sp-a",
            )
        )
    assert other_space["sticky"].deleted == []
    assert other_space["sticky"].rows.space_of["s-b"] == "sp-b"
    assert "is not in space sp-a" in caplog.text


async def test_calendar_saved_cross_space_is_refused(
    bus, other_space, handlers, caplog
):
    """No row change, no CalendarEventCreated, no buffer flush."""
    seen = []
    bus.subscribe(CalendarEventCreated, lambda e: seen.append(e))
    with caplog.at_level("WARNING"):
        await handlers._on_calendar_saved(
            _event(
                FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
                {
                    "id": "e-b",
                    "calendar_id": "cal-a",
                    "summary": "stolen",
                    "created_by": "u-1",
                    "start": "2026-05-15T18:00:00+00:00",
                    "end": "2026-05-15T20:00:00+00:00",
                },
                space_id="sp-a",
            )
        )
    assert other_space["calendar"].saved == []
    assert other_space["calendar"].flush_calls == []
    assert seen == []
    assert "is not in space sp-a" in caplog.text


async def test_calendar_deleted_cross_space_is_refused(
    bus, other_space, handlers, caplog
):
    """No row change and no CalendarEventDeleted on the bus."""
    seen = []
    bus.subscribe(CalendarEventDeleted, lambda e: seen.append(e))
    with caplog.at_level("WARNING"):
        await handlers._on_calendar_deleted(
            _event(
                FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
                {"id": "e-b"},
                space_id="sp-a",
            )
        )
    assert other_space["calendar"].deleted == []
    assert "e-b" in other_space["calendar"]._events
    assert seen == []
    assert "is not in space sp-a" in caplog.text


async def test_rsvp_updated_cross_space_is_refused(other_space, handlers, caplog):
    occ = "2026-05-15T18:00:00+00:00"
    with caplog.at_level("WARNING"):
        await handlers._on_rsvp_updated(
            _event(
                FederationEventType.SPACE_RSVP_UPDATED,
                {
                    "event_id": "e-b",
                    "user_id": "u-attacker",
                    "occurrence_at": occ,
                    "status": "going",
                    "updated_at": "2026-05-10T00:00:00+00:00",
                },
                space_id="sp-a",
            )
        )
    assert other_space["calendar"].rsvps == {}
    assert other_space["calendar"].buffer == {}
    assert "is not in space sp-a" in caplog.text


async def test_rsvp_deleted_cross_space_is_refused(other_space, handlers, caplog):
    occ = "2026-05-15T18:00:00+00:00"
    other_space["calendar"].rsvps[("e-b", "u-9", occ)] = SimpleNamespace(
        user_id="u-9", status="going", updated_at=""
    )
    with caplog.at_level("WARNING"):
        await handlers._on_rsvp_deleted(
            _event(
                FederationEventType.SPACE_RSVP_DELETED,
                {
                    "event_id": "e-b",
                    "user_id": "u-9",
                    "occurrence_at": occ,
                    "updated_at": "2026-05-10T00:00:00+00:00",
                },
                space_id="sp-a",
            )
        )
    assert ("e-b", "u-9", occ) in other_space["calendar"].rsvps
    assert other_space["calendar"].buffer == {}
    assert "is not in space sp-a" in caplog.text


async def test_buffered_rsvp_carries_the_gated_space(repos, handlers):
    """An out-of-order RSVP is buffered under the space it was gated on."""
    occ = "2026-05-15T18:00:00+00:00"
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-later",
                "user_id": "u-9",
                "occurrence_at": occ,
                "status": "going",
                "updated_at": "2026-05-10T00:00:00+00:00",
            },
            space_id="sp-a",
        )
    )
    assert repos["calendar"].buffer[("e-later", "u-9", occ)]["space_id"] == "sp-a"


@pytest.mark.parametrize(
    "handler_name,payload",
    [
        ("_on_task_saved", {"id": "t-1", "list_id": "l-1", "title": "x"}),
        ("_on_task_deleted", {"id": "t-1"}),
        ("_on_page_saved", {"id": "p-1", "title": "x"}),
        ("_on_page_deleted", {"id": "p-1"}),
        ("_on_sticky_saved", {"id": "s-1", "author": "u", "content": "x"}),
        ("_on_sticky_deleted", {"id": "s-1"}),
        (
            "_on_calendar_saved",
            {
                "id": "e-1",
                "calendar_id": "c-1",
                "summary": "x",
                "created_by": "u",
                "start": "2026-05-15T18:00:00+00:00",
                "end": "2026-05-15T19:00:00+00:00",
            },
        ),
        ("_on_calendar_deleted", {"id": "e-1"}),
        (
            "_on_rsvp_updated",
            {
                "event_id": "e-1",
                "user_id": "u",
                "occurrence_at": "2026-05-15T18:00:00+00:00",
                "status": "going",
                "updated_at": "2026-05-10T00:00:00+00:00",
            },
        ),
        (
            "_on_rsvp_deleted",
            {
                "event_id": "e-1",
                "user_id": "u",
                "occurrence_at": "2026-05-15T18:00:00+00:00",
                "updated_at": "2026-05-10T00:00:00+00:00",
            },
        ),
    ],
)
async def test_routing_payload_space_mismatch_is_dropped(
    repos, handlers, caplog, handler_name, payload
):
    """Routing field and payload copy disagree → nothing is written."""
    evt = _event(
        FederationEventType.SPACE_TASK_UPDATED,
        dict(payload, space_id="sp-b"),
        space_id="sp-a",
    )
    with caplog.at_level("WARNING"):
        await getattr(handlers, handler_name)(evt)
    assert repos["task"].saved == [] and repos["task"].deleted == []
    assert repos["page"].saved == [] and repos["page"].deleted == []
    assert repos["sticky"].saved == [] and repos["sticky"].deleted == []
    assert repos["calendar"].saved == [] and repos["calendar"].deleted == []
    assert repos["calendar"].rsvps == {} and repos["calendar"].buffer == {}
    assert "does not match payload space" in caplog.text


# ─── Cross-space refusal: polls, schedules, gallery, zones, bazaar ──────
#
# The fakes put every unknown row in ``sp-1``; these tests pin a row to
# ``sp-b`` and send the event gated for ``sp-a``.


async def test_poll_vote_cross_space_is_refused(repos, handlers, caplog):
    repos["poll"].valid_options.add(("p-b", "o-b"))
    repos["poll"].post_space["p-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_poll_vote(
            _event(
                FederationEventType.SPACE_POLL_VOTE_CAST,
                {"post_id": "p-b", "option_ids": ["o-b"], "voter_user_id": "u"},
                space_id="sp-a",
            )
        )
    assert repos["poll"].inserted == [] and repos["poll"].cleared == []
    assert "is not in space sp-a" in caplog.text


async def test_poll_closed_cross_space_is_refused(repos, handlers, caplog):
    repos["poll"].post_space["p-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_poll_closed(
            _event(
                FederationEventType.SPACE_POLL_CLOSED,
                {"post_id": "p-b"},
                space_id="sp-a",
            )
        )
    assert repos["poll"].closed == []
    assert "is not in space sp-a" in caplog.text


async def test_schedule_created_cross_space_is_refused(repos, handlers, caplog):
    repos["poll"].post_space["p-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_schedule_created(
            _event(
                FederationEventType.SPACE_SCHEDULE_CREATED,
                {
                    "post_id": "p-b",
                    "title": "x",
                    "slots": [{"id": "s", "slot_date": "2026-07-01"}],
                },
                space_id="sp-a",
            )
        )
    assert repos["poll"].scheduled == []
    assert "is not in space sp-a" in caplog.text


@pytest.mark.parametrize("response", ["yes", "retracted"])
async def test_schedule_response_cross_space_is_refused(
    repos, handlers, caplog, response
):
    repos["poll"].slot_space["s-b"] = "sp-b"
    repos["poll"].responses[("s-b", "u")] = "no"
    with caplog.at_level("WARNING"):
        await handlers._on_schedule_response_updated(
            _event(
                FederationEventType.SPACE_SCHEDULE_RESPONSE_UPDATED,
                {"slot_id": "s-b", "user_id": "u", "response": response},
                space_id="sp-a",
            )
        )
    assert repos["poll"].responses == {("s-b", "u"): "no"}
    assert "is not in space sp-a" in caplog.text


async def test_schedule_response_applies_in_space(repos, handlers):
    await handlers._on_schedule_response_updated(
        _event(
            FederationEventType.SPACE_SCHEDULE_RESPONSE_UPDATED,
            {"slot_id": "s-1", "user_id": "u", "response": "maybe"},
            space_id="sp-1",
        )
    )
    assert repos["poll"].responses == {("s-1", "u"): "maybe"}
    await handlers._on_schedule_response_updated(
        _event(
            FederationEventType.SPACE_SCHEDULE_RESPONSE_UPDATED,
            {"slot_id": "s-1", "user_id": "u", "response": "retracted"},
            space_id="sp-1",
        )
    )
    assert repos["poll"].responses == {}


async def test_schedule_finalized_is_scoped(repos, handlers, caplog):
    repos["poll"].post_space["p-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_schedule_finalized(
            _event(
                FederationEventType.SPACE_SCHEDULE_FINALIZED,
                {"post_id": "p-b", "slot_id": "s-1"},
                space_id="sp-a",
            )
        )
    assert repos["poll"].finalized == []
    assert "is not in space sp-a" in caplog.text
    await handlers._on_schedule_finalized(
        _event(
            FederationEventType.SPACE_SCHEDULE_FINALIZED,
            {"post_id": "p-1", "slot_id": "s-1"},
            space_id="sp-1",
        )
    )
    assert repos["poll"].finalized == [("p-1", "s-1")]


async def test_schedule_finalized_tells_who_answered_without_a_calendar_entry(
    repos, handlers, bus
):
    """A peer's finalise publishes the notification-only event — never
    ``SchedulePollFinalized``, whose calendar bridge would add a second
    calendar entry next to the organiser's — once per finalise."""
    finalized: list[SchedulePollFinalized] = []
    remote: list[RemoteSchedulePollFinalized] = []

    async def _fin(event: SchedulePollFinalized) -> None:
        finalized.append(event)

    async def _remote(event: RemoteSchedulePollFinalized) -> None:
        remote.append(event)

    bus.subscribe(SchedulePollFinalized, _fin)
    bus.subscribe(RemoteSchedulePollFinalized, _remote)
    evt = _event(
        FederationEventType.SPACE_SCHEDULE_FINALIZED,
        {"post_id": "p-1", "slot_id": "s-1"},
        space_id="sp-1",
    )
    await handlers._on_schedule_finalized(evt)
    await handlers._on_schedule_finalized(evt)  # redelivered
    assert finalized == []
    (event,) = remote
    assert (event.post_id, event.space_id, event.finalized_by) == (
        "p-1",
        "sp-1",
        "u-seller",
    )
    assert event.origin_instance_id == "peer-a"
    # Picking another time tells them again.
    await handlers._on_schedule_finalized(
        _event(
            FederationEventType.SPACE_SCHEDULE_FINALIZED,
            {"post_id": "p-1", "slot_id": "s-2"},
            space_id="sp-1",
        )
    )
    assert len(remote) == 2


async def test_refused_schedule_finalize_publishes_nothing(repos, handlers, bus):
    remote: list[RemoteSchedulePollFinalized] = []

    async def _remote(event: RemoteSchedulePollFinalized) -> None:
        remote.append(event)

    bus.subscribe(RemoteSchedulePollFinalized, _remote)
    repos["poll"].post_space["p-b"] = "sp-b"
    await handlers._on_schedule_finalized(
        _event(
            FederationEventType.SPACE_SCHEDULE_FINALIZED,
            {"post_id": "p-b", "slot_id": "s-1"},
            space_id="sp-a",
        )
    )
    assert remote == []


async def test_gallery_item_saved_cross_space_is_refused(gallery_handlers, caplog):
    handlers, gallery = gallery_handlers
    gallery.album_space["alb-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_item_saved(
            _event(
                FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                {"id": "gi-x", "album_id": "alb-b", "uploaded_by": "u"},
                space_id="sp-a",
            ),
        )
    assert gallery.created == [] and gallery.counts == {}
    assert "is not in space sp-a" in caplog.text


async def test_gallery_item_deleted_cross_space_is_refused(gallery_handlers, caplog):
    handlers, gallery = gallery_handlers
    gallery.album_space["alb-b"] = "sp-b"
    gallery.items_by_id["gi-b"] = SimpleNamespace(id="gi-b", album_id="alb-b")
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_item_deleted(
            _event(
                FederationEventType.SPACE_GALLERY_ITEM_DELETED,
                {"id": "gi-b"},
                space_id="sp-a",
            ),
        )
    assert gallery.deleted == [] and "gi-b" in gallery.items_by_id
    assert "is not in space sp-a" in caplog.text


class _FakeZoneRepo:
    def __init__(self) -> None:
        self.rows = _ScopedRows()
        self.stored: dict = {}
        self.upserted: list = []
        self.deleted: list[str] = []
        self.deleted_by: list[str] = []

    async def get(self, zone_id):
        if zone_id in self.stored and zone_id in self.rows.space_of:
            return self.stored[zone_id]
        return self.rows.row(zone_id)

    async def upsert(self, zone, *, space_id):
        if not self.rows.claim(zone.id, space_id):
            return False
        self.stored[zone.id] = zone
        self.upserted.append(zone)
        return True

    async def delete(self, zone_id, *, space_id, deleted_by=""):
        if not self.rows.drop(zone_id, space_id):
            return False
        self.deleted.append(zone_id)
        self.deleted_by.append(deleted_by)
        return True


@pytest.fixture
def zone_handlers(bus, repos):
    zones = _FakeZoneRepo()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        zone_repo=zones,
    )
    h.attach_to(_FakeFederationService())
    return h, zones


_ZONE = {
    "zone_id": "z-1",
    "name": "Home",
    "latitude": 47.1,
    "longitude": 8.5,
    "radius_m": 100,
}


async def test_zone_upserted_and_deleted_in_space(zone_handlers):
    handlers, zones = zone_handlers
    await handlers._on_zone_upserted(
        _event(FederationEventType.SPACE_ZONE_UPSERTED, dict(_ZONE), space_id="sp-1")
    )
    assert [z.id for z in zones.upserted] == ["z-1"]
    assert zones.upserted[0].space_id == "sp-1"
    await handlers._on_zone_deleted(
        _event(
            FederationEventType.SPACE_ZONE_DELETED, {"zone_id": "z-1"}, space_id="sp-1"
        )
    )
    assert zones.deleted == ["z-1"]


async def test_zone_upserted_malformed_or_missing_drops(zone_handlers):
    handlers, zones = zone_handlers
    await handlers._on_zone_upserted(
        _event(
            FederationEventType.SPACE_ZONE_UPSERTED, {"zone_id": "z"}, space_id="sp-1"
        )
    )
    await handlers._on_zone_upserted(
        _event(
            FederationEventType.SPACE_ZONE_UPSERTED,
            dict(_ZONE, latitude="nope"),
            space_id="sp-1",
        )
    )
    await handlers._on_zone_upserted(
        _event(FederationEventType.SPACE_ZONE_UPSERTED, dict(_ZONE))
    )
    await handlers._on_zone_deleted(
        _event(FederationEventType.SPACE_ZONE_DELETED, {}, space_id="sp-1")
    )
    assert zones.upserted == [] and zones.deleted == []


async def _zone_up(handlers, **over):
    await handlers._on_zone_upserted(
        _event(
            FederationEventType.SPACE_ZONE_UPSERTED,
            dict(_ZONE, **over),
            space_id="sp-1",
            from_instance="peer-x",
        )
    )


async def test_zone_upserted_applies_the_icon(zone_handlers):
    handlers, zones = zone_handlers
    await _zone_up(handlers, icon="🏫")
    assert zones.upserted[-1].icon == "🏫"


async def test_zone_upserted_publishes_with_origin(bus, zone_handlers):
    """A remote zone edit reaches open maps live: the handler publishes
    ``SpaceZoneUpserted`` tagged with the sender, so the outbound fan-out
    skips it (no echo) while the realtime frame still goes out."""
    handlers, _zones = zone_handlers
    seen = _record(bus, SpaceZoneUpserted)
    await _zone_up(handlers, icon="🏫")
    assert len(seen) == 1
    ev = seen[0]
    assert (ev.space_id, ev.zone_id, ev.icon) == ("sp-1", "z-1", "🏫")
    assert ev.origin_instance_id == "peer-x"


async def test_zone_upsert_refused_publishes_nothing(bus, zone_handlers):
    handlers, _zones = zone_handlers
    seen = _record(bus, SpaceZoneUpserted)
    await _zone_up(handlers, icon="not an emoji")
    assert seen == []


async def test_zone_deleted_publishes_with_origin(bus, zone_handlers):
    handlers, _zones = zone_handlers
    await _zone_up(handlers)
    seen = _record(bus, SpaceZoneDeleted)
    await handlers._on_zone_deleted(
        _event(
            FederationEventType.SPACE_ZONE_DELETED,
            {"zone_id": "z-1", "deleted_by": "u-admin"},
            space_id="sp-1",
            from_instance="peer-x",
        )
    )
    assert len(seen) == 1
    assert (seen[0].zone_id, seen[0].origin_instance_id) == ("z-1", "peer-x")


async def test_zone_upserted_without_icon_key_keeps_the_stored_icon(zone_handlers):
    """An older admin household (pre-icon) editing a zone must not wipe
    the icon a newer household set: an absent key means "keep"."""
    handlers, zones = zone_handlers
    await _zone_up(handlers, icon="🏫")
    await _zone_up(handlers, radius_m=300)  # no "icon" key at all
    assert zones.upserted[-1].radius_m == 300
    assert zones.upserted[-1].icon == "🏫"


async def test_zone_upserted_without_icon_key_never_copies_another_spaces_icon(
    zone_handlers,
):
    """The keep-the-stored-icon lookup is by zone id only: a row with the
    same id in ANOTHER space must never lend this space its icon."""
    handlers, zones = zone_handlers
    zones.rows.space_of["z-1"] = "sp-other"
    zones.stored["z-1"] = SimpleNamespace(id="z-1", space_id="sp-other", icon="🏫")
    await _zone_up(handlers)  # no "icon" key, for sp-1
    assert all(z.icon != "🏫" for z in zones.upserted)


async def test_zone_upserted_without_icon_key_new_zone_has_none(zone_handlers):
    handlers, zones = zone_handlers
    await _zone_up(handlers)
    assert zones.upserted[-1].icon is None


async def test_zone_upserted_explicit_null_icon_clears(zone_handlers):
    handlers, zones = zone_handlers
    await _zone_up(handlers, icon="🏫")
    await _zone_up(handlers, icon=None)
    assert zones.upserted[-1].icon is None


@pytest.mark.parametrize("icon", ["school", "🏫🏠", "", "<b>", 5, "🏫" * 17])
async def test_zone_upserted_invalid_icon_dropped(zone_handlers, caplog, icon):
    handlers, zones = zone_handlers
    with caplog.at_level("WARNING"):
        await _zone_up(handlers, icon=icon)
    assert zones.upserted == []
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "sp-1" in text and "peer-x" in text and "icon" in text


@pytest.mark.parametrize(
    "over",
    [
        {"name": "x" * 10_240},
        {"name": "Ho\x00me<img src=x>"},
        {"name": "   "},
        {"color": "red;background:url(x)"},
        {"color": "#3b82f6\n"},
    ],
    ids=["10kb-name", "control-char-name", "blank-name", "css-color", "nl-color"],
)
async def test_zone_upserted_invalid_display_data_dropped(zone_handlers, caplog, over):
    """A space admin household can't plant an oversized / control-char
    name or a CSS-injection colour: the event is dropped with a WARNING
    naming the space and sender — never the (hostile) name itself."""
    handlers, zones = zone_handlers
    with caplog.at_level("WARNING"):
        await handlers._on_zone_upserted(
            _event(
                FederationEventType.SPACE_ZONE_UPSERTED,
                dict(_ZONE, **over),
                space_id="sp-1",
                from_instance="peer-x",
            )
        )
    assert zones.upserted == []
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warnings, "drop must be logged at WARNING"
    text = " ".join(r.getMessage() for r in warnings)
    assert "sp-1" in text and "peer-x" in text
    assert "<img" not in text and "xxxxxxxx" not in text
    assert "background" not in text


async def test_zone_upserted_normalises_valid_display_data(zone_handlers):
    handlers, zones = zone_handlers
    await handlers._on_zone_upserted(
        _event(
            FederationEventType.SPACE_ZONE_UPSERTED,
            dict(_ZONE, name="  Home  ", color="#3B82F6"),
            space_id="sp-1",
        )
    )
    assert zones.upserted[0].name == "Home"
    assert zones.upserted[0].color == "#3b82f6"


@pytest.mark.parametrize(
    "over",
    [
        {"latitude": "nan"},
        {"longitude": "inf"},
        {"latitude": float("nan")},
        {"latitude": -90.0001},
        {"longitude": 181},
        {"radius_m": -1},
        {"radius_m": 24},
        {"radius_m": 50_001},
        {"radius_m": 10**12},
    ],
    ids=[
        "nan-str-lat",
        "inf-str-lon",
        "nan-lat",
        "lat-below",
        "lon-181",
        "neg-radius",
        "radius-24",
        "radius-50001",
        "huge-radius",
    ],
)
async def test_zone_upserted_invalid_geometry_dropped(zone_handlers, caplog, over):
    """F8: the same coordinate / radius rules as the local API — a peer
    can't plant a NaN / infinite / out-of-range zone or a radius outside
    25 m – 50 km on every member's map. Dropped with a WARNING."""
    handlers, zones = zone_handlers
    with caplog.at_level("WARNING"):
        await handlers._on_zone_upserted(
            _event(
                FederationEventType.SPACE_ZONE_UPSERTED,
                dict(_ZONE, **over),
                space_id="sp-1",
                from_instance="peer-x",
            )
        )
    assert zones.upserted == []
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_zone_upserted_truncates_coordinates_to_4dp(zone_handlers):
    """F8 / CLAUDE.md GPS rule: inbound zone coords are stored at 4 dp."""
    handlers, zones = zone_handlers
    await handlers._on_zone_upserted(
        _event(
            FederationEventType.SPACE_ZONE_UPSERTED,
            dict(_ZONE, latitude=47.123456789, longitude=8.98765432),
            space_id="sp-1",
        )
    )
    z = zones.upserted[0]
    assert (z.latitude, z.longitude) == (47.1235, 8.9877)


async def test_zone_cross_space_is_refused(zone_handlers, caplog):
    handlers, zones = zone_handlers
    zones.rows.claim("z-1", "sp-b")
    with caplog.at_level("WARNING"):
        await handlers._on_zone_upserted(
            _event(
                FederationEventType.SPACE_ZONE_UPSERTED, dict(_ZONE), space_id="sp-a"
            )
        )
        await handlers._on_zone_deleted(
            _event(
                FederationEventType.SPACE_ZONE_DELETED,
                {"zone_id": "z-1"},
                space_id="sp-a",
            )
        )
    assert zones.upserted == [] and zones.deleted == []
    assert zones.rows.space_of["z-1"] == "sp-b"
    assert caplog.text.count("is not in space sp-a") == 2


async def test_bazaar_listing_created_cross_space_is_refused(bazaar_handlers, caplog):
    handlers, bazaar = bazaar_handlers
    bazaar.post_space["bzr-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_listing_created(
            _event(
                FederationEventType.BAZAAR_LISTING_CREATED,
                {
                    "post_id": "bzr-b",
                    "seller_user_id": "u",
                    "mode": "fixed",
                    "title": "T",
                },
                space_id="sp-a",
            ),
        )
    assert bazaar.saved == []
    assert "is not in space sp-a" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "sold", "winner_user_id": "evil", "winning_price": 1},
        {"status": "expired"},
        {"status": "cancelled"},
    ],
)
async def test_bazaar_listing_updated_cross_space_is_refused(
    bazaar_status_handlers, caplog, payload
):
    handlers, bazaar = bazaar_status_handlers
    bazaar.listing_space["bzr-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_listing_updated(
            _event(
                FederationEventType.BAZAAR_LISTING_UPDATED,
                dict(payload, post_id="bzr-b"),
                space_id="sp-a",
            ),
        )
    assert bazaar.sold == [] and bazaar.expired == [] and bazaar.cancelled == []
    assert "is not in space sp-a" in caplog.text


async def test_bazaar_bid_placed_cross_space_is_refused(bazaar_bids_handlers, caplog):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.listing_space["bzr-b"] = "sp-b"
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_bid_placed(
            _event(
                FederationEventType.BAZAAR_BID_PLACED,
                {
                    "bid_id": "bid-x",
                    "listing_post_id": "bzr-b",
                    "bidder_user_id": "u",
                    "amount": 1,
                },
                space_id="sp-a",
            ),
        )
    assert bazaar.placed == []
    assert "is not in space sp-a" in caplog.text


async def test_bazaar_offer_accepted_cross_space_is_refused(
    bazaar_bids_handlers, caplog
):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.listing_space["bzr-b"] = "sp-b"
    bazaar.existing_bids["bid-b"] = SimpleNamespace(id="bid-b", listing_post_id="bzr-b")
    with caplog.at_level("WARNING"):
        await handlers._on_bazaar_offer_accepted(
            _event(
                FederationEventType.BAZAAR_OFFER_ACCEPTED,
                {"bid_id": "bid-b"},
                space_id="sp-a",
            ),
        )
    assert bazaar.accepted == []
    assert "is not in space sp-a" in caplog.text


async def test_bazaar_offer_accepted_unknown_bid_is_silent(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    await handlers._on_bazaar_offer_accepted(
        _event(
            FederationEventType.BAZAAR_OFFER_ACCEPTED,
            {"bid_id": "ghost"},
            space_id="sp-1",
        ),
    )
    assert bazaar.accepted == []


@pytest.mark.parametrize(
    "handler_name,payload",
    [
        ("_on_poll_created", {"post_id": "p", "question": "q", "options": _opts("p")}),
        ("_on_poll_vote", {"post_id": "p", "option_ids": ["o"], "voter_user_id": "u"}),
        ("_on_poll_closed", {"post_id": "p"}),
        ("_on_schedule_created", {"post_id": "p", "title": "t", "slots": [{}]}),
        ("_on_schedule_response_updated", {"slot_id": "s", "user_id": "u"}),
        ("_on_schedule_finalized", {"post_id": "p", "slot_id": "s"}),
    ],
)
async def test_poll_handlers_need_a_space(repos, handlers, handler_name, payload):
    """No space at all → nothing is written."""
    await getattr(handlers, handler_name)(
        _event(FederationEventType.SPACE_POLL_CLOSED, payload)
    )
    poll = repos["poll"]
    assert not (poll.inserted or poll.closed or poll.scheduled or poll.finalized)
    assert poll.responses == {} and poll.created == []


# ─── §24.11 authorship ──────────────────────────────────────────────
#
# Every handler consults the authorship binder with the RIGHT user: the
# claimed author on a create, the stored owner on an edit / delete, the
# voter / bidder / seller for the personal and owner-only actions. With a
# binder that says "no", nothing is written.


class _FullBazaarRepo(_FakeBazaarRepoWithBids):
    def __init__(self) -> None:
        super().__init__()
        self.saved: list = []
        self.cancelled: list[str] = []
        self.status = BazaarStatus.ACTIVE
        self.no_listing = False

    async def get_listing(self, post_id):
        # ``p-new*`` is a wrapper post with no listing yet.
        if self.no_listing or post_id.startswith("p-new"):
            return None
        return SimpleNamespace(
            post_id=post_id,
            space_id=self.listing_space.get(post_id, "sp-1"),
            seller_user_id="u-seller",
            status=self.status,
            mode=self.mode,
            end_time="2026-06-08T00:00:00+00:00",
        )

    async def save_listing(self, listing, *, space_id):
        self.saved.append(listing)
        return True

    async def mark_cancelled(self, post_id, *, space_id, ended_at=None):
        self.cancelled.append(post_id)
        return True


@pytest.fixture
def full(bus, repos):
    gallery = _FakeGalleryRepo()
    zones = _FakeZoneRepo()
    bazaar = _FullBazaarRepo()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        poll_repo=repos["poll"],
        gallery_repo=gallery,
        zone_repo=zones,
        bazaar_repo=bazaar,
    )
    h.attach_to(_FakeFederationService())
    repos.update(gallery=gallery, zones=zones, bazaar=bazaar)
    return h, repos


def _cal(**extra):
    return {
        "id": "e-new",
        "calendar_id": "sp-1",
        "summary": "x",
        "created_by": "u-claimed",
        "start": "2026-06-10T18:00:00+00:00",
        "end": "2026-06-10T19:00:00+00:00",
        **extra,
    }


_OCC = "2026-06-10T18:00:00+00:00"

#: ``(handler, payload, rule, user the rule must be asked about, seed)``
_BOUND = [
    (
        "_on_task_saved",
        {"id": "t-new", "list_id": "l", "title": "x", "created_by": "u-claimed"},
        "may_author",
        "u-claimed",
        None,
    ),
    (
        "_on_task_saved",
        {"id": "t-1", "list_id": "l", "title": "x", "created_by": "u-claimed"},
        "writes_here",
        "",
        ("task", "t-1"),
    ),
    ("_on_task_deleted", {"id": "t-1"}, "writes_here", "", ("task", "t-1")),
    (
        "_on_page_saved",
        {"id": "pg-new", "title": "x", "created_by": "u-claimed"},
        "may_author",
        "u-claimed",
        None,
    ),
    (
        "_on_page_saved",
        {"id": "pg-1", "title": "x", "created_by": "u-claimed"},
        "writes_here",
        "",
        ("page", "pg-1"),
    ),
    ("_on_page_deleted", {"id": "pg-1"}, "writes_here", "", ("page", "pg-1")),
    (
        "_on_sticky_saved",
        {"id": "st-new", "author": "u-claimed", "content": "x"},
        "may_author",
        "u-claimed",
        None,
    ),
    (
        "_on_sticky_saved",
        {"id": "st-1", "content": "x"},
        "writes_here",
        "",
        ("sticky", "st-1"),
    ),
    ("_on_sticky_deleted", {"id": "st-1"}, "writes_here", "", ("sticky", "st-1")),
    ("_on_calendar_saved", _cal(), "may_author", "u-claimed", None),
    (
        "_on_rsvp_updated",
        {
            "event_id": "e-1",
            "user_id": "u-rsvp",
            "status": "going",
            "occurrence_at": _OCC,
        },
        "acts_for",
        "u-rsvp",
        None,
    ),
    (
        "_on_rsvp_deleted",
        {"event_id": "e-1", "user_id": "u-rsvp", "occurrence_at": _OCC},
        "acts_for",
        "u-rsvp",
        "rsvp",
    ),
    (
        "_on_poll_vote",
        {"post_id": "p-1", "option_ids": ["o-1"], "voter_user_id": "u-voter"},
        "acts_for",
        "u-voter",
        None,
    ),
    ("_on_poll_closed", {"post_id": "p-1"}, "acts_for", "u-seller", None),
    (
        "_on_poll_created",
        {"post_id": "p-new", "question": "q", "options": _opts("p-new")},
        "may_author",
        "u-seller",
        None,
    ),
    (
        "_on_schedule_created",
        {"post_id": "p-1", "title": "t", "slots": [{"id": "s"}]},
        "may_author",
        "u-seller",
        None,
    ),
    (
        "_on_schedule_response_updated",
        {"slot_id": "s-1", "user_id": "u-voter", "response": "yes"},
        "acts_for",
        "u-voter",
        None,
    ),
    (
        "_on_schedule_finalized",
        {"post_id": "p-1", "slot_id": "s-1"},
        "acts_for",
        "u-seller",
        None,
    ),
    (
        "_on_gallery_item_saved",
        {"id": "gi-new", "album_id": "alb", "uploaded_by": "u-claimed"},
        "may_author",
        "u-claimed",
        None,
    ),
    ("_on_gallery_item_deleted", {"id": "gi-1"}, "may_mutate", "u-up", "gallery"),
    (
        "_on_zone_upserted",
        {"zone_id": "z", "name": "Z", "latitude": 1, "longitude": 1, "radius_m": 100},
        "is_admin_household",
        "",
        None,
    ),
    ("_on_zone_deleted", {"zone_id": "z"}, "is_admin_household", "", ("zones", "z")),
    (
        "_on_bazaar_listing_created",
        {
            "post_id": "p-new",
            "seller_user_id": "u-seller",
            "mode": "offer",
            "title": "x",
            "currency": "EUR",
        },
        "may_author",
        "u-seller",
        None,
    ),
    (
        "_on_bazaar_listing_updated",
        {"post_id": "p-1", "status": "cancelled"},
        "acts_for",
        "u-seller",
        None,
    ),
    (
        "_on_bazaar_bid_placed",
        {
            "bid_id": "b-new",
            "listing_post_id": "p-1",
            "bidder_user_id": "u-bidder",
            "amount": 5,
        },
        "acts_for",
        "u-bidder",
        None,
    ),
    ("_on_bazaar_offer_accepted", {"bid_id": "b-1"}, "acts_for", "u-seller", "bid"),
    (
        "_on_bazaar_offer_made",
        {
            "offer_id": "o-new",
            "listing_post_id": "p-1",
            "offerer_user_id": "u-remote",
            "amount": 5,
        },
        "acts_for",
        "u-remote",
        None,
    ),
    (
        "_on_bazaar_offer_updated",
        {"offer_id": "o-1", "status": "accepted"},
        "acts_for",
        "u-seller",
        "offer",
    ),
    (
        "_on_bazaar_offer_updated",
        {"offer_id": "o-1", "status": "withdrawn"},
        "acts_for",
        "u-buyer",
        "offer",
    ),
]


def _seed(repos, seed):
    if seed is None:
        return
    if seed == "gallery":
        repos["gallery"].items_by_id["gi-1"] = SimpleNamespace(
            id="gi-1", album_id="alb", uploaded_by="u-up", url="", thumbnail_url=""
        )
        return
    if seed == "rsvp":
        repos["calendar"].rsvps[("e-1", "u-rsvp", _OCC)] = SimpleNamespace(
            user_id="u-rsvp", status="going"
        )
        return
    if seed == "bid":
        repos["bazaar"].existing_bids["b-1"] = SimpleNamespace(
            id="b-1", listing_post_id="p-1", bidder_user_id="u-bidder", amount=1
        )
        return
    if seed == "offer":
        repos["bazaar"].offers["o-1"] = BazaarOffer(
            id="o-1",
            listing_post_id="p-1",
            offerer_user_id="u-buyer",
            amount=5,
            created_at="",
        )
        return
    kind, row_id = seed
    repos[kind].rows.claim(row_id, "sp-1")


def _writes(repos) -> tuple:
    """Everything a handler could have written, in one comparable value."""
    poll = repos["poll"]
    return (
        list(repos["task"].saved),
        list(repos["task"].deleted),
        list(repos["page"].saved),
        list(repos["page"].deleted),
        list(repos["sticky"].saved),
        list(repos["sticky"].deleted),
        list(repos["calendar"].saved),
        dict(repos["calendar"].rsvps),
        dict(repos["calendar"].buffer),
        list(poll.inserted),
        list(poll.created),
        list(poll.closed),
        list(poll.scheduled),
        dict(poll.responses),
        list(poll.finalized),
        list(repos["gallery"].created),
        list(repos["gallery"].deleted),
        list(repos["zones"].upserted),
        list(repos["zones"].deleted),
        list(repos["bazaar"].saved),
        list(repos["bazaar"].cancelled),
        list(repos["bazaar"].placed),
        list(repos["bazaar"].accepted),
        dict(repos["bazaar"].offers),
    )


def _prime(repos, seed):
    _seed(repos, seed)
    repos["calendar"]._events["e-1"] = (
        "sp-1",
        SimpleNamespace(created_by="u-author", rrule=None),
    )
    repos["poll"].valid_options.add(("p-1", "o-1"))
    repos["poll"].no_poll.add("p-new")


_BOUND_IDS = [f"{h}:{rule}:{user or '-'}" for h, _p, rule, user, _s in _BOUND]


@pytest.mark.parametrize(
    ("handler", "payload", "rule", "user", "seed"), _BOUND, ids=_BOUND_IDS
)
async def test_each_handler_asks_the_right_rule_about_the_right_user(
    full, handler, payload, rule, user, seed
):
    h, repos = full
    _prime(repos, seed)
    before = _writes(repos)
    await getattr(h, handler)(
        _event(FederationEventType.SPACE_POST_CREATED, dict(payload), space_id="sp-1")
    )
    assert (rule, "sp-1", user) in repos["auth"].calls, repos["auth"].calls
    # …and with a "yes", the write really lands (the control for the
    # refusal test below).
    assert _writes(repos) != before


@pytest.mark.parametrize(
    ("handler", "payload", "rule", "user", "seed"), _BOUND, ids=_BOUND_IDS
)
async def test_a_refused_author_writes_nothing(
    full, handler, payload, rule, user, seed
):
    h, repos = full
    _prime(repos, seed)
    repos["auth"].answer = False
    before = _writes(repos)
    await getattr(h, handler)(
        _event(FederationEventType.SPACE_POST_CREATED, dict(payload), space_id="sp-1")
    )
    assert _writes(repos) == before


async def test_a_collaborative_sticky_edit_keeps_the_stored_author(full):
    """``SPACE_STICKY_UPDATED`` carries no author; the edit applies under
    the row's own."""
    h, repos = full
    repos["sticky"].rows.claim("st-1", "sp-1")
    await h._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_UPDATED,
            {"id": "st-1", "content": "edited"},
            space_id="sp-1",
        )
    )
    assert [s.author for s in repos["sticky"].saved] == ["u-author"]


async def test_a_new_sticky_without_an_author_is_dropped(full):
    h, repos = full
    await h._on_sticky_saved(
        _event(
            FederationEventType.SPACE_STICKY_CREATED,
            {"id": "st-new", "content": "x"},
            space_id="sp-1",
        )
    )
    assert repos["sticky"].saved == []


async def test_a_new_page_naming_nobody_needs_a_writer_household(full):
    h, repos = full
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_CREATED,
            {"id": "pg-new", "title": "x"},
            space_id="sp-1",
        )
    )
    assert ("writes_here", "sp-1", "") in repos["auth"].calls
    assert len(repos["page"].saved) == 1


async def test_a_listing_must_hang_off_the_sellers_own_post(full):
    h, repos = full
    repos["post"].author["p-new"] = "u-other"
    await h._on_bazaar_listing_created(
        _event(
            FederationEventType.BAZAAR_LISTING_CREATED,
            {
                "post_id": "p-new",
                "seller_user_id": "u-seller",
                "mode": "offer",
                "title": "x",
                "currency": "EUR",
            },
            space_id="sp-1",
        )
    )
    assert repos["bazaar"].saved == []
    assert repos["auth"].refusals == ["p-new"]


async def test_a_listing_for_a_post_not_here_is_a_quiet_no_op(full, caplog):
    h, repos = full
    repos["post"].missing.add("p-1")
    with caplog.at_level("DEBUG"):
        await h._on_bazaar_listing_created(
            _event(
                FederationEventType.BAZAAR_LISTING_CREATED,
                {
                    "post_id": "p-1",
                    "seller_user_id": "u-seller",
                    "mode": "offer",
                    "title": "x",
                    "currency": "EUR",
                },
                space_id="sp-1",
            )
        )
    assert repos["bazaar"].saved == []
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_a_status_change_on_a_settled_listing_is_debug_not_warning(full, caplog):
    """A replayed ``BAZAAR_LISTING_UPDATED`` against a listing that is
    already terminal is delivery noise, not a security event."""
    h, repos = full
    repos["bazaar"].status = BazaarStatus.CANCELLED
    with caplog.at_level("DEBUG"):
        await h._on_bazaar_listing_updated(
            _event(
                FederationEventType.BAZAAR_LISTING_UPDATED,
                {"post_id": "p-1", "status": "cancelled"},
                space_id="sp-1",
            )
        )
    assert repos["bazaar"].cancelled == []
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert "already cancelled" in caplog.text


@pytest.mark.parametrize(
    ("handler", "event_type", "payload"),
    [
        ("_on_task_deleted", FederationEventType.SPACE_TASK_DELETED, {"id": "gone"}),
        ("_on_page_deleted", FederationEventType.SPACE_PAGE_DELETED, {"id": "gone"}),
        (
            "_on_sticky_deleted",
            FederationEventType.SPACE_STICKY_DELETED,
            {"id": "gone"},
        ),
        (
            "_on_calendar_deleted",
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            {"id": "gone"},
        ),
        (
            "_on_gallery_item_deleted",
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gone"},
        ),
        (
            "_on_bazaar_listing_updated",
            FederationEventType.BAZAAR_LISTING_UPDATED,
            {"post_id": "gone", "status": "expired"},
        ),
        ("_on_poll_closed", FederationEventType.SPACE_POLL_CLOSED, {"post_id": "gone"}),
    ],
)
async def test_a_replayed_delete_of_a_row_not_here_is_debug_only(
    full, caplog, handler, event_type, payload
):
    h, repos = full
    repos["post"].missing.add("gone")
    repos["bazaar"].no_listing = True
    with caplog.at_level("DEBUG"):
        await getattr(h, handler)(_event(event_type, payload, space_id="sp-1"))
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert "gone not applied" in caplog.text


async def test_a_zone_from_a_non_moderator_is_refused_at_warning(full, caplog):
    h, repos = full
    repos["auth"].answer = False
    with caplog.at_level("WARNING"):
        await h._on_zone_deleted(
            _event(
                FederationEventType.SPACE_ZONE_DELETED,
                {"zone_id": "z"},
                space_id="sp-1",
            )
        )
    assert "does not moderate this space" in caplog.text


async def test_a_collaborative_write_from_a_seatless_household_warns(full, caplog):
    h, repos = full
    repos["page"].rows.claim("pg-1", "sp-1")
    repos["auth"].answer = False
    with caplog.at_level("WARNING"):
        await h._on_page_deleted(
            _event(
                FederationEventType.SPACE_PAGE_DELETED, {"id": "pg-1"}, space_id="sp-1"
            )
        )
    assert repos["page"].deleted == []
    assert "holds no writer seat here" in caplog.text


async def test_a_new_zone_binds_its_claimed_creator(full):
    h, repos = full

    class _ModeratorButNotAuthor(_AllowAuthorship):
        async def may_author(self, event, space_id, user_id):
            self.calls.append(("may_author", space_id, user_id))
            return False

    h._authorship = _ModeratorButNotAuthor()
    await h._on_zone_upserted(
        _event(
            FederationEventType.SPACE_ZONE_UPSERTED,
            {
                "zone_id": "z-new",
                "name": "Z",
                "latitude": 1,
                "longitude": 1,
                "radius_m": 100,
                "created_by": "u-claimed",
            },
            space_id="sp-1",
        )
    )
    assert repos["zones"].upserted == []


async def test_an_existing_listing_is_never_re_created(full, caplog):
    """A re-sent ``BAZAAR_LISTING_CREATED`` would reset a settled listing's
    status and could hand it to another seller — it is a quiet no-op."""
    h, repos = full
    with caplog.at_level("DEBUG"):
        await h._on_bazaar_listing_created(
            _event(
                FederationEventType.BAZAAR_LISTING_CREATED,
                {
                    "post_id": "p-1",
                    "seller_user_id": "u-seller",
                    "mode": "offer",
                    "title": "x",
                    "currency": "EUR",
                },
                space_id="sp-1",
            )
        )
    assert repos["bazaar"].saved == []
    assert "listing already here" in caplog.text


async def test_an_expiry_from_a_non_seller_household_is_debug_noise(full, caplog):
    """Every household sweeps expiries; an older one still announces its
    result. Once the listing has ended that is noise, not a refusal."""
    h, repos = full

    async def _ended(post_id):
        return SimpleNamespace(
            post_id=post_id,
            space_id="sp-1",
            seller_user_id="u-seller",
            status=BazaarStatus.ACTIVE,
            end_time="2000-01-01T00:00:00+00:00",
        )

    repos["bazaar"].get_listing = _ended
    repos["auth"].answer = False
    with caplog.at_level("DEBUG"):
        await h._on_bazaar_listing_updated(
            _event(
                FederationEventType.BAZAAR_LISTING_UPDATED,
                {"post_id": "p-1", "status": "expired"},
                space_id="sp-1",
            )
        )
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert "expiry is announced by the seller's household" in caplog.text
    assert repos["auth"].refusals == []


# ─── Gallery review follow-ups ───────────────────────────────────────


@pytest.fixture
def gallery_env(bus, repos, tmp_path):
    """Handlers with media cleanup wired, and the bus events they publish
    captured."""
    gallery = _FakeGalleryRepo()
    media = tmp_path / "media"
    media.mkdir()
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        gallery_repo=gallery,
        media_dir=media,
        media_refs=_NoRefs(),
        legacy_album_deletes=LegacyAlbumDeletes(),
    )
    seen: list[object] = []

    async def _capture(event) -> None:
        seen.append(event)

    for cls in (
        GalleryAlbumCreated,
        GalleryAlbumUpdated,
        GalleryAlbumDeleted,
        GalleryItemUploaded,
        GalleryItemDeleted,
    ):
        bus.subscribe(cls, _capture)
    return h, gallery, media, seen


class _NoRefs:
    """Media reference repo stub: nothing else references any file."""

    async def is_referenced(self, basename):
        return False

    async def referenced_basenames(self):
        return set()

    async def forget_space_media_refs(self, names):
        return None

    async def gfs_copies_in_space(self, space_id, names):
        return set()


def _created(**over):
    return _event(
        FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
        _album_payload(**over),
        space_id="sp-1",
    )


async def test_the_system_identity_cannot_own_an_album(gallery_env):
    handlers, gallery, _media, _seen = gallery_env
    await handlers._on_gallery_album_created(_created(owner_user_id=SYSTEM_AUTHOR))
    assert gallery.albums == {}


async def test_the_per_space_album_limit_holds_for_federated_albums(gallery_env):
    handlers, gallery, _media, _seen = gallery_env
    gallery.space_album_count = ALBUMS_PER_SPACE
    await handlers._on_gallery_album_created(_created())
    assert gallery.albums == {}
    gallery.space_album_count = ALBUMS_PER_SPACE - 1
    await handlers._on_gallery_album_created(_created())
    assert "alb-new" in gallery.albums


async def test_a_held_album_redelivered_for_its_owner_is_a_quiet_no_op(
    gallery_env, caplog
):
    handlers, gallery, _media, seen = gallery_env
    await handlers._on_gallery_album_created(_created())
    calls = len(handlers._authorship.calls)
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_album_created(_created(name="Again"))
    assert gallery.albums["alb-new"].name == "Holiday"
    assert len(handlers._authorship.calls) == calls  # nothing to authorise
    assert not caplog.records
    assert [type(e) for e in seen] == [GalleryAlbumCreated]


async def test_a_held_album_claimed_for_another_owner_is_refused(gallery_env, caplog):
    handlers, gallery, _media, seen = gallery_env
    await handlers._on_gallery_album_created(_created())
    seen.clear()
    with caplog.at_level("WARNING"):
        await handlers._on_gallery_album_created(_created(owner_user_id="u-other"))
    assert gallery.albums["alb-new"].owner_user_id == "u-remote"
    assert "already held for another owner" in caplog.text
    assert seen == []


def _bound_album(owner: str = "u-remote", space: str = "sp-1") -> str:
    return mint_owner_bound_id(GALLERY_ALBUM_KIND, space_id=space, owner_user_id=owner)


async def test_a_delete_that_overtakes_its_create_keeps_the_album_away(gallery_env):
    """Migration 0085: the overtaking delete leaves a durable tombstone for
    an id bound to its owner here, naming the deleter."""
    handlers, gallery, _media, _seen = gallery_env
    album_id = _bound_album()
    gallery.missing.add(album_id)
    await handlers._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": album_id, "owner_user_id": "u-remote", "actor_user_id": "u-x"},
            space_id="sp-1",
        )
    )
    assert gallery.stubbed_albums == [(album_id, "u-remote")]
    assert gallery.tombstoned_albums[album_id] == ("sp-1", "u-x")
    await handlers._on_gallery_album_created(
        _created(id=album_id, owner_user_id="u-remote")
    )
    assert gallery.albums == {}


@pytest.mark.parametrize(
    "album_id",
    [
        pytest.param("alb-new", id="legacy"),
        pytest.param(_bound_album(space="sp-2"), id="another-space"),
        pytest.param(_bound_album(owner="u-other"), id="another-owner"),
    ],
)
async def test_an_overtaking_delete_of_an_id_not_bound_here_stays_in_memory(
    gallery_env, album_id
):
    """No durable tombstone for an id that proves no space — the bounded
    in-memory record keeps the create that follows out instead (the test
    authorship admits every household as a moderator)."""
    handlers, gallery, _media, _seen = gallery_env
    gallery.missing.add(album_id)
    await handlers._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": album_id, "owner_user_id": "u-remote"},
            space_id="sp-1",
        )
    )
    assert gallery.stubbed_albums == []
    assert handlers._legacy_album_deletes.is_deleted("sp-1", album_id)
    await handlers._on_gallery_album_created(
        _created(id=album_id, owner_user_id="u-remote")
    )
    assert gallery.albums == {}


async def test_an_album_deleted_here_is_not_brought_back_by_a_replay(gallery_env):
    handlers, gallery, _media, _seen = gallery_env
    gallery.tombstoned_albums["alb-new"] = ("sp-1", "u-a")
    await handlers._on_gallery_album_created(_created())
    assert gallery.albums == {}


async def test_an_album_edit_can_clear_the_cover(gallery_env):
    handlers, gallery, _media, _seen = gallery_env
    await handlers._on_gallery_album_updated(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
            {"id": "alb-1", "name": "Same", "cover_item_id": None},
            space_id="sp-1",
        )
    )
    assert gallery.album_patches == [("alb-1", {"name": "Same", "cover_item_id": None})]


async def test_applied_album_changes_are_published_with_their_origin(gallery_env):
    """This household's own screens refresh; the origin keeps the outbound
    bridge from sending them back."""
    handlers, _gallery, _media, seen = gallery_env
    await handlers._on_gallery_album_created(_created())
    await handlers._on_gallery_album_updated(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
            {"id": "alb-new", "name": "Renamed"},
            space_id="sp-1",
        )
    )
    await handlers._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": "alb-new"},
            space_id="sp-1",
        )
    )
    assert [type(e) for e in seen] == [
        GalleryAlbumCreated,
        GalleryAlbumUpdated,
        GalleryAlbumDeleted,
    ]
    assert {e.origin_instance_id for e in seen} == {"peer-a"}
    assert {e.space_id for e in seen} == {"sp-1"}
    assert seen[0].owner_id == "u-remote"


async def test_applied_item_changes_are_published_with_their_origin(gallery_env):
    handlers, _gallery, _media, seen = gallery_env
    payload = {
        "id": "gi-1",
        "album_id": "alb-1",
        "uploaded_by": "u-remote",
        "item_type": "photo",
        "thumbnail_url": "api/media/t.webp",
    }
    for _ in range(2):  # a redelivery publishes nothing new
        await handlers._on_gallery_item_saved(
            _event(
                FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                payload,
                space_id="sp-1",
            )
        )
    await handlers._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-1"},
            space_id="sp-1",
        )
    )
    assert [type(e) for e in seen] == [GalleryItemUploaded, GalleryItemDeleted]
    up, gone = seen
    assert (up.item_id, up.album_id, up.uploader, up.space_id) == (
        "gi-1",
        "alb-1",
        "u-remote",
        "sp-1",
    )
    assert up.origin_instance_id == gone.origin_instance_id == "peer-a"


async def test_item_media_references_are_normalised(gallery_env):
    """Only the canonical local ``api/media/<name>`` shape is stored — a
    query string is dropped, anything else (a full URL, another path)
    stores nothing."""
    handlers, gallery, _media, _seen = gallery_env
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {
                "id": "gi-n",
                "album_id": "alb-1",
                "uploaded_by": "u-remote",
                "url": "https://elsewhere.example/api/media/full.webp",
                "thumbnail_url": "/api/media/t.webp?sig=abc",
            },
            space_id="sp-1",
        )
    )
    item = gallery.created[-1]
    assert (item.url, item.thumbnail_url) == ("", _here("t.webp"))


async def test_a_federated_item_delete_removes_its_files(gallery_env):
    handlers, _gallery, media, _seen = gallery_env
    local = {
        n: _here(n).removeprefix("api/media/") for n in ("full.webp", "thumb.webp")
    }
    for name in local.values():
        (media / name).write_bytes(b"x")
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {
                "id": "gi-f",
                "album_id": "alb-1",
                "uploaded_by": "u-remote",
                "url": "api/media/full.webp",
                "thumbnail_url": "api/media/thumb.webp",
            },
            space_id="sp-1",
        )
    )
    await handlers._on_gallery_item_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_DELETED,
            {"id": "gi-f"},
            space_id="sp-1",
        )
    )
    assert not (media / local["full.webp"]).exists()
    assert not (media / local["thumb.webp"]).exists()


async def test_a_federated_album_delete_removes_its_items_files(gallery_env):
    handlers, gallery, media, _seen = gallery_env
    (media / "a.webp").write_bytes(b"x")
    (media / "keep.webp").write_bytes(b"x")
    gallery.album_media["alb-1"] = ["api/media/a.webp"]
    await handlers._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": "alb-1"},
            space_id="sp-1",
        )
    )
    assert not (media / "a.webp").exists()
    assert (media / "keep.webp").exists()


async def test_a_refused_album_delete_keeps_the_files(gallery_env):
    handlers, gallery, media, _seen = gallery_env
    (media / "a.webp").write_bytes(b"x")
    gallery.album_media["alb-b"] = ["api/media/a.webp"]
    gallery.album_space["alb-b"] = "sp-b"
    await handlers._on_gallery_album_deleted(
        _event(
            FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
            {"id": "alb-b"},
            space_id="sp-1",
        )
    )
    assert (media / "a.webp").exists()


# ─── Space timetables (v_39) ─────────────────────────────────────────
# Registration only — the handlers run against the real app, registry and
# SQLite in tests/protocol/test_space_timetable_federation.py.


class _NoTimetables:
    """The handlers must not touch the repo before a check passes."""

    async def get(self, timetable_id):  # pragma: no cover — never reached
        raise AssertionError("repo read before the payload was accepted")


def _timetable_handlers(bus, repos, timetable_repo):
    return SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
        timetable_repo=timetable_repo,
    )


async def test_timetable_handlers_register_only_with_a_repo(bus, repos):
    types = {
        FederationEventType.SPACE_TIMETABLE_UPSERTED,
        FederationEventType.SPACE_TIMETABLE_DELETED,
    }
    fed = _FakeFederationService()
    _timetable_handlers(bus, repos, _NoTimetables()).attach_to(fed)
    assert types <= {t for t, _ in fed._event_registry.registered}
    fed = _FakeFederationService()
    _timetable_handlers(bus, repos, None).attach_to(fed)
    assert not types & {t for t, _ in fed._event_registry.registered}


async def test_timetable_with_an_icon_the_emoji_rule_now_refuses_still_parses():
    """An older peer may send an icon the looser pre-2026.10 emoji rule
    accepted: only that icon is dropped, never the whole timetable."""
    at = datetime(2026, 6, 1, tzinfo=UTC)
    lesson = TimetableEntry(
        id="e1",
        weekday=0,
        start=time(8, 0),
        end=time(8, 45),
        title="Mathe",
        icon="🏫" + "\U000e0067" * 3,
    )
    wire = to_wire_dict(
        Timetable(
            id="tt-1",
            name="5b",
            created_by="u-adm",
            created_at=at,
            updated_at=at,
            entries=(lesson,),
        )
    )
    tt = SpaceContentInboundHandlers._parse_timetable(
        _event(FederationEventType.SPACE_TIMETABLE_UPSERTED, {"timetable": wire}),
        "sp-1",
    )
    assert tt is not None
    assert (tt.entries[0].title, tt.entries[0].icon) == ("Mathe", None)


async def test_timetable_payload_without_a_space_or_timetable_is_dropped(bus, repos):
    h = _timetable_handlers(bus, repos, _NoTimetables())

    def ev(event_type, payload, space_id):
        return FederationEvent(
            msg_id="m",
            event_type=event_type,
            from_instance="peer",
            to_instance="us",
            timestamp=datetime.now(UTC).isoformat(),
            payload=payload,
            space_id=space_id,
        )

    await h._on_timetable_upserted(
        ev(FederationEventType.SPACE_TIMETABLE_UPSERTED, {"timetable": {}}, None)
    )
    await h._on_timetable_upserted(
        ev(FederationEventType.SPACE_TIMETABLE_UPSERTED, {"timetable": 1}, "sp-1")
    )
    await h._on_timetable_deleted(
        ev(FederationEventType.SPACE_TIMETABLE_DELETED, {"timetable_id": ""}, "sp-1")
    )
    # A handler set without the repo is inert.
    none = _timetable_handlers(bus, repos, None)
    await none._on_timetable_upserted(
        ev(FederationEventType.SPACE_TIMETABLE_UPSERTED, {}, "sp-1")
    )
    await none._on_timetable_deleted(
        ev(FederationEventType.SPACE_TIMETABLE_DELETED, {}, "sp-1")
    )


async def test_task_before_its_list_is_refused_with_a_warning(handlers, caplog):
    """The repo refuses a task whose list isn't held in the space; the
    handler names the list at WARNING and never invents it."""

    class _NoListRepo(_FakeSpaceTaskRepo):
        async def save(self, task, *, space_id):
            return False

    handlers._task_repo = _NoListRepo()
    with caplog.at_level("WARNING"):
        await handlers._on_task_saved(
            _event(
                FederationEventType.SPACE_TASK_CREATED,
                {"id": "t-9", "list_id": "l-missing", "title": "x", "priority": None},
                space_id="sp-1",
            )
        )
    assert "names list l-missing" in caplog.text
    assert handlers._task_repo.lists == {}


async def test_inbound_publishes_the_stored_task_row(bus, handlers):
    """M2: the upsert keeps columns the payload can't change (the row's own
    ``created_by``), so the live event carries the row as stored, not the
    payload as parsed."""

    class _KeepsCreator(_FakeSpaceTaskRepo):
        async def save(self, task, *, space_id):
            held = self.tasks.get(task.id)
            stored = (
                task if held is None else copy.replace(task, created_by=held.created_by)
            )
            return await super().save(stored, space_id=space_id)

    repo = _KeepsCreator()
    repo.hold(_held_task("t-1", created_by="u-original"), "sp-1")
    handlers._task_repo = repo
    seen = _record(bus, TaskUpdated)
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_UPDATED,
            {
                "id": "t-1",
                "list_id": "list-1",
                "title": "x",
                "created_by": "u-forged",
                "priority": None,
            },
            space_id="sp-1",
        )
    )
    assert seen[0].task.created_by == "u-original"


async def test_inbound_publishes_the_stored_list_row(bus, repos, handlers):
    """M2 for lists: a re-sent create renames in place; the event carries
    the stored row's name as the repo holds it."""

    class _Trims(_FakeSpaceTaskRepo):
        async def save_list(self, lst, *, space_id):
            return await super().save_list(
                TaskList(id=lst.id, name=lst.name.upper(), created_by=lst.created_by),
                space_id=space_id,
            )

    handlers._task_repo = _Trims()
    seen = _record(bus, TaskListCreated)
    lid = mint_owner_bound_id(
        SPACE_TASK_LIST_KIND, space_id="sp-1", owner_user_id="u-1"
    )
    await handlers._on_task_list_created(
        _event(
            FederationEventType.SPACE_TASK_LIST_CREATED,
            {"id": lid, "name": "chores", "created_by": "u-1"},
            space_id="sp-1",
        )
    )
    assert seen[0].name == "CHORES"


async def test_live_legacy_list_id_is_refused(repos, handlers, caplog):
    """I2 (unit): a live create of a legacy (unbound) list id is refused."""
    with caplog.at_level("WARNING"):
        await handlers._on_task_list_created(
            _event(
                FederationEventType.SPACE_TASK_LIST_CREATED,
                {
                    "id": "0f2c3d4e5f60718293a4b5c6d7e8f901",
                    "name": "L",
                    "created_by": "u-1",
                },
                space_id="sp-1",
            )
        )
    assert repos["task"].lists == {}
    assert "legacy" in caplog.text


async def test_task_with_an_invisible_title_is_dropped_with_a_warning(
    repos, handlers, caplog
):
    """M4: a peer's title that is only bidi / zero-width characters is
    refused (at WARNING), never stored as a blank row."""
    with caplog.at_level("WARNING"):
        await handlers._on_task_saved(
            _event(
                FederationEventType.SPACE_TASK_CREATED,
                {"id": "t-1", "list_id": "list-1", "title": "\u202e\u200b"},
                space_id="sp-1",
            )
        )
    assert repos["task"].saved == []
    assert "visible title" in caplog.text


# ─── §4.3 access levels: every collaborative write consults them (v_42) ──


_ACCESS_CASES = [
    # (event type, payload, feature, action, seed)
    (
        FederationEventType.SPACE_PAGE_CREATED,
        {"id": "pg-new", "title": "T", "created_by": "u-author"},
        "pages",
        "create",
        None,
    ),
    (
        FederationEventType.SPACE_PAGE_DELETED,
        {"id": "pg-held"},
        "pages",
        "delete",
        "page",
    ),
    (
        FederationEventType.SPACE_STICKY_CREATED,
        {"id": "st-new", "author": "u-author", "content": "x"},
        "stickies",
        "create",
        None,
    ),
    (
        FederationEventType.SPACE_STICKY_DELETED,
        {"id": "st-held"},
        "stickies",
        "delete",
        "sticky",
    ),
    (
        FederationEventType.SPACE_TASK_UPDATED,
        {"id": "tk-held", "list_id": "list-1", "title": "edited"},
        "tasks",
        "edit",
        "task",
    ),
    (
        FederationEventType.SPACE_TASK_DELETED,
        {"id": "tk-held"},
        "tasks",
        "delete",
        "task",
    ),
    (
        FederationEventType.SPACE_TASK_LIST_UPDATED,
        {"id": "ls-held", "name": "Renamed"},
        "tasks",
        "edit",
        "list",
    ),
    (
        FederationEventType.SPACE_TASK_LIST_DELETED,
        {"id": "ls-held"},
        "tasks",
        "delete",
        "list",
    ),
    (
        FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
        {
            "id": "ev-new",
            "calendar_id": "sp-1",
            "summary": "S",
            "created_by": "u-author",
            "start": "2026-06-10T18:00:00+00:00",
            "end": "2026-06-10T19:00:00+00:00",
        },
        "calendar",
        "create",
        None,
    ),
]


async def _seed_for_access(repos, seed):
    from socialhome.domain.page import Page
    from socialhome.domain.sticky import Sticky

    if seed == "page":
        await repos["page"].save(
            Page(
                id="pg-held",
                title="T",
                content="",
                created_by="u-author",
                created_at="",
                updated_at="",
                space_id="sp-1",
            ),
            space_id="sp-1",
        )
    elif seed == "sticky":
        await repos["sticky"].save(
            Sticky(
                id="st-held",
                author="u-author",
                content="x",
                color="#FFF9B1",
                position_x=0,
                position_y=0,
                created_at="",
                updated_at="",
                space_id="sp-1",
            ),
            space_id="sp-1",
        )
    elif seed == "task":
        repos["task"].lists["list-1"] = (
            "sp-1",
            TaskList(id="list-1", name="L", created_by="u-author"),
        )
        repos["task"].hold(_held_task("tk-held"), "sp-1")
    elif seed == "list":
        repos["task"].lists["ls-held"] = (
            "sp-1",
            TaskList(id="ls-held", name="L", created_by="u-author"),
        )


def _access_handler(handlers, event_type):
    return {
        FederationEventType.SPACE_PAGE_CREATED: handlers._on_page_saved,
        FederationEventType.SPACE_PAGE_DELETED: handlers._on_page_deleted,
        FederationEventType.SPACE_STICKY_CREATED: handlers._on_sticky_saved,
        FederationEventType.SPACE_STICKY_DELETED: handlers._on_sticky_deleted,
        FederationEventType.SPACE_TASK_UPDATED: handlers._on_task_saved,
        FederationEventType.SPACE_TASK_DELETED: handlers._on_task_deleted,
        FederationEventType.SPACE_TASK_LIST_UPDATED: handlers._on_task_list_updated,
        FederationEventType.SPACE_TASK_LIST_DELETED: handlers._on_task_list_deleted,
        FederationEventType.SPACE_CALENDAR_EVENT_CREATED: handlers._on_calendar_saved,
    }[event_type]


@pytest.mark.parametrize(
    ("event_type", "payload", "feature", "action", "seed"), _ACCESS_CASES
)
async def test_a_collaborative_write_asks_the_access_level_with_its_actor(
    handlers, repos, event_type, payload, feature, action, seed
):
    await _seed_for_access(repos, seed)
    await _access_handler(handlers, event_type)(
        _event(event_type, {**payload, "actor_user_id": "u-act"}, space_id="sp-1")
    )
    assert repos["auth"].access_calls == [("sp-1", feature, action, "u-act")]


@pytest.mark.parametrize(
    ("event_type", "payload", "feature", "action", "seed"), _ACCESS_CASES
)
async def test_a_write_the_access_level_refuses_changes_nothing(
    handlers, repos, event_type, payload, feature, action, seed
):
    await _seed_for_access(repos, seed)
    repos["auth"].access = False
    before = (
        list(repos["page"].saved),
        list(repos["sticky"].saved),
        list(repos["task"].saved),
        dict(repos["task"].lists),
        list(repos["calendar"].saved),
    )
    await _access_handler(handlers, event_type)(
        _event(event_type, dict(payload), space_id="sp-1")
    )
    assert repos["auth"].access_calls[0][3] is None  # an older sender: no actor
    assert (
        list(repos["page"].saved),
        list(repos["sticky"].saved),
        list(repos["task"].saved),
        dict(repos["task"].lists),
        list(repos["calendar"].saved),
    ) == before
    assert repos["page"].deleted == []
    assert repos["sticky"].deleted == []
    assert repos["task"].deleted == []
    assert repos["task"].deleted_lists == []
    assert repos["calendar"].deleted == []


async def test_a_task_edit_is_judged_on_the_held_rows_creator(handlers, repos):
    """The payload's ``created_by`` never decides who owns the row an edit
    touches — the stored row does (as for stickies and calendar events)."""
    await _seed_for_access(repos, "task")
    await handlers._on_task_saved(
        _event(
            FederationEventType.SPACE_TASK_UPDATED,
            {
                "id": "tk-held",
                "list_id": "list-1",
                "title": "x",
                "created_by": "u-forged",
            },
            space_id="sp-1",
        )
    )
    assert repos["auth"].access_owners == ["u-author"]


def test_deleter_prefers_the_approver_then_the_actor():
    """A list tombstone's ``deleted_by``: the approver of a reviewed delete
    (v_43), else the payload actor (v_42), else nobody."""

    def ev(payload):
        return FederationEvent(
            msg_id="m",
            event_type=FederationEventType.SPACE_TASK_LIST_DELETED,
            from_instance="peer",
            to_instance="us",
            timestamp="",
            payload=payload,
            space_id="sp-1",
        )

    assert _deleter(ev({"actor_user_id": "u-a"})) == "u-a"
    assert (
        _deleter(ev({"actor_user_id": "u-a", "moderation": {"approved_by": "u-mod"}}))
        == "u-mod"
    )
    assert _deleter(ev({"moderation": "junk", "actor_user_id": "u-a"})) == "u-a"
    assert _deleter(ev({})) == ""


async def test_the_archived_listener_answers_writers_only(bus, repos):
    class _Engine(_FakeConflicts):
        def __init__(self):
            super().__init__("host", host="self")
            self.archived: list = []

        async def on_archived_write(self, event, space):
            self.archived.append(event.from_instance)

    class _Fed(_FakeFederationService):
        def __init__(self):
            super().__init__()
            self.listeners: list = []

        def add_archived_write_listener(self, cb):
            self.listeners.append(cb)

    engine = _Engine()
    fed = _Fed()
    h = _page_handlers(bus, repos, engine)
    h.attach_to(fed)
    (listener,) = fed.listeners
    space = SimpleNamespace(id="sp-1", owner_instance_id="self")
    ev = _event(FederationEventType.SPACE_PAGE_UPDATED, {"id": "p-1"}, space_id="sp-1")
    await listener(ev, space)
    assert engine.archived == ["peer-a"]
    # A household without a writer seat hears nothing; nor a non-page write.
    h._authorship = _AllowAuthorship(answer=False)
    await listener(ev, space)
    h._authorship = repos["auth"]
    await listener(
        _event(FederationEventType.SPACE_STICKY_UPDATED, {"id": "s"}, space_id="sp-1"),
        space,
    )
    await listener(ev, None)
    assert engine.archived == ["peer-a"]


@pytest.mark.parametrize(
    ("cover", "expected"),
    [
        ("https://tracker.example/pixel.png", None),
        ("//tracker.example/p.png", None),
        ("javascript:alert(1)", None),
        ("api/media/cover.webp", "LOCAL"),
    ],
)
async def test_calendar_event_keeps_only_a_local_cover(
    repos, handlers, cover, expected
):
    """F7: a space event's ``cover_url`` renders as ``<img src>`` for every
    member — a third-party URL would leak their IPs, so it is dropped."""
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "ev-1",
                "calendar_id": "cal-1",
                "summary": "Picnic",
                "created_by": "u-1",
                "start": "2026-06-10T17:00:00+00:00",
                "end": "2026-06-10T19:00:00+00:00",
                "cover_url": cover,
            },
            space_id="sp-1",
        )
    )
    assert len(repos["calendar"].saved) == 1
    if expected == "LOCAL":  # the sender's file, by its name here
        expected = _here("cover.webp")
    assert repos["calendar"].saved[0][1].cover_url == expected


async def test_a_collaborators_edit_of_our_event_keeps_our_cover(
    repos, handlers, tmp_path
):
    """Our event shows its cover under our upload name. A collaborator
    household edits the event and keeps the cover: it holds it by its
    content name and sends that name with the hash. The bytes held here are
    that hash, so the event keeps our cover's name — re-pointed, it named a
    file we never held (fetched again from the host, no longer ours to
    serve)."""
    (tmp_path / "397e.webp").write_bytes(b"our cover")
    h = hashlib.sha256(b"our cover").hexdigest()
    sc = space_content_media_name("sp-1", h, "397e.webp")
    handlers.attach_media_names(
        SpaceMediaNamer(own_instance_id="self", files=MediaFileHasher(tmp_path))
    )
    base = {
        "id": "ev-ours",
        "calendar_id": "cal-1",
        "summary": "Picnic",
        "created_by": "u-1",
        "start": "2026-06-10T17:00:00+00:00",
        "end": "2026-06-10T19:00:00+00:00",
    }
    await handlers._on_calendar_saved(
        _event(FederationEventType.SPACE_CALENDAR_EVENT_CREATED, base, space_id="sp-1")
    )
    sp, held = repos["calendar"]._events["ev-ours"]
    repos["calendar"]._events["ev-ours"] = (
        sp,
        replace(held, cover_url="api/media/397e.webp"),
    )
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            {
                **base,
                "summary": "Picnic at noon",
                "cover_url": f"api/media/{sc}",
                "files": {sc: {"h": h}},
                "files_suite": "sha256",
            },
            space_id="sp-1",
        )
    )
    _sp, ev = repos["calendar"].saved[-1]
    assert (ev.summary, ev.cover_url) == ("Picnic at noon", "api/media/397e.webp")


async def test_a_collaborators_cover_with_other_bytes_takes_its_content_name(
    repos, handlers, tmp_path
):
    """R2 on the live path: a held cover whose bytes are not the hash the
    edit commits is not that file — the event takes the content name."""
    (tmp_path / "397e.webp").write_bytes(b"our old cover")
    new = hashlib.sha256(b"the new cover").hexdigest()
    sc = space_content_media_name("sp-1", new, "397e.webp")
    handlers.attach_media_names(
        SpaceMediaNamer(own_instance_id="self", files=MediaFileHasher(tmp_path))
    )
    base = {
        "id": "ev-new",
        "calendar_id": "cal-1",
        "summary": "Picnic",
        "created_by": "u-1",
        "start": "2026-06-10T17:00:00+00:00",
        "end": "2026-06-10T19:00:00+00:00",
    }
    await handlers._on_calendar_saved(
        _event(FederationEventType.SPACE_CALENDAR_EVENT_CREATED, base, space_id="sp-1")
    )
    sp, held = repos["calendar"]._events["ev-new"]
    repos["calendar"]._events["ev-new"] = (
        sp,
        replace(held, cover_url="api/media/397e.webp"),
    )
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            {
                **base,
                "cover_url": f"api/media/{sc}",
                "files": {sc: {"h": new}},
                "files_suite": "sha256",
            },
            space_id="sp-1",
        )
    )
    _sp, ev = repos["calendar"].saved[-1]
    assert ev.cover_url == f"api/media/{sc}"


async def test_a_release_of_our_own_event_keeps_our_upload_name(
    repos, handlers, tmp_path
):
    """The host releases our own person's moderated event (a create: no row
    here yet, only the queued item). The item shows the cover under its
    upload name; the release calls it by its content name with the hash.
    The stored event keeps the upload name — no fetch of our own cover."""
    (tmp_path / "397e.webp").write_bytes(b"our cover")
    h = hashlib.sha256(b"our cover").hexdigest()
    sc = space_content_media_name("sp-1", h, "397e.webp")
    handlers.attach_media_names(
        SpaceMediaNamer(own_instance_id="self", files=MediaFileHasher(tmp_path))
    )
    repos["auth"].released = ("api/media/397e.webp",)
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "ev-rel",
                "calendar_id": "cal-1",
                "summary": "Picnic",
                "created_by": "u-1",
                "start": "2026-06-10T17:00:00+00:00",
                "end": "2026-06-10T19:00:00+00:00",
                "cover_url": f"api/media/{sc}",
                "files": {sc: {"h": h}},
                "files_suite": "sha256",
                "moderation": {"item_id": "item-1", "approved_by": "u-mod"},
            },
            space_id="sp-1",
        )
    )
    _sp, ev = repos["calendar"].saved[-1]
    assert ev.cover_url == "api/media/397e.webp"


# ─── Migration 0085: a tombstoned id never comes back by a live create ──


async def test_a_tombstoned_sticky_is_not_recreated(bus, repos, caplog):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    repos["sticky"].tombstones.add(("st-gone", "sp-1"))
    with caplog.at_level("DEBUG"):
        await h._on_sticky_saved(
            _event(
                FederationEventType.SPACE_STICKY_CREATED,
                {"id": "st-gone", "author": "u-a", "content": "back"},
                space_id="sp-1",
            )
        )
    assert repos["sticky"].saved == []
    assert "deleted here already" in caplog.text


async def test_a_tombstoned_calendar_event_is_not_recreated(bus, repos):
    h = SpaceContentInboundHandlers(
        bus=bus,
        authorship=repos["auth"],
        post_repo=repos["post"],
        page_repo=repos["page"],
        sticky_repo=repos["sticky"],
        task_repo=repos["task"],
        calendar_repo=repos["calendar"],
    )
    repos["calendar"].tombstones.add(("ev-gone", "sp-1"))
    await h._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "ev-gone",
                "calendar_id": "sp-1",
                "summary": "Back",
                "created_by": "u-a",
                "start": "2026-06-01T10:00:00+00:00",
                "end": "2026-06-01T11:00:00+00:00",
            },
            space_id="sp-1",
        )
    )
    assert repos["calendar"].saved == []


async def test_a_tombstoned_gallery_item_is_not_recreated_or_announced(gallery_env):
    handlers, gallery, _media, seen = gallery_env
    gallery.tombstoned_items.add("gi-gone")
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {"id": "gi-gone", "album_id": "alb-1", "uploaded_by": "u-remote"},
            space_id="sp-1",
        )
    )
    assert gallery.created == [] and seen == []


async def test_zone_upserted_dropped_by_a_follower_only_household(zone_handlers, repos):
    """Owner decision 13, receiving half: a household that only follows the
    space stores no zone, even from an older sender that still sends one."""
    handlers, zones = zone_handlers
    repos["auth"].member_household = False
    await handlers._on_zone_upserted(
        _event(FederationEventType.SPACE_ZONE_UPSERTED, dict(_ZONE), space_id="sp-1")
    )
    assert zones.upserted == []


async def test_an_offer_answer_accepts_a_since_demoted_seat(
    repos, bazaar_bids_handlers
):
    """An answer changes a row the actor already owns: ``any_role``."""
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    asked: list[bool] = []
    auth = repos["auth"]
    plain = auth.acts_for

    async def _acts_for(event, space_id, user_id, *, any_role=False):
        asked.append(any_role)
        return await plain(event, space_id, user_id, any_role=any_role)

    auth.acts_for = _acts_for
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {"offer_id": "o-1", "status": "rejected", "space_id": "sp-1"},
        )
    )
    assert asked == [True]
    assert bazaar.offers["o-1"].status == "rejected"


# ─── A declined bid / an answer's reason ─────────────────────────────


def _bid(bid_id="bid-1", bidder="u-buyer", **kw) -> BazaarBid:
    return BazaarBid(
        id=bid_id,
        listing_post_id="bzr-1",
        bidder_user_id=bidder,
        amount=500,
        created_at="",
        **kw,
    )


def _declined(**overrides) -> dict:
    return {
        "bid_id": "bid-1",
        "listing_post_id": "bzr-1",
        "status": "rejected",
        "reason": "not to you",
        "space_id": "sp-1",
        **overrides,
    }


async def test_a_declined_bid_of_ours_keeps_the_reason_and_tells_the_bidder(
    repos, bus, bazaar_bids_handlers
):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-1"] = _bid()
    seen = _capture(bus, BazaarOfferRejected)
    await handlers._on_bazaar_offer_updated(
        _event(FederationEventType.BAZAAR_OFFER_UPDATED, _declined())
    )
    got = bazaar.existing_bids["bid-1"]
    assert (got.rejected, got.rejection_reason) == (True, "not to you")
    # Only the listing's seller may decline it.
    assert ("acts_for", "sp-1", "u-seller") in repos["auth"].calls
    [evt] = seen
    assert (evt.bid_id, evt.offer_id, evt.reason, evt.origin_instance_id) == (
        "bid-1",
        "",
        "not to you",
        "peer-a",
    )


async def test_a_declined_bid_of_someone_elses_keeps_no_reason(
    bus, bazaar_bids_handlers
):
    """Another member household mirrors the decline, never the words."""
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-1"] = _bid(bidder="u-remote")
    seen = _capture(bus, BazaarOfferRejected)
    await handlers._on_bazaar_offer_updated(
        _event(FederationEventType.BAZAAR_OFFER_UPDATED, _declined())
    )
    got = bazaar.existing_bids["bid-1"]
    assert (got.rejected, got.rejection_reason) == (True, None)
    [evt] = seen
    assert evt.reason is None


@pytest.mark.parametrize(
    ("label", "bid", "overrides"),
    [
        ("an unknown bid", None, {}),
        ("not a rejection", _bid(), {"status": "accepted"}),
        ("already declined", _bid(rejected=True, rejection_reason="first"), {}),
        ("already accepted", _bid(accepted=True), {}),
        ("a reason that is no text", _bid(), {"reason": 7}),
        ("an over-long reason", _bid(), {"reason": "x" * 281}),
        ("another space", _bid(), {"space_id": "sp-other"}),
    ],
)
async def test_a_bid_decline_that_does_not_apply_changes_nothing(
    bus, bazaar_bids_handlers, label, bid, overrides
):
    """A decline changes nothing on a bid declined or accepted here
    already (``BID_STATES``) — the first answer's words stand."""
    handlers, bazaar = bazaar_bids_handlers
    if bid is not None:
        bazaar.existing_bids["bid-1"] = bid
    seen = _capture(bus, BazaarOfferRejected)
    payload = _declined(**overrides)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            payload,
            space_id=payload["space_id"],
        )
    )
    assert bazaar.existing_bids.get("bid-1") == bid, label
    assert seen == [], label


async def test_a_bid_decline_from_a_household_not_seating_the_seller_is_refused(
    repos, bus, bazaar_bids_handlers
):
    handlers, bazaar = bazaar_bids_handlers
    repos["auth"].answer = False
    bazaar.existing_bids["bid-1"] = _bid()
    seen = _capture(bus, BazaarOfferRejected)
    await handlers._on_bazaar_offer_updated(
        _event(FederationEventType.BAZAAR_OFFER_UPDATED, _declined())
    )
    assert not bazaar.existing_bids["bid-1"].rejected
    assert repos["auth"].refusals == ["bid-1"]
    assert seen == []


async def test_a_lost_race_on_a_bid_decline_publishes_nothing(
    bus, bazaar_bids_handlers, caplog
):
    """The bid was withdrawn between the handler's read and the repo's
    write: ``advance_bid`` says it did not advance, nobody is told."""
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-1"] = _bid()

    async def _gone(bid_id, state, *, space_id, reason=None):
        return False

    bazaar.advance_bid = _gone
    seen = _capture(bus, BazaarOfferRejected)
    with caplog.at_level("DEBUG"):
        await handlers._on_bazaar_offer_updated(
            _event(FederationEventType.BAZAAR_OFFER_UPDATED, _declined())
        )
    assert seen == []
    assert "already answered" in caplog.text


async def test_a_declined_offer_keeps_the_sellers_reason(bus, bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    seen = _capture(bus, BazaarOfferRejected)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {
                "offer_id": "o-1",
                "status": "rejected",
                "reason": "sold",
                "space_id": "sp-1",
            },
        )
    )
    assert bazaar.offers["o-1"].rejection_reason == "sold"
    [evt] = seen
    assert evt.reason == "sold"


async def test_a_reason_on_an_accept_is_not_kept(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.offers["o-1"] = _offer("o-1")
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            {
                "offer_id": "o-1",
                "status": "accepted",
                "reason": "x",
                "space_id": "sp-1",
            },
        )
    )
    assert bazaar.offers["o-1"].status == "accepted"
    assert bazaar.offers["o-1"].rejection_reason is None


# ─── A withdrawn bid ─────────────────────────────────────────────────


def _withdrawal(**overrides) -> dict:
    return {
        "bid_id": "bid-1",
        "listing_post_id": "bzr-1",
        "status": "withdrawn",
        "space_id": "sp-1",
        **overrides,
    }


@pytest.fixture
def open_auction(bazaar_bids_handlers):
    handlers, bazaar = bazaar_bids_handlers
    bazaar.mode = BazaarMode.AUCTION
    bazaar.end_time = "2099-01-01T00:00:00+00:00"
    bazaar.existing_bids["bid-1"] = _bid(bidder="u-remote")
    return handlers, bazaar


async def test_a_withdrawn_bid_is_withdrawn_here_too(repos, bus, open_auction):
    handlers, bazaar = open_auction
    seen = _capture(bus, BazaarBidWithdrawn)
    await handlers._on_bazaar_offer_updated(
        _event(FederationEventType.BAZAAR_OFFER_UPDATED, _withdrawal())
    )
    assert bazaar.withdrawn == ["bid-1"]
    # Only the household seating the bidder may withdraw it.
    assert ("acts_for", "sp-1", "u-remote") in repos["auth"].calls
    [evt] = seen
    assert (evt.bid_id, evt.offer_id, evt.space_id, evt.origin_instance_id) == (
        "bid-1",
        "",
        "sp-1",
        "peer-a",
    )


@pytest.mark.parametrize(
    ("label", "bid", "listing", "overrides"),
    [
        ("an unknown bid", None, {}, {}),
        ("already accepted", _bid(accepted=True), {}, {}),
        ("already declined", _bid(rejected=True, rejection_reason="first"), {}, {}),
        ("already withdrawn", _bid(withdrawn=True), {}, {}),
        ("another space", _bid(), {}, {"space_id": "sp-other"}),
        ("the auction ended", _bid(), {"end_time": "2020-01-01T00:00:00Z"}, {}),
        ("the listing is sold", _bid(), {"status": BazaarStatus.SOLD}, {}),
    ],
)
async def test_a_bid_withdrawal_that_does_not_apply_changes_nothing(
    bus, open_auction, label, bid, listing, overrides
):
    """A withdrawal takes effect on a pending bid only: one the seller
    declined (it keeps the answer and its reason) or accepted outranks it,
    one withdrawn already is a replay (``BID_STATES``) — and a pending one
    on a listing that is over stays."""
    handlers, bazaar = open_auction
    bazaar.existing_bids.pop("bid-1")
    if bid is not None:
        bazaar.existing_bids["bid-1"] = bid
    for attr, value in listing.items():
        setattr(bazaar, attr, value)
    seen = _capture(bus, BazaarBidWithdrawn)
    payload = _withdrawal(**overrides)
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            payload,
            space_id=payload["space_id"],
        )
    )
    assert bazaar.withdrawn == [], label
    assert bazaar.existing_bids.get("bid-1") == bid, label
    assert seen == [], label


async def test_a_decline_that_crossed_a_withdrawal_stands_with_its_reason(
    bus, bazaar_bids_handlers
):
    """The bidder withdrew while the seller's decline was on its way: the
    seller's answer outranks the withdrawal (owner decision 2026-11-12), so
    this household ends where one that heard the decline first does —
    declined, with the reason when the bidder is one of ours."""
    handlers, bazaar = bazaar_bids_handlers
    bazaar.existing_bids["bid-1"] = _bid(withdrawn=True)
    seen = _capture(bus, BazaarOfferRejected)
    payload = _declined()
    await handlers._on_bazaar_offer_updated(
        _event(
            FederationEventType.BAZAAR_OFFER_UPDATED,
            payload,
            space_id=payload["space_id"],
        )
    )
    got = bazaar.existing_bids["bid-1"]
    assert (got.rejected, got.withdrawn, got.accepted) == (True, False, False)
    assert len(seen) == 1


def _bid_state(bid) -> str:
    return BID_STATES[
        bid_rank(accepted=bid.accepted, rejected=bid.rejected, withdrawn=bid.withdrawn)
    ]


@pytest.mark.parametrize(
    ("first", "second", "ends"),
    [
        ("rejected", "withdrawn", "rejected"),
        ("withdrawn", "rejected", "rejected"),
        ("accepted", "withdrawn", "accepted"),
        ("withdrawn", "accepted", "accepted"),
    ],
)
async def test_crossing_bid_answers_end_the_same_in_either_order(
    open_auction, first, second, ends
):
    """The seller declines or accepts while the bidder withdraws: every
    household ends on the seller's answer, whichever arrives first."""
    handlers, bazaar = open_auction

    async def _apply(state):
        if state == "accepted":
            await handlers._on_bazaar_offer_accepted(
                _event(
                    FederationEventType.BAZAAR_OFFER_ACCEPTED,
                    {"bid_id": "bid-1"},
                    space_id="sp-1",
                )
            )
            return
        payload = _declined() if state == "rejected" else _withdrawal()
        await handlers._on_bazaar_offer_updated(
            _event(FederationEventType.BAZAAR_OFFER_UPDATED, payload)
        )

    await _apply(first)
    assert _bid_state(bazaar.existing_bids["bid-1"]) == first
    await _apply(second)
    assert _bid_state(bazaar.existing_bids["bid-1"]) == ends


async def test_a_bid_withdrawal_from_a_household_not_seating_the_bidder_is_refused(
    repos, bus, open_auction
):
    handlers, bazaar = open_auction
    repos["auth"].answer = False
    seen = _capture(bus, BazaarBidWithdrawn)
    await handlers._on_bazaar_offer_updated(
        _event(FederationEventType.BAZAAR_OFFER_UPDATED, _withdrawal())
    )
    assert bazaar.withdrawn == []
    assert repos["auth"].refusals == ["bid-1"]
    assert seen == []


async def test_a_lost_race_on_a_bid_withdrawal_publishes_nothing(
    bus, open_auction, caplog
):
    """The bid was accepted between the handler's read and the repo's
    write: ``advance_bid`` says it did not advance, nobody is told."""
    handlers, bazaar = open_auction

    async def _gone(bid_id, state, *, space_id, reason=None):
        return False

    bazaar.advance_bid = _gone
    seen = _capture(bus, BazaarBidWithdrawn)
    with caplog.at_level("DEBUG"):
        await handlers._on_bazaar_offer_updated(
            _event(FederationEventType.BAZAAR_OFFER_UPDATED, _withdrawal())
        )
    assert seen == []
    assert "already answered" in caplog.text


# ─── v_80 — media_refs for link-joined members ──────────────────────────


class _GfsMediaSink:
    """Renames each described file ``sg-<name>``; records what it kept."""

    def __init__(self):
        self.received: list[tuple] = []
        self.items: list[tuple] = []
        self.kept: list[dict] = []
        self.as_shown: list[tuple] = []

    async def localize(
        self, space_id, raw_refs, media_urls, *, item_id, origin, hashes=None
    ):
        #: v_85 — the hash map the handler passed (by the author's names).
        self.hashes = hashes
        urls = [u for u in media_urls if u]
        if isinstance(raw_refs, dict):
            self.received.append((space_id, raw_refs, urls))
        self.items.append((item_id, origin))
        described = raw_refs if isinstance(raw_refs, dict) else {}
        names = {
            u.rsplit("/", 1)[-1]: "sg-" + u.rsplit("/", 1)[-1]
            for u in urls
            if u.rsplit("/", 1)[-1] in described
        }
        return SpaceMediaLocalization(names=names, refs=(object(),) if names else ())

    def localize_as_shown(self, space_id, raw_refs, media_urls, *, item_id, origin):
        self.as_shown.append((space_id, raw_refs, list(media_urls), item_id, origin))
        return SpaceMediaLocalization(refs=(object(),))

    async def keep(self, loc, *, prefetch=True):
        if loc.refs:
            self.kept.append(dict(loc.names))
        return []


_V80_REFS = {"c.webp": {"blob_id": "c" * 64, "suite": "s", "epoch": 0, "size": 9}}


async def test_a_hosts_page_version_keeps_its_files_under_the_pages_names(bus, repos):
    """v_82: the page is the host's version byte for byte — its descriptor
    is kept under the names the page shows, the version never rewritten."""
    engine = _FakeConflicts("member", host="peer-a")
    h = _page_handlers(bus, repos, engine)
    sink = _GfsMediaSink()
    h.attach_gfs_media(sink)
    _held(repos)
    body = "![p](api/media/p.webp)"
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": body,
                "cover_image_url": "api/media/c.webp",
                "seq": 4,
                "conflict": [],
                "media_refs": _V80_REFS,
            },
            space_id="sp-1",
        )
    )
    assert sink.as_shown == [
        ("sp-1", _V80_REFS, ["api/media/c.webp", "api/media/p.webp"], "p-1", "peer-a")
    ]
    assert sink.kept == [{}]
    assert engine.mirrored[0]["version"].content == body


async def test_a_link_joined_member_keeps_an_open_sides_files_too(bus, repos):
    """Review finding 2: the host's descriptor describes the version AND its
    open sides — a page whose version shows no file still has a side's
    pictures to keep."""
    engine = _FakeConflicts("member", host="peer-a")
    h = _page_handlers(bus, repos, engine)
    sink = _GfsMediaSink()
    h.attach_gfs_media(sink)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": "no pictures",
                "seq": 4,
                "conflict": [
                    {
                        "title": "T",
                        "content": "![s](api/media/s.webp)",
                        "cover": "api/media/sc.webp",
                        "by": "u-x",
                        "at": "2026-01-01T00:00:00+00:00",
                    }
                ],
                "media_refs": _V80_REFS,
            },
            space_id="sp-1",
        )
    )
    assert sink.as_shown == [
        (
            "sp-1",
            _V80_REFS,
            ["api/media/sc.webp", "api/media/s.webp"],
            "p-1",
            "peer-a",
        )
    ]


async def test_another_households_page_descriptor_is_never_kept(bus, repos):
    engine = _FakeConflicts("member", host="host-iid")
    h = _page_handlers(bus, repos, engine)
    sink = _GfsMediaSink()
    h.attach_gfs_media(sink)
    _held(repos)
    await h._on_page_saved(
        _event(
            FederationEventType.SPACE_PAGE_UPDATED,
            {
                "id": "p-1",
                "title": "T",
                "content": "![p](api/media/p.webp)",
                "seq": 9,
                "media_refs": _V80_REFS,
            },
            space_id="sp-1",
        )
    )
    assert sink.as_shown == [] and sink.kept == []


async def test_calendar_cover_media_refs_are_kept(repos, handlers):
    sink = _GfsMediaSink()
    handlers.attach_gfs_media(sink)
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-c",
                "calendar_id": "cal-1",
                "summary": "Picnic",
                "created_by": "u-1",
                "start": "2026-04-18T10:00:00+00:00",
                "end": "2026-04-18T11:00:00+00:00",
                "cover_url": "api/media/c.webp",
                "media_refs": _V80_REFS,
            },
            space_id="sp-1",
        )
    )
    assert sink.received == [("sp-1", _V80_REFS, ["api/media/c.webp"])]
    assert sink.kept == [{"c.webp": "sg-c.webp"}]
    # #1309 re-review 1: the event shows the reader's own name for its cover.
    _space, held = await handlers._calendar_repo.get_event("e-c")
    assert held.cover_url == "api/media/sg-c.webp"


async def test_calendar_without_media_refs_keeps_nothing(repos, handlers):
    sink = _GfsMediaSink()
    handlers.attach_gfs_media(sink)
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-n",
                "calendar_id": "cal-1",
                "summary": "Picnic",
                "created_by": "u-1",
                "start": "2026-04-18T10:00:00+00:00",
                "end": "2026-04-18T11:00:00+00:00",
                "cover_url": "api/media/c.webp",
            },
            space_id="sp-1",
        )
    )
    assert sink.received == []
    assert sink.kept == []


async def test_gallery_item_media_refs_are_kept(gallery_handlers):
    handlers, _gallery = gallery_handlers
    sink = _GfsMediaSink()
    handlers.attach_gfs_media(sink)
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {
                "id": "gi-m",
                "album_id": "alb-1",
                "uploaded_by": "alice",
                "item_type": "photo",
                "url": "/api/media/f.jpg",
                "thumbnail_url": "/api/media/t.jpg",
                "width": 800,
                "height": 600,
                "occurred_at": "2026-04-10T12:00:00+00:00",
                "media_refs": _V80_REFS,
            },
            space_id="sp-1",
        ),
    )
    assert sink.received == [
        ("sp-1", _V80_REFS, ["api/media/t.jpg", "api/media/f.jpg"])
    ]


async def test_a_gallery_items_files_take_the_readers_names(gallery_handlers):
    """#1309 re-review 1: the stored item names the reader's own copies."""
    handlers, gallery = gallery_handlers
    sink = _GfsMediaSink()
    handlers.attach_gfs_media(sink)
    entry = {"blob_id": "c" * 64, "suite": "s", "epoch": 0, "size": 9}
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {
                "id": "gi-r",
                "album_id": "alb-1",
                "uploaded_by": "alice",
                "item_type": "photo",
                "url": "/api/media/f.jpg",
                "thumbnail_url": "/api/media/t.jpg",
                "width": 800,
                "height": 600,
                "occurred_at": "2026-04-10T12:00:00+00:00",
                "media_refs": {"f.jpg": entry, "t.jpg": entry},
            },
            space_id="sp-1",
        ),
    )
    item = await gallery.get_item("gi-r")
    assert (item.url, item.thumbnail_url) == (
        "api/media/sg-f.jpg",
        "api/media/sg-t.jpg",
    )
    assert sink.kept == [{"t.jpg": "sg-t.jpg", "f.jpg": "sg-f.jpg"}]


async def test_calendar_cover_hash_map_reaches_the_gfs_namer(repos, handlers):
    """v_85: a hashed cover the event also describes keeps its one content
    name — the GFS namer gets the map the envelope's signature vouches for."""
    sink = _GfsMediaSink()
    handlers.attach_gfs_media(sink)
    await handlers._on_calendar_saved(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            {
                "id": "e-h",
                "calendar_id": "cal-1",
                "summary": "Picnic",
                "created_by": "u-1",
                "start": "2026-04-18T10:00:00+00:00",
                "end": "2026-04-18T11:00:00+00:00",
                "cover_url": "api/media/c.webp",
                "media_refs": _V80_REFS,
                "files": {"c.webp": {"h": "c" * 64}},
                "files_suite": "sha256",
            },
            space_id="sp-1",
        )
    )
    assert {n: fh.h for n, fh in sink.hashes.items()} == {"c.webp": "c" * 64}


# ─── One row id: every handler reads it like the release check ──────────
#
# ``content_row_id``: the keys naming a row must all carry one string. An
# event whose keys name two rows (a host releasing item X while writing row
# Y), or a row named by a non-string the handler would coerce, writes
# nothing — the release check judges the same id the handler writes.

_FORGED_IDS = ("row-Y", 7, ["row-Y"])

_TASK = {
    "list_id": "list-1",
    "title": "Fix the sink",
    "status": "todo",
    "created_by": "u-1",
}
_PAGE = {
    "title": "Shopping tips",
    "content": "Buy local",
    "created_by": "u-1",
    "created_at": "2026-04-18T00:00:00+00:00",
    "updated_at": "2026-04-18T00:00:00+00:00",
}
_STICKY = {"author": "u-1", "content": "Water plants", "color": "#FFF9B1"}
_EVENT = {
    "calendar_id": "cal-1",
    "summary": "Weekly sync",
    "created_by": "u-1",
    "start": "2026-04-18T10:00:00+00:00",
    "end": "2026-04-18T11:00:00+00:00",
}


@pytest.mark.parametrize(
    ("handler", "event_type", "repo", "body", "keys"),
    [
        (
            "_on_task_saved",
            FederationEventType.SPACE_TASK_CREATED,
            "task",
            _TASK,
            ("id", "task_id"),
        ),
        (
            "_on_page_saved",
            FederationEventType.SPACE_PAGE_CREATED,
            "page",
            _PAGE,
            ("id", "page_id"),
        ),
        (
            "_on_sticky_saved",
            FederationEventType.SPACE_STICKY_CREATED,
            "sticky",
            _STICKY,
            ("id", "sticky_id"),
        ),
        (
            "_on_calendar_saved",
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            "calendar",
            _EVENT,
            ("id", "event_id"),
        ),
    ],
)
async def test_an_event_naming_two_rows_writes_neither(
    repos, handlers, handler, event_type, repo, body, keys
):
    """Calendar: the release check read ``event_id`` first and the handler
    ``id``; tasks, pages and stickies coerced a non-string ``id`` with
    ``str()`` while the check skipped it for the alias."""
    first, alias = keys
    for forged in _FORGED_IDS:
        for payload in (
            {**body, first: forged, alias: "row-X"},
            {**body, first: "row-X", alias: forged},
        ):
            await getattr(handlers, handler)(
                _event(event_type, payload, space_id="sp-1")
            )
    assert repos[repo].saved == []
    # Both keys naming the one row is the honest shape.
    await getattr(handlers, handler)(
        _event(event_type, {**body, first: "row-X", alias: "row-X"}, space_id="sp-1")
    )
    assert len(repos[repo].saved) == 1


async def test_a_gallery_item_naming_two_rows_writes_neither(gallery_handlers):
    handlers, gallery = gallery_handlers
    body = {
        "album_id": "alb-1",
        "uploaded_by": "alice",
        "item_type": "photo",
        "thumbnail_url": "/api/media/t.jpg",
        "width": 800,
        "height": 600,
        "occurred_at": "2026-04-10T12:00:00+00:00",
    }
    for forged in _FORGED_IDS:
        for payload in (
            {**body, "id": forged, "item_id": "gi-X"},
            {**body, "id": "gi-X", "item_id": forged},
        ):
            await handlers._on_gallery_item_saved(
                _event(
                    FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                    payload,
                    space_id="sp-1",
                )
            )
    assert gallery.created == []
    # The honest shape: both keys name the one item.
    await handlers._on_gallery_item_saved(
        _event(
            FederationEventType.SPACE_GALLERY_ITEM_CREATED,
            {**body, "id": "gi-X", "item_id": "gi-X"},
            space_id="sp-1",
        )
    )
    assert [i.id for i in gallery.created] == ["gi-X"]


async def test_a_bazaar_listing_named_by_a_non_string_is_dropped(bazaar_handlers):
    handlers, bazaar = bazaar_handlers
    for forged in (7, ["bzr-1"], "bzr-1"):
        await handlers._on_bazaar_listing_created(
            _event(
                FederationEventType.BAZAAR_LISTING_CREATED,
                {
                    "post_id": forged,
                    "space_id": "sp-1",
                    "seller_user_id": "u-seller",
                    "mode": "fixed",
                    "title": "Vintage chair",
                    "description": "Nice.",
                    "image_urls": [],
                    "end_time": "2026-06-01T00:00:00+00:00",
                    "currency": "USD",
                    "status": "active",
                    "price": 4500,
                    "created_at": "2026-05-23T10:00:00+00:00",
                },
            ),
        )
    # Only the honest string id (the last one) lands.
    assert [x.post_id for x in bazaar.saved] == ["bzr-1"]


async def _settle(repos, handlers, *, user_id, held_at, sent_at, status="going"):
    """The organiser's household (u-org) settles ``user_id``'s request
    held here stamped ``held_at``, its write stamped ``sent_at``."""
    seed = datetime(2099, 4, 18, 10, 0, tzinfo=UTC)
    repos["calendar"]._events["e-set"] = (
        "sp-1",
        CalendarEvent(
            id="e-set",
            calendar_id="sp-1",
            summary="x",
            start=seed,
            end=seed,
            created_by="u-org",
            capacity=3,
        ),
    )
    key = ("e-set", user_id, seed.isoformat())
    repos["calendar"].rsvps[key] = CalendarRSVP(
        event_id="e-set",
        user_id=user_id,
        status="requested",
        updated_at=held_at,
        occurrence_at=seed.isoformat(),
    )
    auth = repos["auth"]
    own = auth.acts_for

    async def organiser_only(event, space_id, uid, *, any_role=False):
        await own(event, space_id, uid, any_role=any_role)
        return uid == "u-org"

    auth.acts_for = organiser_only
    await handlers._on_rsvp_updated(
        _event(
            FederationEventType.SPACE_RSVP_UPDATED,
            {
                "event_id": "e-set",
                "user_id": user_id,
                "occurrence_at": seed.isoformat(),
                "status": status,
                "updated_at": sent_at,
            },
            space_id="sp-1",
        )
    )
    auth.acts_for = own
    return repos["calendar"].rsvps[key]


async def test_a_delayed_settling_write_never_beats_a_newer_answer(repos, handlers):
    """Fable F2: a settle sent before the member's newer answer (here a
    fresh request) is older than it, and stays older — its stamp is never
    raised above what was sent."""
    now = datetime.now(UTC)
    got = await _settle(
        repos,
        handlers,
        user_id="u-2",
        held_at=(now - timedelta(seconds=5)).isoformat(),
        sent_at=(now - timedelta(seconds=60)).isoformat(),
    )
    assert got.status == "requested"


async def test_a_settle_of_a_request_stamped_ahead_still_applies(repos, handlers):
    """The requester's clock runs ahead of ours: the organiser stamped the
    approval just after the request, and it applies here though both are
    ahead of our clock."""
    ahead = datetime.now(UTC) + timedelta(seconds=200)
    got = await _settle(
        repos,
        handlers,
        user_id="u-2",
        held_at=ahead.isoformat(),
        sent_at=(ahead + timedelta(microseconds=1)).isoformat(),
    )
    assert got.status == "going"


async def test_a_settle_is_stamped_just_after_what_it_settles_everywhere(
    repos, handlers
):
    """Fable N1: every household — the member's own included — stores a
    settle one microsecond after the answer it settles, whatever the
    settler's clock said, so a later promotion stamped by another clock
    never splits households."""
    held = (datetime.now(UTC) - timedelta(seconds=30)).replace(microsecond=0)
    for user_id in ("u-seller", "u-2"):  # one of our people, and not
        got = await _settle(
            repos,
            handlers,
            user_id=user_id,
            held_at=held.isoformat(),
            sent_at=(datetime.now(UTC) + timedelta(seconds=120)).isoformat(),
        )
        assert (got.status, got.updated_at) == (
            "going",
            (held + timedelta(microseconds=1)).isoformat(),
        ), user_id


async def test_a_settle_is_checked_and_stamped_against_one_read(repos, handlers):
    """Fable R2: the receiver's gate (``_rsvp_allowed``) and the settle's
    stamp read the member's answer separately. A member's newer decline
    landing between them let a settle stamped ahead (an older peer stamps
    ``now``) be re-stamped after the decline and overwrite it. Gate and
    stamp now share one read: the settle stays older than the decline."""
    now = datetime.now(UTC)
    asked = (now - timedelta(seconds=60)).isoformat()
    declined = (now - timedelta(seconds=1)).isoformat()
    cal = repos["calendar"]
    read = cal.list_rsvps
    calls = 0

    async def decline_lands_after_the_first_read(event_id, *, occurrence_at=None):
        nonlocal calls
        calls += 1
        rows = await read(event_id, occurrence_at=occurrence_at)
        if calls == 1:
            key = next(k for k in cal.rsvps if k[1] == "u-2")
            cal.rsvps[key] = CalendarRSVP(
                event_id=key[0],
                user_id="u-2",
                status="declined",
                updated_at=declined,
                occurrence_at=key[2],
            )
        return rows

    cal.list_rsvps = decline_lands_after_the_first_read
    got = await _settle(
        repos, handlers, user_id="u-2", held_at=asked, sent_at=now.isoformat()
    )
    cal.list_rsvps = read
    assert got.status == "declined"


async def test_a_remote_event_delete_frees_its_cover(gallery_env, repos):
    """A remote space event delete frees the cover the event showed right
    away, not at the next orphan sweep."""
    handlers, _gallery, media, _seen = gallery_env
    (media / "cover.webp").write_bytes(b"x")
    repos["calendar"]._events["e-1"] = (
        "sp-1",
        SimpleNamespace(
            created_by="u-author",
            summary="Picnic",
            rrule=None,
            cover_url="api/media/cover.webp",
        ),
    )
    await handlers._on_calendar_deleted(
        _event(
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            {"id": "e-1"},
            space_id="sp-1",
        )
    )
    assert repos["calendar"].deleted == ["e-1"]
    assert not (media / "cover.webp").exists()
