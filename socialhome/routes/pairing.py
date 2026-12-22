"""Pairing + connections HTTP routes (§11, §23.71).

The pairing flow:

1. ``POST /api/pairing/initiate`` — generate a QR payload for the peer to scan.
2. ``POST /api/pairing/accept``   — scan-side: consume the QR payload and
   return a six-digit verification code the admins compare out of band.
3. ``POST /api/pairing/confirm``  — admins match codes -> instance becomes
   ``CONFIRMED``.

Paired-instance management:

* ``GET /api/pairing/connections`` — list the paired households (any
  status); a space seat (§D2b) is never listed.
* ``DELETE /api/pairing/connections/{instance_id}`` — unpair (a still
  pending pairing is cancelled instead).
* ``DELETE /api/pairing/pending/{instance_id}`` — cancel a pairing that was
  never confirmed; never touches a confirmed one (409).

``GET /api/connections`` is a read-only alias for the list endpoint that the
Connections page and the dashboard's NetworkMap consume.
"""

from __future__ import annotations

import logging
from typing import Literal

from wirehawk import web

from ..app_keys import (
    auto_pair_coordinator_key,
    auto_pair_inbox_key,
    child_protection_service_key,
    dm_routing_service_key,
    federation_repo_key,
    federation_service_key,
    federation_transport_key,
    outbox_repo_key,
    pairing_cancel_service_key,
    pairing_relay_queue_key,
    peer_gfs_relay_service_key,
    peer_home_sharing_service_key,
    peer_unpair_service_key,
    peer_user_visibility_repo_key,
    platform_adapter_key,
    preferences_service_key,
    profile_federation_outbound_key,
    user_repo_key,
)
from ..domain.federation import (
    PAIRING_REACH_GFS,
    FederationEventType,
    InstanceSource,
    PairingAlreadyConfirmedError,
    PairingStatus,
    RemoteInstance,
    gfs_relay_available,
    is_paired,
    is_relay_only,
    is_space_seat,
    pending_kind,
)
from ..federation.pairing_gfs_reach import parse_reach
from ..security import error_response
from ..services.peer_home_sharing_service import UnknownInstanceError
from .base import BaseView

log = logging.getLogger(__name__)


def _instance_dict(
    inst,
    *,
    transport_state: Literal["rtc", "https"] | None = None,
    queued_envelopes: int,
    dropped_envelopes: int,
    last_relay_accepted_at: str | None,
    gfs_routes: int,
    shares_space: bool = False,
) -> dict:
    """Public-shape view of a :class:`RemoteInstance`.

    Omits the KEK-encrypted session keys (``key_self_to_remote`` /
    ``key_remote_to_self``) and the ``routing_secret`` — those are stored
    fields, never exposed over HTTP (§27.9 SENSITIVE_FIELDS).

    ``transport_state`` is the current federation transport for this
    peer: ``"rtc"`` (WebRTC DataChannel open), ``"https"`` (HTTPS
    inbox fallback), or ``None`` (unreachable / pending — caller
    short-circuits when reachability is False or status is not
    confirmed).

    ``queued_envelopes`` is the peer's pending federation-outbox backlog
    (``AbstractOutboxRepo.count_pending_for``) — envelopes still waiting
    to go out. ``dropped_envelopes`` is the count permanently given up on
    (``count_failed_for``): a PERMANENT rejection or an exhausted retry
    budget, never retried. The two are reported separately because
    conflating them renders data loss as a reassuring "queued for
    delivery".

    Both are required keyword arguments and, like ``transport_state``, are
    computed by the caller — this helper stays I/O-free. No default: a
    placeholder ``0`` on the single-instance responses (confirm, PATCH)
    would describe a healthy-looking peer that in fact has a backlog, and
    nothing in the shape would signal the number was made up. One extra
    indexed ``COUNT(*)`` on a mutation path is cheaper than that trap.

    ``last_relay_accepted_at`` is when the connection-server relay last
    ACCEPTED an envelope for this peer
    (:meth:`FederationService.last_relay_accepted_at`, in-memory, local
    only). Acceptance is not delivery, so it never feeds
    ``last_reachable_at``; ``relay_only`` is derived from the two via
    :func:`~socialhome.domain.federation.is_relay_only`.

    ``gfs_routes`` is the number of confirmed relay routes to this peer
    (``peer_gfs_routes`` rows — GFSes both households were proven to use).
    Required for the same reason as the envelope counts. Together with
    ``gfs_relay`` (our own opt-in), ``peer_keywrap_known`` and
    ``gfs_relay_available`` it lets the SPA say "on — reachable through N
    GFS", "on — waiting for the other household" or "not available".
    """
    status = (
        inst.status.value if isinstance(inst.status, PairingStatus) else inst.status
    )
    reachable = inst.is_reachable() if hasattr(inst, "is_reachable") else True
    local_alias = getattr(inst, "local_alias", None)
    effective = (
        inst.effective_display_name
        if hasattr(inst, "effective_display_name")
        else ((local_alias or "").strip() or inst.display_name)
    )
    return {
        "instance_id": inst.id,
        # ``display_name`` carries the *effective* name — alias if the
        # admin set one, else the peer's federated display_name. Most
        # SPA call sites only need the rendered string; they get the
        # post-alias value for free without checking ``local_alias``.
        "display_name": effective,
        # The raw federated display_name is preserved so the Manage
        # modal can show "Peer advertises: <federated_name>" alongside
        # the editable alias input.
        "federated_display_name": inst.display_name,
        "local_alias": local_alias,
        # Per-peer home-location sharing toggle (§share_home).  Default True.
        # Listed next to local_alias because both are per-pair local toggles.
        "share_home": getattr(inst, "share_home", True),
        # GFS fallback (v_54 switch). ``gfs_relay`` is OUR opt-in for this
        # peer; ``gfs_routes`` the GFSes both sides were proven to share;
        # ``peer_keywrap_known`` whether we can seal to the peer at all
        # (it sends its key when ITS admin turns the switch on);
        # ``gfs_relay_available`` whether the switch can ever work with
        # this peer (confirmed, directly paired, new enough). Never names
        # a GFS — the routes are counted, not listed.
        "gfs_relay": bool(getattr(inst, "gfs_relay", False)),
        "gfs_routes": gfs_routes,
        "peer_keywrap_known": bool(getattr(inst, "remote_keywrap_pk", None)),
        "gfs_relay_available": gfs_relay_available(inst),
        "status": status,
        # Which handshake a pending row is (``code`` / ``request`` /
        # ``approval``), ``None`` once confirmed — the SPA words the
        # cancel for it.
        "pending_kind": pending_kind(inst),
        # A pending pairing with a household we already share a space
        # with: the space keeps working while it waits (and when it is
        # cancelled) — the SPA says so on the pending card.
        "shares_space": shares_space,
        "reachable": reachable,
        "transport": transport_state,
        # Undelivered envelopes still queued for this peer. A peer that
        # has been offline for months piles these up; the count is what
        # distinguishes "dropped a minute ago" from "gone since spring".
        "queued_envelopes": queued_envelopes,
        # Envelopes permanently given up on (terminal ``failed``). These
        # will NOT be retried — surfacing them beside the queue is the
        # difference between "still going out" and "silently lost".
        "dropped_envelopes": dropped_envelopes,
        "paired_at": getattr(inst, "paired_at", None),
        # Reachability *timestamps*, not just the ``reachable`` boolean.
        # "Not connected" is the single most common federation support
        # question, and the boolean alone can't distinguish "dropped a
        # minute ago" from "hasn't worked for three weeks" — which is the
        # difference between waiting and re-pairing. Both are plain UTC
        # timestamps already on the row; the SPA renders them locally.
        "last_reachable_at": getattr(inst, "last_reachable_at", None),
        "unreachable_since": getattr(inst, "unreachable_since", None),
        # "Accepted by the connection server" vs "delivered": a peer whose
        # recent traffic has only been handed to the relay is relay-only.
        "last_relay_accepted_at": last_relay_accepted_at,
        "relay_only": is_relay_only(
            last_relay_accepted_at,
            getattr(inst, "last_reachable_at", None),
        ),
        "source": (inst.source.value if hasattr(inst.source, "value") else inst.source),
        # Monotonic protocol version the peer last advertised via
        # INSTANCE_CAPABILITIES_UPDATED. Useful for an admin "is this
        # peer behind?" panel and for the federation-demo harness to
        # assert that the announcement round-tripped after pairing.
        "proto_version": getattr(inst, "proto_version", 1),
        # Household coordinates are 4dp-truncated at the schema level
        # (§25). Safe to expose: they're per-household, not per-user, and
        # already shipped to/from peers via the pairing exchange.
        "home_lat": getattr(inst, "home_lat", None),
        "home_lon": getattr(inst, "home_lon", None),
    }


async def _gfs_route_count(view: BaseView, instance_id: str) -> int:
    """Confirmed GFS relay routes to *instance_id* (a count, never a list:
    which GFS they go through is nobody's business but ours)."""
    return len(await view.svc(federation_repo_key).list_gfs_routes(instance_id))


async def _share_home_choice(view: BaseView, body: dict) -> bool | None:
    """The admin's home-sharing choice for the household being paired:
    the body's boolean ``share_home``, else the household's
    ``share_home_default``. ``None`` for a non-boolean value."""
    if "share_home" in body:
        value = body["share_home"]
        return value if isinstance(value, bool) else None
    prefs = await view.svc(preferences_service_key).get_household()
    return prefs.share_home_default


def _share_home_invalid() -> web.Response:
    return error_response(422, "UNPROCESSABLE", "share_home must be a boolean.")


class PairingInitiateView(BaseView):
    """``POST /api/pairing/initiate`` — generate QR pairing payload.

    The inbox URL is sourced from the platform adapter, not from the
    request body. In standalone mode this comes from
    ``[standalone].external_url``; in HA mode it's the value the HA
    integration has pushed into ``instance_config`` (Nabu Casa Remote
    UI or admin-set ``external_url``).

    Optional body ``{reach?: "url" | "url_gfs" | "gfs", gfs_id?: str,
    share_home?: bool}`` picks how the scanner reaches us (an empty or
    unparseable body is the classic ``url`` code) and whether the code
    carries our home location — absent ``share_home`` is the household's
    ``share_home_default``, a non-boolean one 422:

    * ``url`` / ``url_gfs`` need a federation base — 422
      ``NOT_CONFIGURED`` without one, as before;
    * ``url_gfs`` / ``gfs`` need an active connection to a GFS that
      relays envelopes (``gfs_id`` when it is one, else the first) — 422
      ``GFS_NOT_CONNECTED`` without one;
    * anything else — 422 ``INVALID_REACH``.

    Admin-only, like every step of the handshake: pairing is a trust
    decision for the whole household.
    """

    async def post(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        body = await self._lenient_body()
        share_home = await _share_home_choice(self, body)
        if share_home is None:
            return _share_home_invalid()
        reach = parse_reach(body.get("reach"))
        raw_gfs_id = body.get("gfs_id")
        gfs_id = raw_gfs_id if isinstance(raw_gfs_id, str) and raw_gfs_id else None
        adapter = self.svc(platform_adapter_key)
        base = (
            None if reach == PAIRING_REACH_GFS else await adapter.get_federation_base()
        )
        if reach != PAIRING_REACH_GFS and not base:
            return error_response(
                422,
                "NOT_CONFIGURED",
                (
                    "Set external URL in Home Assistant (Settings ▸ System ▸ "
                    "Network / Nabu Casa) or config.toml [standalone].external_url "
                    "before pairing."
                ),
            )
        qr = await self.svc(federation_service_key).initiate_pairing(
            base,
            reach=reach,
            gfs_id=gfs_id,
            share_home=share_home,
        )
        return web.json_response(qr, status=201)

    async def _lenient_body(self) -> dict:
        """The optional reach selection. Absent, unparseable or not an
        object means "the classic code" — the endpoint took no body before
        reach existed, and old clients still send garbage or nothing."""
        if not self.request.body_exists:
            return {}
        try:
            parsed = await self.request.json()
        except Exception:  # noqa: BLE001 — an old client's junk body
            return {}
        return parsed if isinstance(parsed, dict) else {}


class PairingAcceptView(BaseView):
    """``POST /api/pairing/accept`` — consume a scanned QR payload.

    The scan side of the handshake, run by a signed-in admin of THIS
    household from the SPA. It is not a peer-to-peer endpoint: the peer's
    reply (``PAIRING_PEER_ACCEPT`` / ``_CONFIRM``) arrives through the
    envelope-signed federation inbox. It therefore goes through the normal
    auth middleware (bearer token, or ingress headers under haos) and is
    admin-only — it creates pairing state and makes this household POST a
    signed body to the scanned inbox URL.

    The body is the scanned code plus the scanning admin's
    ``share_home?: bool`` — whether our peer-accept carries our home
    location (absent = the household's ``share_home_default``; a
    non-boolean 422 before anything is stored or sent). The SPA always
    sets it, after the code's own fields, so a ``share_home`` key planted
    in a code can never decide it.
    """

    async def post(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        body = dict(await self.body())
        share_home = await _share_home_choice(self, body)
        if share_home is None:
            return _share_home_invalid()
        body.pop("share_home", None)
        adapter = self.svc(platform_adapter_key)
        own_base = await adapter.get_federation_base()
        result = await self.svc(federation_service_key).accept_pairing(
            body,
            own_inbox_base_url=own_base,
            share_home=share_home,
        )
        return web.json_response(result)


class PairingConfirmView(BaseView):
    """``POST /api/pairing/confirm`` — finalise pairing with verification code.

    Admin-only, like the rest of the handshake.
    """

    async def post(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        body = await self.body()
        token = str(body.get("token") or "")
        code = str(body.get("verification_code") or "")
        if not token or not code:
            return error_response(
                422,
                "UNPROCESSABLE",
                "token and verification_code are required.",
            )
        fed = self.svc(federation_service_key)
        instance = await fed.confirm_pairing(token, code)
        outbox = self.svc(outbox_repo_key)
        return web.json_response(
            _instance_dict(
                instance,
                queued_envelopes=await outbox.count_pending_for(instance.id),
                dropped_envelopes=await outbox.count_failed_for(instance.id),
                last_relay_accepted_at=fed.last_relay_accepted_at(instance.id),
                gfs_routes=await _gfs_route_count(self, instance.id),
            )
        )


class PairingIntroduceView(BaseView):
    """``POST /api/pairing/introduce`` (§11.9 friend-of-friend).

    Body: ``{"target_instance_id": str, "via_instance_id": str,
             "message"?: str}``. Sends a ``PAIRING_INTRO_RELAY``
    event to the intermediary (``via_instance_id``), which notifies
    its admin and — if accepted — forwards the intro to the target.

    Admin-only: asking to be introduced is a trust decision for the
    whole household.
    """

    async def post(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        body = await self.body()
        target = str(body.get("target_instance_id") or "")
        via = str(body.get("via_instance_id") or "")
        if not target or not via:
            return error_response(
                422,
                "UNPROCESSABLE",
                "target_instance_id and via_instance_id are required.",
            )
        if target == via:
            return error_response(
                422,
                "UNPROCESSABLE",
                "target_instance_id and via_instance_id must differ.",
            )
        fed_repo = self.svc(federation_repo_key)
        if await fed_repo.get_instance(via) is None:
            return error_response(
                404,
                "NOT_FOUND",
                f"Relay peer {via!r} not found.",
            )
        message = str(body.get("message") or "")[:500]
        result = await self.svc(federation_service_key).send_event(
            to_instance_id=via,
            event_type=FederationEventType.PAIRING_INTRO_RELAY,
            payload={
                "target_instance_id": target,
                "message": message,
            },
        )
        if not result.ok:
            return error_response(
                502,
                "UPSTREAM_UNREACHABLE",
                "Could not reach the relay instance — retry later.",
            )
        return web.Response(status=204)


class PairingConnectionCollectionView(BaseView):
    """``GET /api/pairing/connections`` — list the households we're paired
    with: confirmed pairings, pairings still pending, and trust-relay pairs.

    Also mounted on ``GET /api/connections`` for the Connections page and
    the dashboard's network map. Readable by every signed-in member (the
    dashboard map shows the paired households read-only); every mutation
    is admin-only.

    A space seat (:func:`~socialhome.domain.federation.is_space_seat`: a
    household met through an invite link or a GFS join, §D2b) is never
    listed. It is no relationship of ours — we reach its people only
    through the space we share, whose member list is where that household
    shows. The row stays stored: the space's relay delivery runs on it.
    """

    async def get(self) -> web.Response:
        self.require_user()
        fed = self.svc(federation_service_key)
        # A pending pairing with a household we share a space with has no
        # row of its own (the row is the space seat, which keeps working):
        # it is listed in the seat's place, as the pending pairing it is.
        listed = await self.svc(federation_repo_key).list_instances()
        staged = {half.id: half for half in fed.pending_pairings.list_staged()}
        shares_space = staged.keys() & {inst.id for inst in listed}
        instances = [staged.pop(inst.id, inst) for inst in listed]
        # (A half whose seat ended meanwhile still waits: listed too.)
        instances.extend(staged.values())
        # A seat with no pending pairing in its place is not a connection.
        instances = [inst for inst in instances if not is_space_seat(inst)]
        transport = self.request.app.state.get(federation_transport_key)
        outbox = self.svc(outbox_repo_key)
        rows = []
        for inst in instances:
            ts: Literal["rtc", "https"] | None = None
            if inst.status is PairingStatus.CONFIRMED and inst.is_reachable():
                if transport is not None and transport.is_ready(inst.id):
                    ts = "rtc"
                else:
                    ts = "https"
            queued = await outbox.count_pending_for(inst.id)
            dropped = await outbox.count_failed_for(inst.id)
            rows.append(
                _instance_dict(
                    inst,
                    transport_state=ts,
                    queued_envelopes=queued,
                    dropped_envelopes=dropped,
                    last_relay_accepted_at=fed.last_relay_accepted_at(inst.id),
                    gfs_routes=await _gfs_route_count(self, inst.id),
                    shares_space=inst.id in shares_space,
                )
            )
        return web.json_response(rows)


class AutoPairViaView(BaseView):
    """``POST /api/pairing/auto-pair-via`` — transitive auto-pair via
    a trusted paired peer (§11 "simple pairing").

    Body: ``{via_instance_id, target_instance_id, target_display_name?}``.
    The routing through the vouching peer happens without admin
    approval on either side of the relay; the target household's
    admin still reviews + approves the incoming request (one click,
    no QR scan) before the pair is established.

    Admin-only, like every other step that changes which households this
    one trusts.
    """

    async def post(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        body = await self.body()
        via = str(body.get("via_instance_id") or "")
        target = str(body.get("target_instance_id") or "")
        display_name = str(body.get("target_display_name") or "")
        if not via or not target:
            return error_response(
                422,
                "UNPROCESSABLE",
                "via_instance_id and target_instance_id are required.",
            )
        adapter = self.svc(platform_adapter_key)
        own_base = await adapter.get_federation_base()
        if not own_base:
            return error_response(
                422,
                "NOT_CONFIGURED",
                (
                    "Set external URL in Home Assistant (Settings ▸ System ▸ "
                    "Network / Nabu Casa) or config.toml [standalone].external_url "
                    "before auto-pairing."
                ),
            )
        coord = self.svc(auto_pair_coordinator_key)
        try:
            result = await coord.request_via(
                via_instance_id=via,
                target_instance_id=target,
                target_display_name=display_name,
                own_inbox_base_url=own_base,
            )
        except ValueError as exc:
            return error_response(422, "UNPROCESSABLE", str(exc))
        return web.json_response(result, status=202)


class AutoPairInboxCollectionView(BaseView):
    """``GET /api/pairing/auto-pair-requests`` — admin inbox of
    incoming transitive auto-pair requests awaiting approval.
    """

    async def get(self) -> web.Response:
        ctx = self.user
        if not ctx.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        inbox = self.svc(auto_pair_inbox_key)
        return web.json_response(
            [
                {
                    "request_id": r.request_id,
                    "from_a_id": r.from_a_id,
                    "from_a_display": r.from_a_display,
                    "via_b_id": r.via_b_id,
                    "via_b_display": r.via_b_display,
                    "ts": r.ts,
                    "received_at": r.received_at,
                }
                for r in inbox.list_pending()
            ]
        )


class AutoPairInboxApproveView(BaseView):
    """``POST /api/pairing/auto-pair-requests/{request_id}/approve``."""

    async def post(self) -> web.Response:
        ctx = self.user
        if not ctx.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        request_id = self.match("request_id")
        adapter = self.svc(platform_adapter_key)
        own_base = await adapter.get_federation_base()
        if not own_base:
            return error_response(
                422,
                "NOT_CONFIGURED",
                (
                    "Set external URL in Home Assistant (Settings ▸ System ▸ "
                    "Network / Nabu Casa) or config.toml [standalone].external_url "
                    "before approving auto-pair requests."
                ),
            )
        coord = self.svc(auto_pair_coordinator_key)
        try:
            inst = await coord.finalize_pending(
                request_id,
                own_inbox_base_url=own_base,
                actor_user_id=ctx.user_id,
            )
        except KeyError:
            return error_response(
                404,
                "NOT_FOUND",
                "Request not found (already handled?).",
            )
        return web.json_response(
            {
                "ok": True,
                "instance_id": inst.id,
                "display_name": inst.display_name,
            }
        )


class AutoPairInboxDeclineView(BaseView):
    """``POST /api/pairing/auto-pair-requests/{request_id}/decline``."""

    async def post(self) -> web.Response:
        ctx = self.user
        if not ctx.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        request_id = self.match("request_id")
        coord = self.svc(auto_pair_coordinator_key)
        body = await self.body()
        try:
            await coord.decline_pending(
                request_id,
                reason=str(body.get("reason") or ""),
                actor_user_id=ctx.user_id,
            )
        except KeyError:
            return error_response(
                404,
                "NOT_FOUND",
                "Request not found (already handled?).",
            )
        return web.json_response({"ok": True})


class PairingConnectionDetailView(BaseView):
    """``PATCH /api/pairing/connections/{instance_id}`` — update per-peer toggles.
    ``DELETE /api/pairing/connections/{instance_id}`` — unpair.

    PATCH accepts one or both of:
    - ``{"share_home": bool}`` — enable / disable home-location sharing with
      this peer.  Handled by :class:`PeerHomeSharingService`.
    - ``{"gfs_relay": bool}`` — turn the GFS fallback on / off for this
      peer (v_54). Confirmed, directly paired households only (409
      ``GFS_RELAY_NOT_ALLOWED`` otherwise). Handled by
      :class:`~socialhome.services.peer_gfs_relay_service.PeerGfsRelayService`.

    Both fields are optional and may be combined in a single request.
    Both methods are admin-only.
    """

    async def patch(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        instance_id = self.match("instance_id")
        body = await self.body()

        # Validate every field before applying any, so a combined body never
        # leaves one change applied and answers an error for the other.
        for field in ("share_home", "gfs_relay"):
            if field in body and not isinstance(body[field], bool):
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    f"{field} must be a boolean.",
                )

        if "gfs_relay" in body:
            # First: it is the one that can still refuse (unknown peer →
            # 404, not a direct pair → 409 — coded errors mapped by
            # ``BaseView``) — before home sharing has changed anything.
            await self.svc(peer_gfs_relay_service_key).set_gfs_relay(
                instance_id,
                enabled=body["gfs_relay"],
                set_by=user.user_id,
            )

        if "share_home" in body:
            try:
                await self.svc(peer_home_sharing_service_key).set_share_home(
                    instance_id,
                    value=body["share_home"],
                    set_by=user.user_id,
                )
            except UnknownInstanceError:
                return error_response(404, "NOT_FOUND", "Peer not found.")

        # Re-read so the response reflects the persisted state.
        inst = await self.svc(federation_repo_key).get_instance(instance_id)
        if inst is None:
            return error_response(404, "NOT_FOUND", "Peer not found.")
        outbox = self.svc(outbox_repo_key)
        return web.json_response(
            _instance_dict(
                inst,
                queued_envelopes=await outbox.count_pending_for(instance_id),
                dropped_envelopes=await outbox.count_failed_for(instance_id),
                last_relay_accepted_at=self.svc(
                    federation_service_key
                ).last_relay_accepted_at(instance_id),
                gfs_routes=await _gfs_route_count(self, instance_id),
            )
        )

    async def delete(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        instance_id = self.match("instance_id")
        inst = await self.svc(federation_repo_key).get_instance(instance_id)
        fed = self.svc(federation_service_key)
        if fed.pending_pairings.staged(instance_id) is not None or (
            inst is not None and inst.status is not PairingStatus.CONFIRMED
        ):
            # A handshake still in flight is cancelled, not unpaired: no
            # UNPAIR tombstone retrying for weeks to a peer that never
            # confirmed. Should it have been confirmed a moment ago, the
            # caller asked for it gone either way — unpair it below. (A
            # pending pairing kept beside a space seat: the card the admin
            # clicked is the pending one — the seat is never what goes.)
            try:
                notified = await self.svc(pairing_cancel_service_key).cancel_pending(
                    instance_id
                )
            except PairingAlreadyConfirmedError:
                pass
            else:
                return web.json_response({"ok": True, "peer_notified": notified})
        if is_space_seat(inst):
            # A household we only share a space with is no pairing to end
            # (a stale pending card whose handshake expired lands here):
            # the seat goes when the shared space does, never by an UNPAIR.
            return error_response(404, "NOT_FOUND", "Instance not found.")
        notified_or_none = await self.svc(peer_unpair_service_key).unpair(instance_id)
        if notified_or_none is None:
            return error_response(404, "NOT_FOUND", "Instance not found.")
        return web.json_response({"ok": True, "peer_notified": notified_or_none})


class PairingPendingDetailView(BaseView):
    """``DELETE /api/pairing/pending/{instance_id}`` — cancel a pairing that
    was never confirmed (the "Cancel" on a pending connection card).

    200 ``{ok, peer_notified}`` when cancelled (``peer_notified: false`` —
    the other household could not be told, or there was no channel to tell
    it on), 404 when there is no pending pairing with that household
    (including a second cancel), 409 ``PAIRING_CONFIRMED`` when it is
    confirmed — including one that was confirmed a moment before the click
    landed; then nothing was removed or sent. A separate resource rather
    than a status switch on ``DELETE /api/pairing/connections/{id}``: the
    admin's intent was "stop this handshake", and a stale card must never
    turn that into tearing down a pairing that just went live. Admin-only.
    See :class:`~socialhome.services.pairing_cancel_service.PairingCancelService`.
    """

    async def delete(self) -> web.Response:
        if not self.user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        notified = await self.svc(pairing_cancel_service_key).cancel_pending(
            self.match("instance_id")
        )
        return web.json_response({"ok": True, "peer_notified": notified})


def _relay_request_dict(req) -> dict:
    return {
        "id": req.id,
        "from_instance": req.from_instance,
        "target_instance_id": req.target_instance_id,
        "message": req.message,
        "received_at": req.received_at.isoformat(),
    }


class PairingRelayRequestCollectionView(BaseView):
    """``GET /api/pairing/relay-requests`` — list pending intro relays (§11.9).

    Admin-only. A paired peer asks us to introduce them to a third
    instance; the request sits here until the admin acts on it.
    """

    async def get(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        queue = self.svc(pairing_relay_queue_key)
        return web.json_response(
            [_relay_request_dict(r) for r in await queue.list_pending()],
        )


class PairingRelayApproveView(BaseView):
    """``POST /api/pairing/relay-requests/{id}/approve`` — forward the intro."""

    async def post(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        request_id = self.match("id")
        queue = self.svc(pairing_relay_queue_key)
        pending = await queue.approve(request_id)
        if pending is None:
            return error_response(404, "NOT_FOUND", "Relay request not found.")
        return web.json_response(_relay_request_dict(pending))


class PairingRelayDeclineView(BaseView):
    """``POST /api/pairing/relay-requests/{id}/decline`` — drop the request."""

    async def post(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        request_id = self.match("id")
        queue = self.svc(pairing_relay_queue_key)
        dropped = await queue.decline(request_id)
        if dropped is None:
            return error_response(404, "NOT_FOUND", "Relay request not found.")
        return web.Response(status=204)


class PairingConnectionVisibleUsersView(BaseView):
    """``GET / PATCH /api/pairing/connections/{instance_id}/visible-users``.

    Per-pair allow / deny list of which local users surface to a paired
    peer. With no row an adult is visible and a protected account hidden
    (owner 2026-12-02): an adult is visible until an admin hides them, a
    protected account hidden until an admin allows it. Admin-only.

    On PATCH the handler also fans the appropriate envelope to the peer
    so their ``remote_users`` mirror tracks the change immediately —
    ``USER_REMOVED`` on every hide (idempotent, so a re-sent hide retries
    it), ``USER_UPDATED`` when a hidden one becomes visible.
    """

    async def get(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        instance_id = self.match("instance_id")
        fed_repo = self.svc(federation_repo_key)
        inst = await fed_repo.get_instance(instance_id)
        if not is_paired(inst):
            # A space seat isn't a pair: no switch is set there, so none
            # survives an upgrade to a pair and pre-answers its "a new pair
            # starts hidden" default for a protected account.
            return error_response(404, "NOT_FOUND", "Paired household not found.")

        users_repo = self.svc(user_repo_key)
        vis_repo = self.svc(peer_user_visibility_repo_key)
        hidden = await vis_repo.hidden_user_ids_for_peer(instance_id)
        local_users = await users_repo.list_active()
        return web.json_response(
            {
                "users": [
                    {
                        "user_id": u.user_id,
                        "username": u.username,
                        "display_name": u.display_name,
                        "is_admin": bool(getattr(u, "is_admin", False)),
                        "visible": u.user_id not in hidden,
                    }
                    for u in local_users
                ]
            }
        )

    async def patch(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        instance_id = self.match("instance_id")
        fed_repo = self.svc(federation_repo_key)
        inst = await fed_repo.get_instance(instance_id)
        if not is_paired(inst):
            # A space seat isn't a pair: no switch is set there, so none
            # survives an upgrade to a pair and pre-answers its "a new pair
            # starts hidden" default for a protected account.
            return error_response(404, "NOT_FOUND", "Paired household not found.")

        body = await self.body()
        updates = body.get("updates")
        if not isinstance(updates, list) or not updates:
            return error_response(
                422,
                "UNPROCESSABLE",
                "updates must be a non-empty list of {user_id, visible} entries.",
            )

        users_repo = self.svc(user_repo_key)
        local_users = await users_repo.list_active()
        local_by_id = {u.user_id: u for u in local_users}

        normalized: list[tuple[str, bool]] = []
        for entry in updates:
            if not isinstance(entry, dict):
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    "Each update must be a {user_id, visible} object.",
                )
            uid = entry.get("user_id")
            vis = entry.get("visible")
            if not isinstance(uid, str) or not isinstance(vis, bool):
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    "Each update needs string user_id + boolean visible.",
                )
            if uid not in local_by_id:
                return error_response(
                    422,
                    "UNPROCESSABLE",
                    f"Unknown local user_id: {uid!r}.",
                )
            normalized.append((uid, vis))

        vis_repo = self.svc(peer_user_visibility_repo_key)
        prev_hidden = await vis_repo.hidden_user_ids_for_peer(instance_id)
        federation = self.svc(federation_service_key)
        # Every account this request leaves hidden — fresh or not: telling
        # the household (``USER_REMOVED``) and the step-out are both
        # idempotent, so re-sending a hide retries one that failed, and a
        # protected account hidden by default can be hidden explicitly too.
        hidden_now: set[str] = set()

        for uid, vis in normalized:
            await vis_repo.set_visibility(
                instance_id=instance_id,
                user_id=uid,
                visible=vis,
                set_by=user.user_id,
            )
            if not vis:
                hidden_now.add(uid)
                continue
            hidden_now.discard(uid)
            if uid in prev_hidden:
                # Re-publish the user's profile so the peer's mirror
                # repopulates the row that ``USER_REMOVED`` previously
                # dropped. Use the current users_repo state — display
                # name / bio may have changed while the user was hidden.
                u = local_by_id[uid]
                try:
                    # The one USER_UPDATED builder: identity binding plus the
                    # §CP.F2 rule (a protected account's name only, to a
                    # household where someone its guardian blocked lives).
                    # Bytes ride along — the peer may have dropped its copy.
                    await self.svc(profile_federation_outbound_key).send_profile(
                        instance_id, u, with_picture=True
                    )
                except Exception:  # pragma: no cover — defensive
                    log.exception(
                        "visible-users: USER_UPDATED republish to %s failed",
                        instance_id,
                    )

        for uid in sorted(hidden_now):
            try:
                await federation.send_event(
                    to_instance_id=instance_id,
                    event_type=FederationEventType.USER_REMOVED,
                    payload={"user_id": uid},
                )
            except Exception:  # pragma: no cover — defensive
                log.exception("visible-users: USER_REMOVED to %s failed", instance_id)

        # §CP.F3: a protected account hidden from this household may no
        # longer message it — it steps out of every group (and call, game
        # table) seating it. A step-out that failed answers 422 after the
        # hide is written; sending the hide again retries it.
        await self.svc(child_protection_service_key).households_refused(hidden_now)

        # Re-read to return the post-update state — uniform shape with GET.
        hidden = await vis_repo.hidden_user_ids_for_peer(instance_id)
        return web.json_response(
            {
                "users": [
                    {
                        "user_id": u.user_id,
                        "username": u.username,
                        "display_name": u.display_name,
                        "is_admin": bool(getattr(u, "is_admin", False)),
                        "visible": u.user_id not in hidden,
                    }
                    for u in local_users
                ]
            }
        )


_ALIAS_MAX_LEN = 80


class PairingConnectionAliasView(BaseView):
    """``PATCH /api/pairing/connections/{instance_id}/alias`` — set or
    clear the local alias for a paired peer.

    The peer's ``display_name`` comes from the federation handshake;
    when it's empty / cryptic (e.g. the truncated instance_id) the
    admin is stuck. This local alias overrides the rendered name in
    every view that surfaces the connection — Friends dashboard,
    Connections list, DM picker — without renaming the peer remotely
    or federating the choice. Pure local UX state.

    Body: ``{"alias": "Brother's house"}`` to set,
    ``{"alias": null}`` (or empty / whitespace-only string) to clear.
    Admin-only.
    """

    async def patch(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        instance_id = self.match("instance_id")
        fed_repo = self.svc(federation_repo_key)
        inst = await fed_repo.get_instance(instance_id)
        if inst is None:
            return error_response(404, "NOT_FOUND", "Peer not found.")

        body = await self.body()
        raw = body.get("alias")
        if raw is None:
            alias: str | None = None
        elif isinstance(raw, str):
            cleaned = raw.strip()
            alias = cleaned if cleaned else None
        else:
            return error_response(
                422,
                "UNPROCESSABLE",
                "alias must be a string or null.",
            )
        if alias is not None and len(alias) > _ALIAS_MAX_LEN:
            return error_response(
                422,
                "UNPROCESSABLE",
                f"alias must be {_ALIAS_MAX_LEN} characters or fewer.",
            )

        await fed_repo.update_alias(instance_id, alias)
        # Re-read so the response reflects the persisted state.
        updated = await fed_repo.get_instance(instance_id)
        assert updated is not None  # we just upserted it
        return web.json_response(
            {
                "instance_id": updated.id,
                "display_name": updated.display_name,
                "local_alias": updated.local_alias,
                "effective_display_name": updated.effective_display_name,
            }
        )


class PairingConnectionTransportDetailView(BaseView):
    """``GET /api/pairing/connections/{instance_id}/transport-detail``.

    Admin-only side panel data for the SPA's Manage detail view.
    Returns ``{"last_relay": {"via": <iid>, "ts": <iso>} | null,
    "inbox_url": <str> | null}``. ``last_relay`` is the most recent DM
    that relayed via a third household within the last 24 hours (the
    "Last DM took the relay path" hint). ``inbox_url`` is the address
    this household delivers to — see :func:`_admin_visible_inbox_url`.
    """

    async def get(self) -> web.Response:
        user = self.user
        if not user.is_admin:
            return error_response(403, "FORBIDDEN", "Admin only.")
        instance_id = self.match("instance_id")
        svc = self.svc(dm_routing_service_key)
        entry = await svc.last_relay_for(instance_id)
        inst = await self.svc(federation_repo_key).get_instance(instance_id)
        fed = self.svc(federation_service_key)
        return web.json_response(
            {
                "last_relay": (
                    {"via": entry.via, "ts": entry.ts} if entry is not None else None
                ),
                "inbox_url": _admin_visible_inbox_url(
                    inst,
                    last_relay_accepted_at=fed.last_relay_accepted_at(instance_id),
                ),
            },
        )


def _admin_visible_inbox_url(
    inst: RemoteInstance | None,
    *,
    last_relay_accepted_at: str | None,
) -> str | None:
    """The peer inbox URL an admin may see on the Manage panel, else None.

    Only for a *confirmed, directly paired* (``manual``) household the
    admin exchanged addresses with at the QR handshake — useful when
    diagnosing "not connected". Never for a ``space_session`` household
    (met through an invite link: the connection server shields each
    household's address from the other) nor for a peer currently reached
    only through the relay. Kept off the member-readable connections
    listing on purpose.
    """
    if inst is None or inst.status is not PairingStatus.CONFIRMED:
        return None
    if inst.source is not InstanceSource.MANUAL:
        return None
    if is_relay_only(last_relay_accepted_at, inst.last_reachable_at):
        return None
    return inst.remote_inbox_url or None
