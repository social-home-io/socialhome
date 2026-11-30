"""Which files of a space row this household ships, and how many (v_86, v_92).

A receiver takes a file only from a household it accepts it from
(``docs/protocol/media.md``, "Who fills a file"):

* the space's **host** — the roster authority (``serves_as_host``: the
  owner, or a delegated admin with a live admin seat and the pinned key's
  seed; never a held seed alone) — every file of every row it streams,
  hashed or not (#1311);
* the row's **author** household — the files of its own people's rows;
* a **trusted** household (a live ``admin`` or ``moderator`` seat) — the
  HASHED files of other people's rows. The bytes are checked against the
  hash the receiver's row carries, so a helper can never change a picture,
  only deliver it.

A §25.6 catch-up (:class:`CatchUpFileGate` without fills) is the host's job
for other people's files: a helper ships only its own people's there, so k
helpers never re-send one file to a newcomer. A helper's
``SPACE_SYNC_RESUME`` replays only its own people's rows and ships only
their files (``resume.py``). Other people's files leave a trusted helper
only on a v_92 ``SPACE_MEDIA_WANTED`` (``services/space_media_wanted.py``),
for one viewed file whose bytes it proved hash to the asked-for content
name (``fills=True``).

Every file (or piece) a household ships on request — a resume, a
``SPACE_MEDIA_WANTED``, a piece asked for directly — is charged to ONE
direct upload budget (:class:`DirectUploadBudget`, owner 2026-11-28): the
holder's ``[federation] direct_upload_bytes_per_s`` (default 6 MiB/s, sized
to a real uplink) over a :data:`BUDGET_WINDOW_S` window, one requester at
most half of it, and at most :data:`BUDGET_MAX_FILES` files per requester
per window. A quarter of the window (:data:`RESERVE_SHARE`) is kept for
LIGHT requesters — those that took under 1/16 of it so far
(:data:`LIGHT_SHARE`, ≈ 225 MiB) — so two heavy requesters never starve a
newcomer's few files (Fable round 3, I8). A file is shipped
whole on request only up to :data:`MAX_ASKED_FILE_BYTES` (the outbox reads
it whole); a larger one comes in pieces. A 200 MiB file
fits one requester's window at once; a newcomer's 2 GiB gallery takes two
windows. Rows are not this module's concern: a non-host provider streams
only its own people's rows (``_OwnPeopleOnly``).
"""

from __future__ import annotations

import pathlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import aiofiles.os

from ....config import (
    DEFAULT_DIRECT_UPLOAD_BYTES_PER_S,
    MIN_DIRECT_UPLOAD_BYTES_PER_S,
)
from ....domain.space import CONTENT_AUTHORITY_ROLES, SpaceMember
from ....services.inbound_media_store import media_basename, media_file_path

#: The window the holder's rate is counted over, in seconds: a resume
#: (once per 30 min) admits up to one window's share at once.
BUDGET_WINDOW_S: float = 10 * 60.0
#: Files one requester is sent per window (resume + wanted + pieces): the
#: per-file work (a lookup, a hash once) stays bounded.
BUDGET_MAX_FILES: int = 3000
#: One requester takes at most 1 / this of the holder's bytes per window.
REQUESTER_SHARE: int = 2
#: 1 / this of the holder's window is kept for LIGHT requesters (Fable
#: round 3, I8): two heavy ones could otherwise spend it all and starve
#: everyone else for 10 minutes.
RESERVE_SHARE: int = 4
#: A requester is light while its bytes this window stay within 1 / this of
#: the holder's window (≈ 225 MiB at the default rate): a newcomer's few
#: files, a viewed video's pieces.
LIGHT_SHARE: int = 16
#: Requester windows remembered (oldest dropped).
BUDGET_TRACKED: int = 4096
#: The largest file shipped WHOLE on request — a ``SPACE_MEDIA_WANTED``
#: ``files`` entry or a resume's file (Fable round 3, I2). The media outbox
#: reads a file whole before it sends it, and its in-flight bound
#: (``space_media_sync_service.MAX_INFLIGHT_FILE_BYTES``) holds only for
#: files up to it; a larger file comes in pieces (v_97, 8 MiB each) or from
#: the GFS cache, never whole on request.
MAX_ASKED_FILE_BYTES: int = 64 * 1024 * 1024

_CONTENT_ROLES: frozenset[str] = frozenset(r.value for r in CONTENT_AUTHORITY_ROLES)


async def local_file_size(media_dir: pathlib.Path, url: str) -> int | None:
    """The size of the file ``url`` names in ``media_dir``; ``None`` when it
    is not here (or the name is not one safe component)."""
    path = media_file_path(media_dir, media_basename(url))
    if path is None:
        return None
    try:
        return (await aiofiles.os.stat(path)).st_size
    except OSError:
        return None


def fits_on_request(size: int | None) -> bool:
    """Whether a file of *size* bytes may be shipped whole on request
    (:data:`MAX_ASKED_FILE_BYTES`); ``None`` (not here) never."""
    return size is not None and 0 <= size <= MAX_ASKED_FILE_BYTES


class DirectUploadBudget:
    """What this household ships other households on request (owner
    2026-11-28): one window per requester (bytes + files) inside one window
    for the holder, both of :data:`BUDGET_WINDOW_S`. Shared by every path
    that ships files on request (a resume's files, ``SPACE_MEDIA_WANTED``,
    a piece asked for directly) — charged before the work, so a request for
    a made-up file still costs."""

    __slots__ = (
        "_clock",
        "_holder",
        "_windows",
        "holder_bytes",
        "light_bytes",
        "requester_bytes",
        "reserved_bytes",
    )

    def __init__(
        self,
        *,
        bytes_per_s: int = DEFAULT_DIRECT_UPLOAD_BYTES_PER_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        rate = max(int(bytes_per_s), MIN_DIRECT_UPLOAD_BYTES_PER_S)
        #: Bytes the holder ships in one window, to everyone.
        self.holder_bytes = int(rate * BUDGET_WINDOW_S)
        #: … and to one requester.
        self.requester_bytes = self.holder_bytes // REQUESTER_SHARE
        #: The part of the holder's bytes only light requesters take (I8).
        self.reserved_bytes = self.holder_bytes // RESERVE_SHARE
        #: A requester is light up to this many bytes in the window.
        self.light_bytes = self.holder_bytes // LIGHT_SHARE
        #: requester → [window start, files, bytes].
        self._windows: OrderedDict[str, list[float]] = OrderedDict()
        #: [window start, bytes] for the holder.
        self._holder: list[float] = [clock(), 0.0]

    def _current(self, window: list[float] | None) -> list[float] | None:
        if window is None or self._clock() - window[0] >= BUDGET_WINDOW_S:
            return None
        return window

    def _holder_used(self) -> float:
        if self._clock() - self._holder[0] >= BUDGET_WINDOW_S:
            self._holder = [self._clock(), 0.0]
        return self._holder[1]

    def _holder_cap(self, requester_bytes: float) -> int:
        """The holder bytes a requester that took *requester_bytes* this
        window may reach: all of them while it is light, the shared part
        (all but the reserve) once it is heavy (I8)."""
        if requester_bytes < self.light_bytes:
            return self.holder_bytes
        return self.holder_bytes - self.reserved_bytes

    def exhausted(self, requester: str) -> bool:
        """Whether nothing more goes to *requester* in this window — its
        share or the holder's bytes it may use spent, or its files."""
        window = self._current(self._windows.get(requester))
        used = window[2] if window is not None else 0.0
        if self._holder_used() >= self._holder_cap(used):
            return True
        return window is not None and (
            window[1] >= BUDGET_MAX_FILES or window[2] >= self.requester_bytes
        )

    def take(self, requester: str, size: int) -> bool:
        """Charge one file of *size* bytes to *requester*, or ``False`` when
        it would pass its share, its files or the holder's bytes it may use
        — a heavy requester never the reserve kept for light ones (I8) —
        nothing charged then."""
        size = max(int(size), 0)
        window = self._current(self._windows.get(requester))
        if window is None:
            window = [self._clock(), 0.0, 0.0]
            self._windows[requester] = window
        self._windows.move_to_end(requester)
        while len(self._windows) > BUDGET_TRACKED:
            self._windows.popitem(last=False)
        light = window[2] + size <= self.light_bytes
        cap = self.holder_bytes if light else self.holder_bytes - self.reserved_bytes
        if (
            window[1] + 1 > BUDGET_MAX_FILES
            or window[2] + size > self.requester_bytes
            or self._holder_used() + size > cap
        ):
            return False
        window[1] += 1
        window[2] += size
        self._holder[1] += size
        return True


class _SpaceMembers(Protocol):
    async def list_members(self, space_id: str) -> list[SpaceMember]: ...

    async def list_local_member_user_ids(self, space_id: str) -> list[str]: ...


class CatchUpFileGate:
    """The file filter for one space."""

    __slots__ = ("_all", "_fills", "_own")

    def __init__(self, *, all_files: bool, own: frozenset[str], fills: bool) -> None:
        self._all = all_files
        self._own = own
        self._fills = fills

    def ship(self, owner: str | None, urls: Sequence[str]) -> list[str]:
        """The files of a row owned by ``owner`` (``None``: names nobody)
        this household ships."""
        if self._all or self._fills or (owner is not None and owner in self._own):
            return list(urls)
        return []

    def own_only(self, owner: str | None, urls: Sequence[str]) -> list[str]:
        """The files of a row owned by ``owner`` only when it is one of this
        household's people — for a sender-bound (``sd-``) name, which only
        vouches for what we delivered of our own, never a relayed row."""
        return list(urls) if owner is not None and owner in self._own else []


class CatchUpFileGates:
    """Builds the :class:`CatchUpFileGate` for a space."""

    __slots__ = ("_authority", "_spaces")

    def __init__(
        self,
        *,
        space_repo: _SpaceMembers,
        roster_authority: Callable[[str], Awaitable[bool]],
    ) -> None:
        self._spaces = space_repo
        self._authority = roster_authority

    async def for_space(self, space_id: str, *, fills: bool = False) -> CatchUpFileGate:
        """The gate for *space_id*. Without *fills* (a §25.6 catch-up) a
        non-host household ships its own people's files only. *fills*
        (``SPACE_MEDIA_WANTED``: the caller proved each file's bytes hash to
        the asked-for content name) lets a trusted household ship other
        people's files too."""
        own = frozenset(await self._spaces.list_local_member_user_ids(space_id))
        if await self._authority(space_id):
            return CatchUpFileGate(all_files=True, own=own, fills=False)
        trusted = fills and any(
            m.user_id in own and str(m.role) in _CONTENT_ROLES
            for m in await self._spaces.list_members(space_id)
        )
        return CatchUpFileGate(all_files=False, own=own, fills=trusted)
