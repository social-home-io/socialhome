"""Bounded JSON reads for GFS HTTP responses.

A paired Global Federation Server is a *remote* party: pairing means we
accept its directory, not that we trust its bytes. A buffered request
reads the whole body before the caller sees it (up to the client's
256 MiB ceiling), so ``(await client.get(...)).json()`` on a hostile or
compromised GFS happily buffers a huge body into household memory — a
one-request OOM against every home that paired with it.

:func:`read_json_capped` is the single read path for every GFS response
this household parses. The caller sends the request with
``client.stream(...)``, so nothing is read before this helper runs. It
refuses an over-large body *before* parsing it, and it never trusts
``Content-Length`` on its own: the header is attacker-supplied, so the
actual read is bounded too (the read stops at the chunk that crosses
``limit``). The body is read to EOF chunk by chunk.

The caps are generous on purpose. A single space listing legitimately
carries a base64 ``data:image/webp`` icon, and a directory carries one per
space, so the limits are sized for "a lot of icons", not for a lean JSON
document. Alongside the byte cap the directory poll also caps the number
of *items* it imports per tick (:data:`MAX_GFS_DIRECTORY_ITEMS`) — a body
under the byte limit can still hold a very large number of tiny rows.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

import nbjson
from wirehawk.client import AsyncResponse

from ..outbound_fetch import declared_length
from ..peer_http import read_head

log = logging.getLogger(__name__)

#: Cap for the public-space directory (``GET /gfs/spaces``) — room for a
#: base64 icon + cover and generous text fields per space, many times over.
MAX_GFS_DIRECTORY_BODY_BYTES: int = 32 * 1024 * 1024

#: Cap on directory rows imported per poll tick, independent of the byte
#: cap: a 32 MB body can still carry a million minimal listings.
MAX_GFS_DIRECTORY_ITEMS: int = 2000


async def read_body_capped(resp: Any, *, url: str, limit: int) -> bytes | None:
    """*resp*'s body as bytes, or ``None`` when it is larger than *limit*
    bytes (by the declared ``Content-Length`` or by what actually arrived).

    *resp* is a streamed :class:`~wirehawk.client.AsyncResponse` (a
    buffered one works too: its body arrives as one chunk). For a body big
    enough that parsing it belongs off the event loop — the caller parses
    the returned bytes in a thread.
    """
    declared = declared_length(resp)
    if declared is not None and declared > limit:
        log.warning(
            "gfs_http: %s declares a %d-byte body (cap %d) — refusing to read it",
            url,
            declared,
            limit,
        )
        return None
    # Read until EOF or until the cap is crossed — never past the chunk
    # that crosses it.
    buf = bytearray()
    async for chunk in resp.iter_bytes():
        buf += chunk
        if len(buf) > limit:
            break
    if len(buf) > limit:
        log.warning(
            "gfs_http: %s returned more than %d bytes — refusing to parse it",
            url,
            limit,
        )
        return None
    return bytes(buf)


async def read_json_capped(resp: Any, *, url: str, limit: int) -> Any | None:
    """Parse *resp*'s JSON body, or return ``None`` when it is unusable.

    ``None`` means "treat this as a failed fetch": the body was larger than
    *limit* bytes (by the declared ``Content-Length`` or by what actually
    arrived), or it was not valid JSON. Callers decide whether that is
    fail-soft (skip this GFS, retry next tick) or fail-closed (seat
    nothing).
    """
    raw = await read_body_capped(resp, url=url, limit=limit)
    if raw is None:
        return None
    try:
        return nbjson.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        log.warning("gfs_http: %s returned an unparsable body: %s", url, exc)
        return None


_DEFAULT_PORTS = {"http": 80, "https": 443}

#: Bytes of a 400's body read for :func:`refusal_detail`.
_REFUSAL_DETAIL_BYTES: int = 512


def gfs_server_address(url: str) -> str:
    """A GFS's comparable address: scheme + host (+ port unless it is the
    scheme's default), lower-cased; path, trailing slash, user info and
    query ignored. ``https://GFS.example:443/`` == ``https://gfs.example``.
    The one normalization for "is this the same server" — the seat binding
    and the duplicate-pairing guard both use it."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return url.strip().rstrip("/").lower()
    try:
        port = parts.port
    except ValueError:
        return url.strip().rstrip("/").lower()
    if port is None or port == _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


async def refusal_detail(resp: AsyncResponse) -> str:
    """What a GFS said about a 400 — the start of its body (at most
    :data:`_REFUSAL_DETAIL_BYTES`), ``""`` for any other status. An older
    node's ``HTTPBadRequest(reason=…)`` repeats its reason there as
    ``"400: <reason>"``; the client does not expose the status line's
    reason phrase itself."""
    if resp.status_code != 400:
        return ""
    return (await read_head(resp, _REFUSAL_DETAIL_BYTES)).decode("utf-8", "replace")


def refused_gfs_key(
    body: dict, status: int, reason: str | None, *, signature_only: bool = False
) -> bool:
    """Whether a GFS refused *body* because it carried ``gfs_key`` — an older
    node (a cluster mid-upgrade) that rejects the unknown field.

    A 400 whose *reason* (:func:`refusal_detail`) says the fields were
    unexpected (the old exact-key parsers' wording). With *signature_only* — a request an older node
    verifies by re-building the signed payload from the fields it knows (the
    owner epoch notice) — a 403 counts too: the old node verified without
    the key and the signature failed. The caller then drops the key for that
    connection and tries once without it."""
    if "gfs_key" not in body:
        return False
    if status == 400 and "unexpected" in (reason or "").lower():
        return True
    return signature_only and status == 403
