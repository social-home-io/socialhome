"""Base class for all route views (Resource-View pattern).

Every route file defines one or more :class:`BaseView` subclasses that
group handlers by REST resource.  ``BaseView`` provides:

* **Centralised error mapping** — domain exceptions raised inside
  ``get()`` / ``post()`` / ``patch()`` / ``delete()`` are caught by
  :meth:`dispatch` and converted into the canonical
  ``{"error": {"code": ..., "detail": ...}}`` JSON envelope. Individual
  handlers never need their own try/except.
* **Typed service access** — ``self.svc(key)`` shortcut.
* **Auth shortcut** — ``self.user`` property.
* **Body parsing** — ``await self.body()`` with automatic 400 on bad JSON.
* **Serialisation** — ``self._json(data, status=200)`` runs
  ``sanitise_for_api`` + ``web.json_response``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from wirehawk import web
from wirehawk.exceptions import ConnectionClosedError

from ..app_keys import (
    child_protection_service_key,
    media_signer_key,
    person_summary_service_key,
    preferences_service_key,
    space_repo_key,
)
from ..auth import SIGNED_URL_PRINCIPAL, current_user
from ..domain.apps import (
    AppAgeRestrictedError,
    AppAlreadyInstalledError,
    AppContactNotFoundError,
    AppIntegrityError,
    AppNotEnabledError,
    AppNotFoundError,
    AppQuotaExceededError,
)
from ..domain.child_protection import AccountProtectedError
from ..domain.errors import CodedError
from ..domain.preferences import FeatureDisabledError
from ..domain.space import (
    AccessAdminOnlyError,
    ContentQueuedForReview,
    GlobalGfsMembersError,
    HostTooOldError,
    HostUnreachableError,
    HouseholdUpgradeRequiredError,
    ModerationAlreadyDecidedError,
    ModerationExpiredError,
    ModerationInProgressError,
    ModerationPayloadTooLargeError,
    ModerationQueueFullError,
    ModerationStaleError,
    ModerationTargetGoneError,
    ModerationUnavailableError,
    PeersTooOldError,
    PrivateGfsLinkMembersError,
    PrivateGfsOffError,
    PublicSpaceLimitError,
    SpaceModerationItem,
    SpacePermissionError,
)
from ..domain.space_bot import (
    BotPostsReviewedError,
    SpaceBotDisabledError,
    SpaceBotError,
    SpaceBotSlugTakenError,
)
from ..domain.theme import ThemeValidationError
from ..domain.timetable import (
    TimetableConflictError,
    TimetableLimitError,
    TimetableOrphanError,
    TimetableValidationError,
)
from ..domain.user import PersonSummary
from ..hardening import reading_body
from ..http_server import StrictMethodView
from ..media_signer import sign_media_urls_in
from ..peer_url import InvalidPeerUrlError
from ..repositories.page_repo import PageLockError, PageNotFoundError
from ..security import error_response, sanitise_for_api
from ..services.bazaar_service import BazaarServiceError, ListingNotFoundError
from ..services.child_protection_service import (
    ChildProtectionError,
    GuardianRequiredError,
)
from ..services.child_protection_service import (
    UserNotFoundError as CpUserNotFoundError,
)
from ..services.dm_service import MediaRequiresDirectPairingError
from ..services.friends_service import FriendNotFoundError
from ..services.gallery_service import GalleryNotFoundError, GalleryPermissionError
from ..services.gfs_connection_service import GfsConnectionError
from ..services.highlight_publication_service import (
    HighlightNotFoundError as HighlightPublicationNotFoundError,
)
from ..services.highlight_publication_service import HighlightPublicationError
from ..services.highlight_service import (
    HighlightFrameLimitError,
    HighlightNotFoundError,
)
from ..services.map_tile_service import TileCoordinateError, TileUnavailableError
from ..services.moment_public_service import MomentPublicFollowAtHomeError
from ..services.moment_service import MomentNotFoundError, MomentRateLimitError
from ..services.page_conflict_service import (
    NoActiveConflictError,
    PageConflictStaleError,
)
from ..services.poll_service import PollNotFoundError
from ..services.preferences_service import ScopeMismatchError
from ..services.presence_service import UserNotFoundError as PresenceUserNotFoundError
from ..services.space_zone_service import (
    SpaceZoneLimitError,
    SpaceZoneNameConflictError,
    SpaceZoneNotFoundError,
)
from ..services.storage_quota_service import StorageQuotaExceeded

log = logging.getLogger(__name__)


def _invalid_json() -> web.HTTPBadRequest:
    return web.HTTPBadRequest(
        text=error_response(400, "BAD_REQUEST", "Invalid JSON body.").text,
        content_type="application/json",
    )


class BaseView(StrictMethodView):
    """Shared base for every route view in Social Home.

    Subclasses define ``async def get/post/patch/delete(self)`` methods.
    Dispatched by HTTP method; ``HEAD`` answers 405 unless a view defines
    ``head`` (:class:`~socialhome.http_server.StrictMethodView`).
    """

    # ── Convenience accessors ────────────────────────────────────────────

    @property
    def user(self):
        """Authenticated user context (calls ``current_user``)."""
        return current_user(self.request)

    def require_user(self) -> None:
        """Assert the auth middleware authenticated this request.

        For a handler that never reads :attr:`user` itself — fails exactly
        like reading it would (``current_user`` raises on a public path).
        """
        current_user(self.request)

    def svc(self, key: web.AppKey) -> Any:
        """Fetch a service from the app container by typed key."""
        return self.request.app[key]

    def match(self, name: str) -> str:
        """Shortcut for ``self.request.match_info[name]``."""
        return self.request.match_info[name]

    async def require_household_feature(self, section: str) -> None:
        """Raise :class:`FeatureDisabledError` if ``feat_{section}`` is off.

        Used from routes that talk directly to a repo (pages, stickies)
        rather than through a service layer — the service-layer check
        stays the authoritative gate for everything else (§18).
        """
        svc = self.request.app.state.get(preferences_service_key)
        if svc is not None:
            await svc.require_enabled(section)

    async def require_space_feature(self, space_id: str, feature: str) -> None:
        """Raise :class:`FeatureDisabledError` if the space has *feature* off.

        ``feature`` is a :class:`SpaceFeatures` field name (``pages``,
        ``calendar``, ``todo``, ``stickies``, ``gallery``). When the
        admin has flipped the toggle off in SpaceSettings, every
        space-scoped handler for that surface returns 403
        FEATURE_DISABLED with section ``"space:<feature>"`` — the
        SPA hides the tab in parallel, so members never see the
        endpoint, but this gate keeps the surface honest against a
        client that constructs the URL directly. Silent no-op when
        the space row doesn't exist; the caller's membership check
        owns the 403 in that case.
        """
        space_repo = self.request.app.state.get(space_repo_key)
        if space_repo is None:
            return
        space = await space_repo.get(space_id)
        if space is None:
            return
        if not getattr(space.features, feature, True):
            raise FeatureDisabledError(f"space:{feature}")

    async def guardian_block_counterparts(self) -> frozenset[str]:
        """Everyone a guardian block (§CP.F2) separates from the caller,
        either way — they see each other by name only (picture and bio
        withheld, :func:`~socialhome.domain.child_protection.name_only`).

        Empty for a signed media URL: that is a capability for one file,
        not a person, so there is no caller to separate.
        """
        cp = self.request.app.state.get(child_protection_service_key)
        ctx = self.user
        if cp is None or ctx is None or not ctx.user_id:
            return frozenset()
        if ctx.user_id == SIGNED_URL_PRINCIPAL:
            return frozenset()
        return await cp.guardian_block_counterparts(ctx.user_id)

    async def named_people(
        self,
        user_ids: Iterable[str],
        *,
        space_id: str | None = None,
        gfs_via: Mapping[str, str] | None = None,
    ) -> dict[str, PersonSummary]:
        """Who each of ``user_ids`` is, as the caller may see them.

        Their name this household holds — with ``space_id``, the per-space
        name first and the space's roster seat last; with ``gfs_via``
        (author → GFS id), the public profile of an author followed only
        through that GFS — and ``None`` for an id nobody here knows, never
        the id. The picture is withheld across a guardian block (§CP.F2)
        and unsigned: sign the payload it goes in. Blank ids are skipped.
        """
        people = self.svc(person_summary_service_key)
        return await people.summarize(
            self.user.user_id,
            {u for u in user_ids if u},
            space_id=space_id,
            gfs_via=gfs_via,
        )

    async def with_people(
        self, rows: list[dict], *, space_id: str | None = None
    ) -> list[dict]:
        """``rows`` (each with a ``user_id``) as new dicts that also carry
        the person's ``display_name``, ``personal_alias``, signed
        ``picture_url`` and ``household`` (:meth:`named_people`).

        ``rows`` is never mutated: a repo's rows can feed a federation
        exporter too, which must not carry what this household knows about
        a person.
        """
        people = self.svc(person_summary_service_key)
        out = await people.enrich(self.user.user_id, rows, space_id=space_id)
        self.sign_media(out)
        return out

    def sign_media(self, payload: Any) -> Any:
        """Sign every media URL in ``payload`` in place (no-op unsigned)."""
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(payload, signer)
        return payload

    async def body(self) -> dict:
        """The JSON object in the request body; 400 on anything else, 413 over
        the server's cap, 408 when it stops arriving."""
        try:
            body = await self.read_json()
        except web.HTTPBadRequest as exc:
            raise _invalid_json() from exc
        if not isinstance(body, dict):
            raise _invalid_json()
        return body

    async def optional_body(self) -> dict:
        """The JSON object in the request body, ``{}`` for none or junk — for
        a route whose body is optional. Too big or cut off is still refused."""
        try:
            body = await self.read_json()
        except web.HTTPBadRequest:
            return {}
        return body if isinstance(body, dict) else {}

    async def read_json(self) -> Any:
        """The request body as JSON, whatever its shape
        (:class:`web.HTTPBadRequest` when it does not parse)."""
        with reading_body():
            return await self.request.json()

    async def read_raw(self) -> bytes:
        """The whole request body, within the server's cap."""
        with reading_body():
            return await self.request.read()

    def _json(self, data: Any, *, status: int = 200) -> web.Response:
        """Return a sanitised JSON response.

        Handles both dict and list payloads. Lists have each dict
        element sanitised individually.
        """
        if isinstance(data, list):
            sanitised: Any = [
                sanitise_for_api(item) if isinstance(item, dict) else item
                for item in data
            ]
        elif isinstance(data, dict):
            sanitised = sanitise_for_api(data)
        else:
            sanitised = data
        return web.json_response(sanitised, status=status)

    def _queued(self, item: SpaceModerationItem) -> web.Response:
        """202 for a write that went to the space moderation queue (§4.3
        ``MODERATED``): nothing was persisted, so the body is the queue
        receipt — never the object the client asked to create."""
        payload = item.payload or {}
        return web.json_response(
            {
                "queued": True,
                "item_id": item.id,
                "feature": item.feature,
                "action": item.action,
                "entity": payload.get("entity"),
                "target_id": payload.get("target_id"),
            },
            status=202,
        )

    # ── Dispatch with centralised error mapping ──────────────────────────

    async def dispatch(self) -> web.StreamResponse | None:
        """Wrap the method dispatch with the error mapping.

        Domain exceptions raised by any handler method are caught here
        and converted into the canonical error envelope.  Individual
        handlers never need their own try/except blocks.
        """
        try:
            return await super().dispatch()
        except web.MultipartError:
            # A ValueError too, but one that would answer a plain-text 400.
            return error_response(422, "UNPROCESSABLE", "Malformed multipart body.")
        except web.HTTPRequestEntityTooLarge:
            # A body read past the server's cap or the route's ceiling.
            return error_response(
                413, "PAYLOAD_TOO_LARGE", "The request body is too large."
            )
        except web.HTTPException:
            raise  # HTTP errors pass through
        except ContentQueuedForReview as queued:
            # Not an error: the write waits for a moderator (202).
            return self._queued(queued.item)
        except CodedError as exc:
            # A refusal that carries its own status, stable code, fixed
            # English detail and safe params (``domain/errors.py``). Comes
            # first: coded errors also subclass the old exception type
            # (``ValueError``, ``SpacePermissionError``…) for their callers.
            return error_response(
                exc.status,
                exc.code,
                exc.detail,
                extra={"params": exc.params} if exc.params else None,
            )
        except ModerationQueueFullError:
            return error_response(
                429, "QUEUE_FULL", "Too many submissions are waiting for review."
            )
        except ModerationPayloadTooLargeError:
            # A ValueError subclass — must precede the generic clause.
            return error_response(
                413, "PAYLOAD_TOO_LARGE", "This is too large to submit for review."
            )
        except ModerationStaleError as exc:
            return error_response(
                409,
                "STALE",
                "This changed since it was submitted.",
                extra={
                    "current": exc.current,
                    "proposed": exc.proposed,
                    "base": exc.base,
                },
            )
        except ModerationExpiredError:
            # A ModerationTargetGoneError subclass — must precede it.
            return error_response(410, "EXPIRED", "This submission has expired.")
        except ModerationTargetGoneError:
            return error_response(410, "TARGET_GONE", "This no longer exists.")
        except ModerationInProgressError:
            return error_response(
                409, "IN_PROGRESS", "This submission is being approved right now."
            )
        except HostUnreachableError as exc:
            return error_response(
                503,
                "HOST_UNREACHABLE",
                "This space's host household isn't known here yet."
                if exc.reason == "unknown_host"
                else "Couldn't reach the space's host household. Try again later.",
                extra={"reason": exc.reason},
            )
        except HostTooOldError as exc:
            if exc.feature == "invite_link":
                return error_response(
                    409,
                    "HOST_TOO_OLD",
                    "The space's home household needs an update before you "
                    "can manage its invite links from here.",
                    extra={"feature": exc.feature},
                )
            if exc.feature == "role_change":
                return error_response(
                    409,
                    "HOST_TOO_OLD",
                    "The space's host household must be updated before roles "
                    "can be changed from here.",
                    extra={"feature": exc.feature},
                )
            if exc.feature == "ban":
                return error_response(
                    409,
                    "HOST_TOO_OLD",
                    "The space's host household must be updated before a "
                    "household can be banned from here.",
                    extra={"feature": exc.feature},
                )
            if exc.feature == "follow":
                return error_response(
                    409,
                    "HOST_TOO_OLD",
                    "The space's home household must be updated before the "
                    "space can be followed.",
                    extra={"feature": exc.feature},
                )
            return error_response(
                409,
                "HOST_TOO_OLD",
                "The space's host household must be updated before this can "
                "be submitted for review.",
                extra={"feature": exc.feature},
            )
        except ModerationUnavailableError:
            return error_response(
                409,
                "FEATURE_UNAVAILABLE",
                "This feature is off or the space is archived.",
            )
        except (
            PageNotFoundError,
            PollNotFoundError,
            ListingNotFoundError,
            GalleryNotFoundError,
            SpaceZoneNotFoundError,
            HighlightNotFoundError,
            HighlightPublicationNotFoundError,
            MomentNotFoundError,
            PresenceUserNotFoundError,
            FriendNotFoundError,
            CpUserNotFoundError,
            AppNotFoundError,
        ) as exc:
            return error_response(404, "NOT_FOUND", str(exc))
        except TileCoordinateError as exc:
            # Subclasses ValueError — must precede the generic ValueError
            # clause below, and the coordinates are client-supplied, so
            # this is a 400 rather than the blanket 422.
            return error_response(400, "BAD_REQUEST", str(exc))
        except TileUnavailableError as exc:
            # We are the gateway to the upstream tile server.
            log.warning("map tile unavailable: %s", exc)
            return error_response(
                502,
                "TILE_UNAVAILABLE",
                "Map tiles are temporarily unavailable.",
            )
        except AppAlreadyInstalledError as exc:
            return error_response(409, "CONFLICT", str(exc))
        except MomentPublicFollowAtHomeError as exc:
            # A ValueError subclass — must precede the generic clause. A
            # friend gets the household follow, never a GFS one.
            return error_response(409, "FOLLOW_AT_HOME", str(exc))
        except AppIntegrityError as exc:
            # §App-integrity: bundle download/verify failure is a bad
            # request (bad app_id, tampered catalog) — 400 UNPROCESSABLE
            # mirrors the existing ValueError convention.
            return error_response(400, "UNPROCESSABLE", str(exc))
        except AppAgeRestrictedError as exc:
            # Own codes (not FORBIDDEN) so the SPA tells "not for your
            # account" from "an admin turned this app off".
            return error_response(403, "APP_AGE_RESTRICTED", str(exc))
        except AppNotEnabledError as exc:
            return error_response(403, "APP_NOT_ENABLED", str(exc))
        except AppContactNotFoundError as exc:
            # Authorization gap (Task 6): the actor addressed a person who is
            # not in their challengeable roster. 403 FORBIDDEN matches the
            # "not allowed" convention used by AppNotEnabledError /
            # AppAgeRestrictedError above.
            return error_response(403, "FORBIDDEN", str(exc))
        except AppQuotaExceededError as exc:
            return error_response(413, "QUOTA_EXCEEDED", str(exc))
        except HighlightPublicationError as exc:
            return error_response(502, "GFS_UNAVAILABLE", str(exc))
        except GfsConnectionError as exc:
            # A paired global server is unreachable / refused the call (e.g.
            # subscribing to a GFS-discovered space while that GFS is down).
            # 502 + GFS_UNAVAILABLE matches HighlightPublicationError above:
            # an upstream we depend on failed, not the caller's request.
            return error_response(502, "GFS_UNAVAILABLE", str(exc))
        except HighlightFrameLimitError as exc:
            return error_response(429, "HIGHLIGHT_FRAME_LIMIT", str(exc))
        except MomentRateLimitError as exc:
            return error_response(
                429,
                "MOMENT_RATE_LIMIT",
                str(exc),
                extra={"next_allowed_at": exc.next_allowed_at},
            )
        except SpaceZoneLimitError as exc:
            return error_response(409, "ZONE_LIMIT", str(exc))
        except SpaceZoneNameConflictError as exc:
            return error_response(409, "ZONE_NAME_TAKEN", str(exc))
        except TimetableConflictError as exc:
            # The SPA refetches and re-applies onto ``current_version``.
            return error_response(
                409,
                "TIMETABLE_CONFLICT",
                "The timetable was changed elsewhere.",
                extra={"current_version": exc.current_version},
            )
        except TimetableOrphanError as exc:
            # DAY_HAS_ENTRIES / DAYS_ORPHAN_ENTRIES — the SPA asks the user
            # to confirm, then retries with replace / drop_orphans.
            return error_response(
                409,
                exc.code,
                f"{exc.count} entries would be removed.",
                extra={"count": exc.count},
            )
        except TimetableLimitError as exc:
            return error_response(409, "TIMETABLE_LIMIT", str(exc))
        except KeyError as exc:
            # §Audit #7 / #15: never echo the raw KeyError text — the
            # missing dict-key name leaks payload structure / internal
            # IDs to a client probing a 404 surface. Fixed string only;
            # the underlying detail is logged for triage.
            log.warning(
                "%s: KeyError surfaced from handler: %s",
                type(self).__name__,
                exc,
            )
            return error_response(404, "NOT_FOUND", "Resource not found.")
        except PublicSpaceLimitError as exc:
            return error_response(409, "SPACE_LIMIT", str(exc))
        except ModerationAlreadyDecidedError as exc:
            return error_response(409, "ALREADY_DECIDED", str(exc))
        except SpaceBotSlugTakenError as exc:
            return error_response(409, "SLUG_TAKEN", str(exc))
        except SpaceBotDisabledError as exc:
            return error_response(403, "BOT_DISABLED", str(exc))
        except BotPostsReviewedError:
            return error_response(
                403,
                "BOT_POSTS_REVIEWED",
                "Posts here are reviewed — a personal bot can't post in this space.",
            )
        except SpaceBotError as exc:
            # Generic validation error from the bot-bridge domain.
            return error_response(422, "UNPROCESSABLE", str(exc))
        except StorageQuotaExceeded as exc:
            # Spec §5.2 maps storage-quota exceeded to HTTP 507
            # "Insufficient Storage" (not 413) so clients can
            # disambiguate from per-file size limits.
            return error_response(507, "STORAGE_FULL", str(exc))
        except ScopeMismatchError as exc:
            log.warning(
                "%s: ScopeMismatchError from handler: %s",
                type(self).__name__,
                exc,
            )
            return error_response(400, "UNPROCESSABLE", str(exc))
        except AccountProtectedError as exc:
            # §CP.R — a PermissionError subclass, so it must precede the
            # generic clause below. Fixed copy + the capability id; never
            # the age or minor flag that caused it.
            return error_response(
                403,
                "ACCOUNT_PROTECTED",
                "Your account is protected by your household. "
                "Ask a guardian if you need this.",
                extra={"capability": exc.capability.value},
            )
        except FeatureDisabledError as exc:
            return error_response(
                403,
                "FEATURE_DISABLED",
                str(exc),
                extra={"section": exc.section},
            )
        except NoActiveConflictError as exc:
            return error_response(409, "NO_CONFLICT", str(exc))
        except PageConflictStaleError as exc:
            return error_response(
                409,
                "STALE",
                "The conflicting versions changed. Reload and pick again.",
                extra={"sides": exc.sides},
            )
        except PageLockError as exc:
            return error_response(409, "LOCKED", str(exc))
        except AccessAdminOnlyError as exc:
            # A SpacePermissionError subclass — must precede it. Stable
            # code + the feature, so the SPA shows "only admins can …".
            return error_response(
                403,
                "ACCESS_ADMIN_ONLY",
                "Only space admins can change this here.",
                extra={"feature": exc.feature},
            )
        except PeersTooOldError as exc:
            # Member households below v_42 cannot enforce access levels;
            # the admin retries with ``force: true`` to apply anyway.
            return error_response(
                409,
                "PEERS_TOO_OLD",
                "Some member households need an update to enforce this.",
                extra={"households": exc.households},
            )
        except PrivateGfsLinkMembersError as exc:
            # Turning a private space's connection-server option off would
            # strand the households that joined through an invite link.
            return error_response(
                409,
                "PRIVATE_GFS_LINK_MEMBERS",
                "Remove the households that joined with a GFS link before "
                "turning the GFS off for this space.",
                extra={"households": exc.households},
            )
        except GlobalGfsMembersError as exc:
            # v_97 — a global space can't become public while households
            # reach it only through a GFS.
            return error_response(
                409,
                "GLOBAL_GFS_MEMBERS",
                "Remove the households that reach this space only through a "
                "GFS before making it public.",
                extra={"households": exc.households},
            )
        except PrivateGfsOffError:
            return error_response(
                409,
                "PRIVATE_GFS_OFF",
                "This private space doesn't use the GFS. Turn it on in the "
                "space settings, or create a local link.",
            )
        except HouseholdUpgradeRequiredError as exc:
            # A SpacePermissionError subclass — must precede it. A stable
            # code: the SPA renders its own translated copy.
            return error_response(403, "HOUSEHOLD_UPGRADE_REQUIRED", str(exc))
        except (
            SpacePermissionError,
            GalleryPermissionError,
            GuardianRequiredError,
        ) as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except (ChildProtectionError, BazaarServiceError) as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        except MediaRequiresDirectPairingError as exc:
            # Distinct from the generic ``ValueError`` clause below
            # because the SPA renders a specific copy ("only paired
            # households can receive media") instead of the safe
            # blanket "Request could not be processed." Issue #319
            # paragraph 5 — the user needs to know *why* their picture
            # didn't go through.
            return error_response(
                422,
                "MEDIA_REQUIRES_DIRECT_PAIRING",
                str(exc),
            )
        except TimetableValidationError as exc:
            # Subclasses ValueError — must precede it. The domain composes
            # these messages itself (field + rule, user input truncated),
            # so the editor can show why a slot was refused.
            return error_response(422, "UNPROCESSABLE", str(exc))
        except InvalidPeerUrlError as exc:
            # Subclasses ValueError — must precede it. The message names
            # the field + the failed rule (never the URL), so the admin who
            # scanned a bad pairing code learns why it was refused.
            return error_response(422, "INVALID_PEER_URL", str(exc))
        except ThemeValidationError as exc:
            # Subclasses ValueError — must precede it. The message names
            # the field + the allowed values (never the submitted value),
            # so the theme studio can say why a save was refused.
            return error_response(422, "INVALID_THEME", str(exc))
        except ValueError as exc:
            # §Audit #7: ``str(exc)`` on a ValueError can carry
            # implementation detail (e.g. "Replay detected: msg_id=…"
            # bubbled up from a service layer). Log full context;
            # surface only a generic validation message.
            log.warning(
                "%s: ValueError surfaced from handler: %s",
                type(self).__name__,
                exc,
            )
            return error_response(
                422,
                "UNPROCESSABLE",
                "Request could not be processed.",
            )
        except ConnectionClosedError:
            # Our client hung up: wirehawk drops the exchange quietly. Or the
            # peer of an outgoing call did: wirehawk logs that and answers 500.
            raise
        except Exception:
            log.exception("Unhandled error in %s", type(self).__name__)
            return error_response(500, "INTERNAL_ERROR")
