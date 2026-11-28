"""Outbound federation bridge for space-feed posts.

Subscribes to :class:`SpacePostCreated` / :class:`PostEdited` /
:class:`PostDeleted` (when scoped to a space) and broadcasts the
corresponding ``SPACE_POST_*`` federation event to every household
that has a member in the space — direct delivery when the peer is
paired CONFIRMED, mesh-routed under ``SPACE_ROUTED`` when not.

Before this service, ``SpacePostCreated`` was only consumed by
local bridges (HA, realtime WS, search indexer, system-album); the
federation outbound for the post never fired, so a remote member
on another household never saw posts in spaces they belonged to.
:mod:`socialhome.services.federation_inbound_service` already
had the inbound half wired (``_on_space_post_created`` saves to
``space_posts`` on receive); the missing outbound is what this
module supplies.

Membership-gating is handled by
:meth:`FederationService.broadcast_to_space_members` — it queries
``space_instances`` for the broadcast set, so non-member relays
never receive the envelope directly. Mesh-routed delivery to a
non-paired member wraps in ``SPACE_ROUTED`` so the intermediate
relay sees only opaque ciphertext (§D1b transport rule, see
CLAUDE.md "Encryption-First Rule").
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..domain.events import (
    CommentAdded,
    CommentDeleted,
    CommentUpdated,
    PostDeleted,
    PostEdited,
    PostReactionChanged,
    SpacePostCreated,
)
from ..domain.federation import FederationEventType
from ..domain.federation_capabilities import FederationCapability
from ..domain.post import post_to_wire_dict
from ..domain.space import PUBLIC_SPACE_TIERS, SpaceType
from ..domain.space_item import (
    CHANNEL_SENT_FIELD,
    ITEM_TYPE_COMMENT,
    ITEM_TYPE_COMMENT_DELETE,
    ITEM_TYPE_COMMENT_EDIT,
    ITEM_TYPE_POST,
    ITEM_TYPE_POST_DELETE,
    ITEM_TYPE_POST_EDIT,
    ITEM_TYPE_REACTION_ADD,
    ITEM_TYPE_REACTION_REMOVE,
)
from ..domain.space_media_fields import item_media_urls
from ..federation.host_equivalence import serves_as_host
from ..infrastructure.event_bus import EventBus
from .file_hashes_sender import FileHashesMixin
from .moderation_release import current_release, with_release
from .space_item_author import build_signed_item_inner
from .space_media_refs import SpaceMediaRefsMixin
from .space_public_author import build_signed_author_inner

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..domain.file_hashes import FileHash
    from ..domain.post import Post
    from ..federation.federation_service import FederationService
    from ..repositories.space_repo import AbstractSpaceRepo
    from ..repositories.user_repo import AbstractUserRepo
    from .gfs_member_publish_service import GfsMemberPublishService
    from .space_media_sync_service import SpaceMediaSyncService
    from .space_writer_cert_service import SpaceWriterCertService

log = logging.getLogger(__name__)


class SpacePostOutbound(SpaceMediaRefsMixin, FileHashesMixin):
    """Bus-event → federation broadcaster for space posts."""

    __slots__ = (
        "_bus",
        "_federation",
        "_federation_repo",
        "_file_hasher",
        "_media_gfs",
        "_media_sync",
        "_member_gfs",
        "_on_gfs_post",
        "_own_identity_seed",
        "_own_instance_id",
        "_own_instance_pk",
        "_spaces",
        "_users",
        "_writer_certs",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        federation_service: FederationService,
        space_repo: AbstractSpaceRepo,
        user_repo: AbstractUserRepo,
        media_sync: SpaceMediaSyncService | None = None,
        federation_repo=None,
    ) -> None:
        self._bus = bus
        self._federation = federation_service
        self._spaces = space_repo
        self._users = user_repo
        #: Identity for the per-author relay-hint signature. Empty until
        #: :meth:`attach_identity` wires the real instance id / pubkey /
        #: seed (mirrors :class:`SpacePublicOutbound`). Without it the
        #: ``public_relay`` hint is omitted and the normal broadcast still
        #: fires.
        self._own_instance_id: str = ""
        self._own_instance_pk: bytes = b""
        self._own_identity_seed: bytes = b""
        #: v_49 — when wired, the relay hint carries this household's writer
        #: cert for the current epoch (a seed holder re-checks + re-stamps it).
        self._writer_certs: SpaceWriterCertService | None = None
        #: v_49 — when wired, a non-seed-holding writer household publishes
        #: its own public/global post to the GFS itself (anonymously).
        self._member_gfs: GfsMemberPublishService | None = None
        #: ``(space_id, post_id)`` once a GFS took our post (the sync
        #: status: it is no longer "Not sent yet").
        self._on_gfs_post: Callable[[str, str], None] | None = None
        #: Optional — when wired, ``SPACE_POST_CREATED`` broadcasts
        #: are followed by per-peer outbox enqueues for every
        #: referenced media URL. The sync service's scheduler reads
        #: rows lazily, chunks files > 1 MiB, retries with
        #: exponential backoff. Without it the receiver's
        #: ``<img src>`` 404s because only the URL string federates.
        self._media_sync = media_sync
        #: v_80 — when wired, the post's pictures reach households that read
        #: the space through a GFS (link-joined members, followers) as a
        #: ``media_refs`` descriptor + one upload per GFS.
        self._media_gfs = None
        #: v_85 — every file of a post / comment rides with its SHA-256.
        self._file_hasher = None
        #: Needed to enumerate the broadcast set (every member
        #: household) for the media outbox. Optional — when ``None``
        #: the media fan-out is a no-op.
        self._federation_repo = federation_repo
        self._bus.subscribe(SpacePostCreated, self._on_space_post_created)
        self._bus.subscribe(PostEdited, self._on_post_edited)
        self._bus.subscribe(PostDeleted, self._on_post_deleted)
        # #117 followup — same gap on comments. ``CommentAdded`` /
        # ``CommentUpdated`` / ``CommentDeleted`` already carry
        # ``space_id`` (unlike the post-level events), so we can
        # gate-and-federate cleanly here.
        self._bus.subscribe(CommentAdded, self._on_comment_added)
        self._bus.subscribe(CommentUpdated, self._on_comment_updated)
        self._bus.subscribe(CommentDeleted, self._on_comment_deleted)
        # A local user's space reaction: v_93 to every member household,
        # and (v_49) over the member relay where the space has one.
        self._bus.subscribe(PostReactionChanged, self._on_reaction_changed)

    def attach_writer_certs(self, writer_certs: SpaceWriterCertService) -> None:
        """Wire the v_49 writer-cert holder for the relay hint."""
        self._writer_certs = writer_certs

    def attach_member_gfs(
        self,
        member_gfs: GfsMemberPublishService,
        *,
        on_published: Callable[[str, str], None] | None = None,
    ) -> None:
        """Wire the v_49 member publisher; *on_published* is told
        ``(space_id, post_id)`` once a GFS took one of our posts."""
        self._member_gfs = member_gfs
        self._on_gfs_post = on_published

    def attach_identity(
        self,
        *,
        own_instance_id: str,
        own_instance_public_key: bytes,
        own_identity_seed: bytes,
    ) -> None:
        """Wire this household's identity so the member broadcast can carry a
        pre-signed ``public_relay`` author hint (mirrors
        :meth:`SpacePublicOutbound.attach_identity`)."""
        self._own_instance_id = own_instance_id
        self._own_instance_pk = own_instance_public_key
        self._own_identity_seed = own_identity_seed

    async def _channel_sends(self, space_id: str, author_user_id: str) -> bool:
        """Whether our post in *space_id* goes on the space's opaque
        channel ourselves — v_97: in every GFS space, as one space item
        through the durable queue, whoever the author is. Never raises."""
        return await self._gfs_space(space_id)

    async def _hosts_gfs_space(self, space_id: str) -> bool:
        """Owner 2026-11-28 (F6): whether we act as *space_id*'s host
        (``serves_as_host``: its owner or a delegated admin serving as host)
        and it is a GFS space — then a follower's own delete that reached us
        off the channel goes on it as one item. The follower sends it to
        every acting host (1-2), so at most that many items; a second is a
        no-op on every seat. Only an authenticated, seated follower
        household triggers it, never the GFS. Never raises."""
        if not await self._gfs_space(space_id):
            return False
        try:
            space = await self._spaces.get(space_id)
            return await serves_as_host(
                self._spaces, space, own_instance_id=self._own_instance_id
            )
        except Exception:
            log.exception("host check failed for space=%s", space_id)
            return False

    async def _gfs_space(self, space_id: str | None) -> bool:
        """Whether *space_id* is a GFS space here (v_97): its posts and
        comments go as space items through the durable queue
        (``broadcast_to_space_members`` → the item sealer), never the v1
        channel publish. Never raises."""
        if self._member_gfs is None or not space_id:
            return False
        try:
            return bool(await self._member_gfs.channel_space(space_id))
        except Exception:
            log.exception("channel check failed for space=%s", space_id)
            return False

    async def _schedule_gfs_publish(
        self, space_id: str, post: Post, *, media_refs: dict | None = None
    ) -> None:
        """Build the GFS inner of our own post and hand it to the member
        publisher's background queue (v_49). ``media_refs``
        (v_80) rides the inner under the author's separate signature over
        the descriptor (``media_refs_sig`` — not part of the main author
        bytes), so followers find the pictures in their GFS's media cache and
        nobody re-publishing the inner can swap them. Never raises."""
        assert self._member_gfs is not None
        try:
            author = await self._users.get_by_user_id(post.author)
            if author is None:
                return
            inner = build_signed_author_inner(
                post=post,
                space_id=space_id,
                author_username=author.username,
                author_pk=self._own_instance_pk,
                author_identity_seed=self._own_identity_seed,
                origin_instance_id=self._own_instance_id,
                author_identity_anchor=author.identity_anchor,
                item_type=ITEM_TYPE_POST,
                item_target=post.id,
                media_refs=media_refs,
                # One name on every path for the post's files.
                file_hashes=await self._file_hashes_of(item_media_urls("posts", post)),
            )
            self._member_gfs.schedule_post(
                space_id,
                post.author,
                inner,
                on_published=self._gfs_took(space_id, post.id),
            )
        except Exception:
            log.exception(
                "member GFS publish could not be scheduled for space=%s post=%s",
                space_id,
                post.id,
            )

    def _gfs_took(
        self, space_id: str, post_id: str
    ) -> Callable[[], Awaitable[None]] | None:
        """The member publisher's ``on_published`` for one post: tell
        :attr:`_on_gfs_post` (``None`` when nobody listens)."""
        note = self._on_gfs_post
        if note is None:
            return None

        async def _took() -> None:
            note(space_id, post_id)

        return _took

    # ── v_49 member publish of comments, reactions, own edits / deletes ──

    async def _member_publishable(self, space_id: str | None) -> bool:
        """A local write in ``space_id`` may go over the member relay: a
        PUBLIC/GLOBAL space that admits followers, with our identity and
        the member publisher wired. The publisher then decides by our cert
        whether THIS author may publish THIS item (else the host path)."""
        if (
            not space_id
            or self._member_gfs is None
            or not (
                self._own_instance_id
                and self._own_instance_pk
                and self._own_identity_seed
            )
        ):
            return False
        if await self._gfs_space(space_id):
            # v_97 — a GFS space's write is ONE space item in the durable
            # queue (the broadcast's item sealer): no v1 channel copy.
            return False
        space = await self._spaces.get(space_id)
        if space is None:
            return False
        if space.space_type in PUBLIC_SPACE_TIERS and bool(
            space.features.allow_subscribers
        ):
            return True
        # v_51 — a private space with an opaque connection-server channel.
        return await self._member_gfs.channel_space(space_id)

    async def _schedule_item(
        self,
        space_id: str,
        author_user_id: str,
        item_type: str,
        *,
        target: str,
        post_id: str,
        ts: str | None = None,
        file_hashes: Mapping[str, FileHash] | None = None,
        **fields: str | None,
    ) -> None:
        """Sign a generic item inner for our own user and hand it to the
        member publisher's background queue. ``ts``: the item's signed stamp
        when the caller already fixed one (default: now). Never raises."""
        assert self._member_gfs is not None
        try:
            author = await self._users.get_by_user_id(author_user_id)
            if author is None:
                return
            inner = build_signed_item_inner(
                item_type=item_type,
                item_target=target,
                space_id=space_id,
                post_id=post_id,
                author_user_id=author_user_id,
                author_username=author.username,
                author_pk=self._own_instance_pk,
                author_identity_seed=self._own_identity_seed,
                origin_instance_id=self._own_instance_id,
                author_identity_anchor=author.identity_anchor,
                ts=ts or datetime.now(UTC).isoformat(),
                file_hashes=file_hashes,
                **fields,
            )
            self._member_gfs.schedule_item(space_id, author_user_id, item_type, inner)
        except Exception:
            log.exception(
                "member GFS %s could not be scheduled for space=%s target=%s",
                item_type,
                space_id,
                target,
            )

    async def _schedule_post_edit(
        self, space_id: str, post: Post, *, edited_at: str | None = None
    ) -> None:
        """The author's edit as a signed snapshot of the edited post plus its
        signed ``edited_at`` (receivers keep the newest). Never raises."""
        assert self._member_gfs is not None
        try:
            author = await self._users.get_by_user_id(post.author)
            if author is None:
                return
            # v_80 — an edit can overtake its create at a follower and then
            # IS the post: it carries the signed descriptor too (uploads
            # already stored are not repeated).
            media_plan = await self._plan_media_refs(
                space_id,
                item_media_urls("posts", post),
                item_id=post.id,
                followers=True,
                author_user_id=post.author,
            )
            inner = build_signed_author_inner(
                post=post,
                space_id=space_id,
                author_username=author.username,
                author_pk=self._own_instance_pk,
                author_identity_seed=self._own_identity_seed,
                origin_instance_id=self._own_instance_id,
                author_identity_anchor=author.identity_anchor,
                item_type=ITEM_TYPE_POST_EDIT,
                item_target=post.id,
                edited_at=edited_at or datetime.now(UTC).isoformat(),
                media_refs=media_plan.wire() if media_plan is not None else None,
                file_hashes=await self._file_hashes_of(item_media_urls("posts", post)),
            )
            await self._upload_media(media_plan, author_user_id=post.author)
            self._member_gfs.schedule_item(
                space_id, post.author, ITEM_TYPE_POST_EDIT, inner
            )
        except Exception:
            log.exception(
                "member GFS post edit could not be scheduled for space=%s post=%s",
                space_id,
                post.id,
            )

    async def _on_reaction_changed(self, event: PostReactionChanged) -> None:
        """A local user's reaction on a space post, added or removed.

        v_93: the delta goes to every member household
        (``SPACE_POST_REACTION``; one at an older version is skipped — it
        keeps showing its own people's reactions). Where the space is also
        read through a GFS, the v_49 ``space_item`` follows as before. Both
        carry the event's own time, so a household that gets both applies
        one. Never an inbound reaction (no echo), never a household post.
        """
        if (
            event.origin_instance_id is not None
            or not event.reactor_user_id
            or not event.space_id
        ):
            return
        at = event.occurred_at.astimezone(UTC).isoformat()
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_POST_REACTION,
                {
                    "space_id": event.space_id,
                    "post_id": event.post.id,
                    "user_id": event.reactor_user_id,
                    "emoji": event.emoji,
                    "action": "add" if event.added else "remove",
                    "at": at,
                },
                min_proto_version=FederationCapability.MIN_FOR_SPACE_POST_REACTIONS,
            )
        except Exception:
            log.exception(
                "SPACE_POST_REACTION broadcast failed for space=%s post=%s",
                event.space_id,
                event.post.id,
            )
        if not await self._member_publishable(event.space_id):
            return
        await self._schedule_item(
            event.space_id,
            event.reactor_user_id,
            ITEM_TYPE_REACTION_ADD if event.added else ITEM_TYPE_REACTION_REMOVE,
            target=event.post.id,
            post_id=event.post.id,
            ts=at,
            emoji=event.emoji,
        )

    async def _on_space_post_created(self, event: SpacePostCreated) -> None:
        """Fan ``SPACE_POST_CREATED`` to every member household.

        The payload mirrors what
        :meth:`FederationInboundService._post_from_payload` expects —
        adding fields here without a matching receiver-side change
        is harmless (older peers ignore extras).
        """
        post = event.post
        # Local source-of-truth fires bus events for both household
        # feed posts (no space_id) AND space posts. Federation here is
        # only for space-scoped rows.
        if not event.space_id:
            return
        # ``origin_instance_id`` is None when the bus event came from
        # a local POST (the SPA's ``/api/spaces/{id}/posts``);
        # populated when ``federation_inbound_service`` re-published
        # after receiving SPACE_POST_CREATED. Re-broadcasting an
        # inbound-driven event would create a federation loop:
        # peer → us → peer → us → … Skip the publish.
        if event.origin_instance_id is not None:
            return
        # Calendar-event posts are derived locally on every household by
        # :class:`CalendarFeedBridge` from the federated
        # ``SPACE_CALENDAR_EVENT_CREATED`` envelope. Federating the
        # bridge's ``SpacePostCreated`` would deliver a *second* post id
        # to peers (their bridge already minted one with the
        # deterministic ``linked_event_id`` and the peer's outbound
        # then re-federates that one back to us), so the originator
        # ends up with two feed cards for one calendar event. Skip the
        # broadcast — the calendar event is the source of truth on the
        # wire and the bridge is the source of truth in each peer's DB.
        #
        # The one linked post that IS federated: an announce card released
        # from the moderation queue (v_43). No household's bridge mints that
        # card (its creator could not post straight away), so the approval
        # is the only source of it — it carries the event link. A bridge
        # card minted while an approved EVENT is applied stays local like
        # any other (it has no ``approved_by``).
        release = current_release()
        if post.linked_event_id is not None and (
            release is None or event.approved_by is None
        ):
            return
        # The post itself in the one shape a resume replays too
        # (``post_to_wire_dict``), plus v_42: who made the write — receivers
        # check it against the space's ``posts`` access level. A create's
        # actor is its author — a release from the moderation queue too
        # (v_43: the approver is named in the approval block instead); a
        # v_42 host's release named the approver here.
        payload: dict = {
            **post_to_wire_dict(post, event.space_id),
            "actor_user_id": (
                post.author if release is not None else event.approved_by or post.author
            ),
        }
        # Attach a pre-signed relay hint so the space's owner can relay this
        # public/global post to the GFS subscribers
        # (remote-author relay). Built only for a public/global space + a local
        # author we can sign for; private spaces never relay to the GFS. A
        # public/global space that allows no subscribers is listed for
        # discovery but is NOT publicly readable, so its GFS relay is dead
        # (see ``space_public_outbound``) — don't sign or ship a hint nothing
        # may use. Members are unaffected: they are fanned out below over
        # ``space_instances`` by ``broadcast_to_space_members``, which never
        # consults the hint.
        space = await self._spaces.get(event.space_id)
        relayable = bool(
            space is not None
            and space.space_type in PUBLIC_SPACE_TIERS
            # v_96 — a global space's channel carries its content to members
            # and followers alike, whatever ``allow_subscribers`` says: the
            # host needs the hint to put a post on the channel that its
            # author could not.
            and (
                space.features.allow_subscribers or space.space_type is SpaceType.GLOBAL
            )
            and self._own_instance_id
            and self._own_instance_pk
            and self._own_identity_seed
        )
        # v_80 / v_97 — in a GFS space every household gets the pictures as
        # a ``media_refs`` descriptor on the one shared payload (and inside
        # the relayed inner) — planned first, because the author signs the
        # descriptor there (a separate ``media_refs_sig``, not in the main
        # author bytes).
        media_urls = item_media_urls("posts", post)
        media_plan = await self._plan_media_refs(
            event.space_id,
            media_urls,
            item_id=post.id,
            followers=relayable,
            author_user_id=post.author,
        )
        media_refs = media_plan.wire() if media_plan is not None else None
        if relayable:
            author = await self._users.get_by_user_id(post.author)
            if author is not None:
                payload["public_relay"] = build_signed_author_inner(
                    post=post,
                    space_id=event.space_id,
                    author_username=author.username,
                    author_pk=self._own_instance_pk,
                    author_identity_seed=self._own_identity_seed,
                    origin_instance_id=self._own_instance_id,
                    # Carry the immutable uuid anchor so a seed-holding relay's
                    # self-cert survives a later username change. Passed raw —
                    # the builder normalises a legacy username-anchored row
                    # (``anchor == username``, the 0041 backfill) to "absent"
                    # so its signed bytes stay v_25-compatible.
                    author_identity_anchor=author.identity_anchor,
                    media_refs=media_refs,
                    file_hashes=await self._file_hashes_of(media_urls),
                )
                # v_49 — our household's writer cert, outside the author
                # signature (it authenticates itself against the space key).
                # Absent → the owner relays it on its own authority, as
                # for a pre-v_49 author.
                if self._writer_certs is not None:
                    try:
                        cert = await self._writer_certs.current_own_cert_wire(
                            event.space_id
                        )
                    except Exception:
                        log.exception(
                            "public_relay: writer cert lookup failed for %s",
                            event.space_id,
                        )
                        cert = None
                    if cert is not None:
                        payload["public_relay"]["writer_cert"] = cert
                # v_96 — we put this post on the space's channel ourselves:
                # the host then does not put it there again (it does for a
                # post without the mark). Outside the author signature,
                # inside the encrypted payload; it only ever stops a copy.
                if await self._channel_sends(event.space_id, post.author):
                    payload["public_relay"][CHANNEL_SENT_FIELD] = True
        with_release(payload)
        payload = await self._with_file_hashes(payload, media_urls)
        payload = self._with_media_refs(payload, media_plan)
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_POST_CREATED,
                payload,
            )
        except Exception:
            log.exception(
                "SPACE_POST_CREATED broadcast failed for space=%s post=%s",
                event.space_id,
                post.id,
            )
        # v_49 — trusted member publish: hand our own post to the member
        # publisher, which publishes it to each capable connection server in
        # the BACKGROUND (post creation never waits on a GFS). The host keeps
        # relaying the post as before — older followers only read the host's
        # copy — and receivers dedupe the two by post id. The GFS copy
        # carries its own inner, with the real item type and target bound
        # inside the author signature.
        if (
            self._member_gfs is not None
            and "public_relay" in payload
            # v_97 — a GFS space's post went as ONE space item in the
            # durable queue (the broadcast above): no v1 channel copy.
            and not await self._gfs_space(event.space_id)
        ):
            await self._schedule_gfs_publish(
                event.space_id, post, media_refs=media_refs
            )
        await self._upload_media(media_plan, author_user_id=post.author)
        # Hand off the bytes-federation to SpaceMediaSyncService.
        # SPACE_POST_CREATED carries only the URL strings; without
        # the outbox-driven SPACE_MEDIA_BLOB stream the receiver's
        # ``<img src>`` 404s because the file only lives on the
        # sender's media path. Outbox enqueues happen post-broadcast
        # so the receiver always gets the post metadata first.
        if (
            self._media_sync is not None
            and self._federation_repo is not None
            and media_urls
        ):
            try:
                targets = await self._federation_repo.list_member_instance_ids(
                    event.space_id,
                )
            except Exception:
                log.exception(
                    "SPACE_MEDIA_BLOB enqueue: list peers failed for space=%s post=%s",
                    event.space_id,
                    post.id,
                )
                return
            own = getattr(self._federation, "_own_instance_id", "") or ""
            targets = [t for t in targets if t and t != own]
            if targets:
                try:
                    await self._media_sync.enqueue_for_post(
                        post_id=post.id,
                        target_instance_ids=targets,
                        media_urls=media_urls,
                        space_id=event.space_id,
                    )
                except Exception:
                    log.exception(
                        "SPACE_MEDIA_BLOB enqueue failed for space=%s post=%s",
                        event.space_id,
                        post.id,
                    )

    async def _on_post_edited(self, event: PostEdited) -> None:
        # ``space_id`` is set by the space-edit path in space_service;
        # household-feed edits leave it ``None`` and stay local.
        if not event.space_id:
            return
        if event.origin_instance_id is not None:
            return
        # Same source-of-truth rule as ``_on_space_post_created``:
        # calendar-derived posts are edited locally on every peer by
        # the :class:`CalendarFeedBridge` consuming
        # ``CalendarEventUpdated``; the bridge bumps the post body off
        # the federated calendar event, so a parallel
        # ``SPACE_POST_UPDATED`` would race / loop.
        if event.post.linked_event_id is not None:
            return
        post = event.post
        # One stamp for both paths: receivers order a post's edits by it
        # (last writer wins), whichever path delivers — or replays — them.
        edited_at = datetime.now(UTC).isoformat()
        payload = {
            "id": post.id,
            "post_id": post.id,
            "space_id": event.space_id,
            "content": post.content,
            "edited_at": edited_at,
        }
        if event.actor_user_id:
            # v_42: the editor (the author, or a moderator / admin).
            payload["actor_user_id"] = event.actor_user_id
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_POST_UPDATED,
                payload,
            )
        except Exception:
            log.exception(
                "SPACE_POST_UPDATED broadcast failed for space=%s post=%s",
                event.space_id,
                post.id,
            )
        # v_49 — only the author's own edit goes over the member relay; a
        # moderator's edit of someone else's post stays on the host path.
        if event.actor_user_id == post.author and await self._member_publishable(
            event.space_id
        ):
            await self._schedule_post_edit(event.space_id, post, edited_at=edited_at)

    async def _on_post_deleted(self, event: PostDeleted) -> None:
        if not event.space_id:
            return
        if event.origin_instance_id is not None:
            return
        payload = {
            "id": event.post_id,
            "post_id": event.post_id,
            "space_id": event.space_id,
        }
        if event.actor_user_id:
            payload["actor_user_id"] = event.actor_user_id
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_POST_DELETED,
                payload,
            )
        except Exception:
            log.exception(
                "SPACE_POST_DELETED broadcast failed for space=%s post=%s",
                event.space_id,
                event.post_id,
            )
        if (
            event.actor_user_id
            and event.actor_user_id == event.author_user_id
            and await self._member_publishable(event.space_id)
        ):
            await self._schedule_item(
                event.space_id,
                event.actor_user_id,
                ITEM_TYPE_POST_DELETE,
                target=event.post_id,
                post_id=event.post_id,
            )

    async def _ship_comment_media(
        self,
        space_id: str,
        correlation_id: str,
        media_urls: list[str],
    ) -> None:
        """Queue a comment's picture for every other member household at
        v_85 (one ``SPACE_MEDIA_BLOB`` outbox row each) — an older one keeps
        the comment's name as sent and never looks the blob up. Fail-soft."""
        if self._media_sync is None or self._federation_repo is None or not media_urls:
            return
        try:
            members = await self._federation_repo.list_member_instance_ids(space_id)
            own = str(self._federation.own_instance_id or "")
            targets = [
                t
                for t in members
                if t
                and t != own
                and await self._federation.space_member_supports(
                    t, min_version=FederationCapability.MIN_FOR_CONTENT_FILE_HASHES
                )
            ]
            if targets:
                await self._media_sync.enqueue_for_blob(
                    space_id=space_id,
                    correlation_id=correlation_id,
                    target_instance_ids=targets,
                    media_urls=media_urls,
                )
        except Exception:
            log.exception(
                "SPACE_MEDIA_BLOB enqueue failed for space=%s item=%s",
                space_id,
                correlation_id,
            )

    # ── Comments ─────────────────────────────────────────────────────────

    async def _on_comment_added(self, event: CommentAdded) -> None:
        if not event.space_id:
            return
        if event.origin_instance_id is not None:
            return
        c = event.comment
        payload: dict = {
            "id": c.id,
            "comment_id": c.id,
            "post_id": event.post_id,
            "space_id": event.space_id,
            "author": c.author,
            "type": c.type.value,
            "content": c.content,
            "media_url": c.media_url,
            "parent_id": c.parent_id,
            "occurred_at": c.created_at.isoformat() if c.created_at else None,
        }
        media_urls = item_media_urls("comments", c)
        payload = await self._with_file_hashes(payload, media_urls)
        # v_97 — in a GFS space the comment's picture goes to the GFS cache
        # like a post's: the descriptor rides the comment.
        media_plan = await self._plan_media_refs(
            event.space_id,
            media_urls,
            item_id=c.id,
            followers=False,
            author_user_id=c.author,
        )
        payload = self._with_media_refs(payload, media_plan)
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_COMMENT_CREATED,
                payload,
            )
        except Exception:
            log.exception(
                "SPACE_COMMENT_CREATED broadcast failed for space=%s comment=%s",
                event.space_id,
                c.id,
            )
        # v_85 — a comment's picture ships like a post's (it is stored
        # content-addressed on the receiver, so only bytes that hash to what
        # the comment carries ever back it).
        await self._upload_media(media_plan, author_user_id=c.author)
        await self._ship_comment_media(event.space_id, c.id, media_urls)
        if await self._member_publishable(event.space_id):
            await self._schedule_item(
                event.space_id,
                c.author,
                ITEM_TYPE_COMMENT,
                target=c.id,
                post_id=event.post_id,
                comment_type=c.type.value,
                parent_id=c.parent_id,
                content=c.content,
                media_url=c.media_url,
                created_at=c.created_at.isoformat() if c.created_at else None,
                # One name on every path for the comment's picture.
                file_hashes=await self._file_hashes_of(media_urls),
            )

    async def _on_comment_updated(self, event: CommentUpdated) -> None:
        if not event.space_id:
            return
        if event.origin_instance_id is not None:
            return
        c = event.comment
        payload: dict = {
            "id": c.id,
            "comment_id": c.id,
            "post_id": event.post_id,
            "space_id": event.space_id,
            "content": c.content,
            # Receivers order a comment's edits by it (last writer wins).
            "edited_at": datetime.now(UTC).isoformat(),
            # The comment's author: a follower's own edit passes the §24.11
            # writer gate only under the comment switch, bound to its seat.
            "author": c.author,
        }
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_COMMENT_UPDATED,
                payload,
            )
        except Exception:
            log.exception(
                "SPACE_COMMENT_UPDATED broadcast failed for space=%s comment=%s",
                event.space_id,
                c.id,
            )
        # The edit carries the whole comment, so a receiver that never saw
        # the comment stores it at its newest content.
        if event.actor_user_id == c.author and await self._member_publishable(
            event.space_id
        ):
            await self._schedule_item(
                event.space_id,
                c.author,
                ITEM_TYPE_COMMENT_EDIT,
                target=c.id,
                post_id=event.post_id,
                comment_type=c.type.value,
                parent_id=c.parent_id,
                content=c.content,
                created_at=c.created_at.isoformat() if c.created_at else None,
            )

    async def _on_comment_deleted(self, event: CommentDeleted) -> None:
        if not event.space_id:
            return
        if event.origin_instance_id is not None and not (
            event.follower_off_channel and await self._hosts_gfs_space(event.space_id)
        ):
            return
        payload = {
            "comment_id": event.comment_id,
            "id": event.comment_id,
            "post_id": event.post_id,
            "space_id": event.space_id,
        }
        if event.author_user_id:
            # As for an edit: a follower's own delete is bound to its seat.
            payload["author"] = event.author_user_id
        try:
            await self._federation.broadcast_to_space_members(
                event.space_id,
                FederationEventType.SPACE_COMMENT_DELETED,
                payload,
            )
        except Exception:
            log.exception(
                "SPACE_COMMENT_DELETED broadcast failed for space=%s comment=%s",
                event.space_id,
                event.comment_id,
            )
        if (
            event.actor_user_id
            and event.actor_user_id == event.author_user_id
            and await self._member_publishable(event.space_id)
        ):
            await self._schedule_item(
                event.space_id,
                event.actor_user_id,
                ITEM_TYPE_COMMENT_DELETE,
                target=event.comment_id,
                post_id=event.post_id,
            )
