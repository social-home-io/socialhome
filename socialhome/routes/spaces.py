"""Space routes — /api/spaces/* (section 23.48-23.73).

Thin handlers delegating to :class:`SpaceService`.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from wirehawk import web

from ..app_keys import (
    alias_resolver_key,
    channel_ring_client_key,
    child_protection_service_key,
    federation_repo_key,
    gfs_server_selection_service_key,
    instance_id_key,
    invite_link_service_key,
    media_signer_key,
    media_transcode_repo_key,
    notification_settings_service_key,
    online_status_service_key,
    presence_service_key,
    profile_picture_repo_key,
    rate_limiter_key,
    report_service_key,
    space_approval_service_key,
    space_author_profile_repo_key,
    space_bot_repo_key,
    space_chat_service_key,
    space_cover_repo_key,
    space_icon_repo_key,
    space_item_outbox_key,
    space_listing_counts_service_key,
    space_moderation_service_key,
    space_remote_location_repo_key,
    space_remote_member_repo_key,
    space_repo_key,
    space_service_key,
    space_summary_service_key,
    space_sync_scheduler_key,
    space_sync_status_key,
    space_zone_repo_key,
    user_repo_key,
)
from ..csp import MEDIA_CSP
from ..domain.child_protection import name_only
from ..domain.errors import CodedError, ImageTooLargeError
from ..domain.link_preview import link_preview_to_dict
from ..domain.local_community import local_area_of, local_area_wire
from ..domain.media_constraints import PROFILE_PICTURE_MAX_UPLOAD_BYTES
from ..domain.notification import SpaceNotifLevel
from ..domain.post import LocationData, Post, PostType
from ..domain.space import (
    APPROVE_VIA_REVIEW,
    APPROVE_VIAS,
    CONTENT_AUTHORITY_ROLES,
    INVITE_VIA_INTERNAL,
    INVITE_VIAS,
    PUBLIC_SPACE_TIERS,
    WRITER_ROLES,
    MemberSpaceListing,
    Space,
    SpaceFeatures,
    SpacePermissionError,
    SpaceRole,
)
from ..domain.space_author_profile import author_picture_url
from ..domain.space_place import place_pin_of, place_pin_wire
from ..domain.space_proposal import ProposalAction
from ..domain.user import SYSTEM_AUTHOR
from ..domain.zone_geo import match_zone
from ..federation.invite_bootstrap import InviteBootstrapHint
from ..hardening import open_multipart
from ..media_signer import sign_media_urls_in, strip_signature_query
from ..rate_limiter import RateLimiter, client_bucket
from ..security import error_response, sanitise_for_api
from ..services.gfs_connection_service import GfsConnectionError
from ..services.space_attention import needs_you_count, space_attention
from ..services.space_member_guard import require_seat
from ..services.space_service import (
    _UNSET_MEMBER_PROFILE,
    DEFAULT_INVITE_TOKEN_TTL_SECONDS,
    INVITE_LINK_ROLES,
    INVITE_ROLE_ERROR,
    normalize_category,
)
from .base import BaseView
from .media_status import READY, media_filename, video_poster_path

_PROFILE_PICTURE_MAX_UPLOAD_BYTES = PROFILE_PICTURE_MAX_UPLOAD_BYTES

#: The PATCH keys that set or clear a local community's area.
_AREA_KEYS: frozenset[str] = frozenset({"lat", "lon", "radius_km"})
#: …and a global space's place pin (``{lat, lon}`` or ``null``). Like the
#: area, host-local listing metadata, not federated config.
_HOST_LOCAL_KEYS: frozenset[str] = _AREA_KEYS | {"place"}

#: Roles the member-role PATCH routes accept (the service applies the
#: owner / admin matrix). ``owner`` moves only by transfer; ``subscriber``
#: is seated by a Follower link, never assigned.
_ASSIGNABLE_ROLES: frozenset[str] = frozenset(
    {SpaceRole.ADMIN.value, SpaceRole.MODERATOR.value, SpaceRole.MEMBER.value}
)


def _features_from_body(
    raw: object,
    *,
    defaults: SpaceFeatures | None = None,
) -> SpaceFeatures | None:
    """Rehydrate :class:`SpaceFeatures` from a PATCH body.

    The wire shape mirrors :meth:`SpaceFeatures.to_wire_dict` —
    boolean flags + access-level enums + an ``allowed_post_types``
    list + ``private_gfs`` (boolean, owner-only, private spaces).
    Missing keys fall back to *defaults*.
    Returns ``None`` when the caller didn't include a ``features``
    block, so the service layer treats it as "leave unchanged".

    Callers pass the space's CURRENT features as *defaults*, so a partial
    body means "change these keys, leave the rest". The SPA happens to PATCH
    the full dict, but the API accepts (and a script will send) a partial one
    — and with class defaults a partial ``{"bazaar": false}`` would reset
    ``allow_subscribers`` to OFF, silently withdrawing the space's public
    readability and evicting its followers.
    """
    if not isinstance(raw, dict):
        return None
    # ``private_gfs`` is a privacy setting: a JSON boolean, never a truthy
    # string (owner-only is enforced by the service).
    private_gfs = raw.get("private_gfs")
    if private_gfs is not None and not isinstance(private_gfs, bool):
        raise ValueError("private_gfs must be a boolean")
    return SpaceFeatures.from_wire_dict(raw, defaults=defaults)


class SpaceCollectionView(BaseView):
    """``GET /api/spaces`` + ``POST /api/spaces`` — list-or-create spaces."""

    async def get(self) -> web.Response:
        """List every space the caller holds a seat in (§23.48) — a
        follower's included (``my_role`` ``subscriber``).

        A lightweight row per space — enough for the sidebar and the
        Spaces page. Use ``GET /api/spaces/{id}`` for the full config.
        """
        ctx = self.user
        listings = await self.svc(space_repo_key).list_member_listings(ctx.user_id)
        rows = [await self._row(listing) for listing in listings]
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(rows, signer)
        return web.json_response(rows)

    async def _row(self, listing: MemberSpaceListing) -> dict:
        s = listing.space
        return sanitise_for_api(
            {
                "id": s.id,
                "name": s.name,
                "emoji": s.emoji,
                # The list-card is the SPA's first read of a
                # space — surfacing the description here avoids
                # the per-space ``GET /api/spaces/{id}`` round-
                # trip the SpaceList page would otherwise need
                # just to render the subtitle on each card.
                "description": s.description,
                "space_type": s.space_type.value,
                "join_mode": s.join_mode.value,
                # Same block the detail endpoint emits — the space
                # browser reads ``features.allow_subscribers`` off
                # each row to decide whether a discoverable space
                # wears the 🔒 "content is private" chip, and
                # withholding it here made the SPA fetch
                # ``/api/spaces/{id}`` once per space on every
                # browse load just to learn one boolean.
                "features": s.features.to_wire_dict(),
                # Read-only archive state — the SPA groups
                # archived spaces out of the active sidebar list.
                "archived": s.archived,
                # Why archived: NULL = normal reversible admin
                # archive; 'dissolved'/'removed' = remote-terminated
                # (read-only, not unarchivable). The SPA picks the
                # banner copy + hides Unarchive off this.
                "archived_reason": s.archived_reason,
                # §D1b — the creator's instance. When it
                # differs from our own, the row is a remote
                # stub: the SPA gates the Settings link + any
                # admin gestures on this field so a member
                # never tries to mutate state the host owns.
                "owner_instance_id": s.owner_instance_id,
                # The Spaces page: who the caller is here (a follower
                # lists under Following), the members the space's people
                # list shows, and when its feed last moved.
                "my_role": listing.role,
                "member_count": listing.member_count,
                "last_activity_at": listing.last_activity_at,
                # Posts by others since the caller last viewed the Feed
                # (0 before the first visit) — the list's quiet "N new".
                "unread_posts": listing.unread_posts,
                # The uploaded icon (signed below), else the SPA draws the
                # emoji or the name's initial.
                "icon_url": (
                    f"api/spaces/{s.id}/icon?v={s.icon_hash}" if s.icon_hash else None
                ),
                # "Needs you" — the total the space's More badge shows;
                # null unless the caller has content authority here.
                "needs_you": await self._needs_you(s.id, listing.role),
                # "Some posts may be missing" — the list's dot; the
                # detail's ``sync.may_be_missing`` — a follower's too (P10:
                # it syncs like a member).
                "sync_may_be_missing": await self._may_be_missing(s.id),
                # v_97 — the "New activity" badge (the space's channel ring
                # holds items not fetched yet), so a reload keeps it; the
                # ``space.activity`` frame moves it live.
                "new_activity": self._new_activity(s.id),
            }
        )

    def _new_activity(self, space_id: str) -> bool:
        ring = self.request.app.state.get(channel_ring_client_key)
        return ring is not None and ring.has_activity(space_id)

    async def _may_be_missing(self, space_id: str) -> bool:
        status_svc = self.request.app.state.get(space_sync_status_key)
        if status_svc is None:
            return False
        return await status_svc.may_be_missing(space_id)

    async def _needs_you(self, space_id: str, role: str) -> int | None:
        if role not in CONTENT_AUTHORITY_ROLES:
            return None
        seat = await self.svc(space_repo_key).get_member(space_id, self.user.user_id)
        if seat is None:
            return None
        attention = await space_attention(
            space_id,
            seat=seat,
            username=self.user.username,
            space_service=self.svc(space_service_key),
            approvals=self.svc(space_approval_service_key),
            reports=self.svc(report_service_key),
            moderation=self.request.app.state.get(space_moderation_service_key),
        )
        return needs_you_count(attention, seat.role)

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        space = await svc.create_space(
            owner_username=ctx.username,
            name=body.get("name", ""),
            description=body.get("description"),
            emoji=body.get("emoji"),
            space_type=body.get("space_type", "private"),
            join_mode=body.get("join_mode", "invite_only"),
            retention_days=body.get("retention_days"),
            category=body.get("category"),
            # A global space is listed on the GFSs its owner picks here
            # (this household's connection ids); required while any GFS is
            # connected. Other tiers take none.
            gfs_ids=body.get("gfs_ids"),
            # A public space may be a local community: centre (4 dp) +
            # radius, all three or none (422 on any other tier).
            lat=body.get("lat"),
            lon=body.get("lon"),
            radius_km=body.get("radius_km"),
            # A global space may be pinned to a place ``{lat, lon}`` — for
            # sorting Discover by distance only (422 on any other tier).
            place=body.get("place"),
        )
        # Discoverable tiers (public / global) may carry an age gate set at
        # creation time; the gate lives in ChildProtectionService, not on the
        # space row. Private spaces gate on invite, so a min_age is ignored.
        min_age = body.get("min_age")
        if min_age is not None and space.space_type in PUBLIC_SPACE_TIERS:
            await self.svc(child_protection_service_key).update_space_age_gate(
                space.id,
                min_age=int(min_age),
                actor_user_id=ctx.user_id,
            )
        return web.json_response(
            sanitise_for_api(
                {
                    "id": space.id,
                    "name": space.name,
                    "space_type": space.space_type.value,
                }
            ),
            status=201,
        )


def _public_space_view(
    space: Space, member_count: int | None, follower_count: int | None
) -> dict:
    """What ``GET /api/spaces/{id}`` shows a caller with no seat in a
    discoverable (public / global) space: the directory-entry fields its
    landing page renders — never the members' config (retention, bots,
    archive state, GFS listing…)."""
    return sanitise_for_api(
        {
            "id": space.id,
            "name": space.name,
            "description": space.description,
            "emoji": space.emoji,
            "space_type": space.space_type.value,
            "join_mode": space.join_mode.value,
            "category": normalize_category(space.category),
            # Readability (may I follow it?) is the one feature flag the
            # landing page reads — the directory ships it too.
            "features": {"allow_subscribers": space.features.allow_subscribers},
            # The space's listing counts (``SpaceListingCountsService``);
            # null = no number.
            "member_count": member_count,
            "follower_count": follower_count,
            # A local community's area — shown before joining, to this
            # household's own people only (this API is the host's).
            "local_area": _local_area_view(space),
            # A global space's place pin — what its GFS listing shows.
            "place": _place_view(space),
        }
    )


def _place_view(space: Space) -> dict | None:
    """``{lat, lon}`` of a global space's place pin, else ``None``."""
    pin = place_pin_of(space)
    return place_pin_wire(pin) if pin is not None else None


def _local_area_view(space: Space) -> dict | None:
    """``{lat, lon, radius_km}`` of a local community, else ``None``."""
    area = local_area_of(space)
    return local_area_wire(area) if area is not None else None


class SpaceDetailView(BaseView):
    """GET/PATCH/DELETE /api/spaces/{id} — get, update, dissolve a space."""

    async def get(self) -> web.Response:
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        space, member = await svc.read_space(space_id, self.user.user_id)
        if member is None:
            # No seat: the caller opened a discoverable space's landing
            # page — the fields a directory entry already publishes, none
            # of the members' config.
            members, followers = await self.svc(
                space_listing_counts_service_key
            ).shown_counts(space)
            return web.json_response(_public_space_view(space, members, followers))
        members, followers = await self.svc(
            space_listing_counts_service_key
        ).shown_counts(space)
        gfs_servers, gfs_unlisted = await self._gfs_listing(space)
        cover_url = (
            f"api/spaces/{space.id}/cover?v={space.cover_hash}"
            if space.cover_hash
            else None
        )
        icon_url = (
            f"api/spaces/{space.id}/icon?v={space.icon_hash}"
            if space.icon_hash
            else None
        )
        payload = sanitise_for_api(
            {
                "id": space.id,
                "name": space.name,
                "description": space.description,
                "emoji": space.emoji,
                "space_type": space.space_type.value,
                "join_mode": space.join_mode.value,
                "category": normalize_category(space.category),
                # The caller's own role here — the SPA's admin / follower
                # UI reads it before the roster loads.
                "my_role": member.role,
                # Members (never followers) and followers: the roster's own
                # counts when this household holds it (a member seat here),
                # else what the host shared in its listing; null = no number
                # (``SpaceListingCountsService.shown_counts``).
                "member_count": members,
                "follower_count": followers,
                "features": space.features.to_wire_dict(),
                "retention_days": space.retention_days,
                "retention_exempt_types": list(space.retention_exempt_types),
                "about_markdown": space.about_markdown,
                "cover_hash": space.cover_hash,
                "cover_url": cover_url,
                "icon_hash": space.icon_hash,
                "icon_url": icon_url,
                "bot_enabled": space.bot_enabled,
                # §23.42 — may owners/admins page everyone with @here? The
                # SPA offers ``@here`` in the mention picker only when on.
                "allow_here_mention": space.allow_here_mention,
                # Read-only archive state — the SPA disables write
                # affordances and shows a read-only banner when true.
                "archived": space.archived,
                # Why archived: NULL = normal reversible admin archive;
                # 'dissolved'/'removed' = remote-terminated (read-only, not
                # unarchivable). Drives the reason-aware banner + hides the
                # Unarchive button in Settings.
                "archived_reason": space.archived_reason,
                # §D1b — see ``SpaceCollectionView.get`` for the
                # complement; the SPA reads this on the SpaceFeedPage
                # to suppress local-only admin gestures on a remote
                # stub.
                "owner_instance_id": space.owner_instance_id,
                # Does another household hold a seat here? Review for
                # features other than posts is host-only until federated
                # moderation: the settings disable it while this is true.
                "has_remote_households": await self._has_remote_households(space.id),
                # v_51 — this private space reaches link-joined members over
                # an opaque connection-server channel, so its owner's
                # publish-mode choice applies (the SPA shows the toggle).
                "gfs_private_channel": await svc.uses_gfs_private_channel(space),
                # Where a GLOBAL space is listed — the owner's signed list,
                # read-only ({display_name, inbox_url, connected}); null for
                # any other tier or while no list is known.
                "gfs_servers": gfs_servers,
                # Global but listed on no GFS ("global, not listed"): the
                # SPA shows a banner until the owner picks servers.
                "gfs_unlisted": gfs_unlisted,
                # This household acts for the host while it's offline (a
                # delegated admin holding the signing seed): a GFS of the
                # space we aren't connected to is then needed, not optional.
                "stands_in_for_host": await svc.stands_in_for_host(space),
                # v_97 — the Connect prompt: a GFS space hosted elsewhere
                # whose content rides only its channel, while this household
                # holds no ``channel_ring`` connection to one of its GFSs.
                "gfs_connect_needed": await self._gfs_connect_needed(space.id),
                # A local community's area ``{lat, lon, radius_km}`` (4 dp
                # centre) or null. Only the hosting household holds one; a
                # member household's stub never has it.
                "local_area": _local_area_view(space),
                # A GLOBAL space's place pin ``{lat, lon}`` or null — shown
                # with its GFS listings, for sorting by distance only.
                "place": _place_view(space),
                # "Needs you": held items, reports, join requests and open
                # proposals waiting for the caller — null unless they have
                # content authority here (owner / admin / moderator).
                # Does this space need sync? ``{state, last_ok_at,
                # waiting_to_send}`` — for every seat, a follower's included
                # (P10: it syncs like a member); null while none is known.
                "sync": await self._sync_status(space.id),
                "attention": await space_attention(
                    space.id,
                    seat=member,
                    username=self.user.username,
                    space_service=svc,
                    approvals=self.svc(space_approval_service_key),
                    reports=self.svc(report_service_key),
                    moderation=self.request.app.state.get(space_moderation_service_key),
                ),
            }
        )
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(payload, signer)
        return web.json_response(payload)

    async def _gfs_listing(self, space) -> tuple[list[dict] | None, bool]:
        """Where a global space is listed — for every seat, a follower's
        included (P10), and, on the owner household, the household admins
        (who manage its GFS connections). Anyone else gets ``(None, False)``:
        which servers list a space is the seats' business."""
        selection = self.request.app.state.get(gfs_server_selection_service_key)
        if selection is None:
            return None, False
        ctx = self.user
        member = await self.svc(space_repo_key).get_member(space.id, ctx.user_id)
        is_member = member is not None
        owner_household_admin = bool(ctx.is_admin) and (
            space.owner_instance_id == self.request.app.state.get(instance_id_key)
        )
        if not (is_member or owner_household_admin):
            return None, False
        return await selection.describe(space)

    async def _sync_status(self, space_id: str) -> dict | None:
        status_svc = self.request.app.state.get(space_sync_status_key)
        if status_svc is None:
            return None
        status = await status_svc.status(space_id)
        if status is None:
            return None
        wire = status.to_wire()
        # When "Check now" works again (UTC ISO 8601), from the per-space
        # limit "Sync now" keeps for the whole household — so a reload
        # shows the countdown at once; absent while it is allowed.
        wait = sync_now_wait_s(self.request.app.state.get(rate_limiter_key), space_id)
        if wait:
            wire["next_check_at"] = (
                datetime.now(UTC) + timedelta(seconds=wait)
            ).isoformat()
        return wire

    async def _gfs_connect_needed(self, space_id: str) -> bool:
        ready = await self.svc(space_service_key).gfs_join_readiness(space_id)
        return ready.gfs_space and not ready.connected

    async def _has_remote_households(self, space_id: str) -> bool:
        moderation = self.request.app.state.get(space_moderation_service_key)
        if moderation is None:
            return False
        return bool(await moderation.has_remote_households(space_id))

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        # A local community's area (a public space hosted here) is
        # host-local and not part of the federated config: set apart, and a
        # body carrying nothing else touches no config at all.
        if _AREA_KEYS & set(body):
            area = await svc.set_local_area(
                space_id,
                actor_username=ctx.username,
                lat=body.get("lat"),
                lon=body.get("lon"),
                radius_km=body.get("radius_km"),
            )
            if not set(body) - _AREA_KEYS:
                return web.json_response(
                    {
                        "id": space_id,
                        "local_area": (
                            local_area_wire(area) if area is not None else None
                        ),
                    }
                )
        if "place" in body:
            pin = await svc.set_place_pin(
                space_id, actor_username=ctx.username, place=body.get("place")
            )
            if not set(body) - _HOST_LOCAL_KEYS:
                return web.json_response(
                    {
                        "id": space_id,
                        "place": place_pin_wire(pin) if pin is not None else None,
                    }
                )
        # ``features`` arrives in the same wire shape the GET response
        # ships (``to_wire_dict``).  The previous handler silently
        # dropped this key, so the SpaceSettings UI's location toggle
        # appeared to save (200 OK) but never actually flipped the
        # feature.  Rehydrate into a ``SpaceFeatures`` instance so the
        # service layer can persist it.
        # Merge onto the space's CURRENT features so a partial body edits only
        # the keys it names (see ``_features_from_body``). ``_require_space``
        # raises the mapped ``SpaceNotFoundError`` for an unknown id, exactly
        # as ``update_config`` would a moment later.
        current = await svc._require_space(space_id)
        # Hosted elsewhere (and not executed here as a delegated admin):
        # the edit is only forwarded — the host decides, and may keep a
        # raised access level back (PEERS_TOO_OLD). The SPA says so.
        forwarded = await svc.config_edits_forward(space_id)
        features = _features_from_body(
            body.get("features"),
            defaults=current.features,
        )
        # ``space_type`` (publication tier) is NOT applied here — it is gated
        # behind multi-admin approval (v_16). The SPA proposes a tier change
        # via ``POST /api/spaces/{id}/proposals``; the generic config PATCH
        # ignores any ``space_type`` it is sent.
        updated = await svc.update_config(
            space_id,
            actor_username=ctx.username,
            name=body.get("name"),
            description=body.get("description"),
            emoji=body.get("emoji"),
            features=features,
            join_mode=body.get("join_mode"),
            retention_days=body.get("retention_days"),
            retention_exempt_types=body.get("retention_exempt_types"),
            about_markdown=(body.get("about_markdown", _UNSET_MEMBER_PROFILE)),
            bot_enabled=body.get("bot_enabled"),
            category=body.get("category"),
            allow_here_mention=(
                body["allow_here_mention"]
                if isinstance(body.get("allow_here_mention"), bool)
                else None
            ),
            # Apply a raised access level although some member households
            # are below v_42 (the SPA's "apply anyway" after a 409
            # PEERS_TOO_OLD).
            force=body.get("force") is True,
        )
        return web.json_response(
            {
                "id": updated.id,
                "name": updated.name,
                "about_markdown": updated.about_markdown,
                "forwarded": forwarded,
            }
        )

    async def delete(self) -> web.Response:
        """Dissolving a space is a critical action — gated behind
        multi-admin approval (v_16). This opens a ``dissolve`` proposal
        (and executes immediately for a solo-admin space). Returns the
        proposal view so the SPA can show the pending state."""
        ctx = self.user
        approvals = self.svc(space_approval_service_key)
        space_id = self.match("id")
        view = await approvals.propose(
            space_id,
            actor_username=ctx.username,
            action=ProposalAction.DISSOLVE,
        )
        return web.json_response({"ok": True, "proposal": view})


class SpaceSummaryView(BaseView):
    """``GET /api/spaces/{id}/summary`` — what each section holds (open
    tasks and the caller's, pages, albums and photos, stickies, active
    bazaar listings, upcoming events) for the meta line of More's section
    rows. Any seat, a follower's included; a section that is off is
    ``null``."""

    async def get(self) -> web.Response:
        out = await self.svc(space_summary_service_key).summary(
            self.match("id"), user_id=self.user.user_id
        )
        return web.json_response(out)


class SpaceUnsentView(BaseView):
    """``/api/spaces/{id}/unsent`` (v_97) — the caller's own items of a GFS
    space that could not be sent ("Couldn't send to {space}"):

    * ``GET`` → ``{"items": [{item_id, event_type, error, created_at,
      retryable, count}]}``, oldest first (``error``: ``refused`` /
      ``too_large`` / ``queue_full`` / ``seal_failed``);
    * ``POST`` (Retry) → ``{"retried": n}`` — the ones that kept their
      bytes go into the queue again, now;
    * ``DELETE`` (Discard) → ``{"discarded": n}``.

    Only the caller's own items: nobody sees, retries or discards another
    person's — except that a household admin also gets the items that name
    nobody (an automation's), so none is lost unseen. Empty when this
    household has no durable item queue."""

    def _outbox(self):
        return self.request.app.state.get(space_item_outbox_key)

    async def get(self) -> web.Response:
        outbox = self._outbox()
        items = (
            await outbox.unsent(
                self.match("id"), self.user.user_id, admin=self.user.is_admin
            )
            if outbox is not None
            else []
        )
        return web.json_response({"items": [i.to_wire() for i in items]})

    async def post(self) -> web.Response:
        outbox = self._outbox()
        n = (
            await outbox.retry(
                self.match("id"), self.user.user_id, admin=self.user.is_admin
            )
            if outbox is not None
            else 0
        )
        return web.json_response({"retried": n})

    async def delete(self) -> web.Response:
        outbox = self._outbox()
        n = (
            await outbox.discard(
                self.match("id"), self.user.user_id, admin=self.user.is_admin
            )
            if outbox is not None
            else 0
        )
        return web.json_response({"discarded": n})


class SpaceProposalsView(BaseView):
    """``GET`` / ``POST /api/spaces/{id}/proposals`` — multi-admin approval
    (quorum) for critical space actions (v_16).

    * ``GET`` lists open proposals (with tally) for the space.
    * ``POST {action, params}`` opens a proposal (``dissolve`` or
      ``set_public_tier``). Any admin may propose; it executes only once a
      majority of the space's admins approve (the proposer auto-counts, so
      a solo-admin space executes immediately).
    * ``set_public_tier`` into ``global`` may carry ``gfs_ids`` — the GFSs
      it is listed on when it executes; kept only for a proposer on the
      owner household (a forwarded proposal drops them → "global, not
      listed").
    """

    async def get(self) -> web.Response:
        approvals = self.svc(space_approval_service_key)
        proposals = await approvals.list_for_space(
            self.match("id"), viewer_user_id=self.user.user_id
        )
        return web.json_response({"proposals": proposals})

    async def post(self) -> web.Response:
        ctx = self.user
        approvals = self.svc(space_approval_service_key)
        body = await self.body()
        try:
            action = ProposalAction(str(body.get("action") or ""))
        except ValueError:
            return error_response(400, "BAD_ACTION", "unknown proposal action")
        params: dict = {}
        if action is ProposalAction.SET_PUBLIC_TIER:
            params["space_type"] = str(body.get("space_type") or "")
            if "gfs_ids" in body:
                # The GFSs a move into the global tier lists the space on.
                # Kept only for a proposer on the owner household.
                params["gfs_ids"] = body["gfs_ids"]
        view = await approvals.propose(
            self.match("id"),
            actor_username=ctx.username,
            action=action,
            params=params,
        )
        return web.json_response({"proposal": view})


class SpaceProposalVoteView(BaseView):
    """``POST /api/spaces/{id}/proposals/{pid}/vote {approve}`` — an admin
    approves or rejects an open proposal. A reject cancels it; reaching a
    majority of approvals executes it (v_16)."""

    async def post(self) -> web.Response:
        ctx = self.user
        approvals = self.svc(space_approval_service_key)
        body = await self.body()
        view = await approvals.vote(
            self.match("id"),
            self.match("pid"),
            actor_username=ctx.username,
            approve=bool(body.get("approve", True)),
        )
        return web.json_response({"proposal": view})


class SpaceArchiveView(BaseView):
    """``POST`` / ``DELETE /api/spaces/{id}/archive`` — archive (make
    read-only + drop from active lists) or restore a space. Owner / admin
    only; reversible. Distinct from ``DELETE /api/spaces/{id}`` (dissolve),
    which is a permanent hard delete.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        await svc.archive_space(self.match("id"), actor_username=ctx.username)
        return web.json_response({"ok": True, "archived": True})

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        await svc.unarchive_space(self.match("id"), actor_username=ctx.username)
        return web.json_response({"ok": True, "archived": False})


class SpaceCompatView(BaseView):
    """``GET /api/spaces/{id}/compat`` — per-space protocol-version
    compatibility of member households (#319 ¶5). Owner / admin only.

    Surfaces which member households lag behind this build's advertised
    ``proto_version`` and which shared-space features that breaks, so a
    space-admin banner can warn "these features won't work until member
    household X upgrades." Households mid-first-handshake (no advertised
    capabilities yet) are excluded — they aren't genuinely behind.
    """

    async def get(self) -> web.Response:
        svc = self.svc(space_service_key)
        c = await svc.space_version_compat(
            self.match("id"), actor_username=self.user.username
        )
        return web.json_response(
            {
                "ours": c.ours,
                "min_member_proto_version": c.min_member_proto_version,
                "lagging_features": list(c.lagging_features),
                "lagging_feature_keys": list(c.lagging_feature_keys),
                "behind_members": [
                    {
                        "instance_id": b.instance_id,
                        "display_name": b.display_name,
                        "proto_version": b.proto_version,
                        "lacking_features": list(b.lacking_features),
                        "lacking_feature_keys": list(b.lacking_feature_keys),
                    }
                    for b in c.behind_members
                ],
            }
        )


def _member_to_dict(
    m,
    space_id: str,
    *,
    display_name: str | None = None,
    personal_alias: str | None = None,
    is_online: bool = False,
    is_idle: bool = False,
    last_seen_at: str | None = None,
    mention: str | None = None,
) -> dict:
    picture_url = (
        f"/api/spaces/{space_id}/members/{m.user_id}/picture?v={m.picture_hash}"
        if m.picture_hash
        else None
    )
    return {
        "user_id": m.user_id,
        "role": m.role,
        "joined_at": m.joined_at,
        "display_name": display_name,
        "space_display_name": m.space_display_name,
        # Spec §4.1.6 — viewer-private rename for this user. The frontend
        # applies the resolution priority space_display_name >
        # personal_alias > display_name when picking what to render.
        "personal_alias": personal_alias,
        "picture_hash": m.picture_hash,
        "picture_url": picture_url,
        # Session-presence indicators (orthogonal to physical presence).
        "is_online": is_online,
        "is_idle": is_idle,
        "last_seen_at": last_seen_at,
        # §23.8.8 — per-space location-share opt-in. The map tab's
        # "sharing chip" reads this off the member row to decide whether
        # to render "You are sharing your location" vs. "Your location
        # is private here". Without it, the SPA always renders the OFF
        # state on a cold load even though the user IS sharing — the
        # backend keeps the opt-in across sessions.
        "location_share_enabled": bool(m.location_share_enabled),
        # §23.42 — the exact @-token a composer inserts to mention this
        # member; resolves uniquely in this space (qualified
        # ``handle@<user_id prefix>`` when two members share a handle).
        # ``None`` when the member has no token-safe handle.
        "mention": mention,
    }


def _remote_member_to_dict(
    rm,
    *,
    display_name_override: str | None = None,
    personal_alias: str | None = None,
    picture_hash: str | None = None,
    is_online: bool = False,
    is_idle: bool = False,
    last_seen_at: str | None = None,
    mention: str | None = None,
    household_name: str | None = None,
) -> dict:
    """Serialize a :class:`SpaceRemoteMember` (§D1b) into the same row
    shape ``SpaceMembersView`` returns for local members, so the SPA's
    ``SpaceMemberList`` can render both in one list without branching.

    ``display_name_override`` — when provided, replaces
    ``rm.display_name`` on the rendered row. The route passes the
    freshest value it found in ``users`` / ``remote_users`` (kept up
    to date by ``USER_UPDATED`` fan-out), so a rename on the remote
    household propagates here without re-inviting. ``rm.display_name``
    stays as the §D1b accept-time snapshot in the row and is used as
    the fallback if the user-table lookup misses (the user has been
    deprovisioned, the row was seeded before USERS_SYNC arrived,
    etc.).

    ``personal_alias`` — viewer-private nickname from
    ``personal_aliases`` (set via :class:`AliasItemView`). The alias
    service stores the row keyed on ``(viewer, target)`` regardless
    of whether the target is local or remote, so this surfaces
    naturally here — the only reason it used to be hardcoded ``None``
    is that the caller wasn't passing it through.

    ``picture_hash`` — when set, builds the same
    ``api/users/{user_id}/picture?v=<hash>`` URL the local row uses.
    The bytes are federated to this household via ``USERS_SYNC`` and
    stored in the shared ``user_profile_pictures`` table keyed by
    ``user_id``, so :class:`UserPictureView` serves them without
    caring whether the target is local or remote.

    Differences from a local row:

    - ``role`` reads ``rm.role`` from ``space_remote_members.role``,
      which can be ``'admin'`` after a cross-household promotion
      (PR #434). Earlier this was hardcoded to ``"member"``, which
      hid promotions in the rendered roster.
    - ``instance_id`` is set so the UI can render a "from {household}"
      affordance and route role / kick PATCH+DELETE to the
      ``/remote-members/{instance}/{user}`` endpoint.
    - ``space_display_name`` is still ``None`` — ``space_remote_members``
      has no per-space override column; admins who want a different
      label per space need a schema bump first (deferred).
    - presence fields default to ``false`` / ``null`` — we have no
      session presence signal from the peer's instance.
    """
    return {
        "user_id": rm.user_id,
        "role": rm.role or "member",
        "joined_at": rm.joined_at or "",
        "display_name": display_name_override or rm.display_name,
        "space_display_name": None,
        "personal_alias": personal_alias,
        "picture_hash": picture_hash,
        "picture_url": (
            f"api/users/{rm.user_id}/picture?v={quote(picture_hash, safe='')}"
            if picture_hash
            else None
        ),
        "is_online": is_online,
        "is_idle": is_idle,
        "last_seen_at": last_seen_at,
        "location_share_enabled": False,
        # New field — the SPA branches on this to render the
        # "from another household" badge + suppress local-only
        # admin gestures.
        "instance_id": rm.instance_id,
        # The peer household's display name (``None`` if not paired) — the
        # @-mention picker labels remote members with it.
        "household_name": household_name,
        "mention": mention,
    }


def _remote_member_to_dict_signed(
    request: web.AsyncRequest,
    rm,
    *,
    display_name_override: str | None = None,
    personal_alias: str | None = None,
    picture_hash: str | None = None,
    is_online: bool = False,
    is_idle: bool = False,
    last_seen_at: str | None = None,
    mention: str | None = None,
    household_name: str | None = None,
) -> dict:
    """:func:`_remote_member_to_dict` + sign the picture URL when set."""
    payload = _remote_member_to_dict(
        rm,
        display_name_override=display_name_override,
        personal_alias=personal_alias,
        picture_hash=picture_hash,
        is_online=is_online,
        is_idle=is_idle,
        last_seen_at=last_seen_at,
        mention=mention,
        household_name=household_name,
    )
    signer = request.app.state.get(media_signer_key)
    if signer is not None:
        sign_media_urls_in(payload, signer)
    return payload


def _signed(request: web.AsyncRequest, payload: dict) -> dict:
    """Sign every ``picture_url`` in ``payload`` for direct ``<img src>``
    use — the picture route answers 401 to an unsigned URL."""
    signer = request.app.state.get(media_signer_key)
    if signer is not None:
        sign_media_urls_in(payload, signer)
    return payload


def _member_to_dict_signed(
    request: web.AsyncRequest,
    m,
    space_id: str,
    *,
    display_name: str | None = None,
    personal_alias: str | None = None,
    is_online: bool = False,
    is_idle: bool = False,
    last_seen_at: str | None = None,
    mention: str | None = None,
) -> dict:
    """:func:`_member_to_dict` + sign ``picture_url`` for the SPA."""
    payload = _member_to_dict(
        m,
        space_id,
        display_name=display_name,
        personal_alias=personal_alias,
        is_online=is_online,
        is_idle=is_idle,
        last_seen_at=last_seen_at,
        mention=mention,
    )
    signer = request.app.state.get(media_signer_key)
    if signer is not None:
        sign_media_urls_in(payload, signer)
    return payload


class SpaceMembersView(BaseView):
    """GET/POST /api/spaces/{id}/members — list or add members."""

    async def get(self) -> web.Response:
        space_id = self.match("id")
        await self.svc(space_service_key).require_reader(space_id, self.user.user_id)
        # D3 (v_96): everyone in the space sees the same roster, followers
        # included — the same rows and fields (P10, owner 2026-11-26: a
        # follower reads everything a member does).
        members = await self.svc(space_repo_key).list_members(space_id)
        # §D1b — federated peers who accepted a cross-household invite
        # are seated in ``space_remote_members``, NOT ``space_members``.
        # Merge them in here or the admin who invited them will look at
        # their member list and not see the person they just invited
        # (the friend joined "into thin air" from Pascal's perspective).
        remote_repo = self.request.app.state.get(space_remote_member_repo_key)
        remote_members = (
            await remote_repo.list_for_space(space_id) if remote_repo else []
        )
        # Resolve global display_name + viewer's personal alias for each
        # member in two bulk calls (no N+1).
        user_repo = self.svc(user_repo_key)
        member_ids = {m.user_id for m in members}
        local_users = await user_repo.list_by_ids(member_ids) if member_ids else []
        display_names: dict[str, str] = {u.user_id: u.display_name for u in local_users}
        last_seen_persisted: dict[str, str | None] = {
            u.user_id: u.last_seen_at for u in local_users
        }
        # Remote members fall back to one-by-one — list_by_ids only
        # reads ``users``, not ``remote_users``.
        for m in members:
            if m.user_id in display_names:
                continue
            remote = await user_repo.get_remote(m.user_id)
            if remote is not None:
                display_names[m.user_id] = remote.display_name
        viewer = self.user
        viewer_id = viewer.user_id if viewer is not None else ""
        # Resolve viewer-private aliases for BOTH local and remote
        # members in one bulk call. ``personal_aliases`` keys on
        # ``(viewer, target_user_id)`` regardless of whether the
        # target is local or remote, so the same lookup covers both.
        # Before this, the remote roster never surfaced the alias
        # the user already set via the friends list (the wire field
        # was hardcoded to ``None``).
        aliases = await self.svc(alias_resolver_key).resolve_users(
            viewer_id,
            [m.user_id for m in members] + [rm.user_id for rm in remote_members],
        )
        # Session-presence snapshot — single call, applied per-row below.
        online_svc = self.request.app.state.get(online_status_service_key)
        online_ids = online_svc.online_user_ids() if online_svc else set()
        idle_ids = online_svc.idle_user_ids() if online_svc else set()
        mention_tokens = await self.svc(space_service_key).mention_tokens(space_id)
        local_rows = [
            _member_to_dict_signed(
                self.request,
                m,
                space_id,
                display_name=display_names.get(m.user_id),
                personal_alias=aliases.get(m.user_id),
                is_online=m.user_id in online_ids,
                is_idle=m.user_id in idle_ids,
                last_seen_at=(
                    online_svc.last_seen(m.user_id).isoformat()
                    if online_svc
                    and m.user_id in online_ids
                    and online_svc.last_seen(m.user_id) is not None
                    else last_seen_persisted.get(m.user_id)
                ),
                mention=mention_tokens.get(m.user_id),
            )
            for m in members
        ]
        # Per-row freshness for the remote roster:
        # - display_name comes from ``remote_users`` (kept fresh by
        #   USER_UPDATED) with the §D1b accept-time snapshot as
        #   fallback.
        # - is_online / is_idle / last_seen come from the SAME
        #   ``online_status_service`` set the local-member loop uses:
        #   :meth:`OnlineStatusService.online_user_ids` already
        #   merges local sessions AND the ``_remote`` cache fed by
        #   inbound USER_ONLINE / USER_OFFLINE federation events, so
        #   the lookup just works without an extra repo call.
        remote_rows = []
        fed_repo = self.request.app.state.get(federation_repo_key)
        household_names: dict[str, str | None] = {}
        for rm in remote_members:
            if rm.instance_id not in household_names:
                inst = (
                    await fed_repo.get_instance(rm.instance_id)
                    if fed_repo is not None
                    else None
                )
                household_names[rm.instance_id] = (
                    inst.effective_display_name if inst is not None else None
                )
            remote_user = await user_repo.get_remote(rm.user_id)
            override = (
                remote_user.display_name
                if remote_user is not None and remote_user.display_name
                else None
            )
            # ``remote_users.picture_hash`` is kept fresh by USERS_SYNC
            # inbound; the bytes land in the shared
            # ``user_profile_pictures`` table keyed by user_id, so the
            # local picture endpoint serves them without any extra
            # routing.
            picture_hash = remote_user.picture_hash if remote_user is not None else None
            is_online = rm.user_id in online_ids
            is_idle = rm.user_id in idle_ids
            last_seen_at: str | None = None
            if online_svc is not None:
                ls = online_svc.last_seen(rm.user_id)
                last_seen_at = ls.isoformat() if ls is not None else None
            remote_rows.append(
                _remote_member_to_dict_signed(
                    self.request,
                    rm,
                    display_name_override=override,
                    personal_alias=aliases.get(rm.user_id),
                    picture_hash=picture_hash,
                    is_online=is_online,
                    is_idle=is_idle,
                    last_seen_at=last_seen_at,
                    mention=mention_tokens.get(rm.user_id),
                    household_name=household_names[rm.instance_id],
                ),
            )
        # ``is_owner`` on every row. On a stub the owner is mirrored as a
        # plain remote seat (its role CHECK has no ``owner``); the host's
        # invite roster named it (migration 0070), so show it as the owner
        # and the SPA offers no role change on it.
        space_svc = self.svc(space_service_key)
        space = await space_svc._require_space(space_id)
        owner_uid = await space_svc.owner_user_id(space)
        for row in local_rows:
            row["is_owner"] = row.get("role") == SpaceRole.OWNER.value
        for row in remote_rows:
            is_owner = (
                owner_uid is not None
                and row.get("user_id") == owner_uid
                and row.get("instance_id") == space.owner_instance_id
            )
            row["is_owner"] = is_owner
            if is_owner:
                row["role"] = SpaceRole.OWNER.value
        # §CP.F2: someone a guardian block separates from the viewer, either
        # way, shows by name only — no per-space or household picture, and
        # offline.
        withheld = await self.guardian_block_counterparts()
        rows = [
            name_only(row) if row.get("user_id") in withheld else row
            for row in local_rows + remote_rows
        ]
        return web.json_response(rows)

    async def post(self) -> web.Response:
        """Issue a pending invitation for a same-household user.

        Used to seat directly via :meth:`SpaceService.add_member`,
        which surprised invitees ("I'm suddenly in this space — no
        idea who put me here"). Now mirrors the cross-household
        flow: a row in ``space_invitations`` is created, the user
        sees it on ``GET /api/local_invites``, and they accept or
        decline via ``POST /api/local_invites/{id}/{decision}``.
        Returns 202 + ``{invitation_id}`` instead of the old 201 +
        ``{user_id, role}`` so the SPA can branch on the response.
        """
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        invitation_id = await svc.invite_local_user(
            space_id,
            actor_username=ctx.username,
            user_id=body["user_id"],
        )
        return web.json_response(
            {
                "invitation_id": invitation_id,
                "invited_user_id": body["user_id"],
                "status": "pending",
            },
            status=202,
        )


async def _read_multipart_image_bytes(request: web.AsyncRequest) -> bytes:
    if not request.content_type.startswith("multipart/"):
        raise ValueError("Expected multipart/form-data.")
    reader = await open_multipart(request, _PROFILE_PICTURE_MAX_UPLOAD_BYTES)
    field = await reader.next()
    if field is None:
        raise ValueError("No file part in upload.")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await field.read_chunk(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _PROFILE_PICTURE_MAX_UPLOAD_BYTES:
            raise ImageTooLargeError(_PROFILE_PICTURE_MAX_UPLOAD_BYTES)
        chunks.append(chunk)
    return b"".join(chunks)


class SpaceMemberMeProfileView(BaseView):
    """``PATCH /api/spaces/{id}/members/me`` — edit per-space profile.

    Picture uploads go to the dedicated picture endpoint; this handler
    handles ``space_display_name`` only.
    """

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        if "space_display_name" not in body:
            return error_response(
                422,
                "UNPROCESSABLE",
                "space_display_name is required.",
            )
        try:
            member = await svc.update_member_profile(
                space_id,
                ctx.user_id,
                actor_user_id=ctx.user_id,
                space_display_name=body["space_display_name"],
            )
        except KeyError:
            return error_response(
                404,
                "NOT_FOUND",
                "You are not a member of this space.",
            )
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        return web.json_response(_member_to_dict_signed(self.request, member, space_id))

    async def delete(self) -> web.Response:
        """Preserve the pre-existing ``DELETE /api/spaces/{id}/members/me``
        "leave space" shortcut that the frontend still uses."""
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        await svc.remove_member(
            space_id,
            actor_username=ctx.username,
            user_id=ctx.user_id,
        )
        return web.json_response({"ok": True})


class SpaceMemberLocationSharingView(BaseView):
    """``PATCH /api/spaces/{id}/members/me/location-sharing`` (§23.8.8).

    Member-self-service: flip the caller's
    ``space_members.location_share_enabled`` for this space without
    needing admin rights. Body: ``{"enabled": bool}``. Returns ``200``
    with ``{"location_share_enabled": bool}`` so the client store can
    update without an extra GET.

    The space admin can still see this member's GPS only when the
    space has ``feature_location = 1`` AND this flag is ``true``;
    flipping it OFF here stops the next presence broadcast from
    reaching this space. No data already in flight is "recalled" —
    the next ``PresenceUpdated`` is the one that's gated.
    """

    async def patch(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        body = await self.body()
        if "enabled" not in body or not isinstance(body["enabled"], bool):
            return error_response(
                422,
                "UNPROCESSABLE",
                "`enabled` must be a boolean.",
            )
        # A follower may not opt in (403 SUBSCRIBER_READ_ONLY); on opt-in
        # the service refires the member's current presence for this one
        # space so the pin appears at once.
        enabled = await self.svc(space_service_key).set_my_location_sharing(
            space_id, ctx.user_id, body["enabled"]
        )
        return web.json_response({"location_share_enabled": enabled})


class SpaceMemberMePictureView(BaseView):
    """``POST`` / ``DELETE /api/spaces/{id}/members/me/picture``."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        try:
            raw = await _read_multipart_image_bytes(self.request)
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        try:
            member = await svc.set_member_picture(
                space_id,
                ctx.user_id,
                actor_user_id=ctx.user_id,
                raw_bytes=raw,
            )
        except KeyError:
            return error_response(
                404,
                "NOT_FOUND",
                "You are not a member of this space.",
            )
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        return web.json_response(_member_to_dict_signed(self.request, member, space_id))

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        try:
            await svc.clear_member_picture(
                space_id,
                ctx.user_id,
                actor_user_id=ctx.user_id,
            )
        except KeyError:
            return error_response(
                404,
                "NOT_FOUND",
                "You are not a member of this space.",
            )
        return web.Response(status=204)


async def _require_picture_reader(view: BaseView, space_id: str) -> None:
    """The read gate for a space's pictures (member and author pictures,
    cover, icon): a bearer caller must be able to read the space
    (``require_reader``) — the seat-gate middleware lets a household admin
    through without a seat, so each picture route runs the gate itself.

    A signed URL carries no user and passes: it is a per-file capability
    minted only for someone who could read it when it was minted (a space
    route behind the read gate, or a pending invite's icon) — signed URLs
    live up to ~7 h (:data:`~socialhome.media_signer.EXP_BUCKET_SECONDS`
    plus the default TTL), so a seat lost since then does not revoke one."""
    ctx = view.user
    if ctx.auth_method == "signed_url":
        return
    await view.svc(space_service_key).require_reader(space_id, ctx.user_id)


class SpaceMemberPictureView(BaseView):
    """``GET /api/spaces/{id}/members/{user_id}/picture`` — stream WebP.
    Anyone who may read the space (:func:`_require_picture_reader`)."""

    async def get(self) -> web.Response:
        space_id = self.match("id")
        user_id = self.match("user_id")
        await _require_picture_reader(self, space_id)
        repo = self.svc(profile_picture_repo_key)
        got = await repo.get_member_picture(space_id, user_id)
        # §CP.F2: none for someone a guardian block separates from the caller.
        if got is not None and user_id in await self.guardian_block_counterparts():
            got = None
        if got is None:
            return error_response(
                404,
                "NOT_FOUND",
                "No per-space picture for this member.",
            )
        bytes_webp, _hash = got
        return web.Response(
            body=bytes_webp,
            content_type="image/webp",
            headers={
                "Content-Security-Policy": MEDIA_CSP,
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )


class SpaceAuthorsView(BaseView):
    """``GET /api/spaces/{id}/authors`` — the space's authors this household
    knows only from their published profiles (v_60): a GFS follower holds no
    roster. ``[{user_id, display_name, bio, picture_url}]`` (signed); name
    only across a guardian block (§CP.F2). Anyone who may read the space."""

    async def get(self) -> web.Response:
        space_id = self.match("id")
        await self.svc(space_service_key).require_reader(space_id, self.user.user_id)
        withheld = await self.guardian_block_counterparts()
        rows = []
        for p in await self.svc(space_author_profile_repo_key).list_for_space(space_id):
            blocked = p.author_user_id in withheld
            rows.append(
                {
                    "user_id": p.author_user_id,
                    "display_name": p.display_name,
                    "bio": None if blocked else p.bio,
                    "picture_url": (
                        None
                        if blocked or not p.picture_hash
                        else author_picture_url(
                            space_id, p.author_user_id, p.picture_hash
                        )
                    ),
                }
            )
        return self._json(self.sign_media(rows))


class SpaceAuthorPictureView(BaseView):
    """``GET /api/spaces/{id}/authors/{user_id}/picture`` — the WebP of a
    cached author profile (v_60). 404 when none, or across a guardian block.

    Anyone who may read the space (:func:`_require_picture_reader`, as
    the author list); a signed URL is the capability
    :class:`SpaceAuthorsView` and a space route's person summaries mint."""

    async def get(self) -> web.Response:
        space_id = self.match("id")
        user_id = self.match("user_id")
        await _require_picture_reader(self, space_id)
        got = await self.svc(space_author_profile_repo_key).get_picture(
            space_id, user_id
        )
        if got is not None and user_id in await self.guardian_block_counterparts():
            got = None
        if got is None:
            return error_response(404, "NOT_FOUND", "No picture for this author.")
        return web.Response(
            body=got[0],
            content_type="image/webp",
            headers={
                "Content-Security-Policy": MEDIA_CSP,
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )


class SpaceCoverView(BaseView):
    """Space hero image (§23 customization).

    * ``GET    /api/spaces/{id}/cover`` — stream the WebP bytes.
    * ``POST   /api/spaces/{id}/cover`` — multipart upload; owner/admin only.
    * ``DELETE /api/spaces/{id}/cover`` — remove the cover.
    """

    async def get(self) -> web.Response:
        # Auth enforced upstream by :class:`SignedMediaStrategy` (signed
        # URL) or :class:`BearerTokenStrategy` (fetch() callers); a bearer
        # caller must be able to read the space.
        space_id = self.match("id")
        await _require_picture_reader(self, space_id)
        repo = self.svc(space_cover_repo_key)
        got = await repo.get(space_id)
        if got is None:
            return error_response(
                404,
                "NOT_FOUND",
                "This space has no cover image set.",
            )
        bytes_webp, _hash = got
        return web.Response(
            body=bytes_webp,
            content_type="image/webp",
            headers={
                "Content-Security-Policy": MEDIA_CSP,
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        try:
            raw = await _read_multipart_image_bytes(self.request)
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        try:
            updated = await svc.set_cover(
                space_id,
                actor_username=ctx.username,
                raw_bytes=raw,
            )
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        payload = {
            "cover_hash": updated.cover_hash,
            "cover_url": f"api/spaces/{space_id}/cover?v={updated.cover_hash}",
        }
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(payload, signer)
        return web.json_response(payload)

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        try:
            await svc.clear_cover(
                space_id,
                actor_username=ctx.username,
            )
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        return web.Response(status=204)


class SpaceIconView(BaseView):
    """Space icon (avatar) image — distinct from the cover banner (§23).

    * ``GET    /api/spaces/{id}/icon`` — stream the WebP bytes.
    * ``POST   /api/spaces/{id}/icon`` — multipart upload; owner/admin only.
    * ``DELETE /api/spaces/{id}/icon`` — remove the icon (falls back to emoji).
    """

    async def get(self) -> web.Response:
        space_id = self.match("id")
        await _require_picture_reader(self, space_id)
        repo = self.svc(space_icon_repo_key)
        got = await repo.get(space_id)
        if got is None:
            return error_response(404, "NOT_FOUND", "This space has no icon set.")
        bytes_webp, _hash = got
        return web.Response(
            body=bytes_webp,
            content_type="image/webp",
            headers={
                "Content-Security-Policy": MEDIA_CSP,
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        try:
            raw = await _read_multipart_image_bytes(self.request)
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        try:
            updated = await svc.set_icon(
                space_id,
                actor_username=ctx.username,
                raw_bytes=raw,
            )
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        payload = {
            "icon_hash": updated.icon_hash,
            "icon_url": f"api/spaces/{space_id}/icon?v={updated.icon_hash}",
        }
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(payload, signer)
        return web.json_response(payload)

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        try:
            await svc.clear_icon(space_id, actor_username=ctx.username)
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        return web.Response(status=204)


class SpaceMemberDetailView(BaseView):
    """``PATCH`` / ``DELETE /api/spaces/{id}/members/{user_id}`` —
    change a member's role or remove them.

    ``{user_id}`` may be the literal string ``"me"``, which is resolved
    to the caller's own ``user_id`` — used by the "Leave space" button
    in the UI so it doesn't need to know the caller's id.
    """

    def _resolve_user_id(self) -> str:
        raw = self.match("user_id")
        return self.user.user_id if raw == "me" else raw

    async def patch(self) -> web.Response:
        """Change a member's role (``role`` in body).

        ``admin`` / ``moderator`` / ``member``. The owner sets any of them;
        an admin moves a member between ``member`` and ``moderator`` only
        (:func:`role_change_allowed` — 403 otherwise).

        On a member household the change is forwarded to the space's host
        (v_47): 202 ``{forwarded: true}``. The host decides; the new role
        arrives with its roster update, a refused one never does. 409
        ``HOST_TOO_OLD`` when the host can't take a forwarded role change.
        """
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        user_id = self._resolve_user_id()
        body = await self.body()
        role = str(body.get("role") or "").strip()
        if role not in _ASSIGNABLE_ROLES:
            return web.json_response(
                {
                    "error": {
                        "code": "UNPROCESSABLE",
                        "detail": "role must be 'admin', 'moderator' or 'member'",
                    }
                },
                status=422,
            )
        forwarded = await svc.set_role(
            space_id,
            actor_username=ctx.username,
            user_id=user_id,
            role=role,
        )
        if forwarded:
            return web.json_response(
                {"user_id": user_id, "role": role, "forwarded": True}, status=202
            )
        return web.json_response({"user_id": user_id, "role": role})

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        user_id = self._resolve_user_id()
        await svc.remove_member(
            space_id,
            actor_username=ctx.username,
            user_id=user_id,
        )
        return web.json_response({"ok": True})


class SpaceBanView(BaseView):
    """POST /api/spaces/{id}/ban — ban a person (``{user_id}``) or a whole
    household (``{instance_id}``, P7b). Exactly one of the two, else 422."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        user_id = body.get("user_id")
        instance_id = body.get("instance_id")
        reason = body.get("reason")
        reason = reason if isinstance(reason, str) else None
        named = [v for v in (user_id, instance_id) if v is not None]
        if len(named) != 1 or not isinstance(named[0], str) or not named[0]:
            raise ValueError("name exactly one of user_id / instance_id")
        if instance_id is not None:
            await svc.ban_household(
                space_id,
                actor_username=ctx.username,
                instance_id=instance_id,
                reason=reason,
            )
        else:
            await svc.ban(
                space_id,
                actor_username=ctx.username,
                user_id=user_id,
                reason=reason,
            )
        return web.json_response({"ok": True})


class SpaceInviteTokenView(BaseView):
    """``POST /api/spaces/{id}/invite-tokens`` — mint an invite link.
    ``GET`` — list the space's live links (admin or owner).

    POST body: ``{role?, uses?, ttl_seconds?: int | null, publish_to_gfs?,
    via?: "gfs" | "internal"}``.
    ``role`` is the seat the redeemer lands in (``member`` — the default
    — / ``subscriber`` / ``moderator`` / ``admin``) and is the ISSUER's
    decision: it is stored on the token row and the redeemer never gets to
    ask for it. Minting ``moderator`` takes the owner or an admin (who may
    promote to it), ``admin`` is owner-only, ``owner`` is never mintable.
    ``publish_to_gfs`` is a paired connection server's id — the link's
    blob is parked there and the response carries the shareable URL.

    ``via`` is the link's type: ``"gfs"`` — a household that never met us
    redeems it through the connection-server relay; ``"internal"`` — only
    households paired with us or reachable over the mesh, never touching a
    connection server. Omitted: ``"internal"`` on a private space whose
    owner has not turned ``features.private_gfs`` on, ``"gfs"`` otherwise.
    ``"gfs"`` on such a private space → 409 ``PRIVATE_GFS_OFF``; an
    unknown value, or ``"internal"`` with ``publish_to_gfs`` → 422.

    ``ttl_seconds`` bounds the link's lifetime and defaults to
    :data:`DEFAULT_INVITE_TOKEN_TTL_SECONDS` when omitted. **Both
    ``null`` and ``0`` mean "never expires"** (uses-limited only): the
    service's own contract is ``None``, and the SPA's expiry picker
    sends the integer ``0`` for its "Never" option, so the two spellings
    are normalised here at the boundary rather than leaving one of them
    to 422 on a perfectly reasonable request. Anything else must be a
    positive integer.

    GET returns only still-redeemable links: an expired or exhausted one
    grants nothing, so there is nothing to show or revoke.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        links = await svc.list_invite_links(space_id, actor_username=ctx.username)
        # Named here, not in the service: on a space hosted elsewhere the
        # links are the host's answer, and its wire shape stays as it is.
        people = await self.named_people(
            (str(link.get("created_by") or "") for link in links), space_id=space_id
        )
        tokens = []
        for link in links:
            person = people.get(str(link.get("created_by") or ""))
            tokens.append(
                {
                    **link,
                    "created_by_name": (
                        person.display_name if person is not None else None
                    ),
                }
            )
        return web.json_response({"tokens": tokens})

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        ttl_raw = body.get("ttl_seconds", DEFAULT_INVITE_TOKEN_TTL_SECONDS)
        ttl_seconds: int | None
        if ttl_raw is None:
            ttl_seconds = None
        else:
            # A JSON integer and nothing else. ``int()`` used to accept
            # — and silently reinterpret — everything nearby: ``0.5``
            # became ``0``, which this route maps to "never expires";
            # ``True`` became one second; ``"60"`` worked by accident and
            # taught callers a shape the API does not promise. An expiry
            # is a number the owner chose, so a value that is not one is
            # a client bug to report, not to guess at. ``bool`` is an
            # ``int`` subclass in Python and is excluded explicitly.
            if isinstance(ttl_raw, bool) or not isinstance(ttl_raw, int):
                return error_response(
                    422, "UNPROCESSABLE", "ttl_seconds must be an integer"
                )
            ttl_seconds = ttl_raw
            if ttl_seconds < 0:
                return error_response(
                    422, "UNPROCESSABLE", "ttl_seconds must not be negative"
                )
            if ttl_seconds == 0:
                # The SPA's "Never" option sends 0; the service spells
                # the same thing ``None``. Normalised here so one
                # boundary owns the two spellings.
                ttl_seconds = None
        role_raw = body.get("role") or SpaceRole.MEMBER.value
        if not isinstance(role_raw, str) or role_raw not in INVITE_LINK_ROLES:
            return error_response(422, "UNPROCESSABLE", INVITE_ROLE_ERROR)
        publish_raw = body.get("publish_to_gfs")
        via_raw = body.get("via")
        if via_raw is not None and via_raw not in INVITE_VIAS:
            return error_response(
                422, "UNPROCESSABLE", "via must be 'gfs' or 'internal'"
            )
        if via_raw == INVITE_VIA_INTERNAL and publish_raw:
            return error_response(
                422,
                "UNPROCESSABLE",
                "A local link is never published to a GFS.",
            )
        try:
            link = await svc.create_invite_link(
                space_id,
                actor_username=ctx.username,
                role=str(role_raw),
                uses=body.get("uses", 1),
                ttl_seconds=ttl_seconds,
                publish_to_gfs=str(publish_raw) if publish_raw else None,
                via=via_raw,
            )
        except GfsConnectionError as exc:
            # Nothing was persisted — the publish runs before the row is
            # written — so this is a clean "it didn't happen".
            #
            # The upstream's own words stay upstream. This used to answer
            # ``str(exc)``, which put
            # ``GFS rejected invite (HTTP 403): {"error": "not the owner
            # of this space"}`` into a toast: not a sentence anybody can
            # act on, and it binds our UI to another project's error
            # vocabulary. Map the status CLASS to something a person can
            # do, and keep the real text in the log where an operator
            # will look for it.
            log.warning(
                "invite publish to a connection server failed for space %s: %s",
                space_id,
                exc,
            )
            return error_response(
                422,
                "GFS_PUBLISH_FAILED",
                _gfs_publish_failure_message(exc.status),
            )
        return web.json_response(link, status=201)


class SpaceInviteTokenItemView(BaseView):
    """``DELETE /api/spaces/{id}/invite-tokens/{token}`` — revoke a link.

    Admin or owner; any admin of the space may revoke any of its links,
    including one another admin minted — a link belongs to the space, not
    to its minter. Idempotent (an unknown token still 204s), and total:
    the local row goes AND the blob comes down on the connection server
    it was published to. Revoking never un-seats anyone who already
    redeemed — that is member removal.
    """

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        await svc.revoke_invite_link(
            self.match("id"),
            self.match("token"),
            actor_username=ctx.username,
        )
        return web.Response(status=204)


class SpaceRemoteInviteView(BaseView):
    """``POST /api/spaces/{id}/remote-invites`` — §D1b cross-household
    private-space invitation. Body: ``{invitee_instance_id,
    invitee_user_id}``. Admin/owner only; target household must be a
    CONFIRMED peer.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        invitee_instance_id = body.get("invitee_instance_id")
        invitee_user_id = body.get("invitee_user_id")
        if not invitee_instance_id or not invitee_user_id:
            return error_response(
                422,
                "UNPROCESSABLE",
                "invitee_instance_id and invitee_user_id are required",
            )
        token = await svc.invite_remote_user(
            space_id,
            actor_username=ctx.username,
            invitee_instance_id=str(invitee_instance_id),
            invitee_user_id=str(invitee_user_id),
        )
        if token == "":
            # Forwarded to the host for owner approval (delegation OFF).
            return web.json_response({"status": "pending_owner_approval"}, status=202)
        return web.json_response({"token": token}, status=201)


class SpaceRemoteMemberRoleView(BaseView):
    """``PATCH`` / ``DELETE /api/spaces/{id}/remote-members/{instance_id}/{user_id}``
    — set a remote member's role (#114) or kick them (#114 phase 2).

    ``PATCH`` body ``{"role": "admin"|"moderator"|"member"}`` — the owner
    sets any of them, an admin moves a member between ``member`` and
    ``moderator`` only; the change federates to every member household via
    ``SPACE_MEMBER_ROLE_CHANGED``. ``moderator`` needs the member's home
    household at v_41 (403 "must upgrade" otherwise). On a member household
    the change is forwarded to the host (v_47): 202 ``{forwarded: true}``,
    or 409 ``HOST_TOO_OLD`` for a host that can't take it.

    ``DELETE`` — admin/owner only; routes through
    :meth:`SpaceService.remove_remote_member` which broadcasts
    ``SPACE_REMOTE_MEMBER_REMOVED`` to the kicked household and
    rotates the space epoch.
    """

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        instance_id = self.match("instance_id")
        user_id = self.match("user_id")
        body = await self.body()
        role = str(body.get("role") or "").strip()
        if role not in _ASSIGNABLE_ROLES:
            return error_response(
                422,
                "UNPROCESSABLE",
                "role must be 'admin', 'moderator' or 'member'",
            )
        forwarded = await svc.set_remote_member_role(
            space_id,
            actor_username=ctx.username,
            instance_id=instance_id,
            user_id=user_id,
            role=role,
        )
        body_out = {"instance_id": instance_id, "user_id": user_id, "role": role}
        if forwarded:
            return web.json_response({**body_out, "forwarded": True}, status=202)
        return web.json_response(body_out)

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        instance_id = self.match("instance_id")
        user_id = self.match("user_id")
        await svc.remove_remote_member(
            space_id,
            actor_username=ctx.username,
            instance_id=instance_id,
            user_id=user_id,
        )
        return web.json_response({"ok": True})


class LocalInviteCollectionView(BaseView):
    """``GET /api/local_invites`` — same-household invitations
    pending for the caller. Symmetric to
    :class:`RemoteInviteCollectionView` (which covers the §D1b
    cross-household case); both list endpoints feed
    ``RemoteInviteInboxBanner`` so a member sees pending invites
    regardless of who issued them.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        if ctx is None or ctx.user_id is None:
            return error_response(401, "UNAUTHENTICATED", "Login required.")
        invites = await self.svc(space_service_key).list_pending_local_invites(
            ctx.user_id
        )
        # The invitee is not a member yet: the icon is only reachable
        # through a signed URL, like every other space icon.
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(invites, signer, extra_fields=("space_icon_url",))
        return web.json_response(invites)


class LocalInviteDecisionView(BaseView):
    """``POST /api/local_invites/{id}/accept`` or ``/decline``."""

    async def post(self) -> web.Response:
        ctx = self.user
        if ctx is None or ctx.user_id is None:
            return error_response(401, "UNAUTHENTICATED", "Login required.")
        invitation_id = self.match("id")
        decision = self.match("decision")
        svc = self.svc(space_service_key)
        if decision == "accept":
            try:
                member = await svc.accept_local_invite(
                    invitation_id,
                    user_id=ctx.user_id,
                )
            except KeyError:
                return error_response(404, "NOT_FOUND", "Invitation not found.")
            return web.json_response(
                {"user_id": member.user_id, "role": member.role},
                status=200,
            )
        if decision == "decline":
            try:
                await svc.decline_local_invite(
                    invitation_id,
                    user_id=ctx.user_id,
                )
            except KeyError:
                return error_response(404, "NOT_FOUND", "Invitation not found.")
            return web.Response(status=204)
        return error_response(
            404,
            "NOT_FOUND",
            f"unknown decision {decision!r}",
        )


class RemoteInviteCollectionView(BaseView):
    """``GET /api/remote_invites`` — inbound cross-household private-space
    invites pending for the caller (§D1b). Allows the UI to render an
    "accept / decline" banner.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        if ctx is None or ctx.user_id is None:
            return web.json_response({"error": "unauthenticated"}, status=401)
        repo = self.svc(space_repo_key)
        rows = await repo.list_pending_remote_invites_for(ctx.user_id)
        return web.json_response(
            [
                {
                    "invite_token": r.get("invite_token"),
                    "space_id": r["space_id"],
                    "inviter_user_id": r.get("invited_by"),
                    "inviter_instance_id": r.get("remote_instance_id"),
                    "space_display_hint": r.get("space_display_hint"),
                    "expires_at": r.get("expires_at"),
                    "created_at": r.get("created_at"),
                }
                for r in rows
            ]
        )


class RemoteInviteDecisionView(BaseView):
    """``POST /api/remote_invites/{token}/accept`` or ``/decline``.

    Dispatched via the URL suffix — the matching route pattern carries
    the decision in ``decision``.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        if ctx is None or ctx.user_id is None:
            return web.json_response({"error": "unauthenticated"}, status=401)
        token = self.match("token")
        decision = self.match("decision")
        svc = self.svc(space_service_key)
        if decision == "accept":
            body = await self.body() if self.request.can_read_body else {}
            await svc.accept_remote_invite(
                token=token,
                user_id=ctx.user_id,
                # A local community's host needs the household's home rounded
                # to ~1 km with the accept; only sent once the person agreed.
                share_location=isinstance(body, dict)
                and body.get("share_location") is True,
            )
        elif decision == "decline":
            await svc.decline_remote_invite(token=token, user_id=ctx.user_id)
        else:
            return error_response(
                404,
                "NOT_FOUND",
                f"unknown decision {decision!r}",
            )
        return web.Response(status=204)


def _bootstrap_hint(
    body: dict,
    *,
    issuer_instance_id: str,
    token: str,
) -> InviteBootstrapHint | None:
    """Build the §D2b hint from a pasted invite code, or ``None``.

    An invite link minted for a stranger carries the issuer's public key
    material alongside the token — the Ed25519 identity key its instance
    id derives from, the static X25519 key-wrap key, and the signature
    binding the two. All three are mandatory: without them there is
    nothing to seal to and nothing to check a substitution against, so a
    partial set yields ``None`` and the redeem falls back to the
    direct-peer / mesh paths (which is also what an older code does).

    ``gfs`` is the base URL of the connection server that served the
    blob — the one relay known to reach the issuer.
    """
    identity_pk = str(body.get("issuer_identity_pk") or "").strip()
    keywrap_pk = str(body.get("issuer_keywrap_pk") or "").strip()
    keywrap_sig = str(body.get("issuer_keywrap_sig") or "").strip()
    if not (identity_pk and keywrap_pk and keywrap_sig):
        return None
    try:
        proto_version = int(body.get("issuer_proto_version") or 1)
    except TypeError, ValueError:
        proto_version = 1
    gfs_raw = body.get("gfs")
    return InviteBootstrapHint(
        invite_token=token,
        space_id=str(body.get("space_id") or "").strip(),
        instance_id=issuer_instance_id,
        identity_pk=identity_pk,
        keywrap_pk=keywrap_pk,
        keywrap_sig=keywrap_sig,
        proto_version=proto_version,
        display_hint=str(body.get("space_display_hint") or ""),
        expires_at=(str(body["expires_at"]) if body.get("expires_at") else None),
        gfs_url=str(gfs_raw).strip() if gfs_raw else "",
    )


log = logging.getLogger(__name__)


def _gfs_publish_failure_message(status: int | None) -> str:
    """A sentence a person can act on for a failed invite publish.

    One per status class, because that is the granularity at which the
    advice differs. Anything else — 5xx, a timeout, TLS, an unreachable
    host — collapses into "not now, try again", which is the honest
    answer: there is nothing the owner can fix.
    """
    if status == 403:
        return (
            "The GFS didn't accept this space's owner key "
            "— re-publish the space and try again"
        )
    if status == 429:
        return (
            "The GFS is getting too many requests from this household "
            "— try again in a minute"
        )
    return "The GFS couldn't publish the link right now"


#: Per-IP budget for ``GET /api/invite-links/{token}/code``. The token is
#: a uuid4 hex (128 bits), so this is not brute-force protection — nothing
#: is guessable here. It is ordinary anonymous-endpoint shedding: the
#: handler does two DB reads plus a signature-free payload build, and one
#: visitor legitimately hits it exactly once per link they open.
INVITE_CODE_RATE_LIMIT: int = 120
INVITE_CODE_RATE_WINDOW_S: int = 60


class InviteLinkCodeView(BaseView):
    """``GET /api/invite-links/{token}/code`` — the pasteable code, public.

    Answers ``{"code": "socialhome://invite#<blob>"}`` when ``token`` is a
    still-redeemable invite link on this household, and a flat ``404``
    for every other case — expired, exhausted, revoked, or never ours.
    The four are deliberately indistinguishable: a differentiated answer
    would turn this into a probe for which links a household has issued.

    **No authentication, by design.** The token IS the credential:
    whoever holds it can already redeem the link, so handing back the
    code that belongs to it grants nothing further. What it buys is the
    ``/join`` landing page's "wrong instance" fallback. An HTTPS invite
    link shared in a chat lands the receiver on the ISSUER's instance,
    where the redeem correctly refuses; the page then offers a code to
    paste into their own home — but a code the page mints client-side
    carries only the token, space id and issuer id, with none of the
    issuer's keys or the connection-server URL, so the receiving
    household cannot bootstrap a redeem with it. The fallback looked
    helpful and dead-ended every time. This hands over the real thing.
    """

    async def get(self) -> web.Response:
        limiter = self.request.app.state.get(rate_limiter_key)
        if limiter is not None:
            client_ip = client_bucket(self.request.remote_address.host)
            if not limiter.is_allowed(
                f"invite-link-code:{client_ip}",
                limit=INVITE_CODE_RATE_LIMIT,
                window_s=INVITE_CODE_RATE_WINDOW_S,
            ):
                return error_response(
                    429,
                    "RATE_LIMITED",
                    "Too many requests — wait a moment.",
                )
        token = self.match("token")
        code = await self.svc(space_service_key).invite_code_for_token(token)
        if code is None:
            return error_response(404, "NOT_FOUND", "No such invite link.")
        return web.json_response({"code": code})


class SpaceInviteLinkView(BaseView):
    """POST /api/spaces/invite-link — body ``{url}`` → ``{invite_code}``.

    The scanner / paste field got a GFS invite link (``…/join/{token}``, what
    the invite QR carries) instead of a code; the household asks that GFS for
    the code behind it (:mod:`socialhome.services.invite_link_service`, which
    guards the request) and the SPA carries on with ``POST /api/spaces/join``.
    404 when the invite expired or was revoked; 422 for a link this household
    won't follow; 502 when its server doesn't answer.
    """

    async def post(self) -> web.Response:
        _ = self.user
        body = await self.body()
        url = body.get("url") if isinstance(body, dict) else None
        code = await self.svc(invite_link_service_key).resolve(url)
        return self._json({"invite_code": code})


class SpaceJoinView(BaseView):
    """POST /api/spaces/join — accept an invite token.

    Accepts an optional ``issuer_instance_id`` body field. When present
    and not equal to our own instance, the service runs a §D2
    cross-instance handshake with the issuer; the issuer validates the
    token, seats us as a remote member, and ACKs back. Errors map to:

    * 422 — issuer not paired / token denied (``SpacePermissionError``)
    * 504 — issuer didn't respond within the timeout (``TimeoutError``)

    A code pasted from a household we have never met carries the
    issuer's public keys too (``issuer_identity_pk``,
    ``issuer_keywrap_pk``, ``issuer_keywrap_sig``,
    ``issuer_proto_version``, ``gfs``, ``expires_at``). Those build the
    §D2b bootstrap hint, which the service uses **only** when neither a
    direct pairing nor a mesh route reaches the issuer — both are
    strictly better and are tried first.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        issuer_raw = body.get("issuer_instance_id") if isinstance(body, dict) else None
        issuer_instance_id = str(issuer_raw).strip() if issuer_raw else None
        bootstrap = (
            _bootstrap_hint(
                body,
                issuer_instance_id=issuer_instance_id,
                token=body["token"],
            )
            if isinstance(body, dict) and issuer_instance_id
            else None
        )
        try:
            result = await svc.redeem_invite_token(
                body["token"],
                user_id=ctx.user_id,
                issuer_instance_id=issuer_instance_id or None,
                bootstrap=bootstrap,
                # The person agreed to send the household's home, rounded to
                # ~1 km, to a local community's host (after LOCATION_REQUIRED).
                share_location=isinstance(body, dict)
                and body.get("share_location") is True,
            )
        except TimeoutError as exc:
            return error_response(504, "ISSUER_TIMEOUT", str(exc))
        # ``SpacePermissionError`` from the cross-instance path means
        # the issuer wouldn't / couldn't honour the token — map to 422
        # so the SPA can render the issuer's reason verbatim. The local
        # path raises the same exception on a ban (banned=True), which
        # ``BaseView.dispatch`` already maps to 403; only catch and remap
        # here when the redeem actually went out over the wire.
        except SpacePermissionError as exc:
            # A coded refusal (a local community's LOCATION_REQUIRED /
            # OUTSIDE_AREA / JOIN_REQUEST_SENT …) keeps its own status and code.
            if (
                issuer_instance_id
                and not exc.banned
                and not isinstance(exc, CodedError)
            ):
                return error_response(422, "REDEEM_DENIED", str(exc))
            raise
        return web.json_response(result)


class _SpaceModerationBase(BaseView):
    """Shared serialisation for the moderation-queue views: the API item
    shape (``SpaceModerationService.describe``) with media URLs signed."""

    async def _items(self, items, *, with_current: bool) -> web.Response:
        svc = self.svc(space_moderation_service_key)
        payload = [await svc.describe(i, with_current=with_current) for i in items]
        # The submitter's name as this household knows them (per-space name,
        # household / ``remote_users``, roster seat); the service's own
        # lookup is the fallback. ``None`` — never the id — when nobody does.
        people = await self.named_people(
            (i.submitted_by for i in items), space_id=self.match("id")
        )
        for row in payload:
            person = people.get(str(row.get("submitted_by") or ""))
            if person is not None and person.display_name:
                row["submitted_by_display"] = person.display_name
        return web.json_response(self.sign_media(payload))


class SpaceModerationQueueView(_SpaceModerationBase):
    """``GET /api/spaces/{id}/moderation?status=pending|all`` — the queue
    (owner / admin / moderator). Pending by default."""

    async def get(self) -> web.Response:
        status = self.request.query.get("status", "pending")
        if status not in ("pending", "all"):
            return error_response(
                422, "UNPROCESSABLE", "status must be 'pending' or 'all'."
            )
        items = await self.svc(space_moderation_service_key).list_items(
            self.match("id"),
            actor_user_id=self.user.user_id,
            include_decided=status == "all",
        )
        return await self._items(items, with_current=True)


class SpaceModerationMineView(_SpaceModerationBase):
    """``GET /api/spaces/{id}/moderation/mine`` — the caller's own
    submissions, any status (any member). Nobody else's."""

    async def get(self) -> web.Response:
        items = await self.svc(space_moderation_service_key).list_mine(
            self.match("id"), user_id=self.user.user_id
        )
        return await self._items(items, with_current=False)


class SpaceModerationApproveView(BaseView):
    """``POST /api/spaces/{id}/moderation/{item_id}/approve`` ``{force?}``."""

    async def post(self) -> web.Response:
        item_id = self.match("item_id")
        body = await self.body() if self.request.can_read_body else {}
        force = bool(body.get("force", False)) if isinstance(body, dict) else False
        result = await self.svc(space_moderation_service_key).approve(
            self.match("id"),
            item_id,
            actor_user_id=self.user.user_id,
            force=force,
        )
        return web.json_response(
            {
                "item_id": item_id,
                # ``publishing``: approved on this member household and
                # handed to the space's host, which publishes it (v_43).
                "status": "publishing" if result.publishing else "approved",
                "target_id": result.target_id,
                # Legacy alias (the posts-only queue's response).
                "post_id": result.post_id,
                # False: published, but a part (a poll, a listing) did not
                # save — approving again finishes it.
                "complete": result.complete,
            }
        )


class SpaceModerationRejectView(BaseView):
    """``POST /api/spaces/{id}/moderation/{item_id}/reject`` ``{reason?}``."""

    async def post(self) -> web.Response:
        item_id = self.match("item_id")
        body = await self.body() if self.request.can_read_body else {}
        reason = body.get("reason") if isinstance(body, dict) else None
        if reason is not None and not isinstance(reason, str):
            return error_response(422, "UNPROCESSABLE", "reason must be a string.")
        await self.svc(space_moderation_service_key).reject(
            self.match("id"),
            item_id,
            actor_user_id=self.user.user_id,
            reason=reason,
        )
        return web.json_response({"item_id": item_id, "status": "rejected"})


class SpaceBanListView(BaseView):
    """GET /api/spaces/{id}/bans — list banned members (admin)."""

    async def get(self) -> web.Response:
        ctx = self.user
        space_svc = self.svc(space_service_key)
        space_id = self.match("id")
        space = await space_svc._require_space(space_id)
        await space_svc._require_admin_or_owner(space, ctx.username)
        repo = self.svc(space_repo_key)
        # Named here, not in the repo rows: ``list_bans`` also feeds the
        # space-sync exporter, whose wire shape must not change.
        people = await self.with_people(
            await repo.list_bans(space_id), space_id=space_id
        )
        fed_repo = self.svc(federation_repo_key)
        names: dict[str, str | None] = {}

        async def household_name(instance_id: str | None) -> str | None:
            if not instance_id:
                return None
            if instance_id not in names:
                peer = await fed_repo.get_instance(instance_id)
                names[instance_id] = peer.display_name if peer else None
            return names[instance_id]

        rows = []
        for p in people:
            iid = await space_svc.banned_household_of(space_id, str(p["user_id"]))
            rows.append(
                {
                    **p,
                    "kind": "person",
                    "instance_id": iid,
                    "household_name": await household_name(iid),
                    # An admin gets no Unban the server would refuse.
                    "banned_by_owner": await space_svc.ban_made_by_owner(
                        space, p.get("banned_by")
                    ),
                }
            )
        for row in await repo.list_household_bans(space_id):
            rows.append(
                {
                    **row,
                    "kind": "household",
                    "household_name": await household_name(str(row["instance_id"])),
                    "banned_by_owner": await space_svc.ban_made_by_owner(
                        space, row.get("banned_by")
                    ),
                }
            )
        return web.json_response(rows)


class SpaceHouseholdUnbanView(BaseView):
    """DELETE /api/spaces/{id}/household-bans/{instance_id} — lift a
    household ban (admin, P7b)."""

    async def delete(self) -> web.Response:
        await self.svc(space_service_key).unban_household(
            self.match("id"),
            actor_username=self.user.username,
            instance_id=self.match("instance_id"),
        )
        return web.json_response({"ok": True})


class SpaceUnbanView(BaseView):
    """DELETE /api/spaces/{id}/bans/{user_id} — unban (admin)."""

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        user_id = self.match("user_id")
        await svc.unban(
            space_id,
            actor_username=ctx.username,
            user_id=user_id,
        )
        return web.json_response({"ok": True})


#: "Sync now" asks per space and hour. A host allows 5 BEGINs an hour per
#: (household, space) and the periodic rounds use 2, so these 3 never make
#: a host refuse the periodic sync.
SYNC_NOW_RATE_LIMIT: int = 3
SYNC_NOW_RATE_WINDOW_S: int = 3600


def _sync_now_key(space_id: str) -> str:
    """The rate-limit bucket of "Sync now": per space, for the whole
    household (every member shares it)."""
    return f"space-sync-now:{space_id}"


def sync_now_wait_s(limiter: RateLimiter | None, space_id: str) -> int:
    """Seconds until "Sync now" is allowed again for *space_id*; ``0``
    when it is now (or no limiter is wired). A pure read."""
    if limiter is None or limiter.has_room(
        _sync_now_key(space_id),
        limit=SYNC_NOW_RATE_LIMIT,
        window_s=SYNC_NOW_RATE_WINDOW_S,
    ):
        return 0
    return limiter.retry_after_s(
        _sync_now_key(space_id), window_s=SYNC_NOW_RATE_WINDOW_S
    )


class SpaceSyncTriggerView(BaseView):
    """POST /api/spaces/{id}/sync — "Sync now", any seat (a follower syncs
    like a member, P10).

    The small incremental ``SPACE_SYNC_BEGIN`` of one round, right away
    (``SpaceSyncScheduler.sync_now``), to each household acting as the
    space's host — one reached only over the mesh too — never to a paired
    co-member (its BEGIN budget for us is not ours to spend); a space hosted
    here asks its paired member households. Never a full stream. Returns ``202 Accepted`` with the households asked; the
    streams arrive on their own (the ``space.sync_state`` frame tells).
    ``429`` past :data:`SYNC_NOW_RATE_LIMIT` an hour for the space.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        space_svc = self.svc(space_service_key)
        space_id = self.match("id")
        await space_svc._require_space(space_id)
        await space_svc._require_member(space_id, ctx.user_id)
        limiter = self.request.app.state.get(rate_limiter_key)
        key = _sync_now_key(space_id)
        if limiter is not None and not limiter.is_allowed(
            key,
            limit=SYNC_NOW_RATE_LIMIT,
            window_s=SYNC_NOW_RATE_WINDOW_S,
        ):
            # When the next one is allowed: the SPA disables "Check now"
            # with "You can check again in {m} min".
            wait = limiter.retry_after_s(key, window_s=SYNC_NOW_RATE_WINDOW_S)
            resp = error_response(
                429,
                "RATE_LIMITED",
                "Synced a moment ago — try again later.",
                extra={"retry_after_s": wait},
            )
            resp.headers["Retry-After"] = str(wait)
            return resp
        targets = await self.svc(space_sync_scheduler_key).sync_now(space_id)
        return web.json_response({"space_id": space_id, "targets": targets}, status=202)


class SpaceFeedReadView(BaseView):
    """``POST /api/spaces/{id}/feed/read`` — the caller viewed the space's
    Feed; the Spaces list's "N new" starts again from now. Any seat."""

    async def post(self) -> web.Response:
        await self.svc(space_service_key).mark_feed_read(
            self.match("id"), self.user.user_id
        )
        return web.Response(status=204)


class SpaceFeedView(BaseView):
    """GET /api/spaces/{id}/feed — space post feed.

    Each post dict carries an optional ``bot`` sub-object when the post
    was authored by the bot-bridge (``author == SYSTEM_AUTHOR``). The
    frontend uses it to render the bot icon + name + attribution line
    instead of the generic "Home Assistant" system chrome.
    """

    async def get(self) -> web.Response:
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        before = self.request.query.get("before")
        limit = min(max(int(self.request.query.get("limit", 20)), 1), 50)
        posts = await svc.list_feed(
            space_id, viewer_user_id=self.user.user_id, before=before, limit=limit
        )
        return web.json_response(await _space_post_payloads(self, posts))


async def _space_post_payloads(view: BaseView, posts: list[Post]) -> list[dict]:
    """Space posts as the SPA reads them — the feed's shape, which a
    post's permalink shares (``GET /api/spaces/{id}/posts/{post_id}``)."""
    bot_repo = view.svc(space_bot_repo_key)
    user_repo = view.svc(user_repo_key)
    # Resolve bot personas for any system-author posts in one round-trip
    # per unique bot_id. The feed is capped at 50 so this is bounded.
    bot_ids = {
        p.bot_id for p in posts if p.author == SYSTEM_AUTHOR and p.bot_id is not None
    }
    bots_by_id = {}
    creators_by_user_id: dict[str, str] = {}
    for bid in bot_ids:
        b = await bot_repo.get(bid)
        if b is None:
            continue
        bots_by_id[bid] = b
        if b.created_by not in creators_by_user_id:
            creator = await user_repo.get_by_user_id(b.created_by)
            creators_by_user_id[b.created_by] = (
                creator.display_name if creator else b.created_by
            )

    # Match the household-feed shape — every type-specific field
    # the SPA needs to render rich posts (image_urls, location,
    # file_meta, reactions, linked_event_id, linked_highlight_id,
    # edited_at) needs to ride along.  The previous shape only
    # carried ``content`` + ``media_url`` so location / image /
    # file / event posts in space feeds rendered as bare text.
    signer = view.request.app.state.get(media_signer_key)
    # Video posts transcode in the background — surface a live
    # ``media_status`` so the SPA renders a "Processing…" placeholder
    # until the ``.webm`` exists. One batched repo read per request.
    video_fns = [
        fn
        for p in posts
        if p.type is PostType.VIDEO and (fn := media_filename(p.media_url)) is not None
    ]
    statuses = await view.svc(media_transcode_repo_key).status_for(video_fns)
    out: list[dict] = []
    for p in posts:
        payload = {
            "id": p.id,
            "author": p.author,
            "type": p.type.value,
            "content": p.content,
            "media_url": p.media_url,
            "image_urls": list(p.image_urls or ()),
            "file_meta": (
                {
                    "url": p.file_meta.url,
                    "mime_type": p.file_meta.mime_type,
                    "original_name": p.file_meta.original_name,
                    "size_bytes": p.file_meta.size_bytes,
                }
                if p.file_meta is not None
                else None
            ),
            "location": (
                {
                    "lat": p.location.lat,
                    "lon": p.location.lon,
                    "label": p.location.label,
                }
                if p.location is not None
                else None
            ),
            "reactions": {
                emoji: sorted(uids) for emoji, uids in (p.reactions or {}).items()
            },
            "comment_count": p.comment_count,
            "pinned": p.pinned,
            "edited_at": p.edited_at.isoformat() if p.edited_at else None,
            "linked_event_id": p.linked_event_id,
            "linked_highlight_id": p.linked_highlight_id,
            # ``thumbnail_url`` inside is signed by the pass below.
            "link_preview": link_preview_to_dict(p.link_preview),
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "bot": _bot_view(p.bot_id, bots_by_id, creators_by_user_id)
            if p.author == SYSTEM_AUTHOR
            else None,
        }
        if p.type is PostType.VIDEO:
            fn = media_filename(p.media_url)
            payload["media_status"] = statuses.get(fn, READY) if fn else READY
            # Signed poster (the ``.webp`` sibling of the ``.webm``
            # ``media_url``) — set the *unsigned* path so the
            # ``sign_media_urls_in`` pass below signs it alongside
            # ``media_url`` (``media_thumbnail_url`` is signable).
            poster = video_poster_path(p.media_url)
            if poster is not None:
                payload["media_thumbnail_url"] = poster
        if signer is not None:
            sign_media_urls_in(payload, signer)
        out.append(sanitise_for_api(payload))
    return out


def _bot_view(
    bot_id: str | None,
    bots_by_id: dict,
    creators_by_user_id: dict[str, str],
) -> dict | None:
    """Render the ``bot`` sub-object for a feed post, or ``None`` fallback.

    None signals "this is a system-authored post but the bot has been
    deleted" — the frontend falls back to the generic HA avatar.
    """
    if bot_id is None:
        return None
    bot = bots_by_id.get(bot_id)
    if bot is None:
        return None
    return {
        "bot_id": bot.bot_id,
        "scope": bot.scope.value,
        "name": bot.name,
        "icon": bot.icon,
        "created_by_display_name": creators_by_user_id.get(
            bot.created_by, bot.created_by
        ),
    }


async def _remote_member_pin_entries(
    request: web.AsyncRequest,
    space_id: str,
    *,
    mode_filter: str = "gps",
) -> list[dict]:
    """Return location entries for remote members of a space.

    Reads the ``space_remote_member_locations`` table populated by
    :class:`PrivateSpaceInviteHandler._on_space_location_updated` and
    enriches each row with the member's display name from
    ``space_remote_members`` (with a fallback to ``remote_users`` if a
    rename arrived since the §D1b accept). ``mode_filter`` picks which
    rows to surface — the host's space privacy tier (gps / zone_only)
    is the authority; rows whose stored mode disagrees are dropped so
    the response matches the host's chosen tier.
    """
    repo = request.app.state.get(space_remote_location_repo_key)
    member_repo = request.app.state.get(space_remote_member_repo_key)
    if repo is None or member_repo is None:
        return []
    # ``picture_url`` stays unsigned here: the view signs the whole
    # response once (``_signed``) — a second pass appends a second
    # ``exp``/``sig`` pair.
    locs = await repo.list_for_space(space_id)
    if not locs:
        return []
    members = {
        (m.instance_id, m.user_id): m
        for m in await member_repo.list_for_space(space_id)
    }
    user_repo = request.app[user_repo_key]
    fed_repo = request.app.state.get(federation_repo_key)
    # A pin is only sent when it changes, so a household that can't be
    # reached leaves its last pin standing: shown as last known, not as
    # "here since". Unknown (a mesh-only member, no row) reads as reachable.
    unreachable: dict[str, bool] = {}
    out: list[dict] = []
    for loc in locs:
        if loc.mode != mode_filter:
            continue
        rm = members.get((loc.instance_id, loc.user_id))
        if rm is None:
            # Location row outlived the member row — skip it. A
            # SPACE_REMOTE_MEMBER_REMOVED should have cascaded the
            # delete; this is defence-in-depth.
            continue
        # Display name: prefer the fresh ``users``/``remote_users`` row
        # over the §D1b accept-time snapshot. Same rule the members
        # endpoint uses.
        display_name = rm.display_name
        remote_user = await user_repo.get_remote(loc.user_id)
        if remote_user is not None and remote_user.display_name:
            display_name = remote_user.display_name
        # Picture URL: ``USERS_SYNC`` lands the WebP bytes in the
        # shared ``user_profile_pictures`` table keyed by user_id;
        # ``UserPictureView`` serves them whether the target is
        # local or remote. Mirror what ``_remote_member_to_dict``
        # does so the map pin shows the member's avatar instead
        # of just initials. Was previously hardcoded ``None``
        # (Pascal's report: "the space/map does not render image
        # profile on the map, only for myself - not for someone
        # on another household").
        picture_hash = remote_user.picture_hash if remote_user is not None else None
        picture_url = (
            # The hash comes over federation — encode it so it can't add
            # query parameters of its own.
            f"api/users/{loc.user_id}/picture?v={quote(picture_hash, safe='')}"
            if picture_hash
            else None
        )
        entry: dict = {
            "user_id": loc.user_id,
            "username": None,
            "display_name": display_name,
            "state": "home",
            "picture_url": picture_url,
            "instance_id": loc.instance_id,
            "updated_at": loc.updated_at,
            # The sender's time of the change (inside its sealed payload).
            "located_since": loc.updated_at,
            "stale": await _household_unreachable(
                fed_repo, loc.instance_id, unreachable
            ),
        }
        if mode_filter == "gps":
            entry["latitude"] = loc.latitude
            entry["longitude"] = loc.longitude
            entry["gps_accuracy_m"] = loc.accuracy_m
        else:  # zone_only
            entry["zone_id"] = loc.zone_id
            entry["zone_name"] = loc.zone_name
        out.append(entry)
    return out


async def _household_unreachable(
    fed_repo, instance_id: str, seen: dict[str, bool]
) -> bool:
    """Whether we hold ``instance_id`` as unreachable (memoised per call)."""
    if instance_id not in seen:
        inst = (
            await fed_repo.get_instance(instance_id) if fed_repo is not None else None
        )
        seen[instance_id] = bool(inst is not None and inst.unreachable_since)
    return seen[instance_id]


class SpacePresenceView(BaseView):
    """``GET /api/spaces/{id}/presence`` — §23.80 space-scoped presence.

    Only members of the space see this. When ``feature_location`` is
    disabled, returns an empty list so the frontend can hide the map
    without a special 403. When enabled, returns each member's GPS pin
    (subject to their per-member ``location_share_enabled`` opt-in).

    The response NEVER carries ``zone_name`` — HA-defined zone names
    are stripped at the household boundary. Per-space display zones
    live in ``space_zones`` (§23.8.7) and are matched to GPS
    client-side. See §25.10.3 WS-events table.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        if ctx is None or ctx.user_id is None:
            return error_response(
                401,
                "UNAUTHENTICATED",
                "Authentication required.",
            )
        space_id = self.match("id")
        repo = self.svc(space_repo_key)
        # A seat, checked before the space row — a follower's included
        # (P10: it reads the map); an unknown id answers the same 403 —
        # no existence oracle.
        await require_seat(repo, space_id, ctx.user_id)
        space = await self.svc(space_service_key)._require_space(space_id)
        if not space.features.location:
            return web.json_response(
                {
                    "feature_enabled": False,
                    "entries": [],
                    "total_members": 0,
                    "sharing_count": 0,
                }
            )
        members = await repo.list_members(space_id)
        opted_in = {m.user_id for m in members if m.location_share_enabled}
        presence_svc = self.svc(presence_service_key)
        # §CP.F2: no pin for anyone a guardian block separates from the
        # viewer, either way (``GET /api/presence`` leaves them out too).
        withheld = await self.guardian_block_counterparts()
        entries = [
            p
            for p in await presence_svc.list_presence_for_members(opted_in)
            if p.user_id not in withheld
        ]
        mode = space.features.location_mode
        # SPA header reads "X sharing / Y members" — Y is the full
        # space roster including remote members from other households
        # (federated via #426 member-list mirror + chunked sync), not
        # just the locals or the active-GPS subset.
        remote_member_repo = self.request.app.state.get(space_remote_member_repo_key)
        remote_member_count = 0
        if remote_member_repo is not None:
            remote_member_count = len(
                await remote_member_repo.list_for_space(space_id),
            )
        total_members = len(members) + remote_member_count
        # X is the number of members who have OPTED IN to sharing. For
        # locals that's ``location_share_enabled=1`` on their row. For
        # remotes we count anyone with a current pin row (the existence
        # of the row is the cross-household proxy for "opted in to share
        # with this space" — the row only lands when their outbound
        # actually fired with sharing on).
        remote_loc_repo = self.request.app.state.get(space_remote_location_repo_key)
        remote_sharing = 0
        if remote_loc_repo is not None:
            remote_locs = await remote_loc_repo.list_for_space(space_id)
            remote_sharing = sum(1 for loc in remote_locs if loc.mode == mode)
        sharing_count = len(opted_in) + remote_sharing

        if mode == "zone_only":
            # Match each opted-in member's GPS to a space zone server-side
            # so the response carries zone labels only — never raw
            # coordinates. Members outside every zone are dropped from
            # the response (matches the outbound's silent-skip rule).
            zone_repo = self.svc(space_zone_repo_key)
            zones = await zone_repo.list_for_space(space_id)
            response_entries = []
            for p in entries:
                if p.latitude is None or p.longitude is None:
                    continue
                matched = match_zone(zones, p.latitude, p.longitude)
                if matched is None:
                    continue
                response_entries.append(
                    {
                        "user_id": p.user_id,
                        "username": p.username,
                        "display_name": p.display_name,
                        "state": p.state,
                        "zone_id": matched.id,
                        "zone_name": matched.name,
                        "picture_url": p.picture_url,
                        "updated_at": p.updated_at,
                        "located_since": p.located_since or p.updated_at,
                    },
                )
            # Remote member pins are added as ``zone_only`` entries
            # only — the sender already applied the zone-only filter
            # before federating, so we trust the ``mode`` field on
            # the stored row.
            response_entries.extend(
                e
                for e in await _remote_member_pin_entries(
                    self.request,
                    space_id,
                    mode_filter="zone_only",
                )
                if e["user_id"] not in withheld
            )
            return web.json_response(
                _signed(
                    self.request,
                    {
                        "feature_enabled": True,
                        "location_mode": "zone_only",
                        "entries": response_entries,
                        "total_members": total_members,
                        "sharing_count": sharing_count,
                    },
                ),
            )

        # gps mode (default)
        local_entries = [
            {
                "user_id": p.user_id,
                "username": p.username,
                "display_name": p.display_name,
                "state": p.state,
                "latitude": p.latitude,
                "longitude": p.longitude,
                "gps_accuracy_m": p.gps_accuracy_m,
                "picture_url": p.picture_url,
                "updated_at": p.updated_at,
                "located_since": p.located_since or p.updated_at,
            }
            for p in entries
        ]
        remote_entries = [
            e
            for e in await _remote_member_pin_entries(self.request, space_id)
            if e["user_id"] not in withheld
        ]
        return web.json_response(
            _signed(
                self.request,
                {
                    "feature_enabled": True,
                    "location_mode": "gps",
                    "entries": local_entries + remote_entries,
                    "total_members": total_members,
                    "sharing_count": sharing_count,
                },
            )
        )


class SpacePostItemView(BaseView):
    """GET/PATCH/DELETE /api/spaces/{id}/posts/{post_id} — read, edit or
    delete a single space post.

    GET is the post's permalink (a notification opens it): the feed's
    shape and read gate (any seat, else 403); 404 once deleted or for a
    post of another space.

    The household-feed twin lives at ``/api/feed/posts/{id}`` and
    routes through ``feed_service``; this view delegates to
    ``space_service`` so the soft-delete + ``SpacePostDeleted``
    federation broadcast fire (the household feed_service can't reach
    the ``space_posts`` table).

    Without this view, the SPA's ``api.delete('/api/spaces/.../posts/...')``
    hit the routing-layer 404 (no handler invoked, no server log),
    and ``handleDelete``'s async-fn rejection was silently swallowed.

    Scope (§24.11): both act only on a post of the PATH space — a post id
    of another space is 404 and unchanged, whatever the caller's role
    there (the service checks authority on the post's own space).
    """

    async def get(self) -> web.Response:
        post = await self.svc(space_service_key).read_post(
            self.match("id"), self.match("post_id"), viewer_user_id=self.user.user_id
        )
        (payload,) = await _space_post_payloads(self, [post])
        return web.json_response(payload)

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        post_id = self.match("post_id")
        body = await self.body()
        new_content = body.get("content")
        if new_content is None:
            return error_response(
                422,
                "VALIDATION_ERROR",
                "content is required.",
            )
        try:
            post = await svc.edit_post(
                post_id,
                editor_user_id=ctx.user_id,
                new_content=new_content,
                space_id=self.match("id"),
            )
        except KeyError:
            return error_response(404, "NOT_FOUND", "Post not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        return web.json_response(
            {
                "id": post.id,
                "content": post.content,
                "edited_at": (post.edited_at.isoformat() if post.edited_at else None),
            },
        )

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        post_id = self.match("post_id")
        try:
            await svc.delete_post(
                post_id, actor_user_id=ctx.user_id, space_id=self.match("id")
            )
        except KeyError:
            return error_response(404, "NOT_FOUND", "Post not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        return web.Response(status=204)


class SpacePostCollectionView(BaseView):
    """POST /api/spaces/{id}/posts — create a post in a space.

    Optional ``poll`` / ``schedule`` objects attach a reply poll / schedule
    poll atomically. Under ``MODERATED`` posts a member's post answers 202
    (``BaseView._queued``) and nothing is published until approval."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        body = await self.body()
        raw_images = body.get("image_urls") or []
        if not isinstance(raw_images, list):
            return error_response(
                422,
                "VALIDATION_ERROR",
                "image_urls must be a list of strings.",
            )
        # A poll / schedule poll rides in the same request so it is created
        # with the post — or reviewed with it under MODERATED posts (202).
        attachments = {k: body[k] for k in ("poll", "schedule") if body.get(k)}
        post = await svc.create_post(
            space_id,
            author_user_id=ctx.user_id,
            type=body.get("type", "text"),
            content=body.get("content"),
            media_url=strip_signature_query(body.get("media_url")),
            image_urls=tuple(strip_signature_query(str(u)) for u in raw_images),
            location=_extract_location(body),
            no_link_preview=bool(body.get("no_link_preview", False)),
            attachments=attachments or None,
        )
        response: dict = {
            "id": post.id,
            "type": post.type.value,
            "content": post.content,
        }
        if post.location is not None:
            response["location"] = {
                "lat": post.location.lat,
                "lon": post.location.lon,
                "label": post.location.label,
            }
        return web.json_response(response, status=201)


def _extract_location(body: dict) -> LocationData | None:
    """Pull a ``location`` block out of the request body.

    Mirrors :func:`socialhome.routes.feed._extract_location`. Returns
    ``None`` when no location was supplied; the service rejects a
    ``LOCATION`` post that arrives without coords.
    """
    raw = body.get("location")
    if not isinstance(raw, dict):
        return None
    lat = raw.get("lat")
    lon = raw.get("lon")
    if lat is None or lon is None:
        return None
    return LocationData(lat=float(lat), lon=float(lon), label=raw.get("label"))


class SpaceOwnershipView(BaseView):
    """``POST /api/spaces/{id}/ownership`` — transfer ownership (§23.48)."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        new_owner = str(body.get("to_user_id") or "").strip()
        if not new_owner:
            return web.json_response(
                {
                    "error": {
                        "code": "UNPROCESSABLE",
                        "detail": "to_user_id is required",
                    }
                },
                status=422,
            )
        await svc.transfer_ownership(
            self.match("id"),
            actor_username=ctx.username,
            to_user_id=new_owner,
        )
        return web.json_response(
            {"space_id": self.match("id"), "new_owner_user_id": new_owner},
        )


class SpaceJoinRequestCollectionView(BaseView):
    """``GET /api/spaces/{id}/join-requests`` + ``POST /api/spaces/{id}/join-requests``.

    * ``GET`` — admin/owner only: list pending requests.
    * ``POST`` — any authenticated user: request to join (if space
      allows request-to-join).
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        space_id = self.match("id")
        requests = await svc.list_pending_join_requests(
            space_id,
            actor_username=ctx.username,
        )
        rows = [sanitise_for_api(r) for r in requests]
        # The service names an applicant from their seat / local row; this
        # household may also know them from its paired households
        # (``remote_users``) — and the queue shows their picture.
        people = await self.named_people(
            (str(r.get("user_id") or "") for r in rows), space_id=space_id
        )
        for row in rows:
            person = people.get(str(row.get("user_id") or ""))
            row["display_name"] = (
                person.display_name if person is not None else None
            ) or row.get("display_name")
            row["picture_url"] = person.picture_url if person is not None else None
        return web.json_response(self.sign_media(rows))

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        request_id = await svc.request_join(
            self.match("id"),
            user_id=ctx.user_id,
            message=body.get("message"),
            # Only when the person agreed in the SPA: a follower stepping up
            # into a local community hosted elsewhere sends its household's
            # home rounded to ~1 km to that host.
            share_location=body.get("share_location") is True,
        )
        # ``open`` space hosted here: seated at once, no request to review.
        return web.json_response(
            {"request_id": request_id, "joined": request_id is None}, status=201
        )


class SpaceJoinRequestDetailView(BaseView):
    """``POST /api/spaces/{id}/join-requests/{request_id}/{action}``.

    ``action`` must be ``approve`` or ``deny``. ``approve`` takes an
    optional body ``{"via": "inline" | "review"}`` (default ``review``):
    the "Needs you" one-tap button sends ``inline``, which the service
    refuses with ``409 REVIEW_REQUIRED`` for a request that needs the
    review page. Any other ``via`` answers 422.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        action = self.match("action")
        request_id = self.match("request_id")
        if action == "approve":
            body = await self.body() if self.request.can_read_body else {}
            via = (
                body.get("via", APPROVE_VIA_REVIEW) if isinstance(body, dict) else None
            )
            if not isinstance(via, str) or via not in APPROVE_VIAS:
                return web.json_response(
                    {
                        "error": {
                            "code": "UNPROCESSABLE",
                            "detail": "via must be 'inline' or 'review'",
                        }
                    },
                    status=422,
                )
            member = await svc.approve_join_request(
                request_id,
                actor_username=ctx.username,
                space_id=self.match("id"),
                via=via,
            )
            # ``member`` is None for a §D2 remote applicant (the seat is
            # finalised on the applicant's household) — return the status
            # without the seat fields rather than dereferencing None.
            resp: dict = {"request_id": request_id, "status": "approved"}
            if member is not None:
                resp["space_id"] = member.space_id
                resp["user_id"] = member.user_id
            return web.json_response(resp)
        if action == "deny":
            await svc.deny_join_request(
                request_id,
                actor_username=ctx.username,
                space_id=self.match("id"),
            )
            return web.json_response(
                {"request_id": request_id, "status": "denied"},
            )
        return web.json_response(
            {
                "error": {
                    "code": "UNPROCESSABLE",
                    "detail": "action must be 'approve' or 'deny'",
                }
            },
            status=422,
        )


class SpacePostReactionView(BaseView):
    """``POST /api/spaces/{id}/posts/{post_id}/reactions`` +
    ``DELETE /api/spaces/{id}/posts/{post_id}/reactions/{emoji}``.

    ``POST`` body: ``{emoji: "👍"}`` — adds a reaction.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        emoji = str(body.get("emoji") or "").strip()
        if not emoji:
            return web.json_response(
                {
                    "error": {
                        "code": "UNPROCESSABLE",
                        "detail": "emoji is required",
                    }
                },
                status=422,
            )
        await svc.add_reaction(
            self.match("post_id"),
            space_id=self.match("id"),
            user_id=ctx.user_id,
            emoji=emoji,
        )
        return web.json_response(
            {"post_id": self.match("post_id"), "emoji": emoji},
            status=201,
        )

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        await svc.remove_reaction(
            self.match("post_id"),
            space_id=self.match("id"),
            user_id=ctx.user_id,
            emoji=self.match("emoji"),
        )
        return web.json_response({"ok": True})


class AdminSpaceCollectionView(BaseView):
    """``GET /api/admin/spaces`` — household-admin list of every space.

    Admin-only: shows active (non-dissolved) spaces across the household
    so operators can dissolve / transfer / inspect any of them from a
    central panel without joining each space.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        if ctx is None or not ctx.is_admin:
            return web.json_response(
                {"error": {"code": "FORBIDDEN", "detail": "Admin only."}},
                status=403,
            )
        repo = self.svc(space_repo_key)
        users = self.svc(user_repo_key)
        own_id = self.request.app.state.get(instance_id_key)
        spaces = await repo.list_all()
        out = []
        for s in spaces:
            members = await repo.list_members(s.id)
            owner = await users.get(s.owner_username)
            out.append(
                sanitise_for_api(
                    {
                        "id": s.id,
                        "name": s.name,
                        "description": s.description,
                        "emoji": s.emoji,
                        "space_type": s.space_type.value,
                        "join_mode": s.join_mode.value,
                        "owner_username": s.owner_username,
                        "owner_instance_id": s.owner_instance_id,
                        "member_count": len(members),
                        "dissolved": bool(s.dissolved),
                        # False once the owner's account here is
                        # deactivated or gone (meaningful only for a space
                        # hosted here — a stub's owner lives elsewhere).
                        "owner_active": owner is not None and owner.is_active(),
                        "hosted_here": s.owner_instance_id == own_id,
                    }
                )
            )
        return web.json_response(out)


class AdminSpaceOwnershipView(BaseView):
    """``/api/admin/spaces/{id}/ownership`` — a household admin reassigns a
    space whose owner has left the household (§23.48).

    * ``GET`` — ``{owner_active, candidates: [{user_id, display_name,
      role}]}``: the local full members who could own it.
    * ``POST {to_user_id}`` — make them owner. Refused while the owner is
      still active (409 ``OWNER_ACTIVE`` — they hand it over themselves in
      the space's settings), for anyone but a household admin (403), and
      for a follower / a member from another household (422), like a
      transfer.
    """

    async def get(self) -> web.Response:
        owner_active, rows = await self.svc(space_service_key).ownership_candidates(
            self.match("id"), actor_username=self.user.username
        )
        return web.json_response(
            {
                "owner_active": owner_active,
                "candidates": [
                    {
                        "user_id": seat.user_id,
                        "display_name": seat.space_display_name or user.display_name,
                        "role": seat.role,
                    }
                    for seat, user in rows
                ],
            }
        )

    async def post(self) -> web.Response:
        body = await self.body()
        to_user_id = str(body.get("to_user_id") or "").strip()
        if not to_user_id:
            return error_response(422, "UNPROCESSABLE", "to_user_id is required")
        await self.svc(space_service_key).reassign_orphaned_ownership(
            self.match("id"),
            actor_username=self.user.username,
            to_user_id=to_user_id,
        )
        return web.json_response(
            {"space_id": self.match("id"), "new_owner_user_id": to_user_id}
        )


def _serialise_comment(comment) -> dict:
    return {
        "id": comment.id,
        "post_id": comment.post_id,
        "author": comment.author,
        "content": comment.content,
        "parent_id": comment.parent_id,
        "deleted": bool(comment.deleted),
        "edited_at": comment.edited_at.isoformat() if comment.edited_at else None,
        "created_at": comment.created_at.isoformat() if comment.created_at else None,
    }


class SpacePostCommentView(BaseView):
    """``POST/GET /api/spaces/{id}/posts/{post_id}/comments`` — add or
    list comments.

    The household-feed twin at ``/api/feed/posts/{id}/comments`` had
    both verbs since forever; the space twin was POST-only. The SPA
    at ``CommentOverlay.tsx`` fires ``api.get(commentsUrl)`` to render
    the thread on every overlay open + after every POST. Without a
    GET handler the server returned 405, the SPA's promise rejected, and
    the overlay rendered "no comments" even though ``post.comment_count``
    correctly incremented — Pascal's symptom: "I see '1 comment' but
    no comment body".
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        content = str(body.get("content") or "").strip()
        if not content:
            return web.json_response(
                {
                    "error": {
                        "code": "UNPROCESSABLE",
                        "detail": "content is required",
                    }
                },
                status=422,
            )
        comment = await svc.add_comment(
            self.match("post_id"),
            author_user_id=ctx.user_id,
            content=content,
            parent_id=body.get("parent_id"),
        )
        return web.json_response(_serialise_comment(comment), status=201)

    async def get(self) -> web.Response:
        svc = self.svc(space_service_key)
        try:
            comments = await svc.list_comments(
                self.match("id"),
                self.match("post_id"),
                viewer_user_id=self.user.user_id,
            )
        except KeyError:
            return error_response(404, "NOT_FOUND", "Post not found.")
        return web.json_response(
            [_serialise_comment(c) for c in comments],
        )


class SpacePostCommentDetailView(BaseView):
    """PATCH/DELETE /api/spaces/{id}/posts/{post_id}/comments/{cid}."""

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        body = await self.body()
        new_content = body.get("content")
        if new_content is None:
            return web.json_response(
                {
                    "error": {
                        "code": "UNPROCESSABLE",
                        "detail": "content is required",
                    }
                },
                status=422,
            )
        comment = await svc.edit_comment(
            self.match("cid"),
            editor_user_id=ctx.user_id,
            new_content=new_content,
        )
        return web.json_response(_serialise_comment(comment))

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        await svc.delete_comment(
            self.match("cid"),
            actor_user_id=ctx.user_id,
        )
        return web.Response(status=204)


class SpaceSubscribeView(BaseView):
    """``POST /api/spaces/{id}/subscribe`` — follow a public or global
    space: a join with the read-only ``subscriber`` role (v_96),
    idempotent (an existing seat of any role is kept). Optional body
    ``{"share_location": true}`` — the person agreed to send this
    household's home (~1 km) to a local community's host. A space hosted
    here seats at once (``{"subscribed": true, "pending": false}``); one
    hosted elsewhere sends its host a follow request, which it approves on
    its own (``{"subscribed": false, "pending": true}``).

    ``DELETE /api/spaces/{id}/subscribe`` — unfollow: leave the subscriber
    seat. No-op for a seat of any other role (so this can't silently leave
    a real member's space). Returns ``{"subscribed": false, "pending":
    false}``.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        body = await self.body() if self.request.can_read_body else {}
        share_location = isinstance(body, dict) and body.get("share_location") is True
        svc = self.svc(space_service_key)
        result = await svc.follow_space(
            ctx.user_id, space_id, share_location=share_location
        )
        return web.json_response(
            {
                "subscribed": bool(result["subscribed"]),
                "pending": bool(result["pending"]),
            }
        )

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        svc = self.svc(space_service_key)
        await svc.unfollow_space(ctx.user_id, space_id)
        return web.json_response({"subscribed": False, "pending": False})


class MySubscriptionsView(BaseView):
    """``GET /api/me/subscriptions`` — the caller's read-only-member
    subscriptions.

    Returns ``{"subscriptions": [{space_id, subscribed_at}, ...]}``
    ordered newest first. The client hydrates metadata (name / cover)
    from its own public-space cache.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        return web.json_response(
            {"subscriptions": await svc.list_subscriptions(ctx.user_id)},
        )


class SpaceGfsJoinRequestsDeclineView(BaseView):
    """``POST /api/spaces/{id}/gfs-join-requests/decline`` — admin / owner:
    decline every pending request that came through the GFS (v_84). Anyone
    on a GFS can ask, so a flood is cleared in one go; each applicant is
    told, as for a single decline. Returns ``{"declined": N}``."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        declined = await svc.decline_gfs_join_requests(
            self.match("id"), actor_username=ctx.username
        )
        return web.json_response({"declined": declined})


class MyJoinRequestsView(BaseView):
    """``GET /api/me/join-requests`` — the caller's own outstanding
    (``pending``) join-requests, as a list of space ids.

    Returns ``{"pending_space_ids": [...], "joining_space_ids": [...],
    "busy_space_ids": [...]}``.
    The SPA merges these into its directory entries so a "Request pending"
    card survives a reload (the optimistic in-memory flag is otherwise lost
    on the next mount). ``joining_space_ids`` (v_84): asked through the GFS,
    approved, the seat still being made — "approved, joining…".
    ``busy_space_ids``: asked through the GFS in the last day, the host
    answered "busy" (no room for more requests), not asked again since —
    "busy, try again later" next to "Ask to join".
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(space_service_key)
        return web.json_response(
            {
                "pending_space_ids": await svc.list_pending_join_request_space_ids(
                    ctx.user_id
                ),
                "joining_space_ids": await svc.list_joining_space_ids(ctx.user_id),
                "busy_space_ids": await svc.list_busy_join_request_space_ids(
                    ctx.user_id
                ),
            },
        )


# ─── Space sidebar links ────────────────────────────────────────────────


class SpaceLinkCollectionView(BaseView):
    """``GET /api/spaces/{id}/links`` — list configured links (members).

    ``POST /api/spaces/{id}/links`` — create a new link (admin/owner).
    Body: ``{label, url, position?}``.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        svc = self.svc(space_service_key)
        try:
            links = await svc.list_links(space_id, actor_user_id=ctx.user_id)
        except KeyError:
            return error_response(404, "NOT_FOUND", "Space not found.")
        return web.json_response({"links": links})

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        body = await self.body()
        svc = self.svc(space_service_key)
        link = await svc.upsert_link(
            space_id=space_id,
            actor_username=ctx.username,
            link_id=None,
            label=str(body.get("label") or ""),
            url=str(body.get("url") or ""),
            position=int(body.get("position", 0) or 0),
        )
        return web.json_response(link, status=201)


class SpaceLinkDetailView(BaseView):
    """``PATCH /api/spaces/{id}/links/{link_id}`` — update an existing link.

    ``DELETE /api/spaces/{id}/links/{link_id}`` — remove the link.
    Both admin/owner-only.
    """

    async def patch(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        link_id = self.match("link_id")
        body = await self.body()
        repo = self.svc(space_repo_key)
        existing = await repo.get_link(link_id)
        if existing is None or existing["space_id"] != space_id:
            return error_response(404, "NOT_FOUND", "Link not found.")
        svc = self.svc(space_service_key)
        link = await svc.upsert_link(
            space_id=space_id,
            actor_username=ctx.username,
            link_id=link_id,
            label=str(body.get("label") or existing["label"]),
            url=str(body.get("url") or existing["url"]),
            position=int(
                body.get("position", existing["position"]) or 0,
            ),
        )
        return web.json_response(link)

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        link_id = self.match("link_id")
        repo = self.svc(space_repo_key)
        existing = await repo.get_link(link_id)
        if existing is None or existing["space_id"] != space_id:
            return error_response(404, "NOT_FOUND", "Link not found.")
        svc = self.svc(space_service_key)
        await svc.delete_link(link_id=link_id, actor_username=ctx.username)
        return web.json_response({"ok": True}, status=200)


# ─── Per-space notification preferences ─────────────────────────────────


_NOTIF_LEVELS = frozenset(level.value for level in SpaceNotifLevel)


class SpaceChatView(BaseView):
    """``GET /api/spaces/{id}/chat`` — the space's chat for the caller.

    ``{enabled, conversation_id, unread, notif_level, muted_until,
    last_read_at}``. A member with a writer role (owner, admin, moderator,
    member) gets the chat — created and its seats reconciled on the way —
    while the space's admins keep it on. A **follower** gets
    ``{"enabled": false, "conversation_id": null, ...}`` (followers neither
    read nor post the chat), as does everyone while the chat is off; a
    non-member, a banned user or an unknown space gets 404. Messages,
    reads, reactions, edits, deletes (moderators: anyone's), mute and level
    use the ``/api/conversations/{id}/...`` routes with ``conversation_id``.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        summary = await self.svc(space_chat_service_key).summary(
            self.match("id"), ctx.username
        )
        return self._json(asdict(summary))


class SpaceChatUnreadView(BaseView):
    """``GET /api/spaces/chat-unread`` — the caller's space-chat unread
    counts for the spaces list, in one call.

    ``{"spaces": {space_id: {unread, notif_level, muted_until}}}`` — one
    entry per space chat the caller holds a live seat in (a writer role,
    not banned, chat on, space not dissolved). ``unread`` follows the Chat
    switch's honest rules: ``0`` while muted, only unread @-mentions at
    ``mentions``. A follower, a space with chat off and a chat never opened
    are absent. ``notif_level`` / ``muted_until`` let the SPA apply the
    same rules to live ``dm.message`` frames.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        rows = await self.svc(space_chat_service_key).unread_by_space(ctx.username)
        return self._json(
            {
                "spaces": {
                    space_id: {
                        "unread": row.unread,
                        "notif_level": row.notif_level,
                        "muted_until": row.muted_until,
                    }
                    for space_id, row in rows.items()
                }
            }
        )


class SpaceNotifPrefsView(BaseView):
    """``GET /api/spaces/{id}/notif-prefs`` — caller's per-space prefs.

    ``PUT /api/spaces/{id}/notif-prefs`` — set notification level.
    Body: ``{level: 'all' | 'mentions' | 'muted', duration?}`` — ``muted``
    takes ``duration`` (``1h`` / ``8h`` / ``1w`` / ``forever``, default
    ``forever``) and keeps the level from before to come back to (D9).

    Both return ``{level, is_default, default_level, muted_until,
    then_level}``: the level that applies now, whether the caller never
    chose, the default for the space's type and their seat (D5), and while
    muted, until when (``9999-…`` = until they turn it back on) and the
    level that comes back. GET also carries the caller's location-sharing
    state so the SPA's per-space menu can render the toggle without a
    second round-trip: ``feature_location`` mirrors the admin-controlled
    space flag, ``location_share_enabled`` mirrors this member's opt-in.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        space_repo = self.svc(space_repo_key)
        member = await space_repo.get_member(space_id, ctx.user_id)
        if member is None:
            return error_response(403, "FORBIDDEN", "Not a space member.")
        space = await space_repo.get(space_id)
        feature_location = bool(space and space.features.location)
        choice = await self.svc(notification_settings_service_key).space_choice(
            ctx.user_id, space_id
        )
        return web.json_response(
            {
                **choice,
                "feature_location": feature_location,
                "location_share_enabled": bool(member.location_share_enabled),
                # A follower reads the map but never shares (P10): no toggle.
                "location_share_allowed": feature_location
                and member.role in WRITER_ROLES,
            }
        )

    async def put(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if await self.svc(space_repo_key).get_member(space_id, ctx.user_id) is None:
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        level = str(body.get("level") or "").strip().lower()
        duration = body.get("duration")
        if level not in _NOTIF_LEVELS or (
            duration is not None and not isinstance(duration, str)
        ):
            return error_response(
                422,
                "UNPROCESSABLE",
                "level must be one of 'all','mentions','muted'.",
            )
        choice = await self.svc(notification_settings_service_key).set_space_level(
            ctx.user_id, space_id, level, duration
        )
        return web.json_response(choice)
