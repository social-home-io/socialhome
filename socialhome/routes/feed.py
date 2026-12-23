"""Feed routes — household post feed.

GET    /api/feed                                   — list feed posts
POST   /api/feed/posts                             — create a post
GET    /api/feed/posts/{id}                        — one post (its permalink)
PATCH  /api/feed/posts/{id}                        — edit a post
DELETE /api/feed/posts/{id}                        — delete a post
POST   /api/feed/posts/{id}/reactions              — add a reaction
DELETE /api/feed/posts/{id}/reactions/{emoji}      — remove a reaction
POST   /api/feed/posts/{id}/comments               — add a comment
GET    /api/feed/posts/{id}/comments               — list comments
PATCH  /api/feed/posts/{id}/comments/{cid}         — edit a comment
DELETE /api/feed/posts/{id}/comments/{cid}         — delete a comment
POST   /api/feed/posts/{id}/save                   — bookmark a post
DELETE /api/feed/posts/{id}/save                   — remove bookmark
GET    /api/feed/saved                             — list bookmarked posts

All handlers are THIN — one service call + JSON response. No SQL here.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime
from urllib.parse import unquote

from wirehawk import web

from ..app_keys import (
    feed_service_key,
    media_signer_key,
    media_transcode_repo_key,
    post_repo_key,
)
from ..domain.post import LocationData, PostType
from ..media_signer import sign_media_urls_in, strip_signature_query
from ..security import error_response, sanitise_for_api
from .base import BaseView
from .media_status import READY, media_filename, video_poster_path

log = logging.getLogger(__name__)


def _serialise(obj) -> object:
    """Recursively serialise domain objects to JSON-safe types."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        raw = dataclasses.asdict(obj)
        return sanitise_for_api(_coerce_datetimes(raw))
    if isinstance(obj, dict):
        return sanitise_for_api(_coerce_datetimes(obj))
    if isinstance(obj, list):
        return [_serialise(item) for item in obj]
    return obj


def _serialise_signed(request: web.AsyncRequest, obj):
    """``_serialise`` + sign ``media_url`` / ``picture_url`` URLs in the
    result so the SPA can load them via ``<img src>`` without a master
    bearer token. Walks dicts and lists recursively (in place).
    """
    payload = _serialise(obj)
    signer = request.app.state.get(media_signer_key)
    if signer is not None:
        sign_media_urls_in(payload, signer)
    return payload


def _stamp_video_poster(request: web.AsyncRequest, payload: dict, media_url) -> None:
    """Set a signed ``media_thumbnail_url`` poster on a video payload.

    The poster is the ``.webp`` sibling of the ``.webm`` ``media_url``
    (shared UUID stem). Signed with the same media signer that signs
    ``media_url`` so the SPA can use it in ``<video poster>`` without a
    bearer token. No-op when the media URL has no derivable poster (e.g.
    a federated external) or no signer is wired.
    """
    poster = video_poster_path(media_url)
    if poster is None:
        return
    signer = request.app.state.get(media_signer_key)
    payload["media_thumbnail_url"] = (
        signer.sign(poster) if signer is not None else poster
    )


def _post_payload(request: web.AsyncRequest, post, statuses: dict[str, str]):
    """One post as the SPA reads it: signed media, and for a video its
    live ``media_status`` (from *statuses*, the batched transcode read)
    plus a signed poster."""
    payload = _serialise_signed(request, post)
    if isinstance(payload, dict) and post.type is PostType.VIDEO:
        fn = media_filename(post.media_url)
        payload["media_status"] = statuses.get(fn, READY) if fn else READY
        _stamp_video_poster(request, payload, post.media_url)
    return payload


def _video_files(posts) -> list[str]:
    """The media file names of the video posts among *posts*."""
    return [
        fn
        for post in posts
        if post.type is PostType.VIDEO
        and (fn := media_filename(post.media_url)) is not None
    ]


def _coerce_datetimes(d: dict) -> dict:
    """Convert datetime values to ISO strings and frozensets to sorted lists."""
    out: dict = {}
    for k, v in d.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif isinstance(v, (frozenset, set)):
            out[k] = sorted(v)
        elif isinstance(v, dict):
            out[k] = _coerce_datetimes(v)
        elif isinstance(v, list):
            out[k] = [
                _coerce_datetimes(i)
                if isinstance(i, dict)
                else sorted(i)
                if isinstance(i, (frozenset, set))
                else i.isoformat()
                if isinstance(i, datetime)
                else i
                for i in v
            ]
        elif isinstance(v, tuple):
            out[k] = list(v)
        else:
            out[k] = v
    return out


# ── Views ────────────────────────────────────────────────────────────────


class FeedCollectionView(BaseView):
    """GET /api/feed — list the household feed, newest-first."""

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        before = self.request.query.get("before")
        try:
            limit = int(self.request.query.get("limit", 20))
        except ValueError:
            limit = 20
        # Pull the latest comment alongside each post so the SPA can
        # render an inline "Lina: yes please!" preview under cards
        # without an N+1 follow-up roundtrip.  Service layer returns
        # ``(post, latest_or_none)`` pairs in feed order.
        pairs = await svc.list_feed_with_latest_comments(
            before=before,
            limit=limit,
            viewer_user_id=ctx.user_id if ctx else None,
        )
        # Video posts transcode in the background — surface a live
        # ``media_status`` so the SPA renders a "Processing…" placeholder
        # until the ``.webm`` exists. One batched repo read per request.
        statuses = await self.svc(media_transcode_repo_key).status_for(
            _video_files(post for post, _ in pairs)
        )
        out: list[object] = []
        for post, latest in pairs:
            payload = _post_payload(self.request, post, statuses)
            if isinstance(payload, dict):
                payload["latest_comment"] = (
                    _serialise_signed(self.request, latest)
                    if latest is not None
                    else None
                )
            out.append(payload)
        return web.json_response(out)


class PostCollectionView(BaseView):
    """POST /api/feed/posts — create a new post."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        body = await self.body()
        raw_images = body.get("image_urls") or []
        if not isinstance(raw_images, list):
            return error_response(
                422,
                "VALIDATION_ERROR",
                "image_urls must be a list of strings.",
            )
        post = await svc.create_post(
            author_user_id=ctx.user_id,
            type=body.get("type", "text"),
            content=body.get("content"),
            media_url=strip_signature_query(body.get("media_url")),
            image_urls=tuple(strip_signature_query(str(u)) for u in raw_images),
            location=_extract_location(body),
            pinned=bool(body.get("pinned", False)),
            no_link_preview=bool(body.get("no_link_preview", False)),
        )
        return web.json_response(_serialise_signed(self.request, post), status=201)


def _extract_location(body: dict) -> LocationData | None:
    """Pull a ``location`` block out of the request body.

    Returns ``None`` when the field is missing — the service layer
    raises ``ValueError`` if the post type is ``location`` but no
    coords were supplied. Routes don't validate; the service is the
    authority on shape (and BaseView.dispatch maps ValueError → 422).
    """
    raw = body.get("location")
    if not isinstance(raw, dict):
        return None
    lat = raw.get("lat")
    lon = raw.get("lon")
    if lat is None or lon is None:
        return None
    return LocationData(
        lat=float(lat),
        lon=float(lon),
        label=raw.get("label"),
    )


class PostDetailView(BaseView):
    """GET/PATCH/DELETE /api/feed/posts/{id} — read, edit or delete a post.

    GET is the post's permalink (a notification opens it): 404 once the
    post is deleted, or when the viewer blocked its author."""

    async def get(self) -> web.Response:
        post = await self.svc(feed_service_key).read_post(
            self.match("id"), viewer_user_id=self.user.user_id
        )
        statuses = await self.svc(media_transcode_repo_key).status_for(
            _video_files([post])
        )
        return web.json_response(_post_payload(self.request, post, statuses))

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        post_id = self.match("id")
        body = await self.body()
        new_content = body.get("content")
        if new_content is None:
            return error_response(422, "VALIDATION_ERROR", "content is required.")
        post = await svc.edit_post(
            post_id,
            editor_user_id=ctx.user_id,
            new_content=new_content,
        )
        return web.json_response(_serialise_signed(self.request, post))

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        post_id = self.match("id")
        await svc.delete_post(post_id, actor_user_id=ctx.user_id)
        return web.Response(status=204)


class PostReactionCollectionView(BaseView):
    """POST /api/feed/posts/{id}/reactions — add a reaction emoji."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        post_id = self.match("id")
        body = await self.body()
        emoji = body.get("emoji", "")
        if not emoji:
            return error_response(422, "VALIDATION_ERROR", "emoji is required.")
        post = await svc.add_reaction(post_id, user_id=ctx.user_id, emoji=emoji)
        return web.json_response(_serialise_signed(self.request, post))


class PostReactionDetailView(BaseView):
    """DELETE /api/feed/posts/{id}/reactions/{emoji} — remove a reaction."""

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        post_id = self.match("id")
        emoji = unquote(self.match("emoji"))
        post = await svc.remove_reaction(post_id, user_id=ctx.user_id, emoji=emoji)
        return web.json_response(_serialise_signed(self.request, post))


class PostCommentView(BaseView):
    """POST/GET /api/feed/posts/{id}/comments — add or list comments."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        post_id = self.match("id")
        body = await self.body()
        comment = await svc.add_comment(
            post_id,
            author_user_id=ctx.user_id,
            content=body.get("content"),
            media_url=strip_signature_query(body.get("media_url")),
            comment_type=body.get("type", "text"),
            parent_id=body.get("parent_id"),
        )
        return web.json_response(
            _serialise_signed(self.request, comment),
            status=201,
        )

    async def get(self) -> web.Response:
        svc = self.svc(feed_service_key)
        post_id = self.match("id")
        comments = await svc.list_comments(post_id)
        return web.json_response(
            [_serialise_signed(self.request, c) for c in comments],
        )


class PostCommentDetailView(BaseView):
    """PATCH/DELETE /api/feed/posts/{id}/comments/{cid}."""

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        body = await self.body()
        new_content = body.get("content")
        if new_content is None:
            return error_response(422, "VALIDATION_ERROR", "content is required.")
        comment = await svc.edit_comment(
            self.match("cid"),
            editor_user_id=ctx.user_id,
            new_content=new_content,
        )
        return web.json_response(_serialise_signed(self.request, comment))

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        await svc.delete_comment(
            self.match("cid"),
            actor_user_id=ctx.user_id,
        )
        return web.Response(status=204)


class PostSaveView(BaseView):
    """POST/DELETE /api/feed/posts/{id}/save — bookmark / unbookmark a post."""

    async def post(self) -> web.Response:
        ctx = self.user
        post_id = self.match("id")
        repo = self.svc(post_repo_key)
        if await repo.get(post_id) is None:
            return error_response(404, "NOT_FOUND", "Post not found.")
        await repo.save_bookmark(ctx.user_id, post_id)
        return web.json_response({"ok": True, "saved": True})

    async def delete(self) -> web.Response:
        ctx = self.user
        post_id = self.match("id")
        repo = self.svc(post_repo_key)
        await repo.unsave_bookmark(ctx.user_id, post_id)
        return web.json_response({"ok": True, "saved": False})


class SavedPostsView(BaseView):
    """GET /api/feed/saved — list posts the current user has bookmarked."""

    async def get(self) -> web.Response:
        ctx = self.user
        repo = self.svc(post_repo_key)
        posts = await repo.list_bookmarks(ctx.user_id)
        video_fns = [
            fn
            for p in posts
            if p.type is PostType.VIDEO
            and (fn := media_filename(p.media_url)) is not None
        ]
        statuses = await self.svc(media_transcode_repo_key).status_for(video_fns)
        out: list[object] = []
        for p in posts:
            payload = _serialise_signed(self.request, p)
            if isinstance(payload, dict) and p.type is PostType.VIDEO:
                fn = media_filename(p.media_url)
                payload["media_status"] = statuses.get(fn, READY) if fn else READY
                _stamp_video_poster(self.request, payload, p.media_url)
            out.append(payload)
        return web.json_response(out)


class FeedReadWatermarkView(BaseView):
    """GET/POST ``/api/me/feed/read`` — caller's feed read-position
    watermark (§23.17.1 scroll restoration).

    ``POST`` body: ``{"post_id": "..."}`` (or ``"post_id": null`` to
    clear). Returns ``{"last_read_post_id", "last_read_at"}``. Unknown
    post ids yield 404.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(feed_service_key)
        data = await svc.get_read_watermark(ctx.user_id)
        return web.json_response(
            data or {"last_read_post_id": None, "last_read_at": None}
        )

    async def post(self) -> web.Response:
        ctx = self.user
        body = await self.body()
        if "post_id" not in body:
            return error_response(
                422, "UNPROCESSABLE", "Body must include 'post_id' (may be null)."
            )
        post_id = body.get("post_id")
        if post_id is not None and not isinstance(post_id, str):
            return error_response(
                422, "UNPROCESSABLE", "'post_id' must be a string or null."
            )
        svc = self.svc(feed_service_key)
        await svc.mark_read(ctx.user_id, post_id=post_id)
        data = await svc.get_read_watermark(ctx.user_id)
        return web.json_response(
            data or {"last_read_post_id": None, "last_read_at": None}
        )
