"""Inbound federation handlers for space-scoped content (§13).

Mirrors tasks, pages, stickies, calendar events, and poll votes from
paired peers into local repos so the UI shows a coherent space view.
Post/comment events are handled elsewhere (federation_inbound_service).

Handlers are lenient: malformed payloads log + return rather than
raise, because §24.11 has already verified the signature + replay
cache, and a peer sending a malformed body shouldn't take the inbound
pipeline down.

Two guards run on every mutation, in this order:

* **Space scope** (``federation/space_scope.py``) — the row must live in
  the space the envelope was gated for; every repo mutator re-checks it
  in SQL.
* **Authorship** (``federation/space_authorship.py``) — the users the
  payload names (author, creator, voter, seller, bidder …) must be members
  seated on the household that signed the envelope. Per family: creates
  bind the claimed author; gallery albums and items change only from the
  owner's / uploader's household or a moderator; tasks / pages / stickies /
  calendar events
  are collaborative (any writer household, attribution kept);
  votes, RSVPs, schedule answers and bids are the voter's own; closing a
  poll, finalising a schedule and settling a listing are the owner's
  alone; zones are moderator-only, and timetables are moderator-only *per
  user* (the named editor is an admin seated on the sender).

A third guard runs on the collaborative families after authorship: the
space's per-feature **access level** (§4.3, v_42) as this household holds
it — an ``ADMIN_ONLY`` feature takes writes only from an admin, the named
``actor_user_id`` bound to the sender (:meth:`SpaceAuthorship.access_admits`).

A refusal is a WARNING; a benign no-op (a replayed delete, a status change
for a listing already settled) is DEBUG — see :func:`log_not_applied`.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import nbjson

from ...domain.bazaar_thread import announced_end
from ...domain.calendar import (
    CalendarEvent,
    CalendarRSVP,
    RSVPStatus,
    RsvpWrite,
    answer_stamp,
    answer_stamp_settling,
    clean_attendees,
    clean_location,
    coerce_capacity,
    material_changes,
)
from ...domain.content_row_id import content_row_id
from ...domain.events import (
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
    PageDeleted,
    PollClosed,
    PollCreated,
    PollVoted,
    RemoteSchedulePollFinalized,
    SpaceZoneDeleted,
    SpaceZoneUpserted,
    TaskCreated,
    TaskDeleted,
    TaskListCreated,
    TaskListDeleted,
    TaskListUpdated,
    TaskUpdated,
    TimetableDeleted,
    TimetableSaved,
)
from ...domain.federation import FederationEventType
from ...domain.file_hashes import parse_file_hashes
from ...domain.gallery import (
    GalleryAlbum,
    GalleryItem,
    SpaceItemInsert,
    valid_taken_day,
)
from ...domain.item_merge import change_stamp
from ...domain.media_constraints import CAPTION_MAX, space_media_ref
from ...domain.page import MAX_PAGE_TITLE_LENGTH, Page
from ...domain.page_version import version_hash
from ...domain.post import (
    BAZAAR_MAX_IMAGES,
    BAZAAR_OFFER_MESSAGE_MAX_CHARS,
    BAZAAR_REJECT_REASON_MAX_CHARS,
    MAX_POLL_OPTIONS,
    MAX_POLL_TEXT,
    BazaarBid,
    BazaarListing,
    BazaarMode,
    BazaarOffer,
    BazaarStatus,
    Post,
    poll_closes_at_from_wire,
    poll_deadline_passed,
    poll_options_from_wire,
)
from ...domain.relay_media_frame import ITEM_ID_MAX_CHARS, bounded_id, bounded_stamp
from ...domain.space import (
    MODERATION_BLOCK_KEY,
    ContentAction,
    SpaceZone,
    validate_zone_color,
    validate_zone_coord,
    validate_zone_icon,
    validate_zone_name,
    validate_zone_radius,
)
from ...domain.space_media_fields import item_media_urls, replace_item_media
from ...domain.space_media_ref import (
    MAX_PAGE_FILES,
    MEDIA_REFS_FIELD,
    SpaceMediaLocalization,
    page_file_count,
    page_media_urls,
)
from ...domain.sticky import MAX_STICKY_CONTENT_LENGTH, Sticky, coerce_peer_sticky
from ...domain.task import Task, TaskList, task_from_wire_dict, task_list_from_wire_dict
from ...domain.timetable import (
    Timetable,
    TimetableValidationError,
    drop_invalid_icons,
    from_wire_dict,
    remote_version_refusal,
    validate,
)
from ...domain.timetable import parse_datetime as parse_timetable_datetime
from ...domain.user import SYSTEM_AUTHOR
from ...federation.owner_bound_id import (
    GALLERY_ALBUM_KIND,
    GALLERY_ITEM_KIND,
    SPACE_CALENDAR_EVENT_KIND,
    SPACE_PAGE_KIND,
    SPACE_STICKY_KIND,
    SPACE_TASK_KIND,
    SPACE_TASK_LIST_KIND,
    SPACE_TIMETABLE_KIND,
    OwnerBinding,
    check_owner_bound_id,
    is_owner_bound,
    owner_bound_id_refused,
)
from ...federation.pending_parent_buffer import (
    PARENT_ALBUM,
    PARENT_GALLERY_ITEM,
    PARENT_POLL,
    PARENT_POST,
)
from ...federation.space_authorship import payload_actor
from ...federation.space_scope import (
    log_cross_space_refusal,
    log_not_applied,
    resolve_space_id,
)
from ...infrastructure.event_bus import EventBus
from ...media.cleanup import unlink_space_item_media, unlink_unreferenced
from ...repositories.bazaar_repo import OfferStateError
from ...utils.datetime import parse_iso8601_optional
from ...utils.rrule import clean_rrule
from ...utils.timezones import coerce_tz
from ..calendar_service import (
    calendar_event_too_large,
    log_calendar_event_not_stored,
)
from ..gallery_service import ALBUMS_PER_SPACE, DESCRIPTION_MAX, NAME_MAX
from ..inbound_media_store import space_media_refs, verbatim_local_media_ref
from ..page_conflict_service import (
    CanonicalVersion,
    PageMode,
    Proposal,
    canonical_from_wire,
    log_page_not_stored,
    page_too_large,
    proposal_from_wire,
)
from ..space_media_names import SpaceMediaNamer

if TYPE_CHECKING:
    import pathlib

    from ...domain.federation import FederationEvent
    from ...federation.federation_service import FederationService
    from ...federation.pending_parent_buffer import PendingParentBuffer
    from ...federation.space_authorship import SpaceAuthorship
    from ...repositories.bazaar_repo import AbstractBazaarRepo
    from ...repositories.calendar_repo import AbstractSpaceCalendarRepo
    from ...repositories.gallery_repo import AbstractGalleryRepo
    from ...repositories.media_reference_repo import AbstractMediaReferenceRepo
    from ...repositories.page_repo import AbstractPageRepo
    from ...repositories.space_poll_repo import AbstractSpacePollRepo
    from ...repositories.space_post_repo import AbstractSpacePostRepo
    from ...repositories.space_zone_repo import AbstractSpaceZoneRepo
    from ...repositories.sticky_repo import AbstractStickyRepo
    from ...repositories.task_repo import AbstractSpaceTaskRepo
    from ...repositories.timetable_repo import AbstractSpaceTimetableRepo
    from ..legacy_album_deletes import LegacyAlbumDeletes
    from ..page_conflict_service import PageConflictService
    from ..space_media_gfs_fetcher import SpaceMediaGfsFetcher

log = logging.getLogger(__name__)


def _has_ended(end_time: str | None) -> bool:
    """``True`` when a listing's ``end_time`` is in the past."""
    end = parse_iso8601_optional(end_time)
    if end is None:
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    return end <= datetime.now(UTC)


def _payload_hash(p: dict) -> str:
    """The version hash a (possibly malformed) proposal stands for."""
    cover = p.get("cover_image_url")
    return version_hash(
        str(p.get("title") or ""),
        str(p.get("content") or ""),
        cover if isinstance(cover, str) else None,
    )


def _version_files(version: CanonicalVersion) -> list[str]:
    """The files a host version shows: its own and its open sides'."""
    urls = page_media_urls(version.cover_image_url, version.content)
    for side in version.conflict:
        urls.extend(page_media_urls(side.cover_image_url, side.content))
    return urls


def _page_from_payload(p: dict, page_id: str, space_id: str) -> Page:
    cover = p.get("cover_image_url")
    return Page(
        id=page_id,
        title=str(p.get("title") or ""),
        content=str(p.get("content") or ""),
        # Ids and stamps bounded where they are read (the size rule
        # measures them at their widest).
        created_by=bounded_id(p.get("created_by")),
        created_at=bounded_stamp(p.get("created_at") or p.get("occurred_at")),
        updated_at=bounded_stamp(p.get("updated_at") or p.get("occurred_at")),
        space_id=space_id,
        cover_image_url=cover if isinstance(cover, str) else None,
        last_editor_user_id=bounded_id(
            p.get("last_editor_user_id") or p.get("actor_user_id")
        )
        or None,
    )


class SpaceContentInboundHandlers:
    """Register space-content inbound handlers."""

    __slots__ = (
        "_authorship",
        "_bazaar_repo",
        "_bus",
        "_calendar_repo",
        "_federation",
        "_gallery_repo",
        "_gfs_media",
        "_legacy_album_deletes",
        "_media_dir",
        "_media_names",
        "_media_refs",
        "_page_conflicts",
        "_page_repo",
        "_pending_parents",
        "_poll_repo",
        "_post_repo",
        "_sticky_repo",
        "_task_repo",
        "_timetable_repo",
        "_zone_repo",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        authorship: SpaceAuthorship,
        post_repo: AbstractSpacePostRepo,
        page_repo: AbstractPageRepo,
        sticky_repo: AbstractStickyRepo,
        task_repo: AbstractSpaceTaskRepo,
        calendar_repo: AbstractSpaceCalendarRepo,
        poll_repo: AbstractSpacePollRepo | None = None,
        gallery_repo: AbstractGalleryRepo | None = None,
        zone_repo: AbstractSpaceZoneRepo | None = None,
        bazaar_repo: AbstractBazaarRepo | None = None,
        timetable_repo: AbstractSpaceTimetableRepo | None = None,
        media_dir: pathlib.Path | None = None,
        media_refs: AbstractMediaReferenceRepo | None = None,
        legacy_album_deletes: LegacyAlbumDeletes | None = None,
        page_conflicts: PageConflictService | None = None,
        pending_parents: PendingParentBuffer | None = None,
    ) -> None:
        self._bus = bus
        #: Holds a poll definition until its post lands, and a vote or a
        #: close until the poll does. ``None``: they are refused as before.
        self._pending_parents = pending_parents
        #: Replays a held event (set by :meth:`attach_to`).
        self._federation: FederationService | None = None
        #: v_48 — applies another household's version of an existing page
        #: (fast-forward / merge / conflict). ``None``: last write wins.
        self._page_conflicts = page_conflicts
        self._authorship = authorship
        self._post_repo = post_repo
        self._page_repo = page_repo
        self._sticky_repo = sticky_repo
        self._task_repo = task_repo
        self._calendar_repo = calendar_repo
        self._poll_repo = poll_repo
        self._gallery_repo = gallery_repo
        self._zone_repo = zone_repo
        self._bazaar_repo = bazaar_repo
        self._timetable_repo = timetable_repo
        #: Where a federated gallery delete removes the files it leaves
        #: unreferenced. Without both, files are kept for the orphan sweep.
        self._media_dir = media_dir
        self._media_refs = media_refs
        #: Overtaking album deletes no tombstone row can prove (a legacy id,
        #: an owner-less v_33 delete) — restart-scoped, bounded.
        self._legacy_album_deletes = legacy_album_deletes
        #: v_80 — keeps a calendar cover's / gallery item's ``media_refs``
        #: (its files in a GFS media cache) and fetches them.
        self._gfs_media: SpaceMediaGfsFetcher | None = None
        #: Received space files take this household's names (sender-bound).
        self._media_names = SpaceMediaNamer()

    def attach_gfs_media(self, fetcher: SpaceMediaGfsFetcher) -> None:
        """Wire the v_80 GFS media fetcher."""
        self._gfs_media = fetcher

    async def _localize_media(
        self,
        event: FederationEvent,
        space_id: str,
        item_id: str,
        urls: Sequence[str | None],
        *,
        held: Sequence[str | None] | None = None,
    ) -> SpaceMediaLocalization:
        """This household's names for an item's files, as delivered by the
        envelope's authenticated sender: its direct names
        (:class:`SpaceMediaNamer`; *held* — what the stored row shows
        already) under the v_80 names of copies kept in a GFS media cache
        (it reached a link-joined member without its bytes). Apply it
        before the item is saved; :meth:`_keep_media` once it is."""
        present = [u for u in urls if u]
        hashes = parse_file_hashes(event.payload)
        # A release of our own person's item: the files it shows are held
        # here under their upload names.
        released = await self._authorship.released_files(event, space_id, item_id)
        return await self._media_names.localize_held(
            space_id,
            event.from_instance,
            present,
            held=[*(held or ()), *released],
            # v_85 — vouched for by the sender's envelope signature.
            hashes=hashes,
            gfs=(
                None
                if self._gfs_media is None
                else functools.partial(
                    self._gfs_media.localize,
                    space_id,
                    event.payload.get(MEDIA_REFS_FIELD),
                    item_id=item_id,
                    origin=event.from_instance,
                    hashes=hashes,
                )
            ),
        )

    def attach_media_names(self, namer: SpaceMediaNamer) -> None:
        """Wire the shared namer (it knows this household's instance id)."""
        self._media_names = namer

    async def _keep_media(self, media: SpaceMediaLocalization) -> None:
        if self._gfs_media is not None:
            await self._gfs_media.keep(media)

    def attach_to(self, federation_service: FederationService) -> None:
        self._federation = federation_service
        registry = federation_service._event_registry

        # Tasks
        registry.register(FederationEventType.SPACE_TASK_CREATED, self._on_task_saved)
        registry.register(FederationEventType.SPACE_TASK_UPDATED, self._on_task_saved)
        registry.register(FederationEventType.SPACE_TASK_DELETED, self._on_task_deleted)
        # Task lists (v_40)
        registry.register(
            FederationEventType.SPACE_TASK_LIST_CREATED, self._on_task_list_created
        )
        registry.register(
            FederationEventType.SPACE_TASK_LIST_UPDATED, self._on_task_list_updated
        )
        registry.register(
            FederationEventType.SPACE_TASK_LIST_DELETED, self._on_task_list_deleted
        )

        # Pages
        if self._page_conflicts is not None:
            # A member's page proposal into a space archived here is
            # answered ``refused/archived`` (the archived gate drops it
            # before any handler runs).
            federation_service.add_archived_write_listener(self._on_archived_page_write)
        registry.register(FederationEventType.SPACE_PAGE_CREATED, self._on_page_saved)
        registry.register(FederationEventType.SPACE_PAGE_UPDATED, self._on_page_saved)
        registry.register(FederationEventType.SPACE_PAGE_DELETED, self._on_page_deleted)

        # Stickies
        registry.register(
            FederationEventType.SPACE_STICKY_CREATED, self._on_sticky_saved
        )
        registry.register(
            FederationEventType.SPACE_STICKY_UPDATED, self._on_sticky_saved
        )
        registry.register(
            FederationEventType.SPACE_STICKY_DELETED, self._on_sticky_deleted
        )

        # Calendar events
        registry.register(
            FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
            self._on_calendar_saved,
        )
        registry.register(
            FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
            self._on_calendar_saved,
        )
        registry.register(
            FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
            self._on_calendar_deleted,
        )
        # Per-(event, user, occurrence) RSVPs.
        registry.register(
            FederationEventType.SPACE_RSVP_UPDATED,
            self._on_rsvp_updated,
        )
        registry.register(
            FederationEventType.SPACE_RSVP_DELETED,
            self._on_rsvp_deleted,
        )

        # Polls — only registered when a poll_repo is attached (deployments
        # without polls skip it entirely, classical behaviour). The wrapper
        # post lands via ``SPACE_POST_CREATED``; ``SPACE_POLL_CREATED``
        # carries the poll itself (question, options with their ids).
        if self._poll_repo is not None:
            registry.register(
                FederationEventType.SPACE_POLL_CREATED,
                self._on_poll_created,
            )
            registry.register(
                FederationEventType.SPACE_POLL_VOTE_CAST,
                self._on_poll_vote,
            )
            registry.register(
                FederationEventType.SPACE_POLL_CLOSED,
                self._on_poll_closed,
            )
            # Schedule polls piggy-back on the poll repo — the
            # response / finalized rows live in the same SQLite module.
            registry.register(
                FederationEventType.SPACE_SCHEDULE_CREATED,
                self._on_schedule_created,
            )
            registry.register(
                FederationEventType.SPACE_SCHEDULE_RESPONSE_UPDATED,
                self._on_schedule_response_updated,
            )
            registry.register(
                FederationEventType.SPACE_SCHEDULE_FINALIZED,
                self._on_schedule_finalized,
            )

        # Gallery — only registered when a gallery_repo is wired. Albums
        # federate their own lifecycle (v_33): an item lands only in an
        # album this household already holds for the space, so an album
        # made after the members joined must reach them first.
        if self._gallery_repo is not None:
            registry.register(
                FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
                self._on_gallery_album_created,
            )
            registry.register(
                FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
                self._on_gallery_album_updated,
            )
            registry.register(
                FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
                self._on_gallery_album_deleted,
            )
            registry.register(
                FederationEventType.SPACE_GALLERY_ITEM_CREATED,
                self._on_gallery_item_saved,
            )
            registry.register(
                FederationEventType.SPACE_GALLERY_ITEM_UPDATED,
                self._on_gallery_item_updated,
            )
            registry.register(
                FederationEventType.SPACE_GALLERY_ITEM_DELETED,
                self._on_gallery_item_deleted,
            )

        # Per-space zones (§23.8.7). Only registered when a zone_repo
        # is wired — keeps the handler optional so older deployments
        # without the catalogue don't choke on inbound zone events.
        if self._zone_repo is not None:
            registry.register(
                FederationEventType.SPACE_ZONE_UPSERTED,
                self._on_zone_upserted,
            )
            registry.register(
                FederationEventType.SPACE_ZONE_DELETED,
                self._on_zone_deleted,
            )

        # Space timetables (v_39) — moderator-only, like zones.
        if self._timetable_repo is not None:
            registry.register(
                FederationEventType.SPACE_TIMETABLE_UPSERTED,
                self._on_timetable_upserted,
            )
            registry.register(
                FederationEventType.SPACE_TIMETABLE_DELETED,
                self._on_timetable_deleted,
            )

        # Bazaar listings. Only registered when a bazaar_repo is wired
        # so deployments without the bazaar feature don't choke on
        # inbound BAZAAR_LISTING_CREATED from a peer that does have it.
        # The wrapper post lands via SPACE_POST_CREATED first; this
        # handler fills in the BazaarListing row keyed on the same
        # ``post_id``.
        if self._bazaar_repo is not None:
            registry.register(
                FederationEventType.BAZAAR_LISTING_CREATED,
                self._on_bazaar_listing_created,
            )
            registry.register(
                FederationEventType.BAZAAR_LISTING_UPDATED,
                self._on_bazaar_listing_updated,
            )
            # F7: cross-household bids + offer acceptance.
            registry.register(
                FederationEventType.BAZAAR_BID_PLACED,
                self._on_bazaar_bid_placed,
            )
            registry.register(
                FederationEventType.BAZAAR_OFFER_ACCEPTED,
                self._on_bazaar_offer_accepted,
            )
            # v_73: offers on fixed-price / negotiable listings, between
            # the seller's and the offerer's household only.
            registry.register(
                FederationEventType.BAZAAR_OFFER_MADE,
                self._on_bazaar_offer_made,
            )
            registry.register(
                FederationEventType.BAZAAR_OFFER_UPDATED,
                self._on_bazaar_offer_updated,
            )

    # ─── Tasks ───────────────────────────────────────────────────────────

    async def _on_task_saved(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        task_id = content_row_id(event.event_type, p)
        # Collaborative, like the local rule (``SpaceTaskService`` lets any
        # space member update, archive or delete any task): an edit needs a
        # writer household, and the upsert keeps the row's own
        # ``created_by``, so the claim is only bound for a new task.
        held = await self._task_repo.get(task_id) if task_id else None
        if held is not None and held[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="task", row_id=task_id
            )
            return
        if (
            held is None
            and task_id
            and await self._task_repo.is_task_deleted(task_id, space_id=space_id)
        ):
            # A household that missed the delete re-announcing the task
            # (or a replay of its create): the tombstone wins.
            log_not_applied(event, what="task", row_id=task_id, reason="deleted here")
            return
        existing = held[1] if held is not None else None
        # The shared wire codec merges onto the held row: an absent key
        # keeps our value, and a v39 sender's lossy fields never wipe it.
        task = task_from_wire_dict(p, existing=existing)
        if task is None:
            log.warning(
                "%s from %s: task without an id, list id or visible title — dropping",
                event.event_type,
                event.from_instance,
            )
            return
        if existing is None and self._bound_id_refused(
            event, SPACE_TASK_KIND, task.id, space_id, task.created_by
        ):
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="task",
            row_id=task.id,
            claimed_author=task.created_by if existing is None else "",
            feature="tasks",
            action=(
                ContentAction.CREATE
                if existing is None
                # A move within its column (only the position changed) is
                # LAYOUT, as on the local path — never held for review.
                else ContentAction.LAYOUT
                if replace(
                    task, position=existing.position, updated_at=existing.updated_at
                )
                == existing
                else ContentAction.EDIT
            ),
            # The held row's creator for an edit — never the payload's. As
            # locally, a task's assignee owns its status (and position): a
            # change of only those, named by an assignee of the HELD row, is
            # judged as their own row's edit.
            row_owner=(
                task.created_by
                if existing is None
                else _assignee_owner(existing, task, payload_actor(event))
            ),
        ):
            return
        if not await self._task_repo.save(task, space_id=space_id):
            if existing is None:
                # Most often a task that overtook its list's create. The
                # list's own event or the ``task_lists`` sync heals it — a
                # task never creates its list.
                log.warning(
                    "%s from %s: task %s names list %s, which is not held in "
                    "space %s — refusing the write",
                    event.event_type,
                    event.from_instance,
                    task.id,
                    task.list_id,
                    space_id,
                )
            else:
                log_cross_space_refusal(
                    event, space_id=space_id, what="task", row_id=task.id
                )
            return
        # Live refresh for local members, with the row as STORED (the
        # upsert keeps columns a payload can't change, like ``created_by``);
        # ``origin_instance_id`` stops the outbound bridge from echoing the
        # peer's own edit back.
        stored = await self._task_repo.get(task.id)
        if stored is not None:
            task = stored[1]
        if existing is None:
            await self._bus.publish(
                TaskCreated(
                    task=task,
                    space_id=space_id,
                    origin_instance_id=event.from_instance,
                )
            )
        else:
            await self._bus.publish(
                TaskUpdated(
                    task=task,
                    space_id=space_id,
                    origin_instance_id=event.from_instance,
                )
            )

    async def _on_task_deleted(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        task_id = content_row_id(event.event_type, event.payload)
        if not task_id:
            return
        existing = await self._task_repo.get(task_id)
        if existing is None:
            log_not_applied(
                event, what="task", row_id=task_id, reason="no such task here"
            )
            return
        if existing[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="task", row_id=task_id
            )
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="task",
            row_id=task_id,
            feature="tasks",
            action=ContentAction.DELETE,
            row_owner=existing[1].created_by,
        ):
            return
        # Tombstoned, not removed (migration 0071): sync / resume tell a
        # household that missed it, and a stale copy cannot come back.
        if not await self._task_repo.delete(
            task_id, space_id=space_id, deleted_by=_deleter(event)
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="task", row_id=task_id
            )
            return
        await self._bus.publish(
            TaskDeleted(
                task_id=task_id,
                list_id=existing[1].list_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Task lists (v_40) ───────────────────────────────────────────────
    #
    # Collaborative like the local rule (any writable member may create,
    # rename or delete a space list): a write needs a writer household; a
    # new list's id is owner-bound to its ``created_by``.

    async def _on_task_list_created(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        lst = task_list_from_wire_dict(event.payload)
        if lst is None:
            log.warning(
                "%s from %s: task list without an id or visible name — dropping",
                event.event_type,
                event.from_instance,
            )
            return
        held = await self._task_repo.get_list(lst.id)
        if held is not None and held[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="task list", row_id=lst.id
            )
            return
        if held is None and await self._task_repo.is_list_deleted(
            lst.id, space_id=space_id
        ):
            # A household that missed the delete re-announcing the list
            # (or a replay of its create): the tombstone wins.
            log_not_applied(
                event, what="task list", row_id=lst.id, reason="deleted here"
            )
            return
        if held is None and not lst.created_by:
            log.warning(
                "%s from %s: new task list %s names no created_by — dropping",
                event.event_type,
                event.from_instance,
                lst.id,
            )
            return
        if held is None and self._bound_id_refused(
            event, SPACE_TASK_LIST_KIND, lst.id, space_id, lst.created_by
        ):
            return
        if held is None and not is_owner_bound(lst.id):
            # Every v_40 sender mints owner-bound list ids, and this event
            # is new in v_40 — a legacy (uuid4) id here can only be a squat
            # on a pre-v_40 list another space holds. Such lists reach us
            # through their host's sync stream instead.
            log.warning(
                "%s from %s: task list %s for space %s has a legacy (unbound) "
                "id — refusing; pre-v40 lists arrive through the host's sync",
                event.event_type,
                event.from_instance,
                lst.id,
                space_id,
            )
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="task list",
            row_id=lst.id,
            claimed_author=lst.created_by if held is None else "",
            feature="tasks",
            action=ContentAction.CREATE if held is None else ContentAction.EDIT,
            row_owner=lst.created_by if held is None else held[1].created_by,
        ):
            return
        if not await self._task_repo.save_list(lst, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="task list", row_id=lst.id
            )
            return
        lst = await self._stored_list(lst)
        if held is None:
            await self._bus.publish(
                TaskListCreated(
                    list_id=lst.id,
                    name=lst.name,
                    space_id=space_id,
                    created_by=lst.created_by,
                    origin_instance_id=event.from_instance,
                )
            )
        else:
            await self._bus.publish(
                TaskListUpdated(
                    list_id=lst.id,
                    name=lst.name,
                    space_id=space_id,
                    origin_instance_id=event.from_instance,
                )
            )

    async def _on_task_list_updated(self, event: FederationEvent) -> None:
        """A rename. Only a list already held here is renamed — an unseen
        list arrives through its create or the ``task_lists`` sync."""
        space_id = resolve_space_id(event)
        if not space_id:
            return
        lst = task_list_from_wire_dict(event.payload)
        if lst is None:
            log.warning(
                "%s from %s: task list without an id or visible name — dropping",
                event.event_type,
                event.from_instance,
            )
            return
        held = await self._task_repo.get_list(lst.id)
        if held is None:
            log_not_applied(
                event, what="task list", row_id=lst.id, reason="no such list here"
            )
            return
        if held[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="task list", row_id=lst.id
            )
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="task list",
            row_id=lst.id,
            feature="tasks",
            action=ContentAction.EDIT,
            row_owner=held[1].created_by,
        ):
            return
        renamed = TaskList(id=lst.id, name=lst.name, created_by=held[1].created_by)
        if not await self._task_repo.save_list(renamed, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="task list", row_id=lst.id
            )
            return
        renamed = await self._stored_list(renamed)
        await self._bus.publish(
            TaskListUpdated(
                list_id=renamed.id,
                name=renamed.name,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _stored_list(self, fallback: TaskList) -> TaskList:
        """The list as the repo now holds it (for the live event)."""
        stored = await self._task_repo.get_list(fallback.id)
        return stored[1] if stored is not None else fallback

    async def _on_task_list_deleted(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        list_id = content_row_id(event.event_type, p)
        if not list_id:
            return
        held = await self._task_repo.get_list(list_id)
        if held is None:
            log_not_applied(
                event, what="task list", row_id=list_id, reason="no such list here"
            )
            return
        if held[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="task list", row_id=list_id
            )
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="task list",
            row_id=list_id,
            feature="tasks",
            action=ContentAction.DELETE,
            row_owner=held[1].created_by,
        ):
            return
        # Tombstoned, not removed (sync / resume tell a household that
        # missed it); the list-tombstone trigger (0071) tombstones its tasks.
        if not await self._task_repo.delete_list(
            list_id, space_id=space_id, deleted_by=_deleter(event)
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="task list", row_id=list_id
            )
            return
        await self._bus.publish(
            TaskListDeleted(
                list_id=list_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Pages ───────────────────────────────────────────────────────────

    async def _on_page_saved(self, event: FederationEvent) -> None:
        """A space page from another household (v_48: host-sequenced).

        * **Under a pre-v_48 host** (or none wired): mirrored as sent, last
          write wins.
        * **On the host**: every member's ``SPACE_PAGE_CREATED`` /
          ``_UPDATED`` is a *proposal* — after the gates (a refusal is
          answered ``refused``/``access``) it goes to
          :meth:`PageConflictService.sequence`.
        * **On a member household**: only the host's versions are taken,
          ordered by ``seq`` (:meth:`PageConflictService.mirror`); another
          member's version of a page held here is ignored, and an unknown
          page another member creates is stored as before, unsequenced.

        Page timestamps are ISO strings (matches the domain type —
        `Page.created_at`/`updated_at` are `str`).
        """
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        page_id = content_row_id(event.event_type, p)
        title = str(p.get("title") or "")
        if (
            not page_id
            or len(page_id) > ITEM_ID_MAX_CHARS
            or (not title and "sequenced" not in p)
        ):
            log.debug("SPACE_PAGE_* missing or oversize required field")
            return
        existing = await self._page_repo.get(page_id)
        if existing is not None and existing.space_id != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="page", row_id=page_id
            )
            return
        engine = self._page_conflicts
        mode, host = (
            await engine.mode(space_id) if engine is not None else (PageMode.LEGACY, "")
        )
        if mode is PageMode.HOST:
            await self._on_page_proposal(event, space_id, page_id, existing)
            return
        tombstoned = existing is None and await self._page_repo.is_page_deleted(
            page_id, space_id=space_id
        )
        if tombstoned and not (host and event.from_instance == host and "seq" in p):
            # Deleted here (migration 0073): a household that missed the
            # delete, or its replay, never brings the page back. Only the
            # host's version may — and only over a tombstone the host never
            # confirmed (:meth:`PageConflictService.mirror`).
            log_not_applied(event, what="page", row_id=page_id, reason="deleted here")
            return
        if (
            mode is PageMode.LEGACY
            and host
            and event.from_instance == host
            and "seq" in p
            and canonical_from_wire(p) is not None
        ):
            # The host sequences (it sent ``seq``) even if we have not seen
            # its v_48 capabilities yet: mirror it as the host's version,
            # never last write wins on our possibly stale view.
            await self._on_host_page_version(
                event, space_id, page_id, existing, tombstoned=tombstoned
            )
            return
        if mode is PageMode.MEMBER and event.from_instance == host:
            await self._on_host_page_version(
                event, space_id, page_id, existing, tombstoned=tombstoned
            )
            return
        if tombstoned:
            return
        if mode is PageMode.MEMBER and existing is not None:
            log.debug(
                "%s from %s: page %s in space %s — only its host sequences a "
                "held page; ignored",
                event.event_type,
                event.from_instance,
                page_id,
                space_id,
            )
            return
        if "sequenced" in p or not title:
            return
        page = _page_from_payload(p, page_id, space_id)
        if mode is PageMode.MEMBER and (
            event.event_type is not FederationEventType.SPACE_PAGE_CREATED
        ):
            return  # an update of a page we never held, not from the host
        if not await self._page_write_gates(event, space_id, page_id, page, existing):
            return
        if page_too_large(
            page, (), was=(existing, ()) if existing is not None else None
        ):
            # The one receiver rule: over the limit and larger than our copy.
            log_page_not_stored(event.event_type, page, (), event.from_instance)
            return
        if existing is not None and engine is not None:
            # A pre-v_48 host: last write wins, the old body kept in history.
            await engine.legacy_apply(existing, page, space_id=space_id)
            return
        if not await self._page_repo.save(page, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="page", row_id=page_id
            )

    async def _page_write_gates(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        page: Page,
        existing: Page | None,
    ) -> bool:
        """Collaborative (any member edits a space page locally): an edit
        needs a writer household; a NEW page is attributed to whoever the
        payload names, so that name must be the sender's (or the host's
        relay), and its id must be bound to that creator."""
        if existing is None and self._bound_id_refused(
            event, SPACE_PAGE_KIND, page_id, space_id, page.created_by
        ):
            return False
        return await self._collaborative_write_allowed(
            event,
            space_id,
            what="page",
            row_id=page_id,
            claimed_author=page.created_by if existing is None else "",
            feature="pages",
            action=ContentAction.CREATE if existing is None else ContentAction.EDIT,
            row_owner=page.created_by if existing is None else existing.created_by,
        )

    async def _on_archived_page_write(self, event: FederationEvent, space) -> None:
        """The archived gate refused a write. Only a household holding a
        live writer seat in the space hears back about a page proposal —
        anyone else gets silence, so the refusal is no oracle — and the
        answer carries no page state."""
        if self._page_conflicts is None or space is None:
            return
        if event.event_type not in (
            FederationEventType.SPACE_PAGE_CREATED,
            FederationEventType.SPACE_PAGE_UPDATED,
        ):
            return
        if not await self._authorship.writes_here(event, str(space.id)):
            return
        await self._page_conflicts.on_archived_write(event, space)

    async def _on_page_proposal(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        existing: Page | None,
    ) -> None:
        """The host: a member household proposes a version of a page.

        A replay is not a proposal: a resume replay (``replay: true``), a
        payload carrying ``seq`` (a version shape) or, for a page held here,
        a ``SPACE_PAGE_CREATED`` without ``base_seq`` never changes — or
        creates — a page here. A live update without
        ``base_seq`` is a pre-v_48 (or not-yet-upgraded) sender's — based on
        the current version. The named actor must be seated on the sender
        at EVERY access level (no other household's user is ever a page's
        editor or a side's author); then the space's level must admit them.
        """
        engine = self._page_conflicts
        assert engine is not None
        p = event.payload
        if "sequenced" in p:
            log.debug("a host takes no host versions (page %s) — ignored", page_id)
            return
        if p.get("replay") is True or (
            existing is not None
            and (
                "seq" in p
                or (
                    event.event_type is FederationEventType.SPACE_PAGE_CREATED
                    and "base_seq" not in p
                )
            )
        ):
            log.debug(
                "%s from %s: page %s — a replay, not a proposal; ignored",
                event.event_type,
                event.from_instance,
                page_id,
            )
            return
        proposal = proposal_from_wire(p)
        if (
            proposal is None
            or not proposal.title
            or len(proposal.title) > MAX_PAGE_TITLE_LENGTH
        ):
            log.warning(
                "%s from %s: page %s in space %s — malformed proposal; refused",
                event.event_type,
                event.from_instance,
                page_id,
                space_id,
            )
            await engine.refuse(
                space_id=space_id,
                page_id=page_id,
                proposal_hash=_payload_hash(p),
                proposer_instance=event.from_instance,
                reason="bad_base",
            )
            return
        if existing is None and (
            (proposal.base_seq or 0) > 0
            or await self._page_repo.is_page_deleted(page_id, space_id=space_id)
        ):
            # Gone: never held, or deleted here (a tombstone is never
            # brought back, whatever ``base_seq`` it claims). The member
            # keeps its words and the SPA offers "Save as new page".
            await engine.refuse(
                space_id=space_id,
                page_id=page_id,
                proposal_hash=proposal.hash,
                proposer_instance=event.from_instance,
                reason="gone",
            )
            return
        if existing is None and (
            not proposal.created_by
            or self._bound_id_refused(
                event, SPACE_PAGE_KIND, page_id, space_id, proposal.created_by
            )
        ):
            return
        actor = proposal.actor_user_id
        # A demoted (read-only) author still edits their own page, as locally.
        bound = await self._authorship.acts_for(
            event,
            space_id,
            actor,
            any_role=existing is not None and actor == existing.created_by,
        )
        if bound and existing is None and proposal.created_by != actor:
            bound = False  # a create is its creator's own write
        if not bound:
            held = await self._authorship.hold_or_refuse(
                event, space_id=space_id, what="page", row_id=page_id, user_id=actor
            )
            if not held:
                await engine.refuse(
                    space_id=space_id,
                    page_id=page_id,
                    proposal_hash=proposal.hash,
                    proposer_instance=event.from_instance,
                    reason="access",
                )
            return
        if not await self._authorship.access_admits(
            event,
            space_id,
            "pages",
            ContentAction.CREATE if existing is None else ContentAction.EDIT,
            actor=actor,
            row_owner=proposal.created_by if existing is None else existing.created_by,
        ):
            await engine.refuse(
                space_id=space_id,
                page_id=page_id,
                proposal_hash=proposal.hash,
                proposer_instance=event.from_instance,
                reason="access",
            )
            return
        if page_file_count(proposal.cover_image_url, proposal.content) > MAX_PAGE_FILES:
            # Every household ships and describes a whole version: a version
            # over the page cap is refused (a v_82 editor never sends one).
            log.warning(
                "%s from %s: page %s in space %s shows more than %d files; refused",
                event.event_type,
                event.from_instance,
                page_id,
                space_id,
                MAX_PAGE_FILES,
            )
            await engine.refuse(
                space_id=space_id,
                page_id=page_id,
                proposal_hash=proposal.hash,
                proposer_instance=event.from_instance,
                reason="access",
            )
            return
        await engine.sequence(
            space_id=space_id,
            page_id=page_id,
            proposal=await self._localized_proposal(
                event, space_id, page_id, proposal, existing
            ),
            proposer_instance=event.from_instance,
        )

    async def _localized_proposal(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        proposal: Proposal,
        existing: Page | None,
    ) -> Proposal:
        """The host: *proposal* with each file it adds renamed to the name
        it takes here as the proposer delivers it (:class:`SpaceMediaNamer`
        — the proposer ships the bytes, and nobody else can fill that
        name), the page's own files kept as they are (v_82). A file is the
        page's own when its current version, an open side or a version in
        its history shows it — a resolution or a revert repeats those. The
        answer names the proposal as SENT (``answers``), so the proposer
        settles its draft. A file another receiving path owns (a DM
        attachment, GFS moment media, a GFS reader copy) is dropped."""
        sent = proposal
        proposal = replace_item_media(
            "pages", proposal, lambda ref: ref if space_media_ref(ref) else None
        )
        urls = page_media_urls(proposal.cover_image_url, proposal.content)
        if not urls:
            return (
                proposal if proposal == sent else replace(proposal, answers=sent.hash)
            )
        held: list[str] = []
        if existing is not None:
            held.extend(page_media_urls(existing.cover_image_url, existing.content))
            engine = self._page_conflicts
            assert engine is not None
            for side in await engine.sides(space_id, page_id):
                held.extend(page_media_urls(side.cover_image_url, side.content))
            for version in await self._page_repo.list_versions(
                page_id, space_id=space_id
            ):
                held.extend(page_media_urls(version.cover_image_url, version.content))
        names = await self._media_names.localize_held(
            space_id, event.from_instance, urls, held=held
        )
        proposal = names.item("pages", proposal)
        await self._fetch_proposed_files(
            event, space_id, page_id, sent, dict(names.names)
        )
        return proposal if proposal == sent else replace(proposal, answers=sent.hash)

    async def _fetch_proposed_files(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        sent: Proposal,
        added: dict[str, str],
    ) -> None:
        """The host, v_82: a proposer reached only through a GFS relay (a
        member seated from an invite link) can't push its new files; its
        proposal describes them (``media_refs``) inside the envelope its
        household signed — the §24.11 pipeline verified that signature and
        made ``event.from_instance`` the proposer before this runs (the GFS
        relays the envelope unchanged). Each file the proposal ADDS is
        fetched from its GFS media cache under the proposer's own ``sd-``
        name — the one the renamed page shows — and ships on to the other
        members like any proposer's file; the blob's AAD names the page and
        the proposer. At most :data:`MAX_PAGE_FILES` entries."""
        refs = event.payload.get(MEDIA_REFS_FIELD)
        if not added or self._gfs_media is None or refs is None:
            return
        await self._keep_media(
            self._gfs_media.localize_proposal(
                space_id, refs, added, item_id=page_id, origin=event.from_instance
            )
        )

    async def _on_host_page_version(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        existing: Page | None,
        *,
        tombstoned: bool = False,
    ) -> None:
        """A member household: the host's canonical version (or its answer
        to our proposal), mirrored by ``seq``. ``tombstoned``: we hold the
        page as a tombstone — the engine revives it only if the host never
        confirmed the delete and still holds the page at or above its
        ``seq``; the row (and its creator) is ours, so it is judged as a
        held page."""
        engine = self._page_conflicts
        assert engine is not None
        p = event.payload
        version = canonical_from_wire(p)
        if version is None:
            if "seq" in p or "sequenced" in p:
                log.warning(
                    "%s from host %s: page %s in space %s — malformed version; ignored",
                    event.event_type,
                    event.from_instance,
                    page_id,
                    space_id,
                )
            return
        held = existing is not None or tombstoned
        if not held and (
            event.event_type is not FederationEventType.SPACE_PAGE_CREATED
            or not version.has_state
        ):
            return  # an update of a page we never held
        refusal = (
            version.sequenced is not None and version.sequenced.outcome == "refused"
        )
        if version.has_state and not refusal:
            # The host already ran the access gate on the edit it sequenced
            # (its ``actor_user_id`` may be any household's member, never
            # seated on the host): only the authorship of a new page — an
            # id bound to its creator, whom the host relays — is checked.
            page = _page_from_payload(p, page_id, space_id)
            if not held and self._bound_id_refused(
                event, SPACE_PAGE_KIND, page_id, space_id, page.created_by
            ):
                return
            if not await self._authorship_allows(
                event,
                space_id,
                what="page",
                row_id=page_id,
                claimed_author=page.created_by if not held else "",
            ):
                return
            # A moderation release is still checked against the item this
            # household holds (v_43 defence in depth).
            if MODERATION_BLOCK_KEY in p and not await self._authorship.access_admits(
                event,
                space_id,
                "pages",
                ContentAction.CREATE if not held else ContentAction.EDIT,
                actor=payload_actor(event),
                row_owner=existing.created_by if existing else page.created_by,
            ):
                return
        # The size rule is the engine's (``mirror``): one rule for every
        # host version — live, a refusal answer, the §25.6 stream.
        await engine.mirror(space_id=space_id, page_id=page_id, version=version)
        if version.has_state and not refusal:
            await self._keep_page_media(event, space_id, page_id, version)

    async def _keep_page_media(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        version: CanonicalVersion,
    ) -> None:
        """v_82 — a link-joined household: the host's version describes the
        files it shows (``media_refs``); they are kept under the names the
        page shows (never rewritten: the page is the host's byte for byte).
        Only the host's version reaches here (the caller checked)."""
        if self._gfs_media is None or MEDIA_REFS_FIELD not in event.payload:
            return
        await self._keep_media(
            self._gfs_media.localize_as_shown(
                space_id,
                event.payload.get(MEDIA_REFS_FIELD),
                _version_files(version),
                item_id=page_id,
                origin=event.from_instance,
            )
        )

    async def _on_page_deleted(self, event: FederationEvent) -> None:
        """A space page delete (migration 0073: tombstoned, not removed).

        Deletes are not sequenced, so households may judge one differently;
        as for every page decision, only the **host's** view is final:

        * from the host of a v_48 space the delete is taken as final (the
          host already judged it — its ``actor_user_id`` may be seated on
          any household), confirming a tombstone we made ourselves;
        * from another household it is gated as before and tombstoned
          *unconfirmed*: a later host version at or above its ``seq``
          brings the page back (:meth:`PageConflictService.mirror`);
        * on the host, an accepted member delete is final and the host
          re-broadcasts it, so every member converges on the host's view.
        """
        space_id = resolve_space_id(event)
        if not space_id:
            return
        page_id = content_row_id(event.event_type, event.payload)
        if not page_id:
            return
        engine = self._page_conflicts
        mode, host = (
            await engine.mode(space_id) if engine is not None else (PageMode.LEGACY, "")
        )
        from_host = bool(host) and event.from_instance == host
        existing = await self._page_repo.get(page_id)
        if existing is None:
            await self._page_delete_of_unseen(event, space_id, page_id, from_host)
            return
        if existing.space_id != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="page", row_id=page_id
            )
            return
        if not (mode is PageMode.MEMBER and from_host) and (
            not await self._collaborative_write_allowed(
                event,
                space_id,
                what="page",
                row_id=page_id,
                feature="pages",
                action=ContentAction.DELETE,
                row_owner=existing.created_by,
            )
        ):
            return
        deleter = _deleter(event)
        deleted = (
            await engine.delete_page(
                space_id,
                page_id,
                deleted_by=deleter,
                from_instance=event.from_instance,
            )
            if engine is not None
            else await self._page_repo.delete(
                page_id, space_id=space_id, deleted_by=deleter, confirmed=False
            )
        )
        if not deleted:
            log_cross_space_refusal(
                event, space_id=space_id, what="page", row_id=page_id
            )
            return
        if mode is PageMode.HOST:
            # The host decided: tell every member household, so the ones
            # that missed (or refused) the member's own broadcast converge.
            await self._bus.publish(
                PageDeleted(page_id=page_id, space_id=space_id, actor_user_id=deleter)
            )

    async def _page_delete_of_unseen(
        self,
        event: FederationEvent,
        space_id: str,
        page_id: str,
        from_host: bool,
    ) -> None:
        """A delete of a page not held live here. From the space's **host**
        (live, its re-broadcast, or its resume replay) it confirms our own
        unconfirmed tombstone; a page we never held gets a stub tombstone,
        so a stale copy another household streams or replays later cannot
        create it — but only for an id owner-bound to its ``created_by`` in
        THIS space (page ids are global)."""
        if await self._page_repo.is_page_deleted(page_id, space_id=space_id):
            if from_host:
                await self._page_repo.confirm_delete(page_id, space_id=space_id)
            else:
                log_not_applied(
                    event, what="page", row_id=page_id, reason="deleted here already"
                )
            return
        created_by = str(event.payload.get("created_by") or "")
        if (
            not from_host
            or check_owner_bound_id(
                SPACE_PAGE_KIND, page_id, space_id=space_id, owner_user_id=created_by
            )
            is not OwnerBinding.VALID
        ):
            log_not_applied(
                event, what="page", row_id=page_id, reason="no such page here"
            )
            return
        await self._page_repo.tombstone(
            page_id,
            space_id=space_id,
            created_by=created_by,
            deleted_by=_deleter(event),
        )

    # ─── Stickies ────────────────────────────────────────────────────────

    async def _on_sticky_saved(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        sticky_id = content_row_id(event.event_type, p)
        author = str(p.get("author") or p.get("created_by") or "")
        # Display fields go through the shared sticky rules: a peer's
        # ``color`` is rendered as CSS, so a non-hex value (``url(...)``
        # tracking beacon, ``red; ...``) is replaced, never stored.
        fields = coerce_peer_sticky(
            content=p.get("content") or p.get("text"),
            color=p.get("color") or p.get("colour"),
            position_x=p.get("position_x"),
            position_y=p.get("position_y"),
        )
        if not sticky_id or not fields.content:
            log.debug("SPACE_STICKY_* missing required field")
            return
        if fields.truncated:
            log.warning(
                "%s from %s: sticky %s in space %s — content over %d "
                "characters, truncated",
                event.event_type,
                event.from_instance,
                sticky_id,
                space_id,
                MAX_STICKY_CONTENT_LENGTH,
            )
        if await self._sticky_repo.is_deleted(sticky_id, space_id=space_id):
            # Migration 0085: a deleted sticky's id never comes back.
            log_not_applied(
                event, what="sticky", row_id=sticky_id, reason="deleted here already"
            )
            return
        existing = await self._sticky_repo.get(sticky_id)
        if existing is not None and existing.space_id != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="sticky", row_id=sticky_id
            )
            return
        if existing is not None:
            # Collaborative edit — ``SPACE_STICKY_UPDATED`` carries no
            # author, and the upsert keeps the row's own anyway.
            author = existing.author
        elif not author:
            log.debug("SPACE_STICKY_CREATED missing author")
            return
        elif self._bound_id_refused(
            event, SPACE_STICKY_KIND, sticky_id, space_id, author
        ):
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="sticky",
            row_id=sticky_id,
            claimed_author=author if existing is None else "",
            feature="stickies",
            action=(
                ContentAction.CREATE
                if existing is None
                # Same words and colour: a drag across the board (LAYOUT).
                else ContentAction.LAYOUT
                if fields.content == existing.content and fields.color == existing.color
                else ContentAction.EDIT
            ),
            row_owner=author,
        ):
            return
        now_iso = str(
            p.get("updated_at") or p.get("created_at") or p.get("occurred_at") or "",
        )
        sticky = Sticky(
            id=sticky_id,
            author=author,
            content=fields.content,
            color=fields.color,
            position_x=fields.position_x,
            position_y=fields.position_y,
            created_at=str(p.get("created_at") or p.get("occurred_at") or ""),
            updated_at=now_iso,
            space_id=space_id,
        )
        if not await self._sticky_repo.save(sticky, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="sticky", row_id=sticky_id
            )

    async def _on_sticky_deleted(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        sticky_id = content_row_id(event.event_type, event.payload)
        if not sticky_id:
            return
        existing = await self._sticky_repo.get(sticky_id)
        if existing is None:
            log_not_applied(
                event, what="sticky", row_id=sticky_id, reason="no such sticky here"
            )
            return
        if existing.space_id != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="sticky", row_id=sticky_id
            )
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="sticky",
            row_id=sticky_id,
            feature="stickies",
            action=ContentAction.DELETE,
            row_owner=existing.author,
        ):
            return
        if not await self._sticky_repo.delete(
            sticky_id, space_id=space_id, deleted_by=payload_actor(event) or ""
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="sticky", row_id=sticky_id
            )

    # ─── Calendar events ─────────────────────────────────────────────────

    async def _on_calendar_saved(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        event_id = content_row_id(event.event_type, p)
        calendar_id = str(p.get("calendar_id") or "")
        summary = str(p.get("summary") or p.get("title") or "")
        created_by = str(p.get("created_by") or "")
        start = parse_iso8601_optional(p.get("start"))
        end = parse_iso8601_optional(p.get("end"))
        if (
            not event_id
            or not calendar_id
            or not summary
            or not created_by
            or start is None
            or end is None
        ):
            log.debug("SPACE_CALENDAR_EVENT_* missing required field")
            return
        # Rendered as ``<img src>`` for every member: only a local media
        # reference — a third-party URL would leak their IPs.
        cover = verbatim_local_media_ref(p.get("cover_url"))
        if cover is not None and space_media_ref(cover) is None:
            cover = None  # a reserved (DM / moment) name is never a cover
        try:
            # Where a household receives: an event saved before the checks
            # a person's save gets stays deliverable (bad ids dropped, the
            # list cut at its cap, an unknown rule kept); a rule over its
            # length cap is refused.
            attendees = clean_attendees(p.get("attendees"), strict=False)
            rrule = clean_rrule(p.get("rrule"), strict=False)
        except ValueError as exc:
            log.warning(
                "%s from %s: calendar event %s in space %s — %s; not stored",
                event.event_type,
                event.from_instance,
                event_id,
                space_id,
                exc,
            )
            return
        ev = CalendarEvent(
            id=event_id,
            # A space event's calendar IS its space (what the repo stores
            # and reads back), never the sender's ``calendar_id``: realtime
            # routes the calendar frame by it and fans an id that is no
            # space out to the whole household — a writer naming ``"x"``
            # would push the event to this household's non-members.
            calendar_id=space_id,
            summary=summary,
            start=start,
            end=end,
            created_by=created_by,
            description=p.get("description"),
            all_day=bool(p.get("all_day", False)),
            attendees=attendees,
            mirrored_from=p.get("mirrored_from"),
            rrule=rrule,
            # The per-occurrence cap members enforce on RSVPs; anything but
            # a non-negative integer (or an older sender's absent field) is
            # no cap.
            capacity=coerce_capacity(p.get("capacity")),
            cover_url=cover,
            location=clean_location(p.get("location")),
            # IANA wall-clock anchor. Old peers omit; default ``"UTC"``.
            # Peer-supplied, so validated here: an unknown zone name
            # makes ``Intl`` throw in the SPA and one bad row breaks
            # the whole space calendar tab. Fail closed on the value,
            # not the event — the row still lands, anchored to UTC.
            tz=coerce_tz(
                p.get("tz"),
                context=(f"{event.event_type} from instance {event.from_instance}"),
            ),
            # §23.15 opt-in feed mirror. Absent on an older sender →
            # default True so the bridge keeps the historic always-mirror
            # behaviour for events from un-upgraded peers.
            announce_in_feed=bool(p.get("announce_in_feed", True)),
        )
        if await self._calendar_repo.is_event_deleted(event_id, space_id=space_id):
            # Migration 0085: a deleted event's id never comes back.
            log_not_applied(
                event,
                what="calendar event",
                row_id=event_id,
                reason="deleted here already",
            )
            return
        existing = await self._calendar_repo.get_event(event_id)
        is_new = existing is None
        if "capacity" not in p and existing is not None and existing[0] == space_id:
            # An older sender (or a moderation release) carries no cap: keep
            # the one held rather than clearing it.
            ev = replace(ev, capacity=existing[1].capacity)
        if existing is not None and existing[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="calendar event", row_id=event_id
            )
            return
        if is_new and self._bound_id_refused(
            event, SPACE_CALENDAR_EVENT_KIND, event_id, space_id, created_by
        ):
            return
        # Collaborative (any member edits a space event locally); the
        # upsert keeps the row's own ``created_by``, so the claim is only
        # bound for a new event.
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="calendar event",
            row_id=event_id,
            claimed_author=created_by if is_new else "",
            feature="calendar",
            action=ContentAction.CREATE if is_new else ContentAction.EDIT,
            row_owner=created_by if existing is None else existing[1].created_by,
        ):
            return
        # The one receiver rule: an event over the limit every household
        # holds (measured whole) AND larger than our copy is not stored. An
        # honest sender never passes it (its own save answers 413); one
        # stored before the limit keeps arriving as long as it does not grow.
        if calendar_event_too_large(
            ev, was=existing[1] if existing is not None else None
        ):
            log_calendar_event_not_stored(event.event_type, ev, event.from_instance)
            return
        media = await self._localize_media(
            event,
            space_id,
            ev.id,
            item_media_urls("calendar", ev),
            held=(
                item_media_urls("calendar", existing[1])
                if existing is not None
                else None
            ),
        )
        ev = media.item("calendar", ev)
        if not await self._calendar_repo.save_event(ev, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="calendar event", row_id=event_id
            )
            return
        await self._keep_media(media)
        # Publish on the local bus so the calendar→feed bridge (Phase B)
        # can mirror the event into space_posts on inbound federation
        # arrivals too. The bridge guards against duplicates by linked_event_id.
        if is_new:
            await self._bus.publish(CalendarEventCreated(event=ev))
        elif existing is not None:
            # An edit made in another household: tell this household's
            # people who are coming when it moved (the notification
            # service's RSVP cohort), refresh their personal-calendar mirrors,
            # the feed card and open calendars — the same subscribers a local
            # edit reaches. ``existing`` is held in this space (checked above).
            await self._bus.publish(
                CalendarEventUpdated(
                    event=ev,
                    material_changes=material_changes(existing[1], ev),
                    actor_user_id=payload_actor(event),
                )
            )
        # Drain any RSVPs that arrived ahead of this event.
        try:
            await self._calendar_repo.flush_pending_rsvps(event_id, space_id=space_id)
        except AttributeError:
            # In-memory test fakes may not implement the buffer.
            pass

    async def _on_calendar_deleted(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        event_id = content_row_id(event.event_type, event.payload)
        if not event_id:
            return
        existing = await self._calendar_repo.get_event(event_id)
        if existing is None:
            log_not_applied(
                event,
                what="calendar event",
                row_id=event_id,
                reason="no such event here",
            )
            return
        if existing[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="calendar event", row_id=event_id
            )
            return
        if not await self._collaborative_write_allowed(
            event,
            space_id,
            what="calendar event",
            row_id=event_id,
            feature="calendar",
            action=ContentAction.DELETE,
            row_owner=existing[1].created_by,
        ):
            return
        # Who is still coming, captured before the RSVP rows CASCADE away
        # with the event: this household's people among them hear of the
        # cancellation (every household tells its own — nothing new on the
        # wire).
        notify = tuple(
            dict.fromkeys(
                r.user_id
                for r in await self._calendar_repo.list_rsvps(event_id)
                if r.status in RSVPStatus.STILL_COMING
            )
        )
        if not await self._calendar_repo.delete_event(
            event_id, space_id=space_id, deleted_by=payload_actor(event) or ""
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="calendar event", row_id=event_id
            )
            return
        # Mirror to the feed bridge so the linked post soft-deletes. The
        # space id scopes the ``calendar.deleted`` WS frame to the
        # space's members (without it RealtimeService fans it out to
        # the whole household).
        await self._bus.publish(
            CalendarEventDeleted(
                event_id=event_id,
                summary=existing[1].summary,
                space_id=space_id,
                notify_user_ids=notify,
                actor_user_id=payload_actor(event),
            )
        )
        await unlink_space_item_media(
            self._media_dir, self._media_refs, space_id, "calendar", existing[1]
        )

    # ─── RSVPs (per-occurrence) ──────────────────────────────────────────

    async def _on_rsvp_updated(self, event: FederationEvent) -> None:
        """Apply a peer's RSVP. If the underlying event hasn't propagated
        yet, buffer the RSVP and let it flush on event arrival."""
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        event_id = str(p.get("event_id") or "")
        user_id = str(p.get("user_id") or "")
        occurrence_at = str(p.get("occurrence_at") or "")
        status = str(p.get("status") or "")
        updated_at = str(p.get("updated_at") or "")
        if (
            not event_id
            or not user_id
            or not occurrence_at
            or status not in RSVPStatus.ALL
        ):
            log.debug("SPACE_RSVP_UPDATED missing or invalid field")
            return
        # An RSVP is the user's own answer: only their household sends it
        # (or the event's organiser settling a request — see
        # :meth:`_rsvp_allowed`). Checked before the buffer too, so an early
        # RSVP cannot squat the (event, user, occurrence) buffer key for
        # somebody else's member.
        # One read of their answer for both the gate and the stamp, so a
        # newer answer landing in between is never settled over (Fable R2).
        held = await self._held_answer(event_id, user_id, occurrence_at)
        if not await self._rsvp_allowed(
            event, space_id, event_id, user_id, occurrence_at, status, held
        ):
            return
        updated_at = await self._answer_stamp_from(
            event, space_id, user_id, updated_at, held
        )
        # The parent event decides whether this is an out-of-order
        # arrival (buffer it) or a cross-space write (refuse it). The
        # write itself is scoped by the repo regardless of what this
        # read said — the read only picks between the two outcomes.
        result = await self._calendar_repo.get_event(event_id)
        if result is None:
            # Out-of-order: event hasn't arrived yet — buffer for flush.
            # The gated space rides along so the buffer can't launder a
            # write into a space this sender was never gated on.
            try:
                await self._calendar_repo.buffer_pending_rsvp(
                    event_id=event_id,
                    user_id=user_id,
                    occurrence_at=occurrence_at,
                    status=status,
                    updated_at=updated_at,
                    space_id=space_id,
                )
            except AttributeError:
                log.debug("calendar_repo lacks buffer_pending_rsvp")
            return
        written = await self._calendar_repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event_id,
                user_id=user_id,
                status=status,
                updated_at=updated_at,
                occurrence_at=occurrence_at,
            ),
            space_id=space_id,
        )
        if written is RsvpWrite.STALE:
            # A newer answer of theirs is held (it arrived first): this one
            # is history — not stored, not buffered.
            return
        if not written:
            if result[0] != space_id:
                log_cross_space_refusal(
                    event, space_id=space_id, what="RSVP for event", row_id=event_id
                )
                return
            # Held here, but no date of the series (yet): the rule edit that
            # adds it may still be on its way, so it waits in the buffer
            # (bounded per person) and is checked again on the next flush —
            # every live or synced update of the event flushes — for a day.
            await self._calendar_repo.buffer_pending_rsvp(
                event_id=event_id,
                user_id=user_id,
                occurrence_at=occurrence_at,
                status=status,
                updated_at=updated_at,
                space_id=space_id,
            )
            return
        if result[1].rrule:
            # Stored: whatever waited under this key and is older goes.
            await self._calendar_repo.drop_pending_rsvp(
                event_id=event_id,
                user_id=user_id,
                occurrence_at=occurrence_at,
                space_id=space_id,
                updated_at=updated_at,
            )

    async def _on_rsvp_deleted(self, event: FederationEvent) -> None:
        """Apply a peer's RSVP removal. For an event not held here yet it
        buffers ``removed`` — so the flush when the event lands honours the
        deletion rather than resurrecting the RSVP. For a held event it
        removes the answer and clears whatever waited under that key; it
        buffers nothing (a withdrawal that found nothing has nothing to
        undo later)."""
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        event_id = str(p.get("event_id") or "")
        user_id = str(p.get("user_id") or "")
        occurrence_at = str(p.get("occurrence_at") or "")
        updated_at = str(p.get("updated_at") or "")
        if not event_id or not user_id or not occurrence_at:
            log.debug("SPACE_RSVP_DELETED missing required field")
            return
        held = await self._held_answer(event_id, user_id, occurrence_at)
        if not await self._rsvp_allowed(
            event, space_id, event_id, user_id, occurrence_at, "removed", held
        ):
            return
        updated_at = await self._answer_stamp_from(
            event, space_id, user_id, updated_at, held
        )
        result = await self._calendar_repo.get_event(event_id)
        if result is None:
            try:
                await self._calendar_repo.buffer_pending_rsvp(
                    event_id=event_id,
                    user_id=user_id,
                    occurrence_at=occurrence_at,
                    status="removed",
                    updated_at=updated_at,
                    space_id=space_id,
                )
            except AttributeError:
                log.debug("calendar_repo lacks buffer_pending_rsvp")
            return
        # Only an answer the withdrawal is not older than goes
        # (``answer_supersedes``): a delayed withdrawal leaves a newer one.
        removed = await self._calendar_repo.remove_rsvp(
            event_id,
            user_id,
            occurrence_at=occurrence_at,
            space_id=space_id,
            updated_at=updated_at,
        )
        if not removed and result[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="RSVP for event", row_id=event_id
            )
            return
        # An answer for this key may be waiting in the buffer for the rule
        # edit that adds its date: one older than the withdrawal never
        # lands. (Nothing is buffered for a withdrawal itself here — one
        # that found no answer has nothing to undo later.)
        await self._calendar_repo.drop_pending_rsvp(
            event_id=event_id,
            user_id=user_id,
            occurrence_at=occurrence_at,
            space_id=space_id,
            updated_at=updated_at,
        )

    # ─── Polls ──────────────────────────────────────────────────────────

    def _hold_for(
        self,
        event: FederationEvent,
        space_id: str,
        kind: str,
        parent_id: str,
        *,
        what: str,
    ) -> bool:
        """Hold ``event`` until ``kind`` ``parent_id`` (a post, its poll, a
        gallery album) lands in ``space_id``, then replay it through the
        §24.11 post-decrypt gates and its handler again. ``False`` when it
        cannot be held — the caller refuses as before."""
        buffer, federation = self._pending_parents, self._federation
        if buffer is None or federation is None:
            return False
        return buffer.hold(
            space_id=space_id,
            kind=kind,
            parent_id=parent_id,
            token=(
                f"{event.event_type}:{parent_id}:{event.from_instance}:{event.msg_id}"
            ),
            sender=event.from_instance,
            size=len(nbjson.dumps(event.payload or {})),
            replay=functools.partial(
                federation.replay_held, event, reason=f"{kind} {parent_id} landed"
            ),
            label=f"{event.event_type} from {event.from_instance} ({what} {parent_id})",
        )

    async def _poll_missing(
        self, event: FederationEvent, space_id: str, post_id: str, *, what: str
    ) -> bool:
        """``True`` when ``post_id`` holds no poll here yet and ``event``
        (a vote, a close) therefore waits for it: held until the post, or
        the poll of a live post of this space, lands — a vote from one
        household routinely overtakes the author's definition. A deleted
        or foreign post is the caller's refusal (``False``)."""
        assert self._poll_repo is not None
        if await self._poll_repo.get_meta(post_id) is not None:
            return False
        got = await self._post_repo.get(post_id)
        if got is None:
            kind = PARENT_POST
        elif got[0] == space_id and not getattr(got[1], "deleted", False):
            kind = PARENT_POLL
        else:
            return False
        if not self._hold_for(event, space_id, kind, post_id, what=what):
            log_not_applied(
                event, what=what, row_id=post_id, reason="no such poll here"
            )
        return True

    async def _on_poll_created(self, event: FederationEvent) -> None:
        """Persist a peer's reply poll — question, options (with the ids
        every household's votes name), ``allow_multiple``, ``closes_at`` —
        on the wrapper post that arrived via ``SPACE_POST_CREATED``.

        Created once: a post that already holds a poll keeps it (a re-send,
        a resume replay, the §25.6 stream that got here first), so nobody
        rewrites a poll people voted in. A definition that overtakes its
        post is held until the post lands."""
        if self._poll_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        post_id = content_row_id(event.event_type, p)
        question = str(p.get("question") or "").strip()
        # Option ids are bound to the post: no other poll can hold them.
        options = poll_options_from_wire(p.get("options"), post_id=post_id)
        closes_ok, closes_at = poll_closes_at_from_wire(p.get("closes_at") or None)
        allow_multiple = p.get("allow_multiple", False)
        if (
            not post_id
            or not 0 < len(question) <= MAX_POLL_TEXT
            or options is None
            or not closes_ok
            or not isinstance(allow_multiple, bool)
        ):
            # An older sender's event carried no options: nothing to keep.
            log.debug("SPACE_POLL_CREATED without a usable poll definition")
            return
        got = await self._post_repo.get(post_id)
        if got is None:
            if not self._hold_for(event, space_id, PARENT_POST, post_id, what="poll"):
                log_not_applied(
                    event, what="poll", row_id=post_id, reason="no such post here"
                )
            return
        # The poll belongs to the wrapper post: its author's household
        # creates it (or the host, releasing a reviewed post).
        anchor = await self._post_in_space(event, space_id, post_id, what="poll")
        if anchor is None:
            return
        if self._system_post_refused(event, space_id, anchor, what="poll"):
            return
        if not await self._authorship.may_author(event, space_id, anchor.author):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="poll",
                row_id=post_id,
                user_id=anchor.author,
            )
            return
        # A poll is part of its post: the space's ``posts`` level applies
        # (§4.3) — under ADMIN_ONLY / MODERATED a plain member's poll is
        # refused unless it is the host's release of the reviewed post.
        if not await self._authorship.access_admits(
            event,
            space_id,
            "posts",
            ContentAction.CREATE,
            actor=payload_actor(event),
            row_owner=anchor.author,
        ):
            return
        created = await self._poll_repo.create_poll_in_space(
            space_id=space_id,
            post_id=post_id,
            question=question,
            closes_at=closes_at,
            allow_multiple=allow_multiple,
            options=options,
        )
        if created is None:
            log_cross_space_refusal(
                event, space_id=space_id, what="poll", row_id=post_id
            )
            return
        if not created:
            # Held already (the §25.6 stream got here first): kept as it
            # is — and what waited for it replays now.
            if self._pending_parents is not None:
                await self._pending_parents.release(
                    space_id=space_id, kind=PARENT_POLL, parent_id=post_id
                )
            return
        # The SPA shows it, and the votes / close held for it replay.
        # ``origin_instance_id`` stops the outbound bridge echoing it back.
        await self._bus.publish(
            PollCreated(
                post_id=post_id,
                question=question,
                allow_multiple=allow_multiple,
                space_id=space_id,
                options=tuple(options),
                closes_at=closes_at,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_poll_vote(self, event: FederationEvent) -> None:
        """Merge a remote voter's selection: ``option_ids`` is the whole
        set after the change (empty — the vote was retracted), as
        :class:`PollFederationOutbound` sends it, stamped ``at`` by the
        voter's household (v_94; an older household sends none and is
        stamped with its envelope's timestamp). While the poll is open
        here the newest stamp wins in any arrival order; once it is closed
        here nothing counts any more, whatever its stamp
        (:meth:`set_votes_in_space`)."""
        if self._poll_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        post_id = str(p.get("post_id") or "")
        raw = p.get("option_ids")
        voter = str(p.get("voter_user_id") or "")
        stamp = change_stamp(p.get("at"), envelope_timestamp=event.timestamp)
        if (
            not post_id
            or not voter
            or not isinstance(raw, list)
            or len(raw) > MAX_POLL_OPTIONS
            or not all(isinstance(o, str) and o for o in raw)
            or stamp is None
        ):
            log_not_applied(event, what="poll vote", row_id=post_id, reason="malformed")
            return
        if not await self._acts_for(event, space_id, voter, "poll vote", post_id):
            return
        if await self._poll_missing(event, space_id, post_id, what="poll vote"):
            return
        # The repo proves, in the same transaction as the write, that every
        # option belongs to this post (a mismatched pair would corrupt the
        # tally) and that the post lives in the gated space — and merges by
        # the stamp.
        outcome = await self._poll_repo.set_votes_in_space(
            space_id=space_id,
            post_id=post_id,
            option_ids=list(raw),
            voter_user_id=voter,
            stamp=stamp,
        )
        if outcome == "refused":
            log_cross_space_refusal(
                event, space_id=space_id, what="poll vote", row_id=post_id
            )
            return
        if outcome == "late":
            # A closed poll's result stands (``PollService.cast_vote``).
            log_not_applied(
                event,
                what="poll vote",
                row_id=post_id,
                reason="the poll is closed",
            )
            return
        if outcome == "kept":
            return  # a re-delivery, or older than the one that stands
        # The open SPA re-reads the tally.
        # ``origin_instance_id`` stops the outbound bridge echoing it back.
        await self._bus.publish(
            PollVoted(
                post_id=post_id,
                voter_user_id=voter,
                option_ids=tuple(dict.fromkeys(raw)),
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_poll_closed(self, event: FederationEvent) -> None:
        if self._poll_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        post_id = str(event.payload.get("post_id") or "")
        if not post_id:
            return
        # Only the poll's author closes it (``PollService.close_poll``, or
        # its household's deadline sweep).
        if await self._poll_missing(event, space_id, post_id, what="poll close"):
            return
        if not await self._post_owner_acts(event, space_id, post_id, what="poll"):
            return
        meta = await self._poll_repo.get_meta(post_id)
        # A close only ever turns on, and it carries no stamp to order
        # votes by: once it is applied here no vote counts here any more
        # (``set_votes_in_space``), so a re-sent or forged close can erase
        # nothing.
        if not await self._poll_repo.close_in_space(post_id, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="poll", row_id=post_id
            )
            return
        if meta is not None and meta["closed"]:
            return  # a redelivery: its voters heard it already
        # Local voters hear the poll closed — "ended" when its deadline had
        # passed (nobody closed it). ``origin_instance_id`` stops the
        # outbound bridge from echoing the peer's own close back.
        await self._bus.publish(
            PollClosed(
                post_id=post_id,
                space_id=space_id,
                actor_user_id=await self._poll_repo.get_post_author(post_id) or "",
                origin_instance_id=event.from_instance,
                at_deadline=meta is not None
                and poll_deadline_passed(meta["closes_at"], datetime.now(UTC)),
            )
        )

    async def _on_schedule_created(
        self,
        event: FederationEvent,
    ) -> None:
        """F5: persist a peer's schedule-poll slot defs locally so the
        remote member's SPA renders the slot picker.

        The wrapper ``PostType.SCHEDULE`` post arrived first via
        ``SPACE_POST_CREATED``; this fills in the
        ``space_schedule_poll_meta`` row + ``space_schedule_slots``
        children keyed on the same ``post_id``. Idempotent — repeat
        deliveries from a chunked-sync replay UPSERT cleanly.
        """
        if self._poll_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        post_id = content_row_id(event.event_type, p)
        title = str(p.get("title") or "")
        slots_raw = p.get("slots") or []
        if not post_id or not title or not slots_raw:
            log.debug("SPACE_SCHEDULE_CREATED missing required field: %s", p)
            return
        # The slots belong to the wrapper post: its author's household
        # creates them.
        anchor = await self._post_in_space(
            event, space_id, post_id, what="schedule poll"
        )
        if anchor is None:
            return
        if self._system_post_refused(event, space_id, anchor, what="schedule poll"):
            return
        if not await self._authorship.may_author(event, space_id, anchor.author):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="schedule poll",
                row_id=post_id,
                user_id=anchor.author,
            )
            return
        try:
            if not await self._poll_repo.create_schedule_poll_in_space(
                space_id=space_id,
                post_id=post_id,
                title=title,
                deadline=p.get("deadline"),
                slots=list(slots_raw),
            ):
                log_cross_space_refusal(
                    event, space_id=space_id, what="schedule poll", row_id=post_id
                )
        except Exception as exc:
            # Malformed slot row etc. — log + drop; catch-up retries. (A
            # wrapper post that has not landed yet is a refusal above.)
            log.debug(
                "SPACE_SCHEDULE_CREATED apply failed for post=%s: %s",
                post_id,
                exc,
                exc_info=True,
            )

    async def _on_schedule_response_updated(
        self,
        event: FederationEvent,
    ) -> None:
        """Mirror a peer's schedule-poll vote / retraction locally."""
        if self._poll_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        slot_id = str(p.get("slot_id") or "")
        user_id = str(p.get("user_id") or "")
        response = str(p.get("response") or "")
        if not slot_id or not user_id:
            log.debug("SPACE_SCHEDULE_RESPONSE_UPDATED missing field")
            return
        if not await self._acts_for(
            event, space_id, user_id, "schedule answer", slot_id
        ):
            return
        if response == "retracted" or not response:
            applied = await self._poll_repo.delete_schedule_response_in_space(
                space_id=space_id,
                slot_id=slot_id,
                user_id=user_id,
            )
        else:
            applied = await self._poll_repo.upsert_schedule_response_in_space(
                space_id=space_id,
                slot_id=slot_id,
                user_id=user_id,
                response=response,
            )
        if not applied:
            log_cross_space_refusal(
                event, space_id=space_id, what="schedule slot", row_id=slot_id
            )

    async def _on_schedule_finalized(
        self,
        event: FederationEvent,
    ) -> None:
        """Mirror a peer's schedule-poll finalisation. The matching
        local calendar entry is produced by
        :class:`ScheduleCalendarBridge` if the household enables it.
        """
        if self._poll_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        post_id = str(event.payload.get("post_id") or "")
        slot_id = str(event.payload.get("slot_id") or "")
        if not post_id or not slot_id:
            return
        # Only the poll's author finalises it (``finalize_schedule_poll``).
        if not await self._post_owner_acts(
            event, space_id, post_id, what="schedule poll"
        ):
            return
        meta = await self._poll_repo.get_schedule_meta(post_id)
        if not await self._poll_repo.finalize_schedule_poll_in_space(
            space_id=space_id,
            post_id=post_id,
            slot_id=slot_id,
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="schedule poll", row_id=post_id
            )
            return
        if meta is not None and meta["finalized_slot_id"] == slot_id:
            return  # a redelivery: who answered heard it already
        # Who answered here hears the time was picked. Not
        # ``SchedulePollFinalized``: the organiser's household already made
        # the calendar entry (it reaches us as a calendar event) and federated it.
        await self._bus.publish(
            RemoteSchedulePollFinalized(
                post_id=post_id,
                space_id=space_id,
                finalized_by=await self._poll_repo.get_post_author(post_id) or "",
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Gallery albums (§23.119, v_33) ──────────────────────────────────

    async def _on_gallery_album_created(self, event: FederationEvent) -> None:
        """Mirror a member's new album into the gated space.

        The album is filed under the space the envelope was gated for and
        starts empty and non-system (``create_album_in_space``); its owner
        must be a member seated on the sending household, the same rule as
        any other create — never the shared bot identity. From v_34 the id
        itself commits to its creator (``federation/owner_bound_id.py``):
        an owner-bound id claimed for anyone else, or for another space, is
        refused on sight, so nobody can announce another household's new
        album first. A legacy (uuid4) id keeps the first-come rule below. An album id held
        here already is only ever a redelivery of that same album: for its
        owner a quiet no-op, for anybody else a refusal. An album deleted
        here (or whose delete overtook this create) is not brought back,
        and the local per-space album limit holds for federated albums too.
        """
        if self._gallery_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        album_id = content_row_id(event.event_type, p)
        owner = str(p.get("owner_user_id") or "")
        name = str(p.get("name") or "").strip()
        if not album_id or not owner or not name or owner == SYSTEM_AUTHOR:
            log.debug("SPACE_GALLERY_ALBUM_CREATED missing or invalid owner / name")
            return
        if not _album_text_ok(name, p.get("description")):
            log.debug("SPACE_GALLERY_ALBUM_CREATED %s over the size limits", album_id)
            return
        binding = check_owner_bound_id(
            GALLERY_ALBUM_KIND, album_id, space_id=space_id, owner_user_id=owner
        )
        if binding is OwnerBinding.MISMATCH:
            log.warning(
                "%s from %s: gallery album id %s is not bound to %r in space "
                "%s — refusing the write",
                event.event_type,
                event.from_instance,
                album_id,
                owner,
                space_id,
            )
            return
        held = await self._gallery_repo.get_album(album_id)
        if held is not None:
            if held.space_id == space_id and held.owner_user_id == owner:
                return  # a redelivery of the album we hold
            log.warning(
                "%s from %s: gallery album %s is already held for another "
                "owner or space here — refusing the write",
                event.event_type,
                event.from_instance,
                album_id,
            )
            return
        if await self._album_deleted_here(space_id, album_id):
            log_not_applied(
                event,
                what="gallery album",
                row_id=album_id,
                reason="deleted here already",
            )
            return
        if not await self._authorship.may_author(event, space_id, owner):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="gallery album",
                row_id=album_id,
                user_id=owner,
            )
            return
        existing = await self._gallery_repo.list_albums(
            space_id, limit=ALBUMS_PER_SPACE + 1
        )
        if len(existing) >= ALBUMS_PER_SPACE:
            log.warning(
                "%s from %s: space %s already holds %d albums — refusing album %s",
                event.event_type,
                event.from_instance,
                space_id,
                ALBUMS_PER_SPACE,
                album_id,
            )
            return
        album = GalleryAlbum(
            id=album_id,
            space_id=space_id,
            owner_user_id=owner,
            name=name,
            description=p.get("description"),
            created_at=p.get("created_at"),
            updated_at=p.get("updated_at"),
        )
        if not await self._gallery_repo.create_album_in_space(album, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery album", row_id=album_id
            )
            return
        if binding is OwnerBinding.LEGACY:
            # The legacy window (v_34): an id minted before the binding,
            # or by a household that does not bind yet, carries no proof
            # of its creator — accepted first-come, as before.
            log.info(
                "%s from %s: gallery album %s has a legacy (unbound) id — "
                "accepted under the first-come rule",
                event.event_type,
                event.from_instance,
                album_id,
            )
        await self._bus.publish(
            GalleryAlbumCreated(
                album_id=album_id,
                space_id=space_id,
                owner_id=owner,
                origin_instance_id=event.from_instance,
            )
        )

    async def _waits_for_item(
        self, event: FederationEvent, space_id: str, item_id: str
    ) -> bool:
        """Hold an edit or a delete of a gallery item not held here — and not
        deleted here — until that item lands (its create most likely waits
        for its album; the replayed create publishes ``GalleryItemUploaded``
        and the edit / delete replays right after it). Keyed on the item,
        not the album the payload names: a move names only its new album,
        and the album's share of the buffer may be full. Without this a
        photo deleted while its create waited came back. Not when the album
        it names was deleted here: its create can never land."""
        assert self._gallery_repo is not None
        album_id = str(event.payload.get("album_id") or "")
        if album_id and await self._album_deleted_here(space_id, album_id):
            return False
        return not await self._gallery_repo.is_item_deleted(
            item_id, space_id=space_id
        ) and self._hold_for(
            event, space_id, PARENT_GALLERY_ITEM, item_id, what="gallery item"
        )

    async def _album_deleted_here(self, space_id: str, album_id: str) -> bool:
        """The album was deleted here: a tombstone row, or a remembered
        delete of a legacy (unbound) id that overtook its create."""
        assert self._gallery_repo is not None
        return await self._gallery_repo.is_album_deleted(
            album_id, space_id=space_id
        ) or (
            self._legacy_album_deletes is not None
            and self._legacy_album_deletes.is_deleted(space_id, album_id)
        )

    async def _gallery_album_mutable(
        self, event: FederationEvent, space_id: str, album_id: str
    ) -> bool:
        """The album is a user album of ``space_id`` the sender may change.

        The owner is read from the stored row — never the payload — and the
        rule is the local "owner or space admin" one
        (``GalleryService._require_album_owner_or_admin``) — settings
        authority, so a moderator seat does not rename / delete a whole
        album that is not its own.
        """
        assert self._gallery_repo is not None
        album = await self._gallery_repo.get_album(album_id)
        if album is None:
            log_not_applied(
                event,
                what="gallery album",
                row_id=album_id,
                reason="no such album here",
            )
            return False
        if album.space_id != space_id or album.is_system:
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery album", row_id=album_id
            )
            return False
        owner = album.owner_user_id or ""
        if not await self._authorship.may_mutate(event, space_id, owner, settings=True):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="gallery album",
                row_id=album_id,
                user_id=owner,
            )
            return False
        return True

    async def _on_gallery_album_updated(self, event: FederationEvent) -> None:
        """Apply a member's rename / description / cover edit.

        A ``cover_item_id`` of ``None`` clears the cover; a key that is
        absent leaves it as it is.
        """
        if self._gallery_repo is None:
            return
        space_id = resolve_space_id(event)
        p = event.payload
        album_id = content_row_id(event.event_type, p)
        if not space_id or not album_id:
            return
        if not await self._gallery_album_mutable(event, space_id, album_id):
            return
        patch: dict = {}
        name = str(p.get("name") or "").strip()
        if name:
            patch["name"] = name
        if "description" in p:
            patch["description"] = p.get("description")
        if "cover_item_id" in p:
            cover = p.get("cover_item_id")
            patch["cover_item_id"] = str(cover) if cover else None
        if not patch:
            return
        if not _album_text_ok(patch.get("name", ""), patch.get("description")):
            log.debug("SPACE_GALLERY_ALBUM_UPDATED %s over the size limits", album_id)
            return
        if not await self._gallery_repo.update_album_in_space(
            album_id, patch, space_id=space_id
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery album", row_id=album_id
            )
            return
        await self._bus.publish(
            GalleryAlbumUpdated(
                album_id=album_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _remember_overtaking_delete(
        self, event: FederationEvent, space_id: str, album_id: str
    ) -> None:
        """Remember a delete of an album not held here yet, so the create it
        overtook does not bring the album back.

        Only a household that could delete the album once it lands may do
        that — an admin household (settings authority, not a moderator
        seat), or the owner's own household. Where it is remembered:

        * an id owner-bound (v_34) to the payload's ``owner_user_id`` in THIS
          space → a durable tombstone row (migration 0085), for good;
        * a legacy (unbound) id — any sender, as v_33 did — or an owner-less
          (v_33) / mismatched delete from an admin household → the bounded,
          restart-scoped :class:`LegacyAlbumDeletes` record only: album ids
          are global, and a durable row for an id that proves no space could
          squat another space's album here for good.
        """
        owner = str(event.payload.get("owner_user_id") or "")
        binding = check_owner_bound_id(
            GALLERY_ALBUM_KIND, album_id, space_id=space_id, owner_user_id=owner
        )
        is_admin = await self._authorship.is_admin_household(event, space_id)
        if binding is OwnerBinding.VALID and (
            is_admin
            or await self._authorship.acts_for(event, space_id, owner, any_role=True)
        ):
            assert self._gallery_repo is not None
            await self._gallery_repo.tombstone_album(
                album_id,
                space_id=space_id,
                owner_user_id=owner,
                deleted_by=payload_actor(event) or "",
            )
            return
        if binding is OwnerBinding.LEGACY or is_admin:
            if self._legacy_album_deletes is not None:
                self._legacy_album_deletes.record(space_id, album_id)
            return
        log.warning(
            "%s from %s: delete of gallery album %s, not held here, comes "
            "from neither its owner's household nor a moderator — not "
            "remembered",
            event.event_type,
            event.from_instance,
            album_id,
        )

    async def _on_gallery_album_deleted(self, event: FederationEvent) -> None:
        """Remove a member's album — and, by cascade, the items in it, with
        their files unless another row still names them.

        A delete for an album not held here yet is remembered, so the
        create it overtook does not bring the album back.
        """
        if self._gallery_repo is None:
            return
        space_id = resolve_space_id(event)
        album_id = content_row_id(event.event_type, event.payload)
        if not space_id or not album_id:
            return
        if await self._gallery_repo.get_album(
            album_id
        ) is None and not await self._gallery_repo.is_album_deleted(
            album_id, space_id=space_id
        ):
            await self._remember_overtaking_delete(event, space_id, album_id)
        if not await self._gallery_album_mutable(event, space_id, album_id):
            return
        media = await self._gallery_repo.list_album_media(album_id)
        if not await self._gallery_repo.delete_album_in_space(
            album_id, space_id=space_id, deleted_by=payload_actor(event) or ""
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery album", row_id=album_id
            )
            return
        await unlink_unreferenced(self._media_dir, self._media_refs, media)
        await self._bus.publish(
            GalleryAlbumDeleted(
                album_id=album_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Gallery items (§23.119) ─────────────────────────────────────────

    async def _on_gallery_item_saved(self, event: FederationEvent) -> None:
        """Mirror a remote upload into the local ``gallery_items`` table.

        Carries the thumbnail and the full ``url``
        (``GalleryItem.to_federation_dict``); both files follow over the
        media outbox, and the ``SPACE_MEDIA_BLOB`` scope check accepts only
        files this row names. Only the canonical local ``api/media/<name>``
        shape is stored (``local_media_ref``); anything else stores nothing.
        The item's ``album_id`` must reference a local album row of the
        gated space (the initial sync, or a ``SPACE_GALLERY_ALBUM_CREATED``,
        seeds those). An album not held here at all — its create still in
        the sender's outbox while the item overtook it — is waited for
        (``PendingParentBuffer``, bounded and expiring; nothing is stored
        or fetched until it lands). Another space's album, a household
        album or one deleted here is refused rather than auto-creating a
        stub.
        """
        if self._gallery_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        item_id = content_row_id(event.event_type, p)
        album_id = str(p.get("album_id") or "")
        uploaded_by = str(p.get("uploaded_by") or p.get("uploader") or "")
        item_type = str(p.get("item_type") or "photo")
        if not item_id or not album_id or not uploaded_by:
            log.debug("SPACE_GALLERY_ITEM_* missing required field")
            return
        item = GalleryItem(
            id=item_id,
            album_id=album_id,
            uploaded_by=uploaded_by,
            item_type=item_type,
            url=space_media_ref(p.get("url")) or "",
            thumbnail_url=space_media_ref(p.get("thumbnail_url")) or "",
            width=int(p.get("width") or 0),
            height=int(p.get("height") or 0),
            duration_s=p.get("duration_s"),
            caption=p.get("caption"),
            taken_at=p.get("taken_at"),
            sort_order=int(p.get("sort_order") or 0),
            created_at=p.get("created_at") or p.get("occurred_at"),
        )
        if self._bound_id_refused(
            event, GALLERY_ITEM_KIND, item_id, space_id, uploaded_by
        ):
            return
        if not await self._authorship.may_author(event, space_id, uploaded_by):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="gallery item",
                row_id=item_id,
                user_id=uploaded_by,
            )
            return
        if await self._gallery_repo.is_item_deleted(item_id, space_id=space_id):
            # Migration 0085: a deleted item's id never comes back (and is
            # not announced as a new upload).
            log_not_applied(
                event,
                what="gallery item",
                row_id=item_id,
                reason="deleted here already",
            )
            return
        album = await self._gallery_repo.get_album(album_id)
        if album is None:
            # Absent here. Only an album never seen is waited for; one
            # deleted here is gone.
            if not await self._album_deleted_here(
                space_id, album_id
            ) and self._hold_for(
                event, space_id, PARENT_ALBUM, album_id, what="gallery item"
            ):
                return
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery album", row_id=album_id
            )
            return
        if album.space_id != space_id or album.is_system:
            # Another space's album, a household album, or our own system
            # ("Posts") album, which never federates: refused before any of
            # the item's files are looked at (the insert would refuse it too).
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery album", row_id=album_id
            )
            return
        media = await self._localize_media(
            event,
            space_id,
            item.id,
            item_media_urls("gallery", item),
        )
        item = media.item("gallery", item)
        try:
            landed = await self._gallery_repo.create_item_in_space(
                item, space_id=space_id
            )
            if landed is SpaceItemInsert.REFUSED:
                log_cross_space_refusal(
                    event, space_id=space_id, what="gallery album", row_id=album_id
                )
                return
        except Exception as exc:
            # A malformed record — log and drop. (The uploader is never an
            # FK: they may live on another household, migration 0046.)
            # Matches the chunked-sync receiver's tolerance.
            log.debug(
                "SPACE_GALLERY_ITEM_CREATED apply failed item=%s: %s",
                item_id,
                exc,
                exc_info=True,
            )
            return
        await self._keep_media(media)
        if landed is SpaceItemInsert.INSERTED:
            # A redelivered id lands nothing and announces nothing.
            await self._bus.publish(
                GalleryItemUploaded(
                    item_id=item_id,
                    album_id=album_id,
                    item_type=item_type,
                    uploader=uploaded_by,
                    space_id=space_id,
                    origin_instance_id=event.from_instance,
                )
            )

    async def _on_gallery_item_updated(self, event: FederationEvent) -> None:
        """Apply a member's caption / day taken / album move (v_79).

        The payload is the item's whole editable state (``caption``,
        ``taken_at``, ``album_id``) — a key left out stays as it is. Every
        rule is read from THIS household's copy, never the payload: the
        item must be held live in a user album of the gated space, and the
        named ``actor_user_id`` must be its uploader (a writer seat on the
        sending household) or hold content authority (owner / admin /
        moderator) as the sender records it — the local edit rule
        (``GalleryService.update_item``). A move lands only in a live user
        album of the same space held here. Bad values (a caption over
        ``CAPTION_MAX``, a day that is not ``YYYY-MM-DD``) refuse the whole
        edit.
        """
        if self._gallery_repo is None:
            return
        space_id = resolve_space_id(event)
        p = event.payload
        item_id = content_row_id(event.event_type, p)
        if not space_id or not item_id:
            return
        item = await self._gallery_repo.get_item(item_id)
        if item is None:
            if not await self._waits_for_item(event, space_id, item_id):
                log_not_applied(
                    event,
                    what="gallery item",
                    row_id=item_id,
                    reason="no such item here",
                )
            return
        album = await self._gallery_repo.get_album(item.album_id)
        if album is None or album.space_id != space_id or album.is_system:
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery item", row_id=item_id
            )
            return
        actor = payload_actor(event)
        if not actor or not await self._may_edit_gallery_item(
            event, space_id, item.uploaded_by, actor
        ):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="gallery item",
                row_id=item_id,
                user_id=actor or item.uploaded_by,
            )
            return
        patch = _gallery_item_patch(p)
        if patch is None:
            log.warning(
                "%s from %s: gallery item %s in space %s carries an invalid "
                "caption or day taken — refusing the edit",
                event.event_type,
                event.from_instance,
                item_id,
                space_id,
            )
            return
        to_album = str(p.get("album_id") or "") or None
        if (
            to_album
            and to_album != item.album_id
            and await self._gallery_repo.get_album(to_album) is None
            and not await self._album_deleted_here(space_id, to_album)
            and self._hold_for(
                event, space_id, PARENT_ALBUM, to_album, what="gallery item"
            )
        ):
            # A move into an album not held here yet: wait for it (the
            # photo itself may have just landed with its own album).
            return
        from_album = await self._gallery_repo.edit_item_in_space(
            item_id, space_id=space_id, patch=patch, to_album_id=to_album
        )
        if from_album is None:
            # The target album is not held here (yet) in this space, or the
            # item went meanwhile — the host's sync brings the state later.
            log_not_applied(
                event,
                what="gallery item",
                row_id=item_id,
                reason="its album is not held here in this space",
            )
            return
        updated = await self._gallery_repo.get_item(item_id)
        if updated is None or (
            updated.album_id == item.album_id
            and updated.caption == item.caption
            and updated.taken_at == item.taken_at
        ):
            return  # a redelivery: nothing changed
        await self._bus.publish(
            GalleryItemUpdated(
                item_id=item_id,
                album_id=updated.album_id,
                from_album_id=from_album if updated.album_id != from_album else None,
                space_id=space_id,
                actor_user_id=actor,
                origin_instance_id=event.from_instance,
            )
        )

    async def _may_edit_gallery_item(
        self, event: FederationEvent, space_id: str, uploaded_by: str, actor: str
    ) -> bool:
        """The named ``actor`` may change a space photo uploaded by
        ``uploaded_by``: it is the uploader, holding a writer seat on the
        sending household, or it holds content authority (owner / admin /
        moderator) as the sender records it."""
        if actor == uploaded_by and await self._authorship.acts_for(
            event, space_id, actor
        ):
            return True
        return await self._authorship.moderates_as(event, space_id, actor)

    async def _on_gallery_item_deleted(self, event: FederationEvent) -> None:
        if self._gallery_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        item_id = content_row_id(event.event_type, event.payload)
        if not item_id:
            return
        item = await self._gallery_repo.get_item(item_id)
        if item is None:
            if not await self._waits_for_item(event, space_id, item_id):
                log_not_applied(
                    event,
                    what="gallery item",
                    row_id=item_id,
                    reason="no such item here",
                )
            return
        album = await self._gallery_repo.get_album(item.album_id)
        if album is None or album.space_id != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery item", row_id=item_id
            )
            return
        # Uploader or a space admin (``GalleryService.delete_item``).
        if not await self._authorship.may_mutate(event, space_id, item.uploaded_by):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="gallery item",
                row_id=item_id,
                user_id=item.uploaded_by,
            )
            return
        # Deletes the item and decrements its album's count in one
        # transaction — only when the item's album lives in the gated
        # space. A duplicate delete from the chunked path finds nothing.
        if not await self._gallery_repo.delete_item_in_space(
            item_id, space_id=space_id, deleted_by=payload_actor(event) or ""
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="gallery item", row_id=item_id
            )
            return
        # Same rule as ``GalleryService.delete_item``: the files go unless
        # another row still names them.
        await unlink_unreferenced(
            self._media_dir, self._media_refs, item_media_urls("gallery", item)
        )
        await self._bus.publish(
            GalleryItemDeleted(
                item_id=item_id,
                album_id=item.album_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Space zones (§23.8.7) ─────────────────────────────────────────

    async def _on_zone_upserted(self, event: FederationEvent) -> None:
        """Mirror a remote ``SPACE_ZONE_UPSERTED`` into ``space_zones``.

        Inbound is lenient: a malformed or partial payload is logged
        and dropped rather than raising — by the time we get here the
        envelope signature + replay cache have already passed (§24.11).
        """
        if self._zone_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        zone_id = str(p.get("zone_id") or p.get("id") or "")
        if not zone_id or not p.get("name"):
            log.debug("SPACE_ZONE_UPSERTED missing required field")
            return
        if not await self._authorship.holds_seat(space_id):
            # Nobody here holds a seat (a follower's counts, P10): the
            # space's places are not ours to keep, whoever sent them.
            log.info(
                "SPACE_ZONE_UPSERTED from %s for %s dropped: this household "
                "holds no seat there",
                event.from_instance,
                space_id,
            )
            return
        # Same display-data rules as the local API (§23.8.7): the name,
        # colour and icon reach every member's map. Never log the name itself.
        # Coordinates and radius pass the same rules too: finite, in
        # range, truncated to 4 dp (CLAUDE.md GPS rule), 25 m – 50 km.
        try:
            name = validate_zone_name(p.get("name"))
            color = validate_zone_color(p.get("color"))
            latitude = validate_zone_coord(p.get("latitude"), name="latitude", limit=90)
            longitude = validate_zone_coord(
                p.get("longitude"), name="longitude", limit=180
            )
            radius_m = validate_zone_radius(p.get("radius_m"))
            icon = validate_zone_icon(p.get("icon"))
        except ValueError as exc:
            log.warning(
                "SPACE_ZONE_UPSERTED from %s: zone %s in space %s refused — %s",
                event.from_instance,
                zone_id[:64],
                space_id,
                exc,
            )
            return
        if not await self._zone_write_allowed(event, space_id, zone_id):
            return
        created_by = str(p.get("created_by") or "")
        existing = await self._zone_repo.get(zone_id)
        if (
            created_by
            and existing is None
            and not await self._authorship.may_author(event, space_id, created_by)
        ):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="zone",
                row_id=zone_id,
                user_id=created_by,
            )
            return
        if "icon" not in p:
            # An older sender (pre-icon) knows nothing of the field: keep
            # the stored icon rather than wiping it. An explicit ``null``
            # clears it.
            icon = (
                existing.icon
                if existing is not None and existing.space_id == space_id
                else None
            )
        zone = SpaceZone(
            id=zone_id,
            space_id=space_id,
            name=name,
            latitude=latitude,
            longitude=longitude,
            radius_m=radius_m,
            color=color,
            icon=icon,
            created_by=created_by,
            created_at=str(
                p.get("created_at") or p.get("updated_at") or "",
            ),
            updated_at=str(
                p.get("updated_at") or p.get("occurred_at") or "",
            ),
        )
        if not await self._zone_repo.upsert(zone, space_id=space_id):
            log_cross_space_refusal(
                event, space_id=space_id, what="zone", row_id=zone_id
            )
            return
        # Live map refresh for local members; the origin keeps the
        # outbound fan-out from echoing it back to the mesh.
        await self._bus.publish(
            SpaceZoneUpserted(
                space_id=space_id,
                zone_id=zone.id,
                name=zone.name,
                latitude=zone.latitude,
                longitude=zone.longitude,
                radius_m=zone.radius_m,
                color=zone.color,
                icon=zone.icon,
                created_by=zone.created_by,
                updated_at=zone.updated_at,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_zone_deleted(self, event: FederationEvent) -> None:
        if self._zone_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        zone_id = str(
            event.payload.get("zone_id") or event.payload.get("id") or "",
        )
        if not zone_id:
            return
        if not await self._zone_write_allowed(event, space_id, zone_id):
            return
        actor = payload_actor(event) or str(event.payload.get("deleted_by") or "")
        if not await self._zone_repo.delete(
            zone_id, space_id=space_id, deleted_by=actor
        ):
            log_cross_space_refusal(
                event, space_id=space_id, what="zone", row_id=zone_id
            )
            return
        await self._bus.publish(
            SpaceZoneDeleted(
                space_id=space_id,
                zone_id=zone_id,
                deleted_by=actor,
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Space timetables (v_39) ─────────────────────────────────────────

    async def _on_timetable_upserted(self, event: FederationEvent) -> None:
        """Apply a remote ``SPACE_TIMETABLE_UPSERTED`` (the whole timetable).

        Checks, in order — each refusal is a WARNING (a replay is DEBUG),
        never an exception out of the handler:

        1. the gated space (:func:`resolve_space_id`);
        2. the timetable parses and passes the domain :func:`validate`
           (schema, bounds, timestamps in 1970–2199, the 96 KiB wire cap);
        3. no assignees — space timetables have none;
        4. an id this household holds lives in this space;
        5. the id is owner-bound to its ``created_by`` in this space
           (timetables are bound from their first release, so any other
           shape is refused) and, for an id new here, that creator is the
           sender's to name;
        6. the editor (``updated_by``) moderates the space from the
           sending household (:meth:`_timetable_write_allowed`);
        7. a deleted id stays deleted;
        8. the version stays clear of the cap and moves at most
           ``MAX_REMOTE_VERSION_JUMP`` past the held copy (no freezing);
        9. last-writer-wins in the repo — an older or replayed version is a
           no-op; a write that lands is published for the realtime layer.
        """
        if self._timetable_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        tt = self._parse_timetable(event, space_id)
        if tt is None:
            return
        if tt.assignees:
            log.warning(
                "%s from %s: timetable %s in space %s names assignees — space "
                "timetables have none; dropping",
                event.event_type,
                event.from_instance,
                tt.id,
                space_id,
            )
            return
        existing = await self._timetable_repo.get(tt.id)
        if existing is not None and existing[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="timetable", row_id=tt.id
            )
            return
        if not self._timetable_id_bound(event, space_id, tt):
            return
        if existing is None and not await self._creator_named_by_sender(
            event, space_id, tt
        ):
            return
        if not await self._timetable_write_allowed(
            event, space_id, tt.id, tt.updated_by or ""
        ):
            return
        if await self._timetable_repo.is_tombstoned(tt.id):
            log_not_applied(
                event, what="timetable", row_id=tt.id, reason="deleted here"
            )
            return
        refusal = remote_version_refusal(
            tt.version, existing[1].version if existing is not None else None
        )
        if refusal is not None:
            log.warning(
                "%s from %s: timetable %s in space %s — %s; dropping",
                event.event_type,
                event.from_instance,
                tt.id,
                space_id,
                refusal,
            )
            return
        if not await self._timetable_repo.apply_remote(tt, space_id=space_id):
            log_not_applied(
                event,
                what="timetable",
                row_id=tt.id,
                reason="not newer than the copy held here",
            )
            return
        await self._bus.publish(
            TimetableSaved(
                timetable=tt,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_timetable_deleted(self, event: FederationEvent) -> None:
        """Tombstone a timetable a space moderator deleted.

        An id this household never saw is tombstoned too, so a create the
        delete overtook can't land afterwards — but only when the id commits
        to the payload's ``created_by`` in THIS space. Otherwise a moderator
        of any space we share could pre-tombstone another space's timetable
        id under its own space and silently eat every later upsert of it
        (the tombstone owns the id), and junk ids would grow the table. A
        replay is a DEBUG no-op; a bad ``deleted_at`` is dropped.
        """
        if self._timetable_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        tt_id = p.get("timetable_id")
        if not isinstance(tt_id, str) or not 0 < len(tt_id) <= _MAX_ROW_ID:
            log.warning(
                "%s from %s: malformed timetable id in space %s — dropping",
                event.event_type,
                event.from_instance,
                space_id,
            )
            return
        existing = await self._timetable_repo.get(tt_id)
        if existing is not None and existing[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="timetable", row_id=tt_id
            )
            return
        deleted_by = p.get("deleted_by")
        if not await self._timetable_write_allowed(
            event,
            space_id,
            tt_id,
            deleted_by if isinstance(deleted_by, str) else "",
        ):
            return
        if await self._timetable_repo.is_tombstoned(tt_id):
            log_not_applied(
                event, what="timetable", row_id=tt_id, reason="already deleted"
            )
            return
        try:
            at = parse_timetable_datetime(p.get("deleted_at"), "deleted_at")
        except TimetableValidationError as exc:
            log.warning(
                "%s from %s: timetable %s in space %s — %s; dropping",
                event.event_type,
                event.from_instance,
                tt_id,
                space_id,
                exc,
            )
            return
        if existing is not None:
            created_by = existing[1].created_by
        else:
            claimed = p.get("created_by")
            created_by = claimed if isinstance(claimed, str) else ""
            if (
                check_owner_bound_id(
                    SPACE_TIMETABLE_KIND,
                    tt_id,
                    space_id=space_id,
                    owner_user_id=created_by,
                )
                is not OwnerBinding.VALID
            ):
                log.warning(
                    "%s from %s: timetable id %s is not bound to %r in space %s "
                    "— no tombstone for an id this space does not own",
                    event.event_type,
                    event.from_instance,
                    tt_id,
                    created_by,
                    space_id,
                )
                return
        if not await self._timetable_repo.tombstone(tt_id, space_id=space_id, at=at):
            log_cross_space_refusal(
                event, space_id=space_id, what="timetable", row_id=tt_id
            )
            return
        await self._bus.publish(
            TimetableDeleted(
                timetable_id=tt_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
                deleted_by=str(deleted_by),
                created_by=created_by,
            )
        )

    @staticmethod
    def _parse_timetable(event: FederationEvent, space_id: str) -> Timetable | None:
        """The payload's timetable, parsed and validated — or ``None``
        (logged at WARNING) for anything malformed or out of bounds."""
        raw = event.payload.get("timetable")
        try:
            if not isinstance(raw, dict):
                raise TypeError("timetable must be an object")
            tt = drop_invalid_icons(from_wire_dict(raw))
            validate(tt)
        except Exception as exc:  # hostile input: never raise out of here
            log.warning(
                "%s from %s: unusable timetable in space %s — dropping: %.200s",
                event.event_type,
                event.from_instance,
                space_id,
                exc,
                exc_info=True,
            )
            return None
        return tt

    @staticmethod
    def _timetable_id_bound(
        event: FederationEvent, space_id: str, tt: Timetable
    ) -> bool:
        """Every space timetable id commits to its creator in its space
        (they are owner-bound from their first release): any other shape,
        or a commitment to anyone / anywhere else, is refused."""
        binding = check_owner_bound_id(
            SPACE_TIMETABLE_KIND, tt.id, space_id=space_id, owner_user_id=tt.created_by
        )
        if binding is OwnerBinding.VALID:
            return True
        log.warning(
            "%s from %s: timetable id %s is not bound to %r in space %s "
            "— refusing the write",
            event.event_type,
            event.from_instance,
            tt.id,
            tt.created_by,
            space_id,
        )
        return False

    async def _creator_named_by_sender(
        self, event: FederationEvent, space_id: str, tt: Timetable
    ) -> bool:
        """A timetable new to this household names a creator the sender
        speaks for (its own seated user, or the host relaying a remote one)."""
        if await self._authorship.may_author(event, space_id, tt.created_by):
            return True
        await self._authorship.hold_or_refuse(
            event,
            space_id=space_id,
            what="timetable",
            row_id=tt.id,
            user_id=tt.created_by,
        )
        return False

    # ─── Bazaar listings ─────────────────────────────────────────────────

    async def _on_bazaar_listing_created(self, event: FederationEvent) -> None:
        """Mirror a remote bazaar listing into the local ``bazaar_listings``
        table.

        The wrapper ``PostType.BAZAAR`` post must already exist on the
        receiver — ``SPACE_POST_CREATED`` ships before this event in
        the federation outbox queue. If the post hasn't landed yet
        (out-of-order delivery or chunked-sync race), the FK to
        ``space_posts.id`` fails and we log + drop; a subsequent
        catch-up sync will retry the enqueue.

        Idempotent: a repeat delivery for the same listing simply
        overwrites the row via the repo's UPSERT path. Reactions /
        comments are stored separately so no data is lost on replay.
        """
        if self._bazaar_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        post_id = content_row_id(event.event_type, p)
        seller_user_id = str(p.get("seller_user_id") or "")
        mode_raw = str(p.get("mode") or "")
        status_raw = str(p.get("status") or "active")
        title = str(p.get("title") or "")
        if not post_id or not seller_user_id or not mode_raw:
            log.debug(
                "BAZAAR_LISTING_CREATED missing required field: %s",
                p,
            )
            return
        try:
            mode = BazaarMode(mode_raw)
            status = BazaarStatus(status_raw)
        except ValueError:
            log.debug(
                "BAZAAR_LISTING_CREATED unknown mode/status: mode=%r status=%r",
                mode_raw,
                status_raw,
            )
            return
        listing = BazaarListing(
            post_id=post_id,
            space_id=space_id,
            seller_user_id=seller_user_id,
            mode=mode,
            title=title,
            end_time=str(p.get("end_time") or ""),
            currency=str(p.get("currency") or "USD"),
            status=status,
            created_at=str(
                p.get("created_at") or p.get("occurred_at") or "",
            ),
            description=p.get("description"),
            image_urls=space_media_refs(p.get("image_urls"), limit=BAZAAR_MAX_IMAGES),
            price=p.get("price"),
            start_price=p.get("start_price"),
            step_price=p.get("step_price"),
            winner_user_id=p.get("winner_user_id"),
            winning_price=p.get("winning_price"),
            sold_at=p.get("sold_at"),
        )
        # The listing hangs off the seller's own wrapper post.
        anchor = await self._post_in_space(
            event, space_id, post_id, what="bazaar listing"
        )
        if anchor is None:
            return
        if await self._bazaar_repo.get_listing(post_id) is not None:
            # A listing is created once; its status then only moves through
            # ``BAZAAR_LISTING_UPDATED`` / ``BAZAAR_OFFER_ACCEPTED``. A re-send
            # would reset the status (a sold listing back to active) and
            # could hand the listing to another seller.
            log_not_applied(
                event,
                what="bazaar listing",
                row_id=post_id,
                reason="listing already here",
            )
            return
        if seller_user_id != anchor.author or not await self._authorship.may_author(
            event, space_id, seller_user_id
        ):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="bazaar listing",
                row_id=post_id,
                user_id=seller_user_id,
            )
            return
        # The seller's household ships the photos: they take its names
        # here — or (v_97, a GFS space) this household's names for the
        # copies in the GFS cache its descriptor names.
        names = await self._localize_media(
            event, space_id, post_id, item_media_urls("bazaar", listing)
        )
        listing = names.item("bazaar", listing)
        try:
            if await self._bazaar_repo.save_listing(listing, space_id=space_id):
                await self._keep_media(names)
            else:
                # The wrapper post is not in this space (or has not landed
                # yet), or the listing id belongs to another space.
                log_cross_space_refusal(
                    event, space_id=space_id, what="bazaar listing", row_id=post_id
                )
        except Exception as exc:
            # CHECK failure (unknown mode/status from a future peer), or
            # any other repo error. Log + drop — the catch-up enqueue at
            # the next §25.6 sync picks this up again.
            log.debug(
                "BAZAAR_LISTING_CREATED apply failed listing=%s: %s",
                post_id,
                exc,
                exc_info=True,
            )

    async def _on_bazaar_listing_updated(self, event: FederationEvent) -> None:
        """Apply a status-only mutation (SOLD / EXPIRED / CANCELLED) to an
        existing ``bazaar_listings`` row.

        Routes by ``status``:

        * ``sold``      → :meth:`AbstractBazaarRepo.mark_sold` with
          winner_user_id + winning_price from the payload.
        * ``expired``   → :meth:`mark_expired`.
        * ``cancelled`` → :meth:`mark_cancelled`.

        All three repo methods are gated on the row's CURRENT status
        being ``active`` — replayed events or out-of-order deliveries
        for a row already in a terminal state are silent no-ops.
        """
        if self._bazaar_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        post_id = content_row_id(event.event_type, p)
        status_raw = str(p.get("status") or "")
        if not post_id or not status_raw:
            log.debug("BAZAAR_LISTING_UPDATED missing required field: %s", p)
            return
        # The mutators below are scoped to ``space_id`` in SQL regardless;
        # this read only separates a cross-space attempt (WARNING) from a
        # benign replay against a terminal state (silent). It also hands
        # the follow-up seller-ownership check the row it needs.
        listing = await self._listing_in_space(event, post_id, space_id)
        if listing is None:
            return
        if listing.status is not BazaarStatus.ACTIVE:
            log_not_applied(
                event,
                what="bazaar listing",
                row_id=post_id,
                reason=f"already {listing.status.value}",
            )
            return
        # Only the seller settles their listing (sold / expired / cancelled
        # are all driven from the seller's household).
        if not await self._authorship.acts_for(event, space_id, listing.seller_user_id):
            if status_raw in ("expired", "sold") and _has_ended(listing.end_time):
                # Every household runs the expiry sweep over the listings it
                # mirrors; an older one still announces its own result. Each
                # applies the expiry locally anyway — this is noise, not an
                # attack on the listing.
                log_not_applied(
                    event,
                    what="bazaar listing",
                    row_id=post_id,
                    reason="expiry is announced by the seller's household",
                )
                return
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="bazaar listing",
                row_id=post_id,
                user_id=listing.seller_user_id,
            )
            return
        try:
            if status_raw == "sold":
                winner = str(p.get("winner_user_id") or "")
                price_raw = p.get("winning_price")
                if not winner or price_raw is None:
                    log.debug("BAZAAR_LISTING_UPDATED sold missing winner/price: %s", p)
                    return
                # The seller's own sale time (the column's SQLite shape), so
                # the listing's Ask-the-seller threads close here when
                # they close there.
                sold_at = announced_end(p.get("sold_at"), now=datetime.now(UTC))
                await self._bazaar_repo.mark_sold(
                    post_id,
                    space_id=space_id,
                    winner_user_id=winner,
                    winning_price=int(price_raw),
                    sold_at=sold_at.strftime("%Y-%m-%d %H:%M:%S"),
                )
                await self._close_pending_offers(post_id, winner)
            elif status_raw == "expired":
                await self._bazaar_repo.mark_expired(post_id, space_id=space_id)
            elif status_raw == "cancelled":
                # A withdrawal ends the listing when the seller withdrew it
                # (the payload's ``end_time``; on arrival from an older
                # household that sends none).
                ended = announced_end(p.get("end_time"), now=datetime.now(UTC))
                await self._bazaar_repo.mark_cancelled(
                    post_id, space_id=space_id, ended_at=ended.isoformat()
                )
            else:
                log.debug(
                    "BAZAAR_LISTING_UPDATED unknown status %r — skipping",
                    status_raw,
                )
        except Exception as exc:
            # ``mark_sold`` raises ValueError when the listing isn't
            # in the active state (replay / out-of-order); log + drop.
            log.debug(
                "BAZAAR_LISTING_UPDATED apply failed listing=%s: %s",
                post_id,
                exc,
                exc_info=True,
            )

    async def _on_bazaar_bid_placed(self, event: FederationEvent) -> None:
        """F7: persist a bid placed on a remote bidder's instance.

        The bid lives canonically on the seller's host but every member
        household mirrors the row so the SPA can render "current high
        bid" consistently. Idempotent — a replay matching an existing
        bid_id is dropped.
        """
        if self._bazaar_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        bid_id = str(p.get("bid_id") or "")
        listing_post_id = str(p.get("listing_post_id") or "")
        bidder = str(p.get("bidder_user_id") or "")
        amount_raw = p.get("amount")
        if not bid_id or not listing_post_id or not bidder or amount_raw is None:
            log.debug("BAZAAR_BID_PLACED missing required field: %s", p)
            return
        # Already-present? Drop silently.
        try:
            existing = await self._bazaar_repo.get_bid(bid_id)
        except Exception:
            log.debug(
                "SpaceContentInboundHandlers._on_bazaar_bid_placed: fail-soft error ignored",
                exc_info=True,
            )
            existing = None
        if existing is not None:
            return
        listing = await self._listing_in_space(event, listing_post_id, space_id)
        if listing is None:
            return
        if not await self._acts_for(event, space_id, bidder, "bid", bid_id):
            return
        try:
            await self._bazaar_repo.place_bid(
                BazaarBid(
                    id=bid_id,
                    listing_post_id=listing_post_id,
                    bidder_user_id=bidder,
                    amount=int(amount_raw),
                    # Never the sender's clock: created_at is the
                    # highest_bid tie-break, so a payload timestamp would
                    # let a household backdate its bid. The repo stamps
                    # arrival time for a falsy value (bazaar_repo.place_bid).
                    created_at="",
                    message=p.get("message"),
                ),
                space_id=space_id,
            )
        except Exception as exc:
            # Listing not yet persisted (race against F4 catch-up) or
            # the listing is no longer active — drop; the seller's
            # state of truth wins. The catch-up enqueue will eventually
            # re-converge if a sync runs.
            log.debug(
                "BAZAAR_BID_PLACED apply failed bid=%s listing=%s: %s",
                bid_id,
                listing_post_id,
                exc,
                exc_info=True,
            )
            return
        # The seller hears of it (on the seller's household — every other
        # one has nobody to tell) and open listings refresh.
        # ``origin_instance_id`` keeps the outbound bridge from echoing.
        refreshed = await self._bazaar_repo.get_listing(listing_post_id)
        await self._bus.publish(
            BazaarBidPlaced(
                listing_post_id=listing_post_id,
                seller_user_id=listing.seller_user_id,
                bidder_user_id=bidder,
                amount=int(amount_raw),
                new_end_time=(refreshed or listing).end_time,
                bid_id=bid_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_bazaar_offer_accepted(
        self,
        event: FederationEvent,
    ) -> None:
        """F7: mirror an offer acceptance on the bidder + every other
        member's local row.

        ``advance_bid`` moves the row to ``accepted`` — a bid only ever
        advances (``BID_STATES``), so an accept that crosses the bidder's
        withdrawal ends the same on every household whichever arrives
        first; the matching F8 BAZAAR_LISTING_UPDATED handler will fire
        separately and mark the listing sold via ``mark_sold``. Both are
        idempotent so the order doesn't matter.
        """
        if self._bazaar_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        bid_id = str(event.payload.get("bid_id") or "")
        if not bid_id:
            log.debug("BAZAAR_OFFER_ACCEPTED missing bid_id: %s", event.payload)
            return
        bid = await self._bazaar_repo.get_bid(bid_id)
        if bid is None:
            log.debug("BAZAAR_OFFER_ACCEPTED unknown bid %s", bid_id)
            return
        listing = await self._listing_in_space(event, bid.listing_post_id, space_id)
        if listing is None:
            return
        # Only the seller accepts an offer (``BazaarService.accept_offer``).
        if not await self._acts_for(
            event, space_id, listing.seller_user_id, "bazaar offer", bid_id
        ):
            return
        if not await self._bazaar_repo.advance_bid(
            bid_id, "accepted", space_id=space_id
        ):
            return  # a replay: accepted here already
        # The buyer hears of it on their own household.
        await self._bus.publish(
            BazaarOfferAccepted(
                listing_post_id=listing.post_id,
                seller_user_id=listing.seller_user_id,
                buyer_user_id=bid.bidder_user_id,
                price=bid.amount,
                bid_id=bid_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    # ─── Bazaar offers (v_73) ───────────────────────────────────────────

    async def _on_bazaar_offer_made(self, event: FederationEvent) -> None:
        """An offer on a listing one of OUR people sells, made on the
        offerer's household (v_73).

        The same rules as an auction bid: the offerer holds a live WRITER
        seat on the sending household (:meth:`SpaceAuthorship.acts_for` — a
        follower, a removed member or a name from another household is
        refused), the listing is active, takes offers and lives in this
        space. A protected offerer was refused where the offer was made
        (``BazaarService.make_offer``). Idempotent on ``offer_id``. The
        seller is told through the usual ``bazaar_bid_placed`` row, which
        a block or guardian block between the two withholds.
        """
        if self._bazaar_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        offer_id = str(p.get("offer_id") or "")
        listing_post_id = str(p.get("listing_post_id") or "")
        offerer = str(p.get("offerer_user_id") or "")
        amount_raw = p.get("amount")
        message = p.get("message") or None
        if (
            not offer_id
            or not listing_post_id
            or not offerer
            or not isinstance(amount_raw, int)
            or isinstance(amount_raw, bool)
            or amount_raw <= 0
            or (
                message is not None
                and (
                    not isinstance(message, str)
                    or len(message) > BAZAAR_OFFER_MESSAGE_MAX_CHARS
                )
            )
        ):
            log.debug(
                "BAZAAR_OFFER_MADE malformed payload from %s", event.from_instance
            )
            return
        if await self._bazaar_repo.get_offer(offer_id) is not None:
            log_not_applied(
                event, what="bazaar offer", row_id=offer_id, reason="already here"
            )
            return
        listing = await self._listing_in_space(event, listing_post_id, space_id)
        if listing is None:
            return
        if not await self._authorship.is_local_user(listing.seller_user_id):
            # Offers go to the seller's household only — another one has
            # no business keeping it.
            log.warning(
                "BAZAAR_OFFER_MADE from %s for listing %s whose seller is not "
                "ours — dropping",
                event.from_instance,
                listing_post_id,
            )
            return
        if (
            listing.status is not BazaarStatus.ACTIVE
            or listing.mode is BazaarMode.AUCTION
            or offerer == listing.seller_user_id
        ):
            log_not_applied(
                event,
                what="bazaar offer",
                row_id=offer_id,
                reason="listing takes no offers",
            )
            return
        if not await self._acts_for(event, space_id, offerer, "bazaar offer", offer_id):
            return
        try:
            await self._bazaar_repo.create_offer(
                BazaarOffer(
                    id=offer_id,
                    listing_post_id=listing_post_id,
                    offerer_user_id=offerer,
                    amount=amount_raw,
                    # Arrival time, never the sender's clock.
                    created_at=datetime.now(UTC).isoformat(),
                    message=message,
                )
            )
        except Exception as exc:
            log.debug(
                "BAZAAR_OFFER_MADE apply failed offer=%s: %s",
                offer_id,
                exc,
                exc_info=True,
            )
            return
        await self._bus.publish(
            BazaarBidPlaced(
                listing_post_id=listing_post_id,
                seller_user_id=listing.seller_user_id,
                bidder_user_id=offerer,
                amount=amount_raw,
                new_end_time=listing.end_time,
                space_id=space_id,
                message=message,
                offer_id=offer_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_bazaar_offer_updated(self, event: FederationEvent) -> None:
        """An offer's answer between the seller's and the offerer's
        household (v_73): ``accepted`` / ``rejected`` only from the
        seller's own household, for an offer one of OUR people made;
        ``withdrawn`` only from the offerer's own household, for an offer
        on a listing one of OUR people sells. The status machine
        (``pending`` → one terminal state) makes a replay a no-op.

        A rejection may carry the seller's ``reason`` (≤ 280 characters,
        kept for the offerer). Keyed on ``bid_id`` instead of ``offer_id``
        it is a declined auction bid (:meth:`_on_bazaar_bid_rejected`) or a
        withdrawn one (:meth:`_on_bazaar_bid_withdrawn`).
        """
        if self._bazaar_repo is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        p = event.payload
        offer_id = str(p.get("offer_id") or "")
        bid_id = str(p.get("bid_id") or "")
        status = str(p.get("status") or "")
        reason = p.get("reason") or None
        if (
            not (offer_id or bid_id)
            or status not in ("accepted", "rejected", "withdrawn")
            or (
                reason is not None
                and (
                    not isinstance(reason, str)
                    or len(reason) > BAZAAR_REJECT_REASON_MAX_CHARS
                )
            )
        ):
            log.debug(
                "BAZAAR_OFFER_UPDATED malformed payload from %s", event.from_instance
            )
            return
        if not offer_id:
            if status == "withdrawn":
                await self._on_bazaar_bid_withdrawn(event, space_id, bid_id)
            else:
                await self._on_bazaar_bid_rejected(
                    event, space_id, bid_id, status, reason
                )
            return
        offer = await self._bazaar_repo.get_offer(offer_id)
        if offer is None:
            log_not_applied(
                event, what="bazaar offer", row_id=offer_id, reason="no such offer"
            )
            return
        listing = await self._listing_in_space(event, offer.listing_post_id, space_id)
        if listing is None:
            return
        if status == "withdrawn":
            actor, ours = offer.offerer_user_id, listing.seller_user_id
        else:
            actor, ours = listing.seller_user_id, offer.offerer_user_id
        if not await self._authorship.is_local_user(ours):
            log.warning(
                "BAZAAR_OFFER_UPDATED from %s for offer %s that none of ours "
                "made or receives — dropping",
                event.from_instance,
                offer_id,
            )
            return
        # A change to a row the actor already owns: a seat demoted to
        # follower since keeps answering / withdrawing, as it may locally.
        if not await self._authorship.acts_for(event, space_id, actor, any_role=True):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="bazaar offer",
                row_id=offer_id,
                user_id=actor,
            )
            return
        try:
            await self._bazaar_repo.update_offer_status(
                offer_id, status, reason=reason if status == "rejected" else None
            )
        except (OfferStateError, KeyError) as exc:
            log_not_applied(
                event, what="bazaar offer", row_id=offer_id, reason=str(exc)
            )
            return
        if status == "accepted":
            # As on the seller's household: any other pending offer of
            # ours on it is over.
            await self._bazaar_repo.reject_other_pending_offers(
                listing.post_id, except_offer_id=offer_id
            )
            await self._bus.publish(
                BazaarOfferAccepted(
                    listing_post_id=listing.post_id,
                    seller_user_id=listing.seller_user_id,
                    buyer_user_id=offer.offerer_user_id,
                    price=offer.amount,
                    space_id=space_id,
                    offer_id=offer_id,
                    origin_instance_id=event.from_instance,
                )
            )
        elif status == "rejected":
            await self._bus.publish(
                BazaarOfferRejected(
                    listing_post_id=listing.post_id,
                    seller_user_id=listing.seller_user_id,
                    bidder_user_id=offer.offerer_user_id,
                    bid_id=offer_id,
                    reason=reason,
                    space_id=space_id,
                    offer_id=offer_id,
                    origin_instance_id=event.from_instance,
                )
            )
        else:
            await self._bus.publish(
                BazaarBidWithdrawn(
                    listing_post_id=listing.post_id,
                    seller_user_id=listing.seller_user_id,
                    bidder_user_id=offer.offerer_user_id,
                    bid_id=offer_id,
                    space_id=space_id,
                    offer_id=offer_id,
                    origin_instance_id=event.from_instance,
                )
            )

    async def _on_bazaar_bid_rejected(
        self,
        event: FederationEvent,
        space_id: str,
        bid_id: str,
        status: str,
        reason: str | None,
    ) -> None:
        """The seller declined a bid (``BAZAAR_OFFER_UPDATED`` keyed on
        ``bid_id``). Every member household mirrors the bid, so every one
        takes the decline — only from the household seating the listing's
        seller (a demoted seat still may, as for offers). The reason is
        kept only where the bidder is one of OUR people; the seller's
        household sends it to no one else. A bid only ever advances
        (``BID_STATES``: pending → withdrawn → declined → accepted): a
        decline takes effect on a pending bid and on one whose withdrawal
        crossed it on the way — every household ends on the decline,
        whichever of the two it heard first; an accepted bid outranks it,
        and a replay or a second decline can't swap the words.
        """
        assert self._bazaar_repo is not None
        if status != "rejected":
            log.debug(
                "BAZAAR_OFFER_UPDATED bid %s: %s is no bid answer", bid_id, status
            )
            return
        bid = await self._bazaar_repo.get_bid(bid_id)
        if bid is None:
            log_not_applied(
                event, what="bazaar bid", row_id=bid_id, reason="no such bid"
            )
            return
        listing = await self._listing_in_space(event, bid.listing_post_id, space_id)
        if listing is None:
            return
        if not await self._authorship.acts_for(
            event, space_id, listing.seller_user_id, any_role=True
        ):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="bazaar bid",
                row_id=bid_id,
                user_id=listing.seller_user_id,
            )
            return
        kept = (
            reason
            if reason and await self._authorship.is_local_user(bid.bidder_user_id)
            else None
        )
        if not await self._bazaar_repo.advance_bid(
            bid_id, "rejected", space_id=space_id, reason=kept
        ):
            log_not_applied(
                event, what="bazaar bid", row_id=bid_id, reason="already answered"
            )
            return
        # The bidder hears of it on their own household (the notification
        # gate drops it everywhere else); open listings refresh.
        await self._bus.publish(
            BazaarOfferRejected(
                listing_post_id=listing.post_id,
                seller_user_id=listing.seller_user_id,
                bidder_user_id=bid.bidder_user_id,
                bid_id=bid_id,
                reason=kept,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _on_bazaar_bid_withdrawn(
        self,
        event: FederationEvent,
        space_id: str,
        bid_id: str,
    ) -> None:
        """The bidder took a bid back (``BAZAAR_OFFER_UPDATED`` keyed on
        ``bid_id``, ``status: withdrawn``). Every member household mirrors
        the bid, so every one takes the withdrawal — only from the
        household seating the bidder (a seat demoted to follower since
        still may, as for an offer), on a listing still open here (active,
        before ``end_time`` — past it the high bid is the winner). A bid
        only ever advances (``BID_STATES``): a withdrawal takes effect on a
        pending bid only — a bid the seller declined or accepted outranks
        it, in whichever order they arrive, so a declined bid keeps the
        seller's answer and reason. A replay is a no-op. The high bid
        recomputes on its own (``highest_bid`` skips a withdrawn bid); the
        seller is not notified, open listings refresh.
        """
        assert self._bazaar_repo is not None
        bid = await self._bazaar_repo.get_bid(bid_id)
        if bid is None:
            log_not_applied(
                event, what="bazaar bid", row_id=bid_id, reason="no such bid"
            )
            return
        listing = await self._listing_in_space(event, bid.listing_post_id, space_id)
        if listing is None:
            return
        if not await self._authorship.acts_for(
            event, space_id, bid.bidder_user_id, any_role=True
        ):
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="bazaar bid",
                row_id=bid_id,
                user_id=bid.bidder_user_id,
            )
            return
        if not listing.is_open(datetime.now(UTC)):
            log_not_applied(
                event, what="bazaar bid", row_id=bid_id, reason="listing closed"
            )
            return
        if not await self._bazaar_repo.advance_bid(
            bid_id, "withdrawn", space_id=space_id
        ):
            log_not_applied(
                event, what="bazaar bid", row_id=bid_id, reason="already answered"
            )
            return
        await self._bus.publish(
            BazaarBidWithdrawn(
                listing_post_id=listing.post_id,
                seller_user_id=listing.seller_user_id,
                bidder_user_id=bid.bidder_user_id,
                bid_id=bid_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )

    async def _close_pending_offers(self, post_id: str, winner_user_id: str) -> None:
        """The seller's household sold ``post_id``: our people's offers on
        it are over — rejected, as the seller's household rejected them
        when it accepted another (``reject_other_pending_offers``; no
        notice there, none here). The winner's own offer is left for its
        ``BAZAAR_OFFER_UPDATED`` accept, whichever arrives first."""
        assert self._bazaar_repo is not None
        for offer in await self._bazaar_repo.list_offers_for_listing(
            post_id, status="pending"
        ):
            if offer.offerer_user_id == winner_user_id:
                continue
            try:
                await self._bazaar_repo.update_offer_status(offer.id, "rejected")
            except OfferStateError, KeyError:
                continue

    async def _listing_in_space(
        self,
        event: FederationEvent,
        post_id: str,
        space_id: str,
    ) -> BazaarListing | None:
        """The bazaar listing ``post_id`` when it lives in ``space_id``.

        ``None`` (logged) otherwise: unknown here is DEBUG — out-of-order
        delivery — another space is the cross-space WARNING. Not the space
        boundary itself (every bazaar mutator is scoped in SQL); it hands
        the seller to the ownership checks and separates the log levels.
        """
        assert self._bazaar_repo is not None
        listing = await self._bazaar_repo.get_listing(post_id)
        if listing is None:
            log_not_applied(
                event,
                what="bazaar listing",
                row_id=post_id,
                reason="no such listing here",
            )
            return None
        if listing.space_id != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="bazaar listing", row_id=post_id
            )
            return None
        return listing

    # ─── Authorship helpers ──────────────────────────────────────────────

    async def _acts_for(
        self,
        event: FederationEvent,
        space_id: str,
        user_id: str,
        what: str,
        row_id: str,
    ) -> bool:
        """Strict rule — ``user_id`` is seated on the sender (logged if not)."""
        if await self._authorship.acts_for(event, space_id, user_id):
            return True
        await self._authorship.hold_or_refuse(
            event, space_id=space_id, what=what, row_id=row_id, user_id=user_id
        )
        return False

    async def _held_answer(
        self, event_id: str, user_id: str, occurrence_at: str
    ) -> CalendarRSVP | None:
        """The answer held here for ``user_id`` on one occurrence."""
        return next(
            (
                r
                for r in await self._calendar_repo.list_rsvps(
                    event_id, occurrence_at=occurrence_at
                )
                if r.user_id == user_id
            ),
            None,
        )

    async def _answer_stamp_from(
        self,
        event: FederationEvent,
        space_id: str,
        user_id: str,
        sent: str,
        held: CalendarRSVP | None,
    ) -> str:
        """The stamp a peer's write on ``user_id``'s answer is applied with
        (``answer_supersedes``). From the person's own household: as sent
        (within the ±300 s clock-skew allowance). Any other write — an
        organiser settling a request, a household promoting a waitlist
        (:meth:`_rsvp_allowed`) — is authorised by the transition, not by
        its stamp: it is applied one microsecond after the answer held here
        (``answer_stamp_settling``, what its sender stamped too), never
        above what was sent. Every household stores the same stamp, so a
        third party can't pin a member's answer (Fable L1), a delayed settle
        stays older than a newer answer (F2), and a later promotion stamped
        by another clock never splits households (N1)."""
        if await self._authorship.acts_for(event, space_id, user_id):
            return sent
        now = datetime.now(UTC)
        stamp = datetime.fromisoformat(answer_stamp(sent, now=now))
        settling = datetime.fromisoformat(
            answer_stamp_settling(held.updated_at if held else None, now=now)
        )
        return min(stamp, settling).isoformat()

    async def _rsvp_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        event_id: str,
        user_id: str,
        occurrence_at: str,
        new_status: str,
        held: CalendarRSVP | None,
    ) -> bool:
        """May the sender set ``user_id``'s RSVP to ``new_status``? ``held``
        is the answer held here for them, read once by the caller (the same
        read the settle's stamp is taken from).

        The user's own household always may. Two transitions of somebody
        ELSE's RSVP are legitimate too, because the calendar service makes
        them on another household's behalf (``SpaceCalendarService``):

        * **settling a request** on a capacity-limited event —
          ``requested`` → ``going`` / ``waitlist`` (approve) or → removed
          (deny) — by the event creator's household or a moderator, the
          federated form of the route's "event creator or space admin"
          gate;
        * **waitlist promotion** — ``waitlist`` → ``going`` when a seat is
          free here — by any writer household, since the household whose
          member dropped out is the one that promotes
          (``_auto_promote_waitlist``).

        Anything else naming somebody else's member is refused.
        """
        if await self._authorship.acts_for(event, space_id, user_id):
            return True
        got = await self._calendar_repo.get_event(event_id)
        if got is not None and got[0] == space_id:
            cal = got[1]
            current = held.status if held is not None else None
            if (
                current == RSVPStatus.REQUESTED
                and new_status
                in (
                    RSVPStatus.GOING,
                    RSVPStatus.WAITLIST,
                    "removed",
                )
                and (
                    await self._authorship.acts_for(event, space_id, cal.created_by)
                    or await self._authorship.has_content_authority(event, space_id)
                )
            ):
                return True
            if (
                current == RSVPStatus.WAITLIST
                and new_status == RSVPStatus.GOING
                and cal.capacity is not None
            ):
                going = sum(
                    1
                    for r in await self._calendar_repo.list_rsvps(
                        event_id, occurrence_at=occurrence_at
                    )
                    if r.status == RSVPStatus.GOING
                )
                if going < cal.capacity and await self._authorship.writes_here(
                    event, space_id
                ):
                    return True
        await self._authorship.hold_or_refuse(
            event, space_id=space_id, what="RSVP", row_id=event_id, user_id=user_id
        )
        return False

    async def _post_in_space(
        self,
        event: FederationEvent,
        space_id: str,
        post_id: str,
        *,
        what: str,
    ) -> Post | None:
        """The space post ``post_id`` when it lives in ``space_id`` (logged
        otherwise — unknown is DEBUG, another space is WARNING)."""
        got = await self._post_repo.get(post_id)
        if got is None:
            log_not_applied(
                event, what=what, row_id=post_id, reason="no such post here"
            )
            return None
        row_space, post = got
        if row_space != space_id:
            log_cross_space_refusal(event, space_id=space_id, what=what, row_id=post_id)
            return None
        return post

    def _system_post_refused(
        self, event: FederationEvent, space_id: str, anchor: Post, *, what: str
    ) -> bool:
        """A poll / schedule poll belongs to a PERSON's post. A system (bot)
        post has no author's household: ``may_author`` admits the system
        author from any sender (any household may relay a bot's post), so
        without this any member household could hang a poll on a bot post."""
        if anchor.author != SYSTEM_AUTHOR:
            return False
        self._authorship.log_refusal(
            event, space_id=space_id, what=what, row_id=anchor.id, user_id=anchor.author
        )
        return True

    async def _post_owner_acts(
        self,
        event: FederationEvent,
        space_id: str,
        post_id: str,
        *,
        what: str,
    ) -> bool:
        """Owner-only state change on a post (close / finalise a poll)."""
        post = await self._post_in_space(event, space_id, post_id, what=what)
        if post is None:
            return False
        return await self._acts_for(event, space_id, post.author, what, post_id)

    @staticmethod
    def _bound_id_refused(
        event: FederationEvent,
        kind: str,
        row_id: str,
        space_id: str,
        owner_user_id: str,
    ) -> bool:
        """A new row's owner-bound id (v_36) names somebody else — refuse.

        Only a row we do not hold yet is checked: an edit of a collaborative
        row keeps the stored attribution whatever the payload claims.
        """
        return owner_bound_id_refused(
            kind,
            row_id,
            space_id=space_id,
            owner_user_id=owner_user_id,
            context=f"{event.event_type} from {event.from_instance}",
        )

    async def _collaborative_write_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        *,
        what: str,
        row_id: str,
        feature: str,
        action: ContentAction,
        claimed_author: str = "",
        row_owner: str = "",
    ) -> bool:
        """Tasks / task lists / pages / stickies / calendar events: any
        writer household edits; a new row's claimed author must be the
        sender's (or relayed by the host). Then the space's ``feature``
        access level must admit the payload's ``actor_user_id`` (v_42,
        :meth:`SpaceAuthorship.access_admits`)."""
        if not await self._authorship_allows(
            event, space_id, what=what, row_id=row_id, claimed_author=claimed_author
        ):
            return False
        return await self._authorship.access_admits(
            event,
            space_id,
            feature,
            action,
            actor=payload_actor(event),
            row_owner=row_owner,
        )

    async def _authorship_allows(
        self,
        event: FederationEvent,
        space_id: str,
        *,
        what: str,
        row_id: str,
        claimed_author: str,
    ) -> bool:
        if claimed_author:
            if await self._authorship.may_author(event, space_id, claimed_author):
                return True
            await self._authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what=what,
                row_id=row_id,
                user_id=claimed_author,
            )
            return False
        if await self._authorship.writes_here(event, space_id):
            return True
        log.warning(
            "%s from %s: %s %s in space %s — the sending household holds no "
            "writer seat here; refusing the write",
            event.event_type,
            event.from_instance,
            what,
            row_id,
            space_id,
        )
        return False

    async def _zone_write_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        zone_id: str,
    ) -> bool:
        """Zones are admin-only locally (``SpaceZoneService``): the host or
        a household holding a live admin seat."""
        if await self._authorship.is_admin_household(event, space_id):
            return True
        log.warning(
            "%s from %s: zone %s in space %s — the sending household does not "
            "moderate this space; refusing the write",
            event.event_type,
            event.from_instance,
            zone_id,
            space_id,
        )
        return False

    async def _timetable_write_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        timetable_id: str,
        user_id: str,
    ) -> bool:
        """Timetables are owner / admin-only locally
        (``SpaceTimetableService``): the sending household must moderate the
        space (the host, or a live admin seat), and the user the write is
        recorded as must be a moderator seated on it — never a plain member
        of an admin household, another household's admin, or a banned user
        (:meth:`SpaceAuthorship.admin_as`)."""
        if not await self._authorship.is_admin_household(event, space_id):
            log.warning(
                "%s from %s: timetable %s in space %s — the sending household "
                "does not moderate this space; refusing the write",
                event.event_type,
                event.from_instance,
                timetable_id,
                space_id,
            )
            return False
        if await self._authorship.admin_as(event, space_id, user_id):
            return True
        log.warning(
            "%s from %s: timetable %s in space %s is recorded as %r, who is "
            "not a moderator seated on the sending household — refusing the "
            "write",
            event.event_type,
            event.from_instance,
            timetable_id,
            space_id,
            user_id,
        )
        return False


#: Upper bound on a row id read from a delete payload (the domain's id cap).
_MAX_ROW_ID = 64


def _gallery_item_patch(payload: dict) -> dict | None:
    """The ``caption`` / ``taken_at`` columns a ``SPACE_GALLERY_ITEM_UPDATED``
    sets — only for keys the payload carries — under the local edit rules
    (``GalleryService.update_item``), or ``None`` when one is invalid."""
    patch: dict = {}
    if "caption" in payload:
        caption = payload.get("caption")
        if caption is not None and not isinstance(caption, str):
            return None
        text = (caption or "").strip()
        if len(text) > CAPTION_MAX:
            return None
        patch["caption"] = text or None
    if "taken_at" in payload:
        taken_at = payload.get("taken_at")
        if taken_at is not None and not isinstance(taken_at, str):
            return None
        try:
            patch["taken_at"] = valid_taken_day(taken_at)
        except ValueError:
            return None
    return patch


def _album_text_ok(name: str, description: object) -> bool:
    """The limits ``GalleryService`` enforces on a local album, for the wire."""
    if len(name) > NAME_MAX:
        return False
    if description is None:
        return True
    return isinstance(description, str) and len(description) <= DESCRIPTION_MAX


def _assignee_owner(existing: Task, incoming: Task, actor: str | None) -> str:
    """The owner an inbound task edit is judged against: the held row's
    creator — or the named actor, when they are one of the HELD row's
    assignees and the edit changes nothing but status / position (the
    local rule, ``SpaceTaskService.update_task``)."""
    if (
        actor
        and actor in (existing.assignees or ())
        and replace(
            incoming,
            status=existing.status,
            position=existing.position,
            updated_at=existing.updated_at,
        )
        == existing
    ):
        return actor
    return existing.created_by


def _deleter(event: FederationEvent) -> str:
    """Who authorised a delete, for a list, task or page tombstone's
    ``deleted_by``: the approver of a reviewed (v_43) delete, else the
    payload's actor (v_42), else nobody. A replay of the tombstone names this user, so it passes
    the space's level wherever the live delete did."""
    block = event.payload.get(MODERATION_BLOCK_KEY)
    if isinstance(block, dict):
        approver = block.get("approved_by")
        if isinstance(approver, str) and approver:
            return approver
    return payload_actor(event) or ""
