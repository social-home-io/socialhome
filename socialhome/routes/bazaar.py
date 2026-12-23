"""Bazaar (marketplace) routes — /api/bazaar/* (§5.2 / §9 / §23.15)."""

from __future__ import annotations

from wirehawk import web

from ..app_keys import (
    bazaar_faq_service_key,
    bazaar_repo_key,
    bazaar_service_key,
    bazaar_thread_service_key,
    conversation_repo_key,
    dm_service_key,
    media_signer_key,
    space_repo_key,
)
from ..domain.child_protection import AccountProtectedError
from ..domain.errors import CodedError
from ..media_signer import sign_media_urls_in, strip_signature_query
from ..repositories.bazaar_repo import BidStateError, OfferStateError
from ..security import error_response
from ..services.bazaar_service import (
    _UNSET,
    BazaarServiceError,
    BidNotFoundError,
    ListingNotFoundError,
    OfferNotFoundError,
)
from .base import BaseView


def _listing_dict(listing) -> dict:
    return {
        "post_id": listing.post_id,
        "space_id": listing.space_id,
        "seller_user_id": listing.seller_user_id,
        "mode": listing.mode.value,
        "title": listing.title,
        "description": listing.description,
        "image_urls": list(listing.image_urls),
        "end_time": listing.end_time,
        "currency": listing.currency,
        "status": listing.status.value,
        "price": listing.price,
        "start_price": listing.start_price,
        "step_price": listing.step_price,
        "winner_user_id": listing.winner_user_id,
        "winning_price": listing.winning_price,
        "sold_at": listing.sold_at,
        "created_at": listing.created_at,
    }


def _listing_dict_signed(request: web.AsyncRequest, listing) -> dict:
    """:func:`_listing_dict` + sign ``image_urls`` for the SPA."""
    payload = _listing_dict(listing)
    signer = request.app.state.get(media_signer_key)
    if signer is not None:
        sign_media_urls_in(payload, signer)
    return payload


def _bid_dict(bid) -> dict:
    return {
        "id": bid.id,
        "listing_post_id": bid.listing_post_id,
        "bidder_user_id": bid.bidder_user_id,
        "amount": bid.amount,
        "message": bid.message,
        "accepted": bid.accepted,
        "rejected": bid.rejected,
        "rejection_reason": bid.rejection_reason,
        "withdrawn": bid.withdrawn,
        "created_at": bid.created_at,
    }


def _offer_dict(offer) -> dict:
    return {
        "id": offer.id,
        "listing_post_id": offer.listing_post_id,
        "offerer_user_id": offer.offerer_user_id,
        "amount": offer.amount,
        "message": offer.message,
        "status": offer.status,
        "created_at": offer.created_at,
        "responded_at": offer.responded_at,
        # Only the seller and the offerer ever get an offer row.
        "rejection_reason": offer.rejection_reason,
    }


def faq_entry_dict(entry) -> dict:
    """One question and its answer as the SPA shows it — never who asked
    (an entry names nobody)."""
    return {
        "entry_id": entry.entry_id,
        "question": entry.question,
        "answer": entry.answer,
        "position": entry.position,
    }


def _int_or_none(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid integer: {value!r}") from exc


class BazaarCollectionView(BaseView):
    """``GET /api/bazaar`` — list listings, optionally filtered.

    Query params:
      * ``seller=me`` — listings owned by the caller (any status)
      * ``status=active|sold|expired|cancelled`` — filter (default: active)

    ``POST /api/bazaar`` creates a new listing.
    """

    async def get(self) -> web.Response:
        """List active listings the caller can see.

        Listings live inside spaces, so visibility follows space
        membership: the caller sees their own listings (any status,
        across all of their spaces) when ``seller=me``, otherwise the
        active listings in spaces they belong to.
        """
        ctx = self.user
        repo = self.svc(bazaar_repo_key)
        q = self.request.query
        if q.get("seller") == "me":
            listings = await repo.list_by_seller(ctx.user_id)
        else:
            spaces = await self.svc(space_repo_key).list_for_user(ctx.user_id)
            space_ids = tuple(s.id for s in spaces)
            listings = await repo.list_active_in_spaces(space_ids)
        return web.json_response(
            [_listing_dict_signed(self.request, lst) for lst in listings],
        )

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        body = await self.body()

        space_id = str(body.get("space_id") or "").strip()
        if not space_id:
            return error_response(422, "UNPROCESSABLE", "space_id is required.")
        title = str(body.get("title") or "").strip()
        if not title:
            return error_response(422, "UNPROCESSABLE", "title is required.")
        mode = body.get("mode")
        if not mode:
            return error_response(422, "UNPROCESSABLE", "mode is required.")
        currency = str(body.get("currency") or "").upper().strip()
        if not currency:
            return error_response(
                422,
                "UNPROCESSABLE",
                "currency is required.",
            )

        image_urls = body.get("image_urls") or []
        if not isinstance(image_urls, list):
            return error_response(
                422,
                "UNPROCESSABLE",
                "image_urls must be a list.",
            )

        try:
            listing = await svc.create_listing(
                space_id=space_id,
                seller_user_id=ctx.user_id,
                mode=mode,
                title=title,
                currency=currency,
                description=body.get("description"),
                duration_days=int(body.get("duration_days") or 7),
                image_urls=tuple(strip_signature_query(str(u)) for u in image_urls),
                price=_int_or_none(body.get("price")),
                start_price=_int_or_none(body.get("start_price")),
                step_price=_int_or_none(body.get("step_price")),
                announce_in_feed=bool(body.get("announce_in_feed", False)),
            )
        except CodedError:
            # ``InvalidMediaRefError`` is also a ``ValueError`` — let
            # ``BaseView.dispatch`` answer it with its stable code.
            raise
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response(
            _listing_dict_signed(self.request, listing),
            status=201,
        )


class SpaceBazaarView(BaseView):
    """``GET /api/spaces/{id}/bazaar`` — list a single space's listings.

    Backs the space Bazaar tab (§23.15). Membership-gated and gated on
    the space's ``bazaar`` feature toggle, mirroring the space calendar
    surface. Returns every listing in the space (any status), newest-first.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        space_repo = self.svc(space_repo_key)
        if await space_repo.get_member(space_id, ctx.user_id) is None:
            return error_response(403, "FORBIDDEN", "Not a space member.")
        await self.require_space_feature(space_id, "bazaar")
        svc = self.svc(bazaar_service_key)
        listings = await svc.list_space_listings(space_id)
        return web.json_response(
            [_listing_dict_signed(self.request, lst) for lst in listings],
        )


class BazaarDetailView(BaseView):
    """``GET/PATCH/DELETE /api/bazaar/{id}``."""

    async def get(self) -> web.Response:
        svc = self.svc(bazaar_service_key)
        try:
            listing = await svc.get_visible_listing(self.match("id"), self.user.user_id)
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        payload = _listing_dict_signed(self.request, listing)
        # Per viewer: may they bid / make an offer (a writer seat)? A
        # follower sees the listing but not the buy controls.
        payload["viewer_can_trade"] = await svc.viewer_can_trade(
            listing, self.user.user_id
        )
        # The seller's questions and answers (v_75) — everyone who sees the
        # listing reads them.
        payload["faq"] = [
            faq_entry_dict(e)
            for e in await self.svc(bazaar_faq_service_key).list_entries(
                listing.post_id, self.user.user_id
            )
        ]
        # What a card shows, in this one read — the bids, the viewer's own
        # offers (all of them for the seller) and the viewer's saved flag —
        # so a feed of listings isn't four reads per card. Same per-viewer
        # scoping as ``/bids``, ``/offers`` and ``/save``.
        viewer = self.user.user_id
        payload["bids"] = [
            _bid_dict(b)
            for b in await svc.list_bids(listing.post_id, viewer_user_id=viewer)
        ]
        payload["offers"] = [
            _offer_dict(o)
            for o in await svc.list_offers(listing.post_id, actor_user_id=viewer)
        ]
        payload["viewer_saved"] = bool(
            await svc.is_listing_saved(user_id=viewer, post_id=listing.post_id)
        )
        return web.json_response(payload)

    async def patch(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        body = await self.body()
        title = body.get("title", _UNSET)
        description = body.get("description", _UNSET)
        try:
            listing = await svc.update_listing(
                post_id=self.match("id"),
                actor_user_id=ctx.user_id,
                title=title,
                description=description,
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "CONFLICT", str(exc))
        return web.json_response(_listing_dict_signed(self.request, listing))

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            await svc.cancel_listing(
                post_id=self.match("id"),
                actor_user_id=ctx.user_id,
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "CONFLICT", str(exc))
        return web.Response(status=204)


class BazaarBidCollectionView(BaseView):
    """``GET/POST /api/bazaar/{id}/bids``."""

    async def get(self) -> web.Response:
        svc = self.svc(bazaar_service_key)
        try:
            bids = await svc.list_bids(
                self.match("id"), viewer_user_id=self.user.user_id
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        return web.json_response([_bid_dict(b) for b in bids])

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        body = await self.body()

        amount = body.get("amount")
        if amount is None:
            return error_response(422, "UNPROCESSABLE", "amount is required.")
        try:
            amount_i = int(amount)
        except TypeError, ValueError:
            return error_response(
                422,
                "UNPROCESSABLE",
                "amount must be an integer.",
            )

        try:
            bid = await svc.place_bid(
                listing_post_id=self.match("id"),
                bidder_user_id=ctx.user_id,
                amount=amount_i,
                message=body.get("message"),
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response(_bid_dict(bid), status=201)


class BazaarBidDetailView(BaseView):
    """``DELETE /api/bazaar/{id}/bids/{bid_id}`` — bidder withdraws."""

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            await svc.withdraw_bid(
                bid_id=self.match("bid_id"),
                actor_user_id=ctx.user_id,
            )
        except BidNotFoundError:
            return error_response(404, "NOT_FOUND", "Bid not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "BID_STATE_ERROR", str(exc))
        return web.Response(status=204)


class BazaarBidAcceptView(BaseView):
    """``POST /api/bazaar/{id}/bids/{bid_id}/accept``."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            await svc.accept_offer(
                bid_id=self.match("bid_id"),
                actor_user_id=ctx.user_id,
            )
        except BidNotFoundError:
            return error_response(404, "NOT_FOUND", "Bid not found.")
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "BID_STATE_ERROR", str(exc))
        except BidStateError as exc:
            return error_response(409, "BID_STATE_ERROR", str(exc))
        return web.json_response({"ok": True})


class BazaarBidRejectView(BaseView):
    """``POST /api/bazaar/{id}/bids/{bid_id}/reject``."""

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        body = await self.body()
        try:
            await svc.reject_offer(
                bid_id=self.match("bid_id"),
                actor_user_id=ctx.user_id,
                reason=(body.get("reason") or None),
            )
        except BidNotFoundError:
            return error_response(404, "NOT_FOUND", "Bid not found.")
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "BID_STATE_ERROR", str(exc))
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response({"ok": True})


# ─── Fixed-price offers (§23.23) ────────────────────────────────────────


class BazaarOfferCollectionView(BaseView):
    """``GET/POST /api/bazaar/{id}/offers``.

    ``GET`` — seller sees every offer; other members see only their own.
    ``POST`` — create a new offer on a fixed/negotiable listing.
    Body: ``{amount, message?}``.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            offers = await svc.list_offers(
                self.match("id"),
                actor_user_id=ctx.user_id,
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        return web.json_response([_offer_dict(o) for o in offers])

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        body = await self.body()
        amount = body.get("amount")
        if amount is None:
            return error_response(422, "UNPROCESSABLE", "amount is required.")
        try:
            amount_i = int(amount)
        except TypeError, ValueError:
            return error_response(
                422,
                "UNPROCESSABLE",
                "amount must be an integer.",
            )
        try:
            offer = await svc.make_offer(
                listing_post_id=self.match("id"),
                offerer_user_id=ctx.user_id,
                amount=amount_i,
                message=body.get("message"),
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except AccountProtectedError:
            raise  # BaseView maps it to 403 ACCOUNT_PROTECTED (+ capability)
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "CONFLICT", str(exc))
        return web.json_response(_offer_dict(offer), status=201)


class BazaarOfferDetailView(BaseView):
    """``DELETE /api/bazaar/{id}/offers/{offer_id}`` — offerer withdraws."""

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            updated = await svc.withdraw_fixed_offer(
                offer_id=self.match("offer_id"),
                actor_user_id=ctx.user_id,
            )
        except OfferNotFoundError:
            return error_response(404, "NOT_FOUND", "Offer not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except OfferStateError as exc:
            return error_response(409, "OFFER_STATE_ERROR", str(exc))
        return web.json_response(_offer_dict(updated))


class BazaarOfferAcceptView(BaseView):
    """``POST /api/bazaar/{id}/offers/{offer_id}/accept`` — seller accepts.

    Flips the listing to ``sold`` and auto-rejects every other pending
    offer on the same listing in one atomic flow.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            updated = await svc.accept_fixed_offer(
                offer_id=self.match("offer_id"),
                actor_user_id=ctx.user_id,
            )
        except OfferNotFoundError:
            return error_response(404, "NOT_FOUND", "Offer not found.")
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except OfferStateError as exc:
            return error_response(409, "OFFER_STATE_ERROR", str(exc))
        except BazaarServiceError as exc:
            return error_response(409, "CONFLICT", str(exc))
        return web.json_response(_offer_dict(updated))


class BazaarOfferRejectView(BaseView):
    """``POST /api/bazaar/{id}/offers/{offer_id}/reject`` — seller rejects.

    Body: ``{reason?}`` — at most 280 characters, for the seller and the
    offerer only. Listing stays active.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        body = await self.body()
        try:
            updated = await svc.reject_fixed_offer(
                offer_id=self.match("offer_id"),
                actor_user_id=ctx.user_id,
                reason=(body.get("reason") or None),
            )
        except OfferNotFoundError:
            return error_response(404, "NOT_FOUND", "Offer not found.")
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        except PermissionError as exc:
            return error_response(403, "FORBIDDEN", str(exc))
        except OfferStateError as exc:
            return error_response(409, "OFFER_STATE_ERROR", str(exc))
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response(_offer_dict(updated))


# ─── Saved listings (§23.23 — buyer bookmarks) ─────────────────────────


class BazaarSaveView(BaseView):
    """``POST /api/bazaar/{id}/save`` — bookmark.

    ``DELETE /api/bazaar/{id}/save`` — unbookmark.
    ``GET /api/bazaar/{id}/save`` — is-saved probe (returns ``{saved}``).
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        saved = await svc.is_listing_saved(
            user_id=ctx.user_id,
            post_id=self.match("id"),
        )
        return web.json_response({"saved": bool(saved)})

    async def post(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        try:
            await svc.save_listing(
                user_id=ctx.user_id,
                post_id=self.match("id"),
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        return web.json_response({"saved": True}, status=201)

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        await svc.unsave_listing(
            user_id=ctx.user_id,
            post_id=self.match("id"),
        )
        return web.json_response({"saved": False})


class MySavedBazaarView(BaseView):
    """``GET /api/me/bazaar/saved`` — the caller's bookmarked listings.

    Returns ``{saved: [{post_id, saved_at}]}`` newest first. The client
    hydrates each listing via ``GET /api/bazaar/{post_id}``.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        svc = self.svc(bazaar_service_key)
        saved = await svc.list_saved_listings(ctx.user_id)
        return web.json_response({"saved": saved})


def listing_thread_dict(info) -> dict:
    """The listing card + thread state a listing thread shows (shared by
    the threads list and ``GET /api/conversations`` rows)."""
    listing = info.listing
    return {
        "post_id": listing.post_id,
        "space_id": listing.space_id,
        "title": listing.title,
        "mode": listing.mode.value,
        "status": listing.status.value,
        "price": listing.price,
        "start_price": listing.start_price,
        "winning_price": listing.winning_price,
        "currency": listing.currency,
        "image_urls": list(listing.image_urls[:1]),
        "seller_user_id": listing.seller_user_id,
        "role": info.role,
        "other_user_id": info.other_user_id,
        "writable": info.writable,
        "closes_at": info.closes_at.isoformat() if info.closes_at else None,
    }


class BazaarAskView(BaseView):
    """``POST /api/bazaar/{id}/ask`` — "Ask the seller" (v_74).

    Opens (or reopens) the caller's conversation with the listing's seller
    and answers ``{"kind": "dm" | "thread", "conversation_id": …}``: the
    normal 1:1 DM when the seller lives in this household or a household it
    paired with directly, else the private listing thread whose messages go
    to the seller's household only. 404 for a listing the caller can't see,
    403 ``SUBSCRIBER_READ_ONLY`` for a follower, 403 ``ACCOUNT_PROTECTED``
    for a protected account, 403 across a block, 409 ``OWN_LISTING`` for the
    seller, 409 ``LISTING_THREAD_CLOSED`` once the listing ended more than 14
    days ago, 409 ``SELLER_HOUSEHOLD_TOO_OLD`` for a seller's household
    below v_74.
    """

    async def post(self) -> web.Response:
        svc = self.svc(bazaar_thread_service_key)
        try:
            result = await svc.ask(self.match("id"), username=self.user.username)
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        return web.json_response(
            {"kind": result.kind, "conversation_id": result.conversation_id},
            status=201,
        )


class BazaarThreadCollectionView(BaseView):
    """``GET /api/bazaar/{id}/threads`` — the "Ask the seller" threads about
    a listing the caller sits in: every buyer's for the seller, the caller's
    own for a buyer. Each row: ``conversation_id``, the other person
    (``user_id``, ``display_name``), ``unread``, ``last_message_at`` and the
    thread state (``writable``, ``closes_at``). 404 for a listing the caller
    can't see."""

    async def get(self) -> web.Response:
        svc = self.svc(bazaar_thread_service_key)
        convos = self.svc(conversation_repo_key)
        dms = self.svc(dm_service_key)
        try:
            threads = await svc.list_threads(
                self.match("id"), username=self.user.username
            )
        except ListingNotFoundError:
            return error_response(404, "NOT_FOUND", "Listing not found.")
        protected = await dms.reader_protected(self.user.user_id)
        rows: list[dict] = []
        for conv, info in threads:
            seats = await convos.list_remote_members(conv.id)
            name = next(
                (s.display_name for s in seats if s.user_id == info.other_user_id),
                None,
            )
            rows.append(
                {
                    "conversation_id": conv.id,
                    "other_user_id": info.other_user_id,
                    "other_display_name": name,
                    "unread": await dms.unread_of_seat(
                        conv.id,
                        username=self.user.username,
                        user_id=self.user.user_id,
                        protected=protected,
                    ),
                    "last_message_at": (
                        conv.last_message_at.isoformat()
                        if conv.last_message_at
                        else None
                    ),
                    "writable": info.writable,
                    "closes_at": (
                        info.closes_at.isoformat() if info.closes_at else None
                    ),
                }
            )
        return web.json_response(rows)


class BazaarFaqCollectionView(BaseView):
    """``GET/POST /api/bazaar/{id}/faq`` — a listing's questions and
    answers (v_75).

    ``GET``: the live entries in display order, for anyone who can see the
    listing (404 otherwise). ``POST {question, answer}``: the seller adds
    one — 201 with the entry; 403 for anyone but the seller (or under the
    space's ``posts`` access level), 403 ``ACCOUNT_PROTECTED``, 422 for a
    listing that ended, 409 ``BAZAAR_FAQ_FULL`` past 10 entries, 422
    ``BAZAAR_FAQ_TEXT`` for an empty / too long / non-text question
    (≤ 200, one line) or answer (≤ 500), 429 ``BAZAAR_FAQ_RATE_LIMITED``.
    """

    async def get(self) -> web.Response:
        try:
            entries = await self.svc(bazaar_faq_service_key).list_entries(
                self.match("id"), self.user.user_id
            )
        except ListingNotFoundError:
            return _listing_not_found()
        return web.json_response([faq_entry_dict(e) for e in entries])

    async def post(self) -> web.Response:
        body = await self.body()
        try:
            entry = await self.svc(bazaar_faq_service_key).add(
                self.match("id"),
                actor_user_id=self.user.user_id,
                question=body.get("question"),
                answer=body.get("answer"),
            )
        except ListingNotFoundError:
            return _listing_not_found()
        return web.json_response(faq_entry_dict(entry), status=201)


class BazaarFaqEntryView(BaseView):
    """``PATCH/DELETE /api/bazaar/{id}/faq/{entry_id}`` — the seller rewords
    (``{question, answer}``) or removes one entry; the same refusals as
    ``POST``, and 404 for an entry the listing doesn't show."""

    async def patch(self) -> web.Response:
        body = await self.body()
        try:
            entry = await self.svc(bazaar_faq_service_key).edit(
                self.match("id"),
                self.match("entry_id"),
                actor_user_id=self.user.user_id,
                question=body.get("question"),
                answer=body.get("answer"),
            )
        except ListingNotFoundError:
            return _listing_not_found()
        return web.json_response(faq_entry_dict(entry))

    async def delete(self) -> web.Response:
        try:
            await self.svc(bazaar_faq_service_key).remove(
                self.match("id"),
                self.match("entry_id"),
                actor_user_id=self.user.user_id,
            )
        except ListingNotFoundError:
            return _listing_not_found()
        return web.Response(status=204)


def _listing_not_found() -> web.Response:
    """The bazaar routes' 404 for a listing the caller can't see — the same
    answer as an unknown id (``BaseView`` maps the error to 403)."""
    return error_response(404, "NOT_FOUND", "Listing not found.")
