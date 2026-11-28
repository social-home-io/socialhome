"""What a space file another household sent is called here.

A space file is addressed by name, and a received file is write-once. If a
received row kept the name its sender used, the first household to push
bytes under that name — any member that learned it from the row — would
decide what every row naming it shows (and what this household re-seals
for its link-joined readers through the GFS media cache). So a received
name is never used as is: a file *F* that household *H* delivers — in a row
it sends, or as ``SPACE_MEDIA_BLOB`` bytes — is stored and referenced as
:func:`~socialhome.services.inbound_media_store.space_direct_media_name`
``(space, H, F)``. *H* is the household this one authenticated (the
envelope's sender, a ``SPACE_ROUTED`` inner's origin, the §25.6 provider).
Another household naming *F* reaches only its own copy.

A row this household already holds keeps the files it has when the
incoming name is the same file: the same name (a household relaying a file
it got from the same origin calls it the same), the sender's name mapped
(the same household again), or this household's own file as another
household calls it (``space_direct_media_name(space, us, F)`` — a
collaborator's edit of our event that kept its cover).

**Hashed files (v_85).** An item that carries a valid ``files`` map
(:mod:`socialhome.domain.file_hashes`) names each hashed file by its
content instead: ``space_content_media_name(space, h)`` — whatever is
stored under it hashes to ``h``, so it needs no sender binding, and an
item naming another item's file name with other bytes only ever reaches
its own. A raw ``sc-`` name is never kept as is: it is re-derived from the
hash the item claims, or (unhashed) rebound to its sender like any name.
A file the stored row shows whose bytes, hashed here, are the committed
hash keeps the name it has here (:meth:`SpaceMediaNamer.held_files`) — the
author's own upload, which the host's copy calls by its content name.
Every receiver (live events, the moderation queue, §25.6 / verified sync
rows) names files through :meth:`SpaceMediaNamer.localize_held`, so the
paths cannot drift.

GFS descriptors (v_80, :class:`SpaceMediaGfsFetcher`) name the files a
link-joined reader fetches from a GFS instead; they take precedence
(:meth:`SpaceMediaNamer.combine`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Protocol

from ..domain.file_hashes import (
    FileHash,
    is_space_content_media_name,
    space_content_media_name,
)
from ..domain.media_constraints import (
    MEDIA_REF_PREFIX,
    is_reserved_media_name,
    space_media_ref,
)
from ..domain.space_media_fields import (
    moderation_payload_urls,
    rename_moderation_payload,
)
from ..domain.space_media_ref import SpaceMediaLocalization
from .inbound_media_store import (
    is_space_direct_media_name,
    media_basename,
    space_direct_media_name,
)


class _ConfinedFiles(Protocol):
    async def confined_to_space(self, basename: str, space_id: str) -> bool: ...


class _FileHashes(Protocol):
    async def hash_name(self, name: str) -> FileHash | None: ...


class SpaceMediaNamer:
    """Maps a received space item's file names to this household's names."""

    __slots__ = ("_files", "_own")

    def __init__(
        self,
        own_instance_id: Callable[[], str] | str = "",
        *,
        files: _FileHashes | None = None,
    ) -> None:
        self._own = own_instance_id
        self._files = files

    def own_instance_id(self) -> str:
        own = self._own
        return str((own() if callable(own) else own) or "")

    async def held_files(
        self,
        space_id: str,
        held: Iterable[str | None],
        hashes: Mapping[str, FileHash] | None,
    ) -> dict[str, str]:
        """The files the stored row shows (*held*) whose bytes, hashed here,
        are a file the item's valid hash map (*hashes*) commits: content
        name → the name the file has here (for :meth:`localize`'s
        *held_content*). The author's own upload is held under its upload
        name while the host's copy calls it by its content name; a held
        name whose bytes are another hash (our old cover) is no match, nor
        is the same hash under another extension (R2 commits both).

        Hashes only what it must: nothing without a map or a hasher, nor
        when the row already shows every committed content name; a
        reserved name (another receiving path's), an ``sc-`` name (its own
        content name already) or an ``sd-`` name (bytes a household
        delivered, which that household alone could refill under it — a
        verified row keeps only a content name or a name this household
        minted) is never hashed. A file missing here is no match."""
        if self._files is None or not hashes:
            return {}
        names = {n for n in (media_basename(u) for u in held) if n}
        wanted = {
            space_content_media_name(space_id, fh.h, name)
            for name, fh in hashes.items()
        }
        if wanted <= names:
            return {}
        found: dict[str, str] = {}
        for name in sorted(names):
            if (
                is_reserved_media_name(name)
                or is_space_content_media_name(name)
                or is_space_direct_media_name(name)
            ):
                continue
            fh = await self._files.hash_name(name)
            if fh is None:
                continue
            content = space_content_media_name(space_id, fh.h, name)
            if content in wanted:
                found.setdefault(content, name)
        return found

    def localize(
        self,
        space_id: str,
        origin: str,
        urls: Iterable[str | None],
        *,
        held: Iterable[str | None] = (),
        hashes: Mapping[str, FileHash] | None = None,
        held_content: Mapping[str, str] | None = None,
        verified: bool = False,
    ) -> SpaceMediaLocalization:
        """This household's names for the files *urls* of an item household
        *origin* delivered, given the files the stored row already shows
        (*held*; empty for a new row) and the item's valid hash map
        (*hashes*, by the sender's file names — v_85). A reserved name (DM /
        moment / GFS media) is left alone — the sanitizers drop it.

        Per file, first match: a hashed file whose committed bytes the row
        holds here (*held_content*, :meth:`held_files`) keeps the name it
        has here; a file the row holds keeps its name; our own file as the
        sender calls it keeps ours; a file the row holds under the sender's
        name keeps it; a hashed file takes its content name; anything else
        its sender-bound name.

        *verified* (a row checked against a signed sync page, Phase 3): a
        hashed file takes its content name unless *held_content* proves the
        held file is those bytes — the leaf commits the hash and extension,
        never the name, so a held name alone (our old cover) must not win
        over it (re-review R2)."""
        if not space_id or not origin:
            return SpaceMediaLocalization()
        held_names = {n for n in (media_basename(u) for u in held) if n}
        own = self.own_instance_id()
        own_names = (
            {space_direct_media_name(space_id, own, h): h for h in held_names}
            if own
            else {}
        )
        names: dict[str, str] = {}
        for url in urls:
            name = media_basename(url)
            if not name or name in names or is_reserved_media_name(name):
                continue
            fh = hashes.get(name) if hashes else None
            mine = (
                held_content.get(space_content_media_name(space_id, fh.h, name))
                if fh is not None and held_content
                else None
            )
            if mine is not None:
                if mine != name:
                    names[name] = mine  # the committed bytes, held here
                continue
            if verified and fh is not None:
                names[name] = space_content_media_name(space_id, fh.h, name)
                continue
            if name in held_names:
                continue  # the same file, by the name it has here
            direct = space_direct_media_name(space_id, origin, name)
            names[name] = (
                own_names.get(name)
                # A legacy row keeps the file it holds from this sender —
                # an edit that now carries hashes never re-points it.
                or (direct if direct in held_names else None)
                or (space_content_media_name(space_id, fh.h, name) if fh else None)
                or direct
            )
        return SpaceMediaLocalization(names=names)

    async def localize_held(
        self,
        space_id: str,
        origin: str,
        urls: Iterable[str | None],
        *,
        held: Iterable[str | None] = (),
        hashes: Mapping[str, FileHash] | None = None,
        verified: bool = False,
        gfs: Callable[[list[str]], Awaitable[SpaceMediaLocalization]] | None = None,
    ) -> SpaceMediaLocalization:
        """The one path every receiver names a space item's files by — live
        events, the moderation queue and §25.6 / verified sync rows alike:
        :meth:`localize` with *held_content* from :meth:`held_files`, so a
        held file whose bytes are the committed hash keeps the name it has
        here (the author's own upload, which another household calls by its
        content name).

        *gfs* (optional) names the item's GFS-described files
        (:class:`SpaceMediaGfsFetcher.localize` bound to the item): it gets
        the files not kept by their bytes — a kept file is here, so no GFS
        name re-points it to be fetched again — and its names take
        precedence (:meth:`combine`)."""
        urls = list(urls)
        held = list(held)
        held_content = await self.held_files(space_id, held, hashes)
        direct = self.localize(
            space_id,
            origin,
            urls,
            held=held,
            hashes=hashes,
            held_content=held_content,
            verified=verified,
        )
        if gfs is None:
            return direct
        kept = set(held_content.values())
        open_urls = [
            u
            for u in urls
            if u and direct.names.get(media_basename(u), media_basename(u)) not in kept
        ]
        return self.combine(direct, await gfs(open_urls))

    @staticmethod
    def combine(
        direct: SpaceMediaLocalization, gfs: SpaceMediaLocalization
    ) -> SpaceMediaLocalization:
        """*direct* names under the GFS ones (a described file is fetched
        from a GFS under its reader name), with the GFS rows to keep."""
        return SpaceMediaLocalization(
            names={**direct.names, **gfs.names}, refs=gfs.refs
        )


def same_file(
    held: object,
    sent: object,
    *,
    space_id: str,
    origin: str,
    hashes: Mapping[str, FileHash] | None = None,
) -> bool:
    """Whether the reference this household holds (*held*) is the file
    household *origin* names *sent*: the same reference, or *sent* under
    the name it takes here as *origin* delivers it (its content name when
    *hashes* — the item's valid hash map — covers it). Both empty is the
    same (no file)."""
    if held == sent or (not held and not sent):
        return True
    if not isinstance(held, str) or not isinstance(sent, str) or not held or not sent:
        return False
    name = media_basename(sent)
    if not name:
        return False
    fh = hashes.get(name) if hashes else None
    if fh is not None:
        return media_basename(held) == space_content_media_name(space_id, fh.h, name)
    return media_basename(held) == space_direct_media_name(space_id, origin, name)


def comment_media_ref(
    space_id: str, value: object, hashes: Mapping[str, FileHash] | None
) -> str | None:
    """A received space comment's picture as stored here: its content
    name when the comment's valid hash map (v_85) covers it, else the
    reference as sent (comments keep their sender's name, as before v_85) —
    never a raw ``sc-`` name, which only a hash may produce, nor a name
    another receiving path owns (``space_media_ref``: a DM's ``dm-``)."""
    ref = space_media_ref(value)
    if ref is None:
        return None
    name = ref[len(MEDIA_REF_PREFIX) :]
    fh = hashes.get(name) if hashes else None
    if fh is not None:
        return MEDIA_REF_PREFIX + space_content_media_name(space_id, fh.h, name)
    return None if is_space_content_media_name(name) else ref


async def space_own_files(
    media_refs: _ConfinedFiles | None, space_id: str, urls: Iterable[str]
) -> list[str]:
    """The files of *urls* that are *space_id*'s own content here — no row
    outside the space names them (``confined_to_space``). A space page's
    names are its host's (v_82): what the host ships must never be a
    household file, a DM's or another space's. No repo: none (fail
    closed)."""
    if media_refs is None:
        return []
    return [
        u
        for u in urls
        if await media_refs.confined_to_space(media_basename(u), space_id)
    ]


def feature_media_urls(feature: str, payload: dict) -> list[str]:
    """Every local media file a moderation queue payload of *feature* (or
    the matching wire event / held row) references — the registry's fields
    of the item (an edit's ``patch`` for a type that has one) and of each
    attached item (a post's bazaar listing):
    :func:`~socialhome.domain.space_media_fields.moderation_payload_urls`."""
    return moderation_payload_urls(feature, payload)


def renamed_media(
    feature: str, payload: dict, rename: Callable[[str | None], str | None]
) -> dict:
    """*payload* with every file :func:`feature_media_urls` lists passed through
    *rename* (same shape, a new dict; a page body reference renamed to
    nothing is emptied)."""
    return rename_moderation_payload(feature, payload, rename)
