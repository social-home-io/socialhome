"""Coded refusals — domain errors the API answers with a stable code.

A :class:`CodedError` carries everything :meth:`BaseView.dispatch` needs to
answer it, so a new refusal is a subclass and never a new ``except``
clause or handler branch:

* ``status`` — the HTTP status (kept per raise site, so turning a
  catch-all ``ValueError`` into a coded error never changes the status a
  client sees);
* ``code`` — the machine-readable code the SPA translates
  (``error.<code>`` in ``client/src/apiErrors.ts``);
* ``detail`` — a fixed English sentence for API clients. Never raw ids,
  library error text or other internals;
* ``params`` — flat, JSON-safe values the translated message needs
  (a price floor, an age, a length limit). Same rule: nothing internal.

Subclasses also inherit the exception type the raise site used before
(``SpacePermissionError``, ``PermissionError``…) so existing ``except``
clauses and callers keep working.
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = [
    "AdminCannotBeProtectedError",
    "CodedError",
    "GfsSelectionInvalidError",
    "GfsSelectionRequiredError",
    "HaOwnerError",
    "ImageTooLargeError",
    "ImageUnreadableError",
    "InvalidMediaRefError",
    "InviteAnswerNeedsGuardianError",
    "InviteAnswerRefusedError",
    "InviteNeedsGuardianError",
    "LastAdminError",
    "NotFoundError",
    "PayloadTooLargeError",
    "SpaceNotPublishableError",
    "TierChangeRequiredError",
    "TranscodeQueueFullError",
    "VideoTooLongError",
    "VideoUnreadableError",
    "WrongTypeError",
]

ParamValue = str | int | float | bool


class CodedError(Exception):
    """A refusal with a stable code, a fixed English detail and safe params."""

    status: int = 422
    code: str = "UNPROCESSABLE"
    detail: str = "Request could not be processed."

    def __init__(
        self,
        detail: str | None = None,
        *,
        status: int | None = None,
        code: str | None = None,
        params: Mapping[str, ParamValue] | None = None,
    ) -> None:
        if detail is not None:
            self.detail = detail
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code
        self.params: dict[str, ParamValue] = dict(params or {})
        super().__init__(self.detail)


class NotFoundError(CodedError, KeyError):
    """The thing a request names is not there (or not visible to the
    caller): a post deleted while the SPA polls its permalink, a member
    who left, a stale id. A normal 404, answered without a log line.

    Subclasses :class:`KeyError` — what these sites raised before — so
    every existing ``except KeyError`` keeps catching it. ``what`` is the
    internal description (ids included) for callers and tests; the client
    only ever sees the fixed :attr:`detail`. A *bare* ``KeyError`` that
    reaches :meth:`BaseView.dispatch` is still logged at WARNING: that one is
    a programming error (a missing dict key), not a missing resource.
    """

    status = 404
    code = "NOT_FOUND"
    detail = "Resource not found."

    def __init__(self, what: str = "") -> None:
        super().__init__()
        # ``str()`` / ``args`` read as the plain ``KeyError(what)`` did.
        self.args = (what,)


class LastAdminError(CodedError):
    """The change would leave the household without a usable admin (an
    active, unprotected one): demoting or deprovisioning the last one."""

    status = 409
    code = "LAST_ADMIN"
    detail = "The household's last admin can't be removed or demoted."


class HaOwnerError(CodedError):
    """The Home Assistant owner (the account the HA integration's token
    belongs to) can't be opted out: the next start re-admits them, and the
    integration's token, once revoked, is never minted again."""

    status = 409
    code = "HA_OWNER"
    detail = "The Home Assistant owner can't be removed from Social Home."


class AdminCannotBeProtectedError(CodedError, ValueError):
    """A protected account is not an admin (migration 0167)."""

    status = 422
    code = "ADMIN_PROTECTED"
    detail = "An admin can't be protected — remove the admin rights first."


class ImageTooLargeError(CodedError):
    """An uploaded picture (avatar, cover, icon) is over the size limit."""

    status = 422
    code = "IMAGE_TOO_LARGE"
    detail = "Upload exceeds size limit."

    def __init__(self, max_bytes: int) -> None:
        # A cap under a megabyte (a space cover / icon) is told in kB
        # (1 kB = 1000 B) so it never reads as "under 1 MB".
        if max_bytes < 1024 * 1024:
            params = {"max_kb": max(1, max_bytes // 1000)}
        else:
            params = {"max_mb": max_bytes // (1024 * 1024)}
        super().__init__(params=params)


class PayloadTooLargeError(CodedError):
    """A request body (or one multipart part) is over the route's cap.

    Raised by the streaming readers in :mod:`socialhome.hardening`
    (``read_body_capped`` / ``read_part_capped``) the moment the bytes
    read cross the cap — the rest of the body is never buffered. 413 like
    the server's own body-size refusal, but with the canonical
    coded envelope so the SPA can tell the user the limit.
    """

    status = 413
    code = "PAYLOAD_TOO_LARGE"
    detail = "Upload exceeds size limit."

    def __init__(self, max_bytes: int) -> None:
        super().__init__(params={"max_mb": max(1, max_bytes // (1024 * 1024))})


class SpaceItemTooLargeError(CodedError, ValueError):
    """A space page, calendar event or space config over the limit of its
    kind, measured whole (``domain/relay_media_frame.py``).

    The limit is the same in every space and on every path — members are
    equal however their household is reached — and is what one item, with
    what others add to it later, takes to cross to any of them. Refused
    where it is saved (413), after authorization, before anything is
    stored.
    """

    status = 413
    code = "SPACE_ITEM_TOO_LARGE"
    detail = "This is too large to share with the space. Shorten it or split it up."

    def __init__(self, max_bytes: int) -> None:
        # The item's limit as a whole, in kB (1000 bytes) — what the SPA
        # shows ("at most … kB in total").
        super().__init__(params={"max_kb": max_bytes // 1000})


class SpaceNameTooLongError(CodedError, ValueError):
    """A space name over its cap (``max`` characters)."""

    status = 422
    code = "SPACE_NAME_TOO_LONG"
    detail = "This space name is too long."

    def __init__(self, max_chars: int) -> None:
        super().__init__(params={"max": max_chars})


class SpaceEmojiTooLongError(CodedError, ValueError):
    """A space emoji over its cap (``max`` code points) — one emoji."""

    status = 422
    code = "SPACE_EMOJI_TOO_LONG"
    detail = "Pick a single emoji."

    def __init__(self, max_chars: int) -> None:
        super().__init__(params={"max": max_chars})


class TextTooLongError(CodedError, ValueError):
    """A free text over its cap (``max`` characters); ``field`` names it."""

    status = 422
    code = "TEXT_TOO_LONG"
    detail = "This text is too long."

    def __init__(self, field: str, max_chars: int) -> None:
        super().__init__(params={"field": field, "max": max_chars})


class CalendarRuleInvalidError(CodedError, ValueError):
    """A recurrence rule this build cannot read, or over ``max``
    characters."""

    status = 422
    code = "CALENDAR_RRULE_INVALID"
    detail = "This repeat rule can't be used."

    def __init__(self, max_chars: int) -> None:
        super().__init__(params={"max": max_chars})


class CalendarAttendeesInvalidError(CodedError, ValueError):
    """An attendee list that is not a list of people, or over ``max``."""

    status = 422
    code = "CALENDAR_ATTENDEES_INVALID"
    detail = "This guest list can't be used."

    def __init__(self, max_attendees: int) -> None:
        super().__init__(params={"max": max_attendees})


class InviteAnswerRefusedError(CodedError, PermissionError):
    """An answer to a personal-calendar invite that the caller can't give:
    the event is not an invite for them on their own calendar, or its
    organiser asked for no answers. The answer goes to the organiser in
    the answerer's name, so household trust (anyone may read or write a
    member's calendar) never stretches to it."""

    status = 403
    code = "INVITE_ANSWER_REFUSED"
    detail = "Only the person invited can answer this invite."


class InviteAnswerNeedsGuardianError(CodedError, PermissionError):
    """A protected account's answer to a personal-calendar invite from a
    household it may not message (§CP.F3, the DM rule: only confirmed
    paired households the account is not hidden from). The answer is a
    message to the organiser, so the one rule for sending decides it."""

    status = 403
    code = "INVITE_ANSWER_NEEDS_GUARDIAN"
    detail = "This household can't see you. A grown-up decides who can."


class InviteNeedsGuardianError(CodedError, PermissionError):
    """A protected account inviting someone to a personal-calendar event,
    or editing one so the change would go to them, whom the one sending rule
    keeps it from: a household it may not message (§CP.F3 — not a confirmed
    pair, or one the account is hidden from) or a person a guardian blocked
    (§CP.F2)."""

    status = 403
    code = "INVITE_NEEDS_GUARDIAN"
    detail = "Ask a grown-up before you send this to these people."


class DmNeedsGuardianError(CodedError, PermissionError):
    """A protected account starting a DM or a group with, adding to a group,
    or messaging into a conversation with, someone of a household the DM
    rule (§CP.F3) doesn't let it message — one that isn't a confirmed pair,
    or that the household admin hid the account from (the per-pair
    visibility)."""

    status = 403
    code = "DM_NEEDS_GUARDIAN"
    detail = "This household can't see you. A grown-up decides who can."


class DownloadTooLargeError(CodedError):
    """A gallery download asks for more photos or bytes than one ZIP holds.
    The SPA says how many fit (``max_items``) and how big (``max_mb``)."""

    status = 413
    code = "DOWNLOAD_TOO_LARGE"
    detail = "Too many photos for one download."

    def __init__(self, max_items: int, max_bytes: int) -> None:
        super().__init__(
            params={
                "max_items": max_items,
                "max_mb": max(1, max_bytes // (1024 * 1024)),
            }
        )


class ImageUnreadableError(CodedError, ValueError):
    """The image library could not open an uploaded picture. The library's
    own error text stays in the server log — it can name files and
    internals, so it never reaches the client."""

    status = 422
    code = "IMAGE_UNREADABLE"
    detail = "This image couldn't be opened."


class VideoTooLongError(CodedError, ValueError):
    """A video is longer than this place keeps (household gallery: 5 min).

    Refused, never cut: ``params`` carry the video's length and the limit
    (whole seconds) so the SPA can say "7:12 long — the gallery keeps
    videos up to 5 minutes".
    """

    status = 422
    code = "VIDEO_TOO_LONG"
    detail = "This video is longer than the gallery keeps."

    def __init__(self, duration_s: float, max_s: int) -> None:
        super().__init__(params={"duration_s": int(duration_s), "max_s": int(max_s)})


class VideoUnreadableError(CodedError, ValueError):
    """The video library could not open an uploaded video (no video
    stream, or not one frame decodes). Its own error text stays in the
    server log."""

    status = 422
    code = "VIDEO_UNREADABLE"
    detail = "This video couldn't be opened."


class TranscodeQueueFullError(CodedError):
    """Too many videos are waiting to be converted; try again later."""

    status = 503
    code = "TRANSCODE_QUEUE_FULL"
    detail = "Too many videos are waiting to be converted. Try again later."


class PageFilesNotShareableError(CodedError, ValueError):
    """A page edit adds pictures this household can't hand to the space's
    host (422 ``PAGE_FILES_NOT_SHAREABLE``): the host reaches us only through
    a GFS relay (we were seated from an invite link) that carries no binary
    media frames (a v_80–86 seat, a GFS without ``envelope_media``), and we
    hold no upload authorization for the space's GFS media cache (no space
    seed we may sign with, no channel key or grant). The words would land and the
    pictures would stay broken for every member — the edit is refused
    instead (v_82)."""

    status = 422
    code = "PAGE_FILES_NOT_SHAREABLE"
    detail = "this household can't share pictures in this space yet"

    def __init__(self) -> None:
        super().__init__(self.detail)


class InvalidMediaRefError(CodedError, ValueError):
    """A media field that is not a local upload (422 ``INVALID_MEDIA_URL``).

    Only ``api/media/<name>`` — the shape ``POST /api/media/upload``
    returns — is stored for a field the SPA renders as an ``<img>`` /
    ``<video>`` source or a link target: a remote URL would leak every
    viewer's IP to its host (docs/principles.md "No third-party fetches
    from user content") and would be dropped by every receiving household
    anyway, a ``javascript:`` URL would be stored XSS. The detail names
    the field and the rule (``params.field`` carries the field name), never the
    submitted value.
    """

    status = 422
    code = "INVALID_MEDIA_URL"
    detail = "media_url must be a file uploaded via /api/media/upload"

    def __init__(self, field: str = "media_url") -> None:
        super().__init__(
            f"{field} must be a file uploaded via /api/media/upload",
            params={"field": field},
        )


class SpaceNotPublishableError(CodedError):
    """Only a global space may be listed on a GFS.

    A private or household space never leaves its member households, so
    publishing one would put its name, description and cover in a GFS
    directory. Raised before anything is sent to the GFS.
    """

    status = 409
    code = "SPACE_NOT_PUBLIC"
    detail = "Only global spaces can be listed on a GFS."


class TierChangeRequiredError(SpaceNotPublishableError):
    """A PUBLIC space is never listed on a GFS.

    Public means "discoverable by the households we are connected with";
    listing it on a GFS *is* making it global, which is a tier change the
    space's admins approve (the quorum proposal), never a side effect of a
    publish. Raised before anything is sent to the GFS. A subclass of
    :class:`SpaceNotPublishableError` so every caller that skips an
    unpublishable space skips this one too.
    """

    status = 409
    code = "TIER_CHANGE_REQUIRED"
    detail = (
        "A public space is only visible to connected households. "
        "Make it global to list it on a GFS."
    )


class GfsKeyRotationUnsupportedError(SpaceNotPublishableError):
    """A space whose admins may hold its signing key (delegation on, or a
    seed shared for the current key epoch) is never listed on a GFS that
    has not proved it re-pins the space key from the owner's cert
    (``authority_rotation``): revoking such an admin could not be enforced
    there (D1, owner decision 2026-11-15). Raised before anything is sent.
    A subclass of :class:`SpaceNotPublishableError` so every caller that
    skips an unpublishable space (re-publish, heal) skips this one too."""

    status = 409
    code = "GFS_KEY_ROTATION_UNSUPPORTED"
    detail = (
        "This GFS can't take a new space key, so admins acting for you "
        "could not be revoked there. Choose another GFS, or turn off "
        "\u201cLet admins act for me\u201d first."
    )


class GfsSelectionRequiredError(CodedError, ValueError):
    """A new global space must name at least one GFS to be listed on, as
    long as the household has an active GFS connection to choose from."""

    status = 422
    code = "GFS_SELECTION_REQUIRED"
    detail = "Choose at least one GFS to list this global space on."


class GfsSelectionInvalidError(CodedError, ValueError):
    """A GFS choice that can't be used. ``params.reason``:

    * ``unknown`` — not one of this household's ACTIVE GFS connections;
    * ``too_many`` — more than ``params.max`` servers;
    * ``not_global`` — servers were chosen for a space that isn't global;
    * ``malformed`` — ``gfs_ids`` is not a list of connection ids;
    * ``unsupported`` — a private space's channel server that does not
      prove ``private_channels``.
    """

    status = 422
    code = "GFS_SELECTION_INVALID"
    detail = "That GFS choice can't be used."

    def __init__(self, reason: str, *, max_servers: int | None = None) -> None:
        params: dict[str, ParamValue] = {"reason": reason}
        if max_servers is not None:
            params["max"] = max_servers
        super().__init__(params=params)


class WrongTypeError(TypeError, ValueError):
    """Malformed input: a field arrived with the wrong type.

    A ``TypeError`` by meaning, and still a ``ValueError`` so every caller
    that already catches malformed input as ``ValueError`` — and
    ``BaseView.dispatch``'s ``ValueError`` clause — answers it exactly as
    before (same status, same message).
    """
