"""Federation protocol version — sender-side gating for new fields.

Every peer carries a single integer ``proto_version`` on its
``remote_instances`` row. It is monotonically bumped each release
that adds a federation surface (a new event type, a new payload
field whose default-if-missing would be wrong, a new wire shape).
Senders gate optional fields with
``federation_service.peer_supports(instance_id, min_version=N)``
before including them, so a v1 receiver never sees a v2 field.

Adding a new federation surface:

1. Bump :data:`OURS` to the next integer.
2. Add a named constant on :class:`FederationCapability` so callers can
   reference the new version by intent (``MIN_FOR_OCCURRENCE_OVERRIDE``)
   instead of a magic number.
3. Wherever the new surface produces an outbound, gate it on
   ``peer_supports(..., min_version=FederationCapability.X)`` and pick
   a degraded fallback for older peers (or skip the send entirely if no
   safe fallback exists).
4. Update :file:`docs/protocol/capabilities.md` with what v_N adds and
   what an older peer should fall back to.

Adding a *flag set* on top of this (per-peer feature opt-in / opt-out)
is deliberately deferred — it only earns its complexity once we have
selective deployments, forks, or asymmetric send/receive support, none
of which exist in v1. A monotonic version covers every case we have
today; flags can layer on later as a backward-compatible
``ALTER TABLE remote_instances ADD COLUMN features TEXT`` if real
operational evidence forces it.

The ``proto_version`` integer is exchanged through
:data:`FederationEventType.INSTANCE_CAPABILITIES_UPDATED` at startup
(see :class:`CapabilitiesOutbound`); the receiving peer's row picks up
the new value, and future ``peer_supports`` calls return ``True`` for
versions at or below it.
"""

from __future__ import annotations

#: The protocol version this build advertises to peers. Bump on every
#: release that ships a federation surface that older peers cannot
#: parse fail-soft (or whose missing-default would silently produce a
#: wrong-but-not-crashing state).
#:
#: History:
#:
#: * **v1** — initial wire (every event type up to the calendar-tz fix).
#: * **v2** — events may carry an IANA ``tz`` field. Old (v1) peers
#:   tolerate it because the receiver defaults ``tz`` to ``"UTC"``,
#:   so the bump is informational; future v3+ features that aren't
#:   fail-soft will be the first to actually flip behaviour via
#:   :func:`FederationService.peer_supports`.
#: * **v3** — DM media (image / video / file). ``DM_MESSAGE`` payloads
#:   may now carry ``file_name``, ``mime_type``, ``file_size_bytes``,
#:   ``media_blob_id``, and (for cross-household sends) a tiny
#:   ``preview_bytes_b64`` thumbnail / poster / glyph that the
#:   receiver renders immediately while a follow-up
#:   :data:`FederationEventType.DM_MEDIA_BLOB` ships the full bytes.
#:   Issue #319 paragraph 5 policy: **fallback**. Sub-v_3 peers
#:   receive a synthesised ``type='text'`` message — see
#:   :mod:`socialhome.federation.compat.dm_media_v3` for the
#:   transform.
#: * **v4** — §11 peer-pairing bootstrap moves off the dedicated
#:   ``/api/pairing/peer-{accept,confirm}`` routes onto the federation
#:   inbox URL as :data:`FederationEventType.PAIRING_PEER_ACCEPT` /
#:   :data:`FederationEventType.PAIRING_PEER_CONFIRM`. Required because
#:   HA / HAOS deployments only proxy the federation inbox path —
#:   remote peers cannot reach any other SH path through Supervisor
#:   Ingress. **No fallback.** Sub-v_4 peers cannot pair under HAOS
#:   today (the bug this version fixes); standalone-to-standalone
#:   pairs with one upgraded side and one sub-v_4 side will fail too
#:   and need both sides upgraded.
#: * **v5** — :data:`FederationEventType.LOCAL_HOME_LOCATION_CHANGED`.
#:   Senders use it to push their HA-sourced home coordinates to every
#:   confirmed peer on every change. Sub-v_5 receivers reject the
#:   unknown event_type with 400 (the §24.11 pipeline's standard
#:   "Unknown event_type" path), which our outbox now treats as a
#:   PERMANENT failure and drops cleanly — so the safety net is the
#:   outbox-drop fix from PR #354. No user-visible regression for
#:   sub-v_5 peers; they just don't get the map update.
#: * **v6** — cross-instance space-invite redeem + federation mesh
#:   routing. Two related additions shipping under the same
#:   release:
#:
#:   * :data:`FederationEventType.SPACE_INVITE_TOKEN_REDEEM` family
#:     (``_REDEEM`` / ``_REDEEM_ACK`` / ``_REDEEM_DENY``). Receiver-
#:     initiated cross-instance redeem for ``socialhome://invite#…``
#:     codes — a paste on the receiver's instance routes to the
#:     issuer over federation and seats the receiver as a remote
#:     space member.
#:   * Generic mesh-routing envelope :data:`FederationEventType
#:     .SPACE_ROUTED` (PR 2) — wraps any inner event so it can
#:     traverse a chain of confirmed peers to reach a target the
#:     origin isn't directly paired with. Same envelope shape works
#:     for invite redemption, space posts, and any future event
#:     type without inventing new ``_ROUTED`` variants per case.
#:   * Route-discovery primitives :data:`FederationEventType
#:     .SPACE_FIND_ROUTE` + :data:`SPACE_ROUTE_FOUND` (PR 2). Per-
#:     target probe + response so the origin can pick a hop-count-
#:     minimal path through the federation network (default
#:     ``max_hops=3``, configurable per deployment).
#:
#:   **No fallback.** Sub-v_6 issuers can't process the redeem;
#:   the receiver-side coordinator gates the outbound on
#:   ``peer_supports(min_version=6)`` and 422s the SPA with a clear
#:   "issuer needs to upgrade" message rather than wasting the 10 s
#:   timeout window. Same gate applies to the mesh-routing
#:   envelopes once PR 2 lands.
#: * **v9** — :data:`FederationEventType.SPACE_REMOTE_ADMIN_KICK`
#:   shipped (#114 phase 2, PR #435). A remote admin can now actually
#:   kick a member of a space hosted elsewhere — host validates the
#:   actor's role from ``space_remote_members.role`` before
#:   dispatching the kick. **Force-upgrade.** Sub-v_9 hosts silently
#:   drop the command (no handler registered), so the kick appears
#:   to succeed on the actor's side but the host never applies it —
#:   the admin's intent is lost. Operators must upgrade hosts before
#:   members try cross-household admin actions.
#: * **v8** — :data:`FederationEventType.SPACE_MEMBER_ROLE_CHANGED`
#:   shipped (#114, PR #434). Host emits this every time an owner
#:   promotes / demotes a remote member's role; receivers update
#:   their local view of the roster (``space_members.role`` for the
#:   affected user's own household, ``space_remote_members.role``
#:   on witnesses). Sub-v_8 peers silently drop the event — their
#:   member-list SPA stays at the pre-change role until the user
#:   re-runs §25.6 sync or accepts a fresh invite. **Best effort.**
#:   Forward-compatible because the SPA never depends on a role
#:   it didn't see propagate; the worst-case is a stale badge.
#: * **v7** — :data:`FederationEventType.SPACE_KEY_EXCHANGE_REKEY`
#:   is now actually shipped (#121, PR #432). Every member-removal
#:   path on the host — local kick, ban, §D1b cross-household kick —
#:   rotates the space epoch and ships the new AES-256 content key
#:   to every remaining member household so a removed member can't
#:   keep decrypting future content with their cached at-rest key.
#:   The event_type itself was declared on the enum since v_1, but
#:   no sender emitted it and no receiver handled it. Sub-v_7
#:   receivers silently ignore the new outbound (event-type
#:   dispatch is best-effort — see
#:   :class:`EventDispatchRegistry.dispatch`); the resulting
#:   degradation is that they fail to decrypt every subsequent
#:   ``SPACE_POST_CREATED`` from this host until they upgrade and
#:   re-sync. **No fallback** — gracefully ignoring the rekey is a
#:   forward-secrecy violation, so we'd rather fail loud. Operators
#:   should expect to upgrade member households together with the
#:   host.
#: * **v10** — :data:`FederationEventType.BAZAAR_LISTING_CREATED` ships
#:   the full :class:`BazaarListing` payload (mode, price, photos,
#:   status, …) so remote household members see what's actually for
#:   sale, not just the caption on the wrapper
#:   ``PostType.BAZAAR`` post that already federated as
#:   ``SPACE_POST_CREATED``. Image bytes ride the existing space
#:   media outbox (correlation_id = listing.post_id). **Best
#:   effort.** Sub-v_10 peers silently drop the event — the wrapper
#:   post still federates, so the recipient sees the caption
#:   ("🛍 Title") but nothing else (today's behaviour). Operators
#:   who want bazaar visibility should upgrade member households
#:   together with the seller's.
#: * **v11** — :data:`FederationEventType.BAZAAR_LISTING_UPDATED` ships
#:   status-only mutations on an existing listing (SOLD / EXPIRED /
#:   CANCELLED). Without it, a remote member sees a stale "active"
#:   listing until the next §25.6 catch-up sync runs (or the seller
#:   re-publishes via ``BAZAAR_LISTING_CREATED``). **Best effort.**
#:   Sub-v_11 peers silently drop; same upgrade story as v_10.
#: * **v12** — F7: cross-household bazaar bids + offer acceptance.
#:   :data:`BAZAAR_BID_PLACED` lets a remote bidder's instance push
#:   bids to the seller's host (and every other member's view);
#:   :data:`BAZAAR_OFFER_ACCEPTED` propagates the seller's acceptance
#:   back to the bidder + every other member. **Best effort.**
#:   Sub-v_12 peers see local bids only — remote bids never reach
#:   the seller's DB and the seller can't accept them. Operators
#:   wanting cross-household bazaar transactions should upgrade
#:   member households alongside sellers.
#: * **v_13** (2026-05-25) — :data:`FederationEventType.SPACE_SYNC_CHUNK`
#:   federation transport for §25.6 chunked sync. Adds the HTTPS chunk
#:   path that fires when the WebRTC handshake never completes (Pascal
#:   saw ``SPACE_SYNC_DIRECT_FAILED`` between two paired instances after
#:   restart; root cause was the requester never emitting
#:   ``SPACE_SYNC_DIRECT_READY`` AND the relay-fallback BEGIN being
#:   silently ignored by the provider). Sub-v_13 providers don't know
#:   how to handle ``prefer_direct=False`` — the requester gates the
#:   relay retry on the peer's advertised version so older peers stick
#:   to direct-only (which still works on the local LAN and behind
#:   modest NATs; cross-NAT fail-soft for older peers becomes "no
#:   sync" rather than silently broken).
#: * **v_14** (2026-05-31) — dedicated binary media DataChannel
#:   (``fed-media-v1``). A CONFIRMED direct peer that advertises v_14+
#:   receives DM + space media as binary frames (no base64) on a second
#:   DataChannel multiplexed on the same federation PeerConnection, so
#:   bulk media stops head-of-line-blocking latency-sensitive control
#:   events on ``fed-v1`` and drops the ~37 % base64 tax. **Fallback.**
#:   Sub-v_14 peers (and any non-CONFIRMED / mesh-only space member —
#:   the binary channel is point-to-point only) keep receiving the
#:   existing JSON :data:`FederationEventType.DM_MEDIA_BLOB` /
#:   :data:`SPACE_MEDIA_BLOB` events over ``fed-v1`` / HTTPS / SPACE_ROUTED.
#:   The sender chooses per-peer via
#:   :meth:`FederationService.peer_supports` so there is no user-visible
#:   regression — only a throughput improvement when both sides are v_14+.
#: * **v_15** (2026-06-01) — generic cross-household admin actions
#:   (:data:`FederationEventType.SPACE_REMOTE_ADMIN_ACTION`). Generalises
#:   the v_9 kick: a remote admin on household A can now run *any*
#:   admin-level mutation on a space hosted on household B — config edit
#:   (name / emoji / features / join-mode / retention), ban / unban,
#:   archive / unarchive. The remote admin's :class:`SpaceService`
#:   forwards an intent envelope to the host; the host re-validates the
#:   actor's ``space_remote_members.role == ADMIN`` and runs the real
#:   host-side method as the owner, so the result federates back to every
#:   member through the normal outbounds (``SPACE_CONFIG_CHANGED`` etc.).
#:   Owner-only actions (dissolve, transfer-ownership, role assignment)
#:   stay host-local and are *not* forwardable. **Force-upgrade.** Sub-v_15
#:   hosts have no handler, so the action would be silently dropped — the
#:   sender gates on :data:`FederationCapability.MIN_FOR_REMOTE_ADMIN_ACTION`
#:   and raises :class:`SpacePermissionError` ("host doesn't support remote
#:   admin actions yet") instead of mutating the local stub, so the actor
#:   gets a clear error rather than a silent divergence. Operators must
#:   upgrade hosts together with admins on other households.
#: * **v_16** (2026-06-01) — multi-admin approval (quorum) for critical
#:   space actions. Dissolving a space and changing its publication tier
#:   (``space_type``) now require a *majority* of the space's admins to
#:   approve — the owner included. A remote admin proposes / votes via the
#:   ``SPACE_REMOTE_ADMIN_ACTION`` envelope (``propose`` / ``vote`` verbs);
#:   the host mirrors the open proposal + tally onto admin households with
#:   :data:`FederationEventType.SPACE_ADMIN_PROPOSAL_UPDATED` so their SPA
#:   can render it and vote. **Force-upgrade.** A remote admin's
#:   :class:`SpaceApprovalService` gates the forward on
#:   :data:`FederationCapability.MIN_FOR_ADMIN_PROPOSALS`; a sub-v_16 host
#:   has no handler, so the forward raises rather than silently dropping
#:   the proposal. Sub-v_16 *members* simply don't see the pending-proposal
#:   UI (best-effort mirror) but the host still collects votes from peers
#:   that do. Operators must upgrade the host before remote admins can
#:   propose / vote.
#: * **v_17** (2026-06-02) — Social Home Apps federation bridge:
#:   :data:`FederationEventType.APP_SESSION` (session lifecycle) and
#:   :data:`FederationEventType.APP_MESSAGE` (application-layer message).
#:   On v_17+ CONFIRMED direct peers a dedicated ``fed-app-v1`` binary
#:   DataChannel carries ``APP_MESSAGE`` as binary frames (same multiplexing
#:   pattern as the v_14 media channel). **Fallback.** Sub-v_17 peers
#:   transparently receive ``APP_MESSAGE`` as a standard JSON federation
#:   event over ``fed-v1`` / HTTPS — the same degraded-but-correct path
#:   the v_14 media channel uses for non-CONFIRMED / older peers. Session
#:   control (``APP_SESSION``) always rides the event path, so an app
#:   session degrades gracefully on older peers; only the binary fast-path
#:   is lost.
#: * **v_18** (2026-06-03) — per-user app session/message routing
#:   (``to_user`` / ``from_user``). ``APP_SESSION`` and ``APP_MESSAGE``
#:   events may now carry a ``to_user`` field (target user's local_id on
#:   the receiving household) and a ``from_user`` display hint. Sub-v_18
#:   peers receive the legacy household-addressed shape (no ``to_user``)
#:   and the local bridge fans the event to all local users (the prior
#:   behaviour). §FIX-I2 relaxed for shared-space co-members.
#: * **v_19** (2026-06-04) — :data:`FederationEventType.INSTANCE_RESYNC_REQUEST`.
#:   A peer can ask us to re-broadcast state for a named scope:
#:   ``"capabilities"`` (re-advertise our ``proto_version``),
#:   ``"space:<id>"`` (replay the space's content — membership-gated), or
#:   ``"calendar:<id>"`` (replay just the space's calendar — membership-gated).
#:   The handler dispatches the scope and re-sends to the requester; the
#:   space / calendar replay reuses the §4.4 ``SPACE_SYNC_RESUME`` machinery
#:   so receivers dedup by primary key. Capability-gated: the sender gates
#:   the outbound on :data:`FederationCapability.MIN_FOR_INSTANCE_RESYNC`
#:   (the operator endpoint 409s a sub-v_19 peer) so the request never
#:   reaches a peer with no handler. **No fallback** — a sub-v_19 peer has
#:   no resync handler, so there is no safe degraded send.
#: * **v_20** (2026-06-08) — :data:`FederationEventType.SPACE_SYNC_REJECTED`.
#:   When a member reconnects and sends ``SPACE_SYNC_BEGIN`` for a space it
#:   is no longer a member of, the host replies with a signed
#:   ``SPACE_SYNC_REJECTED {sync_id, space_id, reason}`` instead of silently
#:   dropping the request. ``reason`` is ``"dissolved"`` (the space no longer
#:   exists on the host) or ``"removed"`` (the space exists but the requester
#:   is no longer a member). The member verifies the event came from the
#:   space's owner instance, then archives its local copy read-only
#:   (``archived_reason`` = the reason) so an offline member who missed the
#:   original ``SPACE_DISSOLVED`` / removal event still reconciles on
#:   reconnect. **Best-effort backstop.** Sub-v_20 hosts silently drop the
#:   non-member sync request as before, so a sub-v_20 member relies on the
#:   normal ``SPACE_DISSOLVED`` broadcast / outbox (unchanged) and may keep
#:   an orphaned stub until that arrives.
#: * **v_21** (2026-06-09) — authenticated mesh route discovery.
#:   :data:`FederationEventType.SPACE_ROUTE_FOUND` now carries
#:   ``target_identity_pk`` (the target's Ed25519 identity public key,
#:   hex) + ``target_eph_sig`` (the target's signature over
#:   ``space-route-found:v1:<request_id>:<target_eph_pk>``). The origin
#:   verifies the ephemeral X25519 key it will seal space content under
#:   is signed by the target's identity (``derive_instance_id(
#:   target_identity_pk) == target``) and that the path actually ends at
#:   the target, before collecting the response. Closes a relay-MITM
#:   (🔴): a malicious confirmed peer on the SPACE_FIND_ROUTE flood could
#:   reply with its OWN ephemeral key and win the shortest-path
#:   tie-break, so the origin sealed real space content (post bodies,
#:   GPS, files — NOT independently encrypted on the mesh path) and the
#:   §D2 invite token under the attacker's key, letting the relay
#:   decrypt it. **No fallback — fail-closed.** A patched origin DROPS
#:   any unsigned / forged / wrong-key ROUTE_FOUND, so a sub-v_21 target
#:   (which ships no signature) becomes mesh-*unreachable* via discovery
#:   until it upgrades. The security trade is intentional: a forgeable
#:   key is strictly worse than a missing route. Direct CONFIRMED peers
#:   and the local short-circuit are unaffected (no relayed ROUTE_FOUND
#:   to trust). Space-scoped: a behind member household can't be reached
#:   over the mesh, so it warns in the per-space compatibility banner.
#: * **v_22** (2026-06-09) — delegated-admin signing-seed share.
#:   :data:`FederationEventType.SPACE_ADMIN_KEY_SHARE` ships the space's
#:   Ed25519 signing seed (the private half of ``identity_public_key``)
#:   from the owner household to a REMOTE admin household when the owner
#:   has opted into ``SpaceFeatures.delegated_admin_authority``. The
#:   recipient can then sign space-authority events even while the owner
#:   is offline. The seed travels ONLY over the encrypted peer-pair path
#:   (``send_with_mesh_fallback`` → directional session key), never
#:   broadcast; the payload carries a ``seed_suite`` tag
#:   (``"ed25519-seed"``) so an unknown suite is rejected, and the
#:   receiver fails closed — it stores the seed only when the event
#:   came from the authentic owner instance AND its own local copy of
#:   the space has ``delegated_admin_authority`` enabled. **No fallback,
#:   fail-closed.** The owner gates the send on
#:   :data:`FederationCapability.MIN_FOR_SPACE_ADMIN_KEY_SHARE`; a
#:   sub-v_22 admin household has no handler, so the owner skips the
#:   send and logs at WARNING (the admin simply can't act offline yet)
#:   rather than blasting a seed at a peer that would drop it. Already-
#:   shared seeds persist when the flag is later turned off — deeper
#:   revocation (seed rotation) is a later phase. Space-scoped: a behind
#:   admin household can't receive delegated authority, so it warns in
#:   the per-space compatibility banner.
#: * **v_23** (2026-06-10) — peer-replicated space roster gossip.
#:   :data:`FederationEventType.SPACE_MEMBER_JOINED` /
#:   :data:`SPACE_MEMBER_LEFT` are now emitted by the host on every roster
#:   mutation (local + remote member add / remove / role change) and
#:   broadcast to every member household via ``broadcast_to_space_members``
#:   (targets ``space_instances`` — the non-member-relay rule holds; never
#:   ``broadcast_to_all``). Each event is **space-authority-signed** — the
#:   payload carries ``authority_sig`` + ``authority_sig_suite`` produced
#:   with the space's Ed25519 seed (:func:`sign_authority_event`) — so any
#:   receiver trusts it by verifying against ``spaces.identity_public_key``
#:   regardless of which household relayed it (the trust root is the
#:   signature, not ``from_instance``). The payload carries a monotonic
#:   ``member_version`` (per ``(space_id, user_id)``) + a ``roster_version``,
#:   both sourced from the space's atomic ``config_sequence``, so the
#:   receiver's version-guarded CRDT merge
#:   (:meth:`AbstractSpaceRemoteMemberRepo.apply_member_event`) converges
#:   regardless of delivery order (removal-wins-tie; a replayed/stale event
#:   is ignored). Before this, a join / leave was host-only and other
#:   member households learned implicitly via §25.6 sync or fresh invites.
#:   **Best-effort, gated.** The host gates the broadcast on
#:   :data:`FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP`; a sub-v_23
#:   member household is skipped silently and keeps learning the roster via
#:   the snapshot / sync path (today's behaviour). Only the owner / seed-
#:   holder can sign — a non-owner without the seed skips signing + gossip
#:   gracefully (falls back to today's behaviour). Space-scoped: a behind
#:   member household won't converge its roster, so it warns in the
#:   per-space compatibility banner.
#: * **v_24** (2026-06-10) — admin-authoritative offline config edits.
#:   :data:`FederationEventType.SPACE_CONFIG_CHANGED` payloads are now
#:   **space-authority-signed**: the emitter (owner host OR a seed-holding
#:   delegated admin) signs the config ``space_meta`` with the space's
#:   Ed25519 seed (:func:`sign_authority_event`), and the receiver accepts
#:   the change by verifying against ``spaces.identity_public_key`` rather
#:   than requiring ``from_instance == owner_instance_id``. This lets a
#:   delegated admin change a space's config (name / description / emoji /
#:   features / join-mode / retention / …) and have every member household
#:   — including the offline owner on reconnect — accept it, the
#:   foundational step for owner-offline spaces. An emitter that holds the
#:   seed for a ``delegated_admin_authority``-ON space executes the edit
#:   LOCALLY + authoritatively (bumps ``config_sequence``, broadcasts the
#:   signed event) instead of forwarding to the host; without the flag or
#:   the seed it keeps the v_15 forward-to-host behaviour. Concurrent
#:   same-sequence edits by two admins converge via a deterministic
#:   ``(config_sequence, author_instance_id)`` lexicographic last-writer-
#:   wins tiebreak recorded on the receiver. Toggling
#:   ``delegated_admin_authority`` itself stays OWNER-only (unchanged).
#:   **Best-effort, gated.** The owner / seed-holder gates the signed
#:   broadcast on :data:`FederationCapability.MIN_FOR_ADMIN_AUTHORITATIVE_OPS`;
#:   a sub-v_24 member household has no authority-verify path so it falls
#:   back to the legacy owner-only gate (a non-owner's signed edit is
#:   dropped there) and reconciles via the §25.6 sync / owner re-broadcast
#:   when the owner next comes online. The owner host still signs every
#:   edit, so an owner-originated change applies on a sub-v_24 peer through
#:   the legacy ``from_instance == owner`` gate (back-compat). Space-scoped:
#:   a behind member household won't accept a delegated admin's offline
#:   config edit, so it warns in the per-space compatibility banner.
#: * **v_25** (2026-06-15) — per-user identity binding (user pubkey +
#:   dual-signed assertion) in
#:   :data:`FederationEventType.USERS_SYNC` / :data:`USER_UPDATED`; older
#:   peers omit it, legacy ``user_id`` unaffected. The sender gates the
#:   extra field on :data:`FederationCapability.MIN_FOR_USER_IDENTITY_KEY`,
#:   so a sub-v_25 peer simply receives the legacy user shape (no per-user
#:   identity key) and keeps addressing users by ``user_id`` exactly as
#:   before. **Best-effort.** Per-user surface, not space-scoped — its lag
#:   affects only the two households exchanging the user roster, so it is
#:   deliberately kept out of the per-space compatibility banner.
#: * **v_26** (2026-06-15) — user_id derivation anchored to immutable
#:   identity_anchor. New users get a UUID identity_anchor; existing
#:   users are frozen to their username as the identity_anchor so their
#:   user_id remains stable across a rename. Senders gate the identity_anchor
#:   field on :data:`FederationCapability.MIN_FOR_IDENTITY_ANCHOR`; sub-v_26
#:   peers fall back to username-derived user_id (today's behaviour) and keep
#:   addressing users by the legacy ``user_id`` field unaffected. **Best-effort.**
#:   Per-user surface, not space-scoped — its lag affects only the two
#:   households exchanging the user roster, so it is deliberately kept out
#:   of the per-space compatibility banner.
#: * **v_27** (2026-06-16) — move-out link: :data:`FederationEventType.USER_MOVED`
#:   (old-home push of a dual-consent move-link) + :data:`USER_IDENTITY_RESOLVE`
#:   (pull backstop) redirect ``old_id@old_home`` → ``new_id@new_home``; the
#:   ``user_id`` stays household-scoped. Senders gate the push / resolve on
#:   :data:`FederationCapability.MIN_FOR_USER_MOVE`. **Best-effort.** Older peer
#:   fallback: not pushed / can't resolve → keeps the stale contact (no data
#:   loss, no auto-follow). Per-user surface, not space-scoped — its lag affects
#:   only the households tracking the moved user, so it is deliberately kept out
#:   of the per-space compatibility banner.
#: * **v_28** (2026-09-17) — mesh route-stale nack:
#:   :data:`FederationEventType.SPACE_ROUTE_STALE`. A ``SPACE_ROUTED`` target
#:   that has no cached ephemeral private half for the ``target_eph_pk`` an
#:   envelope was sealed under (it restarted; the key lived only in RAM) signs
#:   ``space-route-stale:v1:<route_id>:<stale_eph_pk>`` with its identity key
#:   and sends the nack back along the reverse path; the origin verifies it,
#:   drops the cached route, and retransmits once via fresh discovery. Hops
#:   gate the forward / emit on :data:`FederationCapability.MIN_FOR_ROUTE_STALE_NACK`.
#:   **Best-effort.** Older-peer fallback: a sub-v_28 hop drops the nack and
#:   behaviour is today's — the origin keeps sealing under the dead key until
#:   ``route_discovery.ROUTE_CACHE_TTL_S`` expires (#648 window). Space-scoped
#:   (the stuck envelopes are space content), so it appears in the per-space
#:   compatibility banner.
#: * **v_29** (2026-09-18) — invite-link bootstrap redeem:
#:   :data:`FederationEventType.SPACE_INVITE_BOOTSTRAP_REDEEM`. Somebody who
#:   opens a space invite link from a household they have never federated with
#:   seals a self-authenticating redeem envelope to the issuer's published
#:   key-wrap key and relays it by instance id through the connection server;
#:   the issuer validates it (``derive_instance_id`` anti-tamper, Ed25519
#:   signature, ±300 s timestamp, nonce replay, atomic token consume, ban, age
#:   gate), seats the redeemer behind an
#:   :data:`~socialhome.domain.federation.InstanceSource.SPACE_SESSION`
#:   instance row, and replies sealed through the same relay. The redeemer
#:   gates the attempt on the issuer's ``proto_version`` **from the invite
#:   blob** — there is no peer row to run ``peer_supports`` against, which is
#:   why the blob carries it. **Fail-fast, not best-effort.** Older-issuer
#:   fallback: the redeemer reads the sub-v_29 version in the blob and fails
#:   with today's "pair with them, or with one of their household's peers"
#:   message, so no envelope is burned on a household that can't answer.
#:   Space-scoped (it is how a household joins a space at all), so it appears
#:   in the per-space compatibility banner.
#: * **v_30** (2026-09-19) — cross-household Follower seats:
#:   ``space_remote_members.role`` may now be ``'subscriber'`` (migration
#:   0054), so a household that redeemed a Follower invite link is seated in
#:   the host's roster as a reader and appears in the v_23 roster gossip with
#:   that role. A sub-v_30 household's ``role`` CHECK admits only
#:   ``member|admin``, so binding ``'subscriber'`` into it raises
#:   ``IntegrityError`` and loses the WHOLE roster event — tombstone included,
#:   unhealable because the version guard drops the retry at the same
#:   ``member_version``. Not fail-soft, therefore gated:
#:   :data:`FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE`. Older-peer
#:   fallback: a subscriber-roled roster event is simply not sent to a
#:   sub-v_30 household, which keeps the pre-v_30 view (the follower is absent
#:   from its roster mirror) rather than losing the event that carried it;
#:   every other roster mutation reaches it unchanged. Receivers also coerce
#:   an out-of-vocabulary role to ``'member'`` rather than dropping the
#:   mutation. Space-scoped, so it appears in the per-space compatibility
#:   banner.
#: * **v_31** (2026-09-19) — authenticated ``SPACE_ROUTED`` origin (#692):
#:   the sealed blob gains ``origin_identity_pk`` / ``origin_sig`` /
#:   ``origin_sig_suite``. The household at ``path[0]`` signs
#:   ``space-routed-origin:v1:<direction>:<route_id>:<path>:<inner_event_type>``
#:   plus a SHA-256 over the sealed material with its Ed25519 identity key,
#:   and the endpoint verifies it before the inner event reaches the
#:   dispatcher. Until v_31 ``path[0]`` was relay-supplied and unproven, so a
#:   mesh peer could probe a household for a route and then ship it an inner
#:   event attributed to any household it liked — defeating the §24.11
#:   post-decrypt gates (ban check, Follower write gate) that judge exactly
#:   that field. Senders **always** sign: the outbound is wire-additive
#:   (pre-v_31 endpoints ignore the extra sealed fields) and the origin often
#:   has no ``remote_instances`` row for a mesh-only target to gate on.
#:   **Fail-closed at the receiver, with a named legacy window.** Older-peer
#:   fallback: an unsigned inner event is accepted only when the receiver
#:   holds a row for the claimed origin AND that row's ``proto_version`` is
#:   below :data:`FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE` —
#:   logged at INFO so the window is visible, and it closes by itself as
#:   peers upgrade. An unsigned event naming an origin at v_31+, or one the
#:   receiver holds no row for, is dropped. Space-scoped (the mesh carries
#:   space content), so it appears in the per-space compatibility banner.
#: * **v_32** (2026-09-27) — :data:`FederationEventType.SPACE_ROSTER_SNAPSHOT`:
#:   the host sends a member household its whole roster in one event — every
#:   live seat plus every removal, each entry an individually
#:   authority-signed ``SPACE_MEMBER_JOINED`` / ``SPACE_MEMBER_LEFT`` payload
#:   the receiver verifies and merges exactly like live roster gossip. Sent
#:   when the host seats a household (its invitation snapshot may be stale),
#:   when a member household first advertises v_32, and on the periodic sync
#:   tick, so a roster mirror that missed gossip — offline, mesh-only, or a
#:   pre-gossip join — heals by itself. It matters from v_32 on because v_32
#:   receivers bind every space-content author to that mirror (§24.11
#:   authorship). Older-peer fallback: nothing is sent to a sub-v_32
#:   household; it keeps learning the roster from live gossip only, as
#:   before, and does not bind authors.
#: * **v_33** (2026-09-28) — gallery albums federate their lifecycle:
#:   :data:`FederationEventType.SPACE_GALLERY_ALBUM_CREATED` /
#:   ``_UPDATED`` / ``_DELETED``. Until v_33 an album reached another
#:   household only in the §25.6 initial sync, so an album created after
#:   the others joined existed on its creator's household alone — and every
#:   ``SPACE_GALLERY_ITEM_CREATED`` uploaded into it was refused everywhere
#:   else (its ``album_id`` named no local album): the member households
#:   got the picture bytes and no gallery rows. The ``SPACE_SYNC_RESUME``
#:   replay now also re-sends the album of every item it replays, ahead of
#:   the item. **Ungated, fail-soft.** Senders always emit: a mesh-only
#:   member household routinely has no ``remote_instances`` row to gate on
#:   (the v_31 reasoning), and a sub-v_33 receiver rejects the unknown
#:   event type — over HTTPS a 400 the outbox drops as permanent; over the
#:   mesh any sub-v_33 hop drops the unknown ``inner_event_type`` — which
#:   leaves it exactly where it was: the album and its items arrive only
#:   with the next full sync. Space-scoped, so it appears in the per-space
#:   compatibility banner.
#: * **v_34** (2026-09-28) — a shared album can only be announced by the
#:   household that created it. A new space album's id is **owner-bound**
#:   (``federation/owner_bound_id.py``): a UUIDv8-shaped 32-hex id carrying
#:   a random nonce, a suite nibble and a SHA-256 commitment over
#:   ``(kind, space_id, owner_user_id, nonce)``. Every receiver path that
#:   files an album — the ``SPACE_GALLERY_ALBUM_CREATED`` handler and the
#:   §25.6 sync receiver — recomputes the commitment and refuses a claim of
#:   that id for any other owner or space, and an unknown suite nibble (no
#:   fallback). The owner's household needs no extra field: a ``user_id``
#:   is derived from its home instance's key and the §24.11 authorship rule
#:   already binds it to the signing household (or the host relaying it),
#:   so a host relay or a resume replay keeps the id valid. No new field,
#:   key or column — the id is self-verifying. **Ungated, wire-compatible.**
#:   Senders always mint bound ids; a sub-v_34 receiver stores one as the
#:   opaque string ids always were (it just doesn't check the binding).
#:   **Legacy window:** an id of any other shape (the uuid4 hex every
#:   earlier album carries, and every album a sub-v_34 household still
#:   creates) keeps the v_33 first-come rule, logged at INFO when it lands.
#:   It is not gated on the sender's advertised version — that is
#:   self-reported, so it could not close the window against a claimant,
#:   and the id's shape is set by its creator, which is what matters. It
#:   closes for new albums as their creators upgrade. Space-scoped.
#: * **v_35** (2026-09-28) — relayed moments are checked against the
#:   household that posted them. ``MOMENT_CREATED`` / ``MOMENT_DELETED``
#:   gain ``origin_identity_pk`` / ``origin_sig`` / ``origin_sig_suite``
#:   inside the encrypted payload: the origin household signs
#:   ``moment-origin:v1:`` + canonical JSON of every stored field (plus the
#:   event type and suite, never ``hop_count``) with its Ed25519 identity
#:   key (``moment_origin.py``). Relays forward the fields
#:   verbatim. A receiver handed a moment by a household other than its
#:   claimed origin verifies against the key it pins for that origin, or a
#:   shipped key bound by ``derive_instance_id(pk) == origin_instance_id``
#:   (a friend-of-friend origin has no ``remote_instances`` row). Until
#:   v_35 a relayed ``origin_instance_id`` could not be checked against
#:   the origin itself. Direct deliveries are unchanged (the envelope
#:   signature binds them). **Senders always sign** (the fields are additive; older
#:   receivers ignore them). **Fail-closed at the receiver, with a named
#:   legacy window:** an unsigned relay is accepted only when the receiver
#:   holds a row for the claimed origin whose ``proto_version`` is below
#:   :data:`FederationCapability.MIN_FOR_MOMENT_ORIGIN_SIGNATURE`, logged
#:   at INFO. A present signature must verify, under a known suite, at any
#:   version. Not space-scoped (moments are household-broadcast).
#: * **v_36** (2026-09-28) — new posts, photos, events and moments can only
#:   be announced by the household that created them. The v_34 owner-bound
#:   id (``federation/owner_bound_id.py``) now covers every other federated
#:   row with an owner: space posts (so the bazaar listing / poll / schedule
#:   rows hung off a wrapper post) and comments, gallery items, calendar
#:   events, tasks, pages, stickies, and moments — the last with the
#:   unscoped ``moment`` kind (no space component; the commitment binds the
#:   author alone). Every receiver path that files a new row — the live
#:   create handlers, the §25.6 sync receiver (the host's stream too), the
#:   host relay / ``SPACE_SYNC_RESUME`` replay (which arrive as live events),
#:   the public-space GFS relay and the GFS public-moment inbound — refuses
#:   a claim of a bound id for anybody but the owner it commits to, and an
#:   unknown suite nibble. A moment create *or delete* naming a bound id for
#:   another author is neither stored, tombstoned nor relayed, so it can no
#:   longer pre-empt the real moment. **Ungated, wire-compatible** — the
#:   v_34 reasoning: senders always mint bound ids, a sub-v_36 receiver
#:   stores them as the opaque strings ids always were, and an id of any
#:   other shape keeps today's rules (the legacy window closes as creators
#:   upgrade). Space-scoped for the compatibility banner.
#: * **v_37** (2026-09-28) — group conversations can include people from
#:   other households. The household that creates a group is its
#:   **authority** (the conversation id is an owner-bound id over that
#:   household's ``instance_id``, kind ``group-conversation``) and alone
#:   ships :data:`FederationEventType.DM_GROUP_ROSTER` — the whole member
#:   list, a monotonic version and the name — to every member household;
#:   a member household reports its own user leaving with
#:   :data:`FederationEventType.DM_GROUP_LEAVE`. Receivers apply a roster
#:   only from the household the id commits to and only when newer, and a
#:   group message never seats anyone. Messages, edits, deletes, reactions
#:   and typing fan out from the sending household to every member
#:   household — direct when paired, otherwise E2E-sealed over the mesh
#:   (``SPACE_ROUTED``). ``CALL_OFFER`` carries ``participants`` and
#:   ``CALL_ANSWER`` / ``CALL_ICE_CANDIDATE`` carry ``to_user`` so group-call
#:   mesh legs reach callees on other households. **No fallback**: a household below v_37 cannot sit
#:   in a cross-household group — the authority refuses to add its people
#:   (the SPA says so in the picker) and never sends it a roster.
#: * **v_38** (2026-09-29) — ``no_relay`` moments. A protected account's
#:   moments (§CP.R) reach its household's directly paired households only:
#:   the origin marks them ``no_relay: true`` inside the v_35 origin
#:   signature (a separate ``moment-origin:v2:`` signing domain, so a relay
#:   can neither strip nor forge the mark); no household relays a marked
#:   moment, and a receiver refuses one that arrives from anyone but its
#:   origin. **Gated, no fallback**: a household below v_38 would relay it,
#:   so it is not sent the protected account's moments at all. Unmarked
#:   moments sign the unchanged v1 bytes.
#: * **v_39** (2026-09-30) — space timetables. A space whose admins turn
#:   on the ``timetable`` feature holds shared timetables (a class
#:   *Stundenplan*): :data:`FederationEventType.SPACE_TIMETABLE_UPSERTED`
#:   ships the whole timetable (last-writer-wins on ``version``) and
#:   :data:`FederationEventType.SPACE_TIMETABLE_DELETED` tombstones one,
#:   both to member households only; the ``timetables`` sync resource
#:   backfills a joiner. Ids are owner-bound (kind ``space-timetable``)
#:   from the first release, and a receiver applies a write only when the
#:   named editor is a moderator seated on the sending household.
#:   **Gated, no fallback**: a household below v_39 is simply not sent
#:   them — the Timetable tab is absent for its members. An older peer
#:   drops the unknown ``timetables`` sync resource on its own.
#: * **v_40** (2026-10-01) — task priority + labels, and one task wire
#:   codec. ``SPACE_TASK_CREATED`` / ``SPACE_TASK_UPDATED``, the ``tasks``
#:   / ``tasks_archived`` sync records and the resume replay all carry the
#:   same shape (:func:`socialhome.domain.task.task_to_wire_dict`), now with
#:   ``priority`` (always present, ``null`` = none) and ``labels``, and the
#:   receivers stop dropping ``due_date`` / ``archived_at``. Merge rule: an
#:   absent key keeps the held value, a present key is authoritative. A
#:   payload without ``priority`` is from a v_39 household, whose inbound
#:   lost the due date / archive / recurrence of every remote task — for a
#:   row already held those fields (and priority / labels) count as absent,
#:   so its edits never wipe them. **Ungated, fallback**: the new fields
#:   ride inside the sealed payload to every member household; a v_39
#:   receiver ignores the unknown keys (its members just don't see
#:   priority or labels). Space-scoped for the compatibility banner.
#:   v_40 also federates space task **lists**: new event types
#:   :data:`FederationEventType.SPACE_TASK_LIST_CREATED` / ``_UPDATED``
#:   (rename) / ``_DELETED``, to member households only, plus the
#:   ``task_lists`` sync resource (streamed before ``tasks``) and the
#:   resume replay. Until now no list ever left its household, so every
#:   remote ``SPACE_TASK_*`` was refused for naming a list the receiver did
#:   not hold. New list ids are owner-bound (kind ``space-task-list``). A
#:   v_39 receiver drops the unknown list events and sync resource — its
#:   tasks keep failing as they always did, nothing regresses.
#: * **v_41** (2026-10-01) — the space ``moderator`` seat
#:   (:attr:`~socialhome.domain.space.SpaceRole.MODERATOR`): content
#:   authority (the moderation queue, edits / deletes of others'
#:   content) without settings authority. The roster gossip and snapshot
#:   carry ``role: "moderator"``; a v_40 receiver's
#:   ``mirrorable_remote_role`` coerces it DOWN to ``member`` (safe, and the
#:   gossip is authority-signed so it cannot be per-peer anyway). The
#:   legacy ``SPACE_MEMBER_ROLE_CHANGED`` is NOT safe the same way — a v_40
#:   receiver drops an unknown role, so a demoted admin would stay ``admin``
#:   there — so the host sends households below v_41 the same event with
#:   ``role: "member"`` (``broadcast_to_space_members(legacy_payload=...,
#:   legacy_below=...)``). **Gated, fallback**: promoting a user whose HOME
#:   household is below v_41 is refused ("household must upgrade"); other
#:   behind households see the moderator as a member and refuse their
#:   moderation edits, which only degrades content authority there.
#: * **v_42** (2026-10-02) — per-feature access levels enforced everywhere
#:   (§4.3). ``ADMIN_ONLY`` on posts / pages / tasks (lists too) / stickies /
#:   calendar now holds on EVERY household: each one gates its own users'
#:   writes against its copy of the space's features (member households'
#:   stubs included — no more "the host decides"), and every receiver
#:   re-checks inbound writes and non-host sync records
#:   (``SpaceAuthorship.access_admits``). Every collaborative write payload
#:   (page / task / task list / sticky / calendar created / updated /
#:   deleted, post updated / deleted, post created too) carries the
#:   ``actor_user_id`` who made it, inside the sealed payload, so the
#:   receiver can bind it to the sender and check its seat. **Ungated,
#:   fallback**: older receivers ignore the field and don't enforce; a
#:   payload without an actor (a v_41 sender) is judged by the sending
#:   household's settings authority. Because a behind household lets its
#:   own people write locally (and its writes reach every member by sync),
#:   raising a level while a member household is below v_42 answers 409
#:   ``PEERS_TOO_OLD`` until the admin applies it anyway (``force``).
#: * **v_43** (2026-10-02) — federated moderation (§4.3 ``MODERATED`` across
#:   households). New event types
#:   :data:`FederationEventType.SPACE_MODERATION_SUBMITTED` (a member's
#:   pending item, sent per target over the pairwise session to the host and
#:   the households holding a live admin / moderator seat — never to a plain
#:   member household, never broadcast) and
#:   :data:`FederationEventType.SPACE_MODERATION_DECIDED` (approved /
#:   rejected, to the host, the approver households and the submitter's
#:   household). Any approver household applies an approved item through
#:   its normal persist path; the ordinary ``SPACE_*`` content event carries
#:   ``moderation: {item_id, approved_by}`` inside the sealed payload, and
#:   receivers accept it under ``MODERATED`` from a household with content
#:   authority (``SpaceAuthorship.may_author_approved``). **Gated, no
#:   fallback**: an approver household below v_43 is not sent submissions; a
#:   host below v_43 makes a stub's submit fail 409 ``HOST_TOO_OLD``; setting
#:   a feature to ``MODERATED`` while a member household is below v_43
#:   answers 409 ``PEERS_TOO_OLD`` unless forced. A v_42 receiver refuses a
#:   non-host approval (it never saw the block) — content approved off the
#:   host reaches only v_43 households.
#: * **v_44** (2026-10-02) — the space authority key rotates on admin
#:   revocation. When a household loses its last admin seat while
#:   ``delegated_admin_authority`` is on (or delegation goes on→off), the
#:   owner host mints a fresh space authority key, signs an
#:   ``authority_cert`` with its HOUSEHOLD identity key
#:   (:mod:`socialhome.authority_cert` — never the old space key, which the
#:   demoted household holds) and sends every member household
#:   :data:`FederationEventType.SPACE_AUTHORITY_ROTATED` (cert + the owner's
#:   baseline config, roster and content key, all signed with the new key).
#:   ``SPACE_ADMIN_KEY_SHARE`` gains ``key_epoch`` + ``authority_cert`` (and
#:   the receiver now requires the shared seed to match its pin);
#:   ``space_meta`` and ``SPACE_ROSTER_SNAPSHOT`` carry the cert so a
#:   household that missed the bundle heals; the GFS re-pins from the cert
#:   on the owner's publish. **Gated, no safe fallback**: the bundle and the
#:   key share go only to households at or above v_44 (a mesh-only member
#:   whose version is unknown also gets the bundle — an older one drops the
#:   unknown type). A household below v_44 stays pinned to the old key: the
#:   owner keeps reaching it with UNSIGNED config and rekeys over the
#:   owner-from-instance path, its roster mirror freezes, and the banner
#:   names the gap.
#: * **v_45** (2026-10-02) — space-scoped reports. ``SPACE_REPORT`` carries
#:   the space (routing field + sealed copy) and goes only to the host and
#:   the admin / moderator households; the receiver triages it as the
#:   space's (content authority), never as a household-admin report. New
#:   :data:`FederationEventType.SPACE_REPORT_DECIDED` syncs a resolve /
#:   dismiss across those households (first decision wins). **Gated, no
#:   fallback**: a reviewer household below v_45 is sent neither event — it
#:   would file the report for its HOUSEHOLD admins, who must not see a
#:   space's reports.
#: * **v_46** (2026-10-02) — authority epoch echo. A member household's
#:   ``SPACE_SYNC_BEGIN`` to the space owner carries
#:   ``authority_epoch_echo`` — the authority epoch it pins, the baseline it
#:   claimed / owes, a rotation epoch it held that the owner's post-restore
#:   bundle showed the owner forgot, and the owner's cert for each claimed
#:   epoch. The owner reacts with its OWN signed state only: a fresh
#:   rotation past an epoch its own cert proves (the bundle carries
#:   ``forgotten_key_epoch``, so members that missed that rotation reset
#:   what it retired), or — unproven — at most a re-sent bundle for a
#:   member that is behind, rate-limited per household and space. **Gated,
#:   degraded fallback**: the echo goes only to an owner at or above v_46
#:   (or a mesh-only one whose version is unknown — an older one ignores
#:   the field); a v_45 owner ignores it, a v_45 member never sends it and
#:   ignores ``forgotten_key_epoch``, so a forgotten rotation stays
#:   undetected there, as before.
#: * **v_47** (2026-10-02) — forwarded role changes. An admin on a member
#:   household (a stub) can change a member's role: the stub ships
#:   ``SPACE_REMOTE_ADMIN_ACTION`` with the new action ``set_member_role``
#:   (``{instance_id, user_id, from_role, role}`` inside the encrypted payload) to the
#:   host, which re-checks the actor's live admin seat on the sending
#:   household, the role matrix (``role_change_allowed``) against its own
#:   roster, the owner refusal and the v_41 moderator floor, then applies it
#:   (or holds it for owner approval while ``delegated_admin_authority`` is
#:   off) and federates the result through the normal role broadcast +
#:   roster gossip. **Gated, no fallback**: a host below v_47 drops the
#:   unknown action silently, so a stub refuses the request with 409
#:   ``HOST_TOO_OLD`` instead of reporting it as sent.
#: * **v_48** (2026-10-02) — host-sequenced space pages. The space's host
#:   is the only sequencer of a page: a member household sends its edit to
#:   the host alone as a proposal (``SPACE_PAGE_UPDATED`` / ``_CREATED`` with
#:   ``base_seq`` + ``base_hash`` + optional ``resolves``); the host merges it
#:   (bounded paragraph diff3) or keeps it as a conflict side, bumps the
#:   page's ``seq`` and broadcasts the canonical version with ``seq``,
#:   ``version_hash``, ``conflict`` and ``sequenced`` (all sealed); members
#:   mirror by ``seq``. Sync / resume records carry ``seq``. **Gated,
#:   degraded fallback**: under a host below v_48 everyone stays last write
#:   wins; a v_48 host sends a member below v_48 the canonical version
#:   without the new fields (``legacy_payload``) and treats that member's
#:   ancestry-less update as a proposal based on the current version.
#: * **v_49** (2026-10-03) — space writer certificates. A seed holder (the
#:   owner or a delegated admin) signs, with the space AUTHORITY key, one
#:   ``writer_cert`` per writer household per content epoch
#:   (``{cert_suite, space_id, epoch, instance_pk, scope, issued_at,
#:   cert_sig}``, :mod:`socialhome.writer_cert`): ``scope: "write"`` for
#:   owner / admin / moderator / member seats, ``"comment"`` for a follower
#:   seat while ``allow_subscriber_comment`` is on. Each household is
#:   delivered its own cert, inside the per-peer encrypted payload of
#:   channels that already exist: the redeem ACK ``space_meta``, the
#:   per-peer ``SPACE_KEY_EXCHANGE_REKEY`` fan-out, ``SPACE_ROSTER_SNAPSHOT``
#:   and the ``SPACE_AUTHORITY_ROTATED`` bundle. An author household puts its
#:   cert in the relayed public-post inner (``public_relay``), so it then
#:   travels — encrypted — to every member and on to subscribers. A
#:   scope-reducing change (a seat lost, comment rights turned off) rotates
#:   the content key; receivers accept a cert-authorized item only at the
#:   newest epoch they hold (or the previous one for a short grace) and drop
#:   one whose cert fails. **Gated, degraded fallback**: certs go only to
#:   v_49 households; an item with no cert from a pre-v_49 author keeps
#:   today's host-authority-signed path (a v_49 author's hint without one
#:   is refused). A member household's self-leave now reaches the host as
#:   ``SPACE_INSTANCE_LEFT {space_id, user_id}`` (gated on v_49 — an older
#:   host would drop the whole household's row and end no seat).
#: * **v_50** (2026-10-04) — strict (anonymous) member publish over the
#:   connection server. A space owner may set ``SpaceFeatures
#:   .gfs_publish_mode = "strict"`` (federated in ``SPACE_CONFIG_CHANGED``,
#:   owner-only, pinned on host inbound). In a strict space a seed holder
#:   delivers each publish-capable household (``write`` OR ``comment`` scope)
#:   the epoch's **writer group key** — ``writer_key`` (``{writer_key_suite,
#:   space_id, epoch, writer_seed, writer_key_cert}``,
#:   :mod:`socialhome.writer_key`) — next to its writer cert, sealed per peer,
#:   in the same four channels. A member then publishes to
#:   ``POST /gfs/member-publish-anon`` signed with that key (no household
#:   identity; the cert rides inside the ciphertext), and the GFS — told the
#:   mode and the authority-signed ``writer_key_cert`` on the owner's epoch
#:   notice — refuses identified publishes into the space. **Gated, degraded
#:   fallback**: a household below v_50 is sent no writer key; its posts take
#:   the host path (its identified publish into a strict space is refused by
#:   the GFS, and the member broadcast to the host always runs anyway).
#: * **v_51** (2026-10-04) — opaque connection-server channels for PRIVATE
#:   spaces with link-joined members. The owner registers a random channel
#:   (id + a channel key HKDF-derived from the space seed) anonymously at its
#:   ``private_channels`` GFS, and a seed holder delivers each member
#:   household its per-epoch grant — ``gfs_channel`` (``{channel_suite,
#:   space_id, channel_id, channel_pk, epoch, gfs_ids, binding_sig_suite,
#:   binding_sig, channel_pass, channel_cert?, writer_key?}``,
#:   :mod:`socialhome.gfs_channel`) — sealed per peer in the same four
#:   channels. Members subscribe (with the pass) and publish over
#:   ``/gfs/channels/*`` (trusted with the channel cert, strict with the
#:   channel writer key); the GFS never sees the space id, name or key.
#:   **Gated, degraded fallback**: a household below v_51 is sent no grant,
#:   so it neither subscribes nor publishes to the channel — its items keep
#:   the host path, and it receives other members' items from the host.
#: * **v_52** (2026-10-04) — forwarded invite links. An admin on a member
#:   household mints, lists and revokes the invite links of a space hosted
#:   elsewhere: each request rides ``SPACE_REMOTE_ADMIN_ACTION`` (``action``
#:   ``create_invite_link`` / ``list_invite_links`` / ``revoke_invite_link``,
#:   ``params`` with a ``request_nonce``) and the host answers with the new
#:   :attr:`~socialhome.domain.federation.FederationEventType
#:   .SPACE_INVITE_LINK_FORWARD_RESULT` (the link it minted in its own table,
#:   its live links, ``revoked``, or an error code). **Gated, no fallback**:
#:   a host below v_52 would drop the unknown action in silence, so the
#:   member household refuses up front with 409 ``HOST_TOO_OLD`` (``feature:
#:   "invite_link"``) instead of waiting out a timeout.
#: * **v_53** (2026-10-08) — shared-GFS route discovery for the paired
#:   relay fallback. A household opted into the relay with a paired peer
#:   sends :attr:`~socialhome.domain.federation.FederationEventType
#:   .GFS_RELAY_PROBE` (``{nonce}``) through each of its OWN connection
#:   servers; the peer receives it only through the servers it shares and
#:   answers :attr:`~socialhome.domain.federation.FederationEventType
#:   .GFS_RELAY_PROBE_ACK` through that same server, so both sides learn
#:   the intersection without either naming a server
#:   (``docs/protocol/gfs-relay.md``). **Gated, no fallback**: a peer below
#:   v_53 is never probed, so it holds no relay routes and gets no relay
#:   fallback — the pair keeps RTC and the HTTPS inbox exactly as before.
#: * **v_54** (2026-10-08) — the GFS fallback for households paired BEFORE
#:   it existed (or paired with a plain ``url`` code). An admin turns the
#:   relay on per connection; a household opted into the relay with a
#:   paired peer now carries its static key-wrap key in
#:   :attr:`~socialhome.domain.federation.FederationEventType
#:   .INSTANCE_CAPABILITIES_UPDATED` (``keywrap_pk`` / ``keywrap_sig`` /
#:   ``keywrap_suite``, inside the encrypted payload), and the receiver
#:   stores it once it verifies bound to the sender's identity key. No new
#:   event type. **Additive, informational gate**: an older receiver
#:   ignores the fields, and an older peer never sends its key, so the
#:   switch cannot complete with it — the connections API reports such a
#:   peer as not available (``gfs_relay_available``) so the admin is told
#:   the other household needs a newer Social Home.
#: * **v_55** (2026-10-08) — space chat. Four new event types,
#:   :attr:`~socialhome.domain.federation.FederationEventType
#:   .SPACE_CHAT_MESSAGE_CREATED` / ``_UPDATED`` / ``_DELETED`` and
#:   ``SPACE_CHAT_REACTION``: the space's own group chat, every field but
#:   the routing ones inside the encrypted payload, message ids owner-bound
#:   (``space-chat-message``) to their author, fanned out only to households
#:   holding a writer seat (``docs/protocol/space-chat.md``). **Gated, no
#:   fallback**: a member household below v_55 is sent no chat event (it
#:   would drop the unknown types anyway) and gets no chat catch-up; its
#:   users simply see no chat.
#: * **v_56** (2026-10-10) — §25.6 space sync streams every calendar event
#:   as its stored row (a recurring event once, with its ``rrule``) and
#:   numbers its chunks (``chunk_index`` inside the encrypted payload). An
#:   older receiver drops ``rrule`` from a ``calendar`` record and its upsert
#:   would turn every series into a one-off event, so **gated with a
#:   fallback**: a requester below v_56 gets the old record set — each
#:   series expanded into its occurrences in a ±10-year window, each under
#:   ``<id>@<start>`` (never the series' own id) — and no ``chunk_index`` (it counts
#:   chunks as before). A moderation release of a calendar event carries
#:   ``capacity`` only to a v_56 household: an older one's fail-closed
#:   release check refuses a key it does not classify.
#: * **v_57** (2026-10-10) — members publish to EVERY GFS the owner listed a
#:   space on (the owner-signed ``gfs_servers`` list), including servers
#:   their own household never connected to, so a follower who uses only one
#:   of them still gets every item while the host is offline. A server this
#:   household is not registered on is sent only anonymous requests
#:   (``/gfs/member-publish-anon``, the seed-only epoch notice, the
#:   identity-free ``/gfs/publish`` relay), over a cookie-less session pinned
#:   to a vetted public address. For that, a seed holder now also delivers
#:   the epoch's writer GROUP key (``writer_key``, unchanged wire shape) in a
#:   TRUSTED publicly readable space, and pins its ``writer_key_cert`` there;
#:   a member holding the key publishes every item anonymously, to every
#:   listed server — one ciphertext is never sent identified anywhere. No new
#:   event type. **Gated, degraded fallback**: a member household below v_57
#:   is sent no writer key in a trusted space, so it keeps publishing
#:   identified to the servers it is registered on (today's behaviour); an
#:   older owner sends no list, and members fall back the same way. Private
#:   channels follow the same model with no further bump: the owner picks a
#:   private space's channel servers (the same signed list), the channel
#:   writer key is pinned in every mode and handed to v_57 writers in
#:   trusted spaces too, and key holders send ``publish-anon`` to every
#:   chosen server their grant names.
#: * **v_58** (2026-10-13) — a §25.6 ``members`` record's ``picture_hash:
#:   null`` from a provider at v_58+ is AUTHORITATIVE for a member that
#:   provider seats (the member's own household — the live profile rule): the
#:   member has no per-space picture, so the receiver drops a stale one it
#:   still holds (hash and blob) — a reset missed while offline converges on
#:   the next catch-up. No wire change and no new event type: the record
#:   always carried the field, but before v_58 a provider's roster upsert
#:   could wipe a seat's hash (fixed in #910, which shipped at v_57), so an
#:   older provider's ``null`` may be damage, not a reset. **Gated, degraded
#:   fallback**: a provider below v_58 (or of unknown version) is never
#:   trusted with a reset — the stale picture stays until the member's next
#:   live ``SPACE_MEMBER_PROFILE_UPDATED``, as before. Not space-scoped;
#:   labelled "Removed profile pictures in space catch-up".
#: * **v_59** (2026-10-19) — local communities: a ``SPACE_DIRECTORY_SYNC``
#:   entry for a public space bound to an area carries ``local_community:
#:   true`` and its ``radius_km`` — never the centre (people's locations are
#:   not shared by design) and no verdict. Every join to one — a
#:   ``SPACE_JOIN_REQUEST``, a ``SPACE_INVITE_TOKEN_REDEEM`` (direct,
#:   mesh-routed or the §D2b sealed body), a ``SPACE_PRIVATE_INVITE_ACCEPT``
#:   — carries ``join_location``: the joining household's home rounded to
#:   2 dp (~1.1 km), sent with the person's consent, inside the join's
#:   sealed payload, to the host only, never stored. The host decides on it:
#:   inside → as before; outside → refused; near the edge → a join request
#:   for its admins (a redeem's DENY ``"join request sent to the admins"``
#:   names it, an accept's ``SPACE_REMOTE_MEMBER_REMOVED`` carries
#:   ``join_request_id``). A private invitation's ``space_meta`` carries
#:   ``local_community: {radius_km}`` so the invitee asks first. No new event
#:   type. (Redefined in place before release; drafts carried the centre,
#:   then a per-household verdict on the home shared through pairing.)
#:   **Gated** on the directory fields: a peer below v_59 gets the entry
#:   WITHOUT them; it lists the space as before, and its join — carrying no
#:   location — is refused by the host (``LOCATION_REQUIRED``) like any join
#:   without one. Not space-scoped; labelled "Local communities".
#: * **v_60** (2026-10-20) — author profiles for a space's GFS followers: a
#:   member household publishes each of its authors' public profile (name,
#:   bio and the hash of a ≤ 24 KB picture, the picture itself as an
#:   unsigned sidecar checked against that hash and sent only when it
#:   changed; a protected account's name only, and so is a person's who
#:   turned off "Show my picture and bio to followers of global spaces" —
#:   flipping it republishes, name only or full, where the profile went;
#:   no wire change) as the ``author_profile``
#:   ``space_item``, author-signed and encrypted under the space content
#:   key, so a follower without a roster names them — on the author's first
#:   post and then only on a real change (persisted dedupe: a rotation or a
#:   restart sends nothing; redefined in place before release). A
#:   receiver below v_60 drops the unknown item type with a WARNING, and
#:   followers are anonymous, so the **gate** is the space's known member
#:   households: none below v_60, or nothing is published (followers keep
#:   reading "Someone"). Space-scoped; labelled "Names for a space's
#:   followers".
#: * **v_61** (2026-10-20, redefined before release) — a new GFS follower's
#:   **author-profile bundle**: when the GFS tells the host a follower took
#:   a NEW seat (``new_subscriber`` with ``reason: "subscribe"``; a reconnect
#:   is ``"reconnect"``, as is a re-subscribe of a held seat the hello did not
#:   just notify; a seat re-created within an hour of its last new seat
#:   forwards no ``accepts``) and the follower's subscribe listed
#:   ``author_profiles_bundle`` in ``accepts``
#:   (next to the signed bytes, forwarded only in that frame), the host
#:   sends the content-key handoff and then ONE
#:   author-profiles bundle event — the authors' own signed
#:   ``author_profile`` items from its cache, sealed to the follower's
#:   key-wrap key — both TARGETED to that follower alone (the GFS
#:   ``targeted_publish`` capability: ``POST /gfs/publish`` with ``to``).
#:   A reconnect re-seals the key only, never a bundle. ``reason`` and
#:   ``accepts`` ship with ``targeted_publish`` and a frame without them
#:   earns no bundle (fail-safe), so they need no capability flag.
#:   No federation event between households: an earlier, never-released v_61
#:   had member households republish to every follower
#:   (``SPACE_FOLLOWER_JOINED``, removed). **Fallback**: an older follower
#:   lists no ``accepts`` (so is sent no bundle), and an older GFS gets no
#:   bundle (and the fanned-out handoff); either way the follower learns names on each
#:   author's next post, as with v_60. Not space-scoped; labelled "Names for
#:   new followers right away" — the version a household's followers code
#:   reads bundles at. **Retired with v_96:** a follower is a member with
#:   the read-only role and learns names from the roster, so the household
#:   neither sends nor opens the bundle (nor the content-key handoff); the
#:   number and its label stay as history.
#: * **v_62** (2026-10-20) — **public moments are encrypted from the GFS.**
#:   A public moment's text, media reference, id and author profile are
#:   sealed under the author's per-author, per-epoch MOMENT CONTENT KEY
#:   (AES-256-GCM, ``seal_suite: "aesgcm-256"``, author-signed envelope); the
#:   GFS sees only ``{author_user_id, instance_id, key_epoch, seal_suite,
#:   ciphertext, signature}`` and refuses anything else. The author's
#:   household seals the key to each follower household's key-wrap key
#:   (``kem_suite``-tagged) and the GFS routes it to that household alone
#:   (``follow_changed`` names a new follower's keys; ``moment_key_request``
#:   asks again; ``POST /gfs/moments/keys`` delivers), gated on the GFS's
#:   signed ``encrypted_moments`` capability. **Fallback**: none in the
#:   clear — an older GFS gets no public moments at all (the author's
#:   sharing settings say so), and an older follower household can't open
#:   them. No household-to-household event, so nothing is
#:   ``peer_supports``-gated; labelled "Public moments encrypted from the
#:   GFS".
#: * **v_63** (2026-10-21) — **photos and videos of public moments reach
#:   GFS followers, encrypted.** The author's household seals a moment's
#:   file once (``media_suite: "aesgcm-256-pad"`` — AES-256-GCM under a key
#:   derived from the moment's item key, padded to a size bucket, ≤ 8 MB),
#:   uploads the same blob to each GFS that proved the signed
#:   ``encrypted_moment_media`` capability (``PUT /gfs/moments/media/{sha256}``)
#:   and names it inside the sealed moment (``media: {blob_id, media_suite,
#:   content_type, poster_blob_id?}``); followers fetch, check the address,
#:   open and keep it. **Fallback**: a v_62 follower ignores ``media`` (it
#:   gets the moment without its file, as before); an older GFS gets no
#:   blob, so its followers get the moment without the file. Nothing is
#:   ``peer_supports``-gated (author → GFS → follower); labelled "Photos and
#:   videos in public moments".
#: * **v_64** (2026-10-21) — **a public moment carries its signed send
#:   time.** The author's household seals ``sent_at`` (Unix seconds of
#:   signing) into every public-moment body — create and delete — so it is
#:   under the envelope signature (which covers the ciphertext) and the
#:   AEAD, with no new plaintext field for the GFS. A follower refuses an
#:   envelope sent more than 25 h ago (a GFS's 24 h offline queue + the key
#:   wait + skew) or more than 5 min ahead, and a create whose
#:   ``created_at`` is after its ``sent_at``; once an author sent one, an
#:   envelope of theirs without it is refused; and a moment already held is
#:   never stored or announced twice. **Fallback**: a v_63 author's
#:   envelopes (no ``sent_at``) are judged by the older rules
#:   (``created_at`` / ``expires_at``); a v_63 follower ignores the field.
#:   Nothing is ``peer_supports``-gated (author → GFS → follower); labelled
#:   "Time-stamped public moments".
#: * **v_65** (2026-10-25) — **authors choose how long followers keep their
#:   moments** (decision 6d). A moment's signed ``expires_at`` is the
#:   author's ``moments.follower_retention_days`` (1–30, default 7) instead
#:   of a fixed 7 days. A v_65 receiver clamps any received ``expires_at``
#:   to ``created_at + 30 d`` on both the household and the GFS path, holds
#:   a delete tombstone for a never-seen moment 30 days, counts a GFS
#:   follow as a follow, and as a relay passes on a ``MOMENT_CREATED`` only
#:   within 48 h of its signed ``occurred_at`` and a ``MOMENT_DELETED`` only
#:   when it changed something here. **Fallback**: none needed — nothing is
#:   ``peer_supports``-gated (a relayed broadcast can't be gated, and the
#:   field is not new): an older receiver keeps whatever ``expires_at`` the
#:   author signed (no 30-day clamp), shows it to followers until then and
#:   holds a never-seen delete for 7 days. Labelled "Choose how long
#:   followers keep your moments".
#: * **v_66** (2026-10-25) — **a moment's delete reaches every copy, even
#:   later** (decision 6c, sign-offs 3 + 4). On the mesh a ``MOMENT_DELETED``
#:   is outbox-``LONG_LIVED``: it keeps retrying on the 4 h ceiling for 30
#:   days instead of giving up after ~10 h, and every relay hop queues its
#:   own copy (≤ 100 of one relayed origin per peer). Over a GFS the author household also posts the delete's
#:   signed certificate (the same ``moment-origin:v1:`` signature — moment
#:   id, author, origin, time; no content) to every GFS whose signed
#:   ``/gfs/info`` proves ``moment_delete_log``; the GFS keeps it 30 days
#:   (GFS migration 0024) and pushes ``moment_delete_certs`` to a follower
#:   household on reconnect, which checks it against the author key it
#:   pinned when it followed. A GFS that proves ``moment_media_30d`` keeps a
#:   moment's blob as long as the moment (≤ 30 days) so a share link keeps
#:   its picture. Only a public moment's delete reaches any GFS. **Fallback**:
#:   gated on the GFS capability, never ``peer_supports`` (author → GFS →
#:   follower; the mesh change is local to the sender's outbox). An older
#:   GFS gets no certificate (its followers get the live delete or the 24 h
#:   queue, as before) and blobs of a week at most; an older follower
#:   ignores the unknown frame; an older relay gives up on a delete after
#:   ~10 h as before. Labelled "Deletes reach every copy of a moment".
#: * **v_67** (2026-10-26) — **reactions reach authors further away**
#:   (decision 9, sign-off 2). A ``MOMENT_CREATED`` carries its origin
#:   household's static key-wrap key (``origin_keywrap_*``, bound to its
#:   identity key, outside the origin signature), and each v_67 relay
#:   appends a return token (``rt``, AES-256-GCM under a key derived from
#:   its own ``routing_secret`` — it names only the household it got the
#:   moment from). A reactor two or three hops away sends a new
#:   ``MOMENT_REACTION_ROUTED`` to the neighbour it got the moment from:
#:   the reaction is sealed to the origin's key-wrap key and signed by the
#:   reactor's household; each relay opens its own token and passes it one
#:   hop back. **Fallback**: a reactor sends only when the origin shipped
#:   its key, every relay added a token and the first relay is v_67
#:   (``peer_supports``); otherwise the reaction stays in its household, as
#:   before. Older households ignore the new create fields. Labelled
#:   "Reactions reach authors further away".
#: * **v_68** (2026-10-26) — **reactions reach authors you follow through a
#:   GFS** (decision 9, sign-off 1). A public moment's sealed body carries
#:   the author household's key-wrap key (``author_keywrap_pk`` +
#:   ``author_keywrap_suite``, under the envelope signature); a follower
#:   household seals a reaction to it — the same ``moment-reaction:v1:``
#:   sealed reaction as v_67 — and posts ``{instance_id, sealed}`` to
#:   ``POST /gfs/moments/users/{author}/react`` on the GFS the moment came
#:   through, only when that GFS proves the signed ``moment_reactions``
#:   capability. The GFS checks the follow, rate-limits and pushes a
#:   ``moment_reaction`` frame to the author's household only (cluster
#:   relay, 24 h queue). **Fallback**: an older author ships no key and an
#:   older GFS proves no capability — the reaction stays in its household,
#:   as before; older followers ignore the new body fields and older
#:   authors never get the frame (they ship no key). Nothing is
#:   ``peer_supports``-gated (author and follower are not paired).
#:   Labelled "Reactions reach authors you follow through a GFS".
#: * **v_69** (2026-10-26) — **everyone sees the full reaction count**
#:   (decision 10). Only the author's household holds every reaction (paired,
#:   2–3 hop and GFS followers' all reach it since v_67 / v_68), so it
#:   re-broadcasts a moment's totals — per-emoji counts (top 8) and the
#:   total, never who — at fixed checkpoints after the moment was made and
#:   only when they changed: new mesh event ``MOMENT_REACTIONS_COUNTED``
#:   (signed by its identity key, ``moment-counts:v1:``,
#:   ``counts_sig_suite: "ed25519"``) at +10 min, +6 h and (while followers
#:   still keep it) +3 days, relayed like a create to households that hold
#:   or relayed the moment; and ``POST /gfs/moments/counts`` (the encrypted
#:   public-moment envelope, ``op: "counts"``, today's key step) at +10 min,
#:   +3 h and +24 h to a GFS that proves the signed ``moment_counts``
#:   capability, pushed only to connected followers that declared
#:   ``ops: ["counts"]`` — never queued. **Fallback**: the mesh event goes
#:   only to v_69 peers (``peer_supports``) — an older household keeps
#:   showing the reactions it holds; an older GFS proves no capability and
#:   gets nothing (its followers keep their own counts). Labelled "Everyone
#:   sees the full reaction count".
#: * **v_70** (2026-10-26) — **a highlight taken away stays away**
#:   ("Change for all of today", #1191). The author can change who sees
#:   today's highlight; households that drop out get ``HIGHLIGHT_DELETED``
#:   (now with ``expires_at``), households that stay with a new slice get
#:   ``HIGHLIGHT_CREATED`` re-sent. A v_70 receiver remembers both by the
#:   author's ``occurred_at`` (``highlight_stamps``, migration 0128): a
#:   CREATED / FRAME_APPENDED no newer than a removal is refused — also for
#:   a highlight it never held — an older re-sent audience never replaces a
#:   newer one, and a removal older than the newest audience is stale. The
#:   sender drops a household's queued envelopes for the highlight before a
#:   removal (outbox key prefix), which also protects older receivers from
#:   outbox reordering. **Fallback**: a change that takes people away from a
#:   household below v_70 (it drops out, or keeps fewer of its people) is
#:   refused with 409 ``HIGHLIGHT_AUDIENCE_PEER_TOO_OLD`` — the author waits
#:   for that household to update; widening is sent to every version (an
#:   older household simply gets the frames). Labelled "A highlight taken
#:   away stays away".
#: * **v_71** (2026-10-28) — **reporters in other households hear their
#:   report was reviewed**. When a space report filed by a member of
#:   another household is resolved or dismissed, the space's **host**
#:   sends one targeted, sealed :data:`FederationEventType.SPACE_REPORT_ANSWERED`
#:   to that household only (never to a reviewer household — it has the
#:   verdict through ``SPACE_REPORT_DECIDED`` — and never to anyone else).
#:   The sealed payload is the report's key the reporter's household
#:   already holds (``space_id``, ``target_type``, ``target_id``,
#:   ``reporter_user_id``) — no verdict, no moderator. The receiver admits
#:   it only from the space's host, for a pending report it filed itself,
#:   closes its copy and tells the reporter "Your report in {space} was
#:   reviewed" (``report_answer``). **Fallback**: a household below v_71 is
#:   sent nothing — its reporter hears nothing, as before. Labelled
#:   "Reporters in other households hear their report was reviewed".
#: * **v_72** (2026-10-29) — **an uninstalled app tells opponents their
#:   games ended** (Apps redesign D9). Uninstalling an app sends each
#:   household a local person plays it with ONE sealed ``APP_SESSION
#:   {verb: "close", reason: "ended", sessions: [{session_id, to_user,
#:   from_user}, ...]}`` (≤ 100 sessions per event, chunked beyond). The
#:   receiver handles each entry like a single close: it ends only a
#:   session its own person plays with exactly that household and person
#:   (an invite stops waiting, a game's close waits in the mailbox), and
#:   tells the player once per opponent ("Ben no longer has Chess, so your
#:   game ended", ``app_game_ended``, no push). **Fallback**: a household
#:   below v_72 gets the per-session close it already knows for each
#:   *pending invite* (``declined`` for one it sent us, ``withdrawn`` for
#:   one we sent) and nothing for games being played — those end there only
#:   when the 90-day session TTL prunes them. Labelled "Games end cleanly
#:   when the other household removes the app".
#: * **v_73** (2026-10-30) — **offers reach sellers in other households**.
#:   An offer on a fixed-price / negotiable listing (``bazaar_offers``) used
#:   to stay on the buyer's household: only auction bids crossed. The
#:   buyer's household now sends ONE sealed
#:   :data:`FederationEventType.BAZAAR_OFFER_MADE` to the seller's household
#:   only (never to the rest of the space — offers are private to the two);
#:   the seller's accept / reject goes back the same way as
#:   :data:`FederationEventType.BAZAAR_OFFER_UPDATED`, a withdrawal the other
#:   way. The receiver takes an offer only for a listing its own person
#:   sells, from the offerer's own household and a writer seat (a follower
#:   or a forged offerer is refused), and an answer only from the household
#:   of the person entitled to give it. An accepted offer's sale reaches
#:   every member household as the existing ``BAZAAR_LISTING_UPDATED``.
#:   **Fallback**: a seller's household below v_73 is sent nothing — the
#:   offer stays on the buyer's household, as before. Labelled "Offers
#:   reach sellers in other households".
#: * **v_74** (2026-10-30) — **"Ask the seller"**. A buyer with a writer
#:   seat in a listing's space asks its seller in a private 1:1 text thread
#:   about that listing (a ``dm`` conversation with
#:   ``conversations.bazaar_listing_id``, migration 0134). One new event,
#:   :attr:`~socialhome.domain.federation.FederationEventType
#:   .BAZAAR_THREAD_MESSAGE` (``space_id`` in the clear; ``listing_post_id``,
#:   ``buyer_user_id``, ``author_user_id``, ``message_id``, ``content``,
#:   ``reply_to_id``, ``created_at`` encrypted), sent to the other person's
#:   household ONLY over the space's own transport
#:   (``broadcast_to_space_members`` narrowed to that household: direct,
#:   ``SPACE_ROUTED`` across a relay, or the link-joined relay seat). Writers
#:   only, protected accounts never, blocks both ways, read-only 14 days
#:   after the listing ended. **Fallback**: none on the wire — a seller's
#:   household below v_74 is sent nothing, and the buyer's "Ask the seller"
#:   answers 409 ``SELLER_HOUSEHOLD_TOO_OLD`` (the SPA says the seller's
#:   household needs an update). Labelled "Ask the seller about a listing".
#: * **v_75** (2026-10-30) — **A listing's questions and answers**. The
#:   seller publishes up to 10 short questions with their answers on a
#:   listing (``bazaar_listing_faq``, migration 0135), often taken from an
#:   "Ask the seller" thread and reworded; an entry never names the asker.
#:   One new event,
#:   :attr:`~socialhome.domain.federation.FederationEventType
#:   .BAZAAR_LISTING_FAQ_UPDATED` — ONE entry per event (a delta: added,
#:   edited or removed), ``space_id`` in the clear; ``listing_post_id``,
#:   ``entry_id``, ``rev``, ``position``, ``removed``, ``question`` (≤ 200)
#:   and ``answer`` (≤ 500) encrypted — from the seller's household to every
#:   member household (``broadcast_to_space_members``: direct,
#:   ``SPACE_ROUTED`` across a relay, the link-joined relay seat; never a
#:   GFS). The receiver takes it only for a listing it holds in that space,
#:   still active, whose seller holds a writer seat on the sending
#:   household; newer ``rev`` wins, a removal is final, ≤ 10 live entries.
#:   The §25.6 ``bazaar`` sync record carries the entries (a late joiner
#:   gets them), so v_75 is a sync line (``SYNC_RECORD_LINES``).
#:   **Fallback**: a member household below v_75 is sent nothing — its
#:   people see the listing without questions and answers, as before.
#:   Labelled "Questions and answers on listings".
#: * **v_76** (2026-10-31) — **Group games (tables), the roster**. An app
#:   session may now seat 2–30 people (a *table*; up to the app's own
#:   ``players.max`` when opened by picking people — owner decision D2).
#:   The host household (*hub*, fixed for the table's
#:   life) keeps the roster and is the only household the others talk to
#:   about it. No new event type: new sealed ``APP_SESSION`` verbs —
#:   ``group_invite`` (hub → an invitee's household, one person),
#:   ``group_join`` / ``group_leave`` (a player's household → hub; a leave
#:   before joining is a decline), ``group_seat`` (hub → the joiner's
#:   household), ``group_roster`` (hub → seated households, at most one
#:   per 5 s per table), ``group_start`` / ``group_close`` (hub → every
#:   household at the table; also the host person's command to the hub
#:   when the host person lives elsewhere after a hand-over) and
#:   ``group_remove`` (host person → hub). The hub's messages carry one
#:   table snapshot (``rev``, state, host seat, players range, note,
#:   expiry, roster ``[{seat, instance, user, name, household, state}]``);
#:   a receiver keeps a snapshot only from the table's hub and only when
#:   newer. Who else was invited never travels. Blocks and children's
#:   rules are enforced by each player's own household (it hides the table
#:   or takes its person out with an ordinary leave); the hub is never
#:   told. **Fallback**: none on the wire — a household below v_76 is
#:   never offered a seat (the invite sheet marks its people, an open
#:   naming one answers 409 ``APP_GROUP_HOUSEHOLD_TOO_OLD``); its 1:1
#:   games are untouched. Not space-scoped, no sync stream change.
#:   Same version (unreleased then): ``group.final`` marks a game's last
#:   message — the hub ends the table ``finished`` after numbering it,
#:   and a copy that ended ``finished`` still takes that one message.
#:   Labelled "Games for groups of players".
#: * **v_77** (2026-10-31) — **Games in a space (space tables)**. A member
#:   opens a group game *in a space* and any member may take a seat (up to
#:   30); the host person presses Start, a two-player table starts when the
#:   second seat fills. The space's "Games allowed here" list
#:   (``SpaceFeatures.allowed_apps``, ≤ 20 app ids, migration 0137) rides
#:   the authority-signed ``SPACE_CONFIG_CHANGED`` / ``_CATCH_UP`` features;
#:   the owner, admins and moderators choose; empty by default. Two new
#:   events: ``SPACE_APP_TABLE`` — the table's *card* (``table_id``,
#:   ``rev``, app, host, note, players, seats taken, state, expiry,
#:   ``announce``), upsert by ``rev``, from the host household to the member
#:   households holding a writer seat only; and ``SPACE_APP_SESSION`` —
#:   the ``group_*`` verbs of a space table between its host household and
#:   ONE player's household over the space's own transport (direct,
#:   ``SPACE_ROUTED``, the link-joined relay seat), so households that
#:   aren't paired play (space membership + Join is the consent, D7).
#:   ``space_id`` is the only routing field of both; never a follower-only
#:   household, never a GFS, never a global space. Not in the §25.6 sync
#:   stream. **Fallback**: a member household below v_77 is sent no card
#:   and no seat; an older admin household's config edit (no
#:   ``allowed_apps`` key) leaves the list as it is. Labelled "Games in a
#:   space".
#: * **v_78** (2026-11-01) — **App engines; the first: the gift draw**
#:   (Gift draw / Wichteln / Lootjes trekken / Père Noël secret / Amigo
#:   invisible). An app declaring ``engines: ["draw"]`` asks Social Home to
#:   draw names at a table (3–30 people); each participant's household does
#:   its part unattended (``app_engines/draw``): person seeds and
#:   deterministic onions, a signed mixing chain of per-entry hashes (a
#:   round broken on purpose names who broke it, to every household), the
#:   circle ordered by a commit-reveal of every household, card commitments
#:   before any card,
#:   key-private 1 KiB cards, couples checked by each giver's household,
#:   signed completion, and a new round only on a proven complaint, a public
#:   void, fewer people or the organiser's visible "Draw again". No new
#:   event type: ONE sealed ``APP_SESSION`` verb, ``engine``, carrying
#:   ``{engine: "draw", engine_suite: "x25519-hkdf-aesgcm256", step, gen,
#:   round, …}`` between the table's hub and each participant household
#:   (picked tables over the pairing, space tables over
#:   ``SPACE_APP_SESSION``); a receiver takes it only for an engine it has,
#:   a suite of it, and a table whose app (as installed here) declares it.
#:   The result shows only in Social Home's own sheet — never to the app.
#:   **Fallback**: none on the wire — a table with a household below v_78
#:   can't start a draw (409 ``APP_DRAW_HOUSEHOLD_TOO_OLD``); a receiver
#:   drops ``engine`` steps from a household below it. Not space-scoped, no
#:   sync stream change. Labelled "Gift draws".
#: * **v_79** (2026-11-02) — **Space gallery edits**. A space photo's
#:   caption, day taken and album (another album of the same space) change
#:   in place: one new event, ``SPACE_GALLERY_ITEM_UPDATED`` —
#:   ``{id, album_id, caption, taken_at, actor_user_id}``, the item's whole
#:   editable state (≤ 1 KB), sealed like every space event, to the member
#:   households only (``broadcast_to_space_members``; ``SPACE_ROUTED``
#:   across a non-member relay; never a GFS). Who may: the uploader or a
#:   space owner / admin / moderator — the receiver checks the named actor
#:   against its own roster copy and its own copy of the item. The §25.6
#:   ``gallery`` record already carries the three fields; a v_79 receiver
#:   now takes the **host's** values for an item it holds (sync line 79,
#:   one full stream for a household crossing it). **Fallback**: a member
#:   household below v_79 is sent nothing; the edit reaches it with the
#:   host's sync once it upgrades. Labelled "Edit photos in a space".
#: * **v_80** (2026-11-06) — **Space pictures through the GFS media cache**.
#:   A space post, calendar event (its new / changed cover) or gallery item
#:   sent to a member household seated from an invite link
#:   (``InstanceSource.SPACE_SESSION`` — reached only through a GFS relay,
#:   too small for the bytes) carries a ``media_refs`` descriptor INSIDE its
#:   encrypted payload: ``{"<local filename>": {blob_id, suite, epoch, size,
#:   scope, addr_suite}}`` — ``blob_id`` the GFS's scope-bound ``sm1``
#:   address — one entry per file of the item (``record_media_urls``, ≤ 16;
#:   a receiver drops entries for files it doesn't show). The author's
#:   household seals each file once (``space_media_seal``: HKDF of the
#:   epoch's content key, deterministic nonce, suite ``aesgcm-256-pad-det``;
#:   only files that are the space's own content) and uploads it once per GFS
#:   whose signed ``space_media`` capability lists the scope
#:   (``PUT /gfs/media/{blob_id}``, the scope only in the signed claim); the
#:   reader fetches ``GET /gfs/media/{blob_id}`` over its cookie-less GFS
#:   session, checks the address with the scope id it knows, decrypts and
#:   stores the file write-once under ITS OWN name for it (``sg-`` hash of
#:   space, delivering household, item and file name; the item's reference is
#:   rewritten) (``space_media_refs``, migration 0142, each
#:   row bound to the item that introduced the file). The §25.6 ``posts`` /
#:   ``calendar`` / ``gallery`` records streamed to such a member carry the
#:   same descriptor (sync line 80). No ``SPACE_MEDIA_BLOB`` push is queued
#:   to a v_80 link-joined member (live), nor to ANY link-joined requester of
#:   a §25.6 catch-up (the relay refuses those bytes whatever the version).
#:   **Since v_92 (one member path):** such a member is pushed like every
#:   member again — as v_87 relay frames or JSON chunks — and the media
#:   outbox skips a push only while its GFS is known to hold the file.
#:   Followers of a global space get the descriptor in the relayed post's
#:   inner under the author's own separate signature (``media_refs_sig``,
#:   suite ``ed25519``; taken only when it verifies) — gated on the GFS's
#:   signed ``space_media`` capability, not this version. **Fallback**: a link-joined member
#:   household below v_80 gets no descriptor; live it keeps the old
#:   ``SPACE_MEDIA_BLOB`` push, which the relay carries only for small
#:   files, and its catch-up gets no pictures — its people see posts without
#:   the pictures that did not fit. Labelled "Pictures in a space for members
#:   who joined by link".
#: * **v_81** (2026-11-07) — **Binary media over HTTPS**. A media chunk
#:   (``SPACE_MEDIA_BLOB`` / ``DM_MEDIA_BLOB``) to a CONFIRMED direct peer
#:   with an inbox URL and no open ``fed-media-v1`` channel is POSTed to
#:   the SAME inbox URL as one binary body — ``\x00SHM`` magic, a frame
#:   suite byte, then the ``fed-media-v1`` frame — instead of the
#:   base64-in-JSON envelope: the signed envelope header (routing fields
#:   only in plaintext) + the AES-256-GCM-sealed chunk as raw bytes, bound by
#:   ``chunk_sha256`` in the signed, encrypted metadata, which also carries
#:   ``media_frame_suite`` (``fed-media-v1``, required over HTTPS and equal
#:   to the suite byte). The receiver tells it from JSON by the body alone,
#:   so Home Assistant's inbox relay (which rewrites ``Content-Type`` and
#:   drops custom headers) carries it unchanged. A 512 KiB chunk is
#:   ~513 KiB on the wire instead of ~933 KB. Same §24.11 inbox pipeline,
#:   same replay cache, same media handlers. **Fallback**: a peer below
#:   v_81 — and any failed POST — gets the JSON chunk as before; mesh
#:   (``SPACE_ROUTED``) and GFS-relay targets stay JSON. Not space-scoped,
#:   no sync stream change. Labelled "Lighter photo and file transfers".
#: * **v_82** (2026-11-07) — **Pictures in a space's pages reach every
#:   member**. A page's files are its cover and the ``api/media/`` pictures
#:   its body shows (``page_media_urls``; at most ``MAX_PAGE_FILES`` = 16 per
#:   version, for everyone). Pages are host-sequenced (v_48) and every
#:   household keeps the host's version byte for byte, so a page keeps the
#:   names the host chose — and on a MEMBER household those names never
#:   address the shared store: a page's file ``N`` is kept page-scoped as
#:   ``space_page_media_name(space, N)`` (``sp-``), mapped on read. A file a
#:   member household adds (a page proposal or a reviewed item) takes that
#:   household's ``sd-`` name on the host (the body rewritten to it; a file
#:   the page, its history or an open side shows keeps its name); the
#:   proposer ships it to the host alone. The host ships each version's new
#:   files (new against its whole history) and its open sides' files to
#:   every other v_82 member household (``SPACE_MEDIA_BLOB`` correlated by the
#:   page — a member takes a page's file from the host only), and describes
#:   the version and its sides to a link-joined v_82 member in one
#:   ``media_refs`` (kept page-scoped). The §25.6 ``pages`` records carry the
#:   descriptor and the host's catch-up ships every live page's files
#:   (version, history, sides) — sync line 82. **Fallback**: a member
#:   household below v_82 is sent no page file (its people see the page
#:   without the pictures it does not hold); a host below v_82 is shipped
#:   no proposal files. Labelled "Pictures in a space's pages".
#: * **v_83** (2026-11-07) — **Older space pictures come back on view**
#:   (space media on demand). A GFS keeps space blobs only as a cache (TTL,
#:   LRU). A reader that misses one on view asks that GFS
#:   (``POST /gfs/media/{blob_id}/wanted`` with the scope and a locator
#:   sealed for space key holders, :mod:`socialhome.space_media_hint`); the
#:   GFS asks ONE holder household over its socket (``space_media_request``,
#:   only a socket that listed ``space_media_serve`` in its hello): for a
#:   listed space its OWNER household only (member fallback is planned as a
#:   follow-up), for a private space's channel a seated household — to send
#:   the same deterministic
#:   ciphertext to ``PUT /gfs/media/serve/{ticket}``. The GFS pipes it to
#:   every waiting reader without storing it, or — fresh or repeatedly asked
#:   content — also keeps it in the cache (the holder's normal upload
#:   authorization). Neither side learns the other: the request names no
#:   reader, readers never see the holder. Large videos (≥ 1 MiB blob) are no
#:   longer uploaded eagerly toward link-joined readers at or above v_83
#:   (and followers on a GFS that proves ``on_demand``) — only on the first
#:   play. **Fallback**: a reader below v_83 never asks (a blob that left the
#:   cache stays missing for it, as before); a holder below v_83 never
#:   listed the label and is never asked; a link-joined reader below v_83
#:   keeps eager video uploads. No household-to-household event, no sync
#:   stream change. Labelled "Older space pictures come back on view".
#:   **Since v_92 (one member path):** the household side never counts a
#:   member as one that asks its GFS (that [v_83, v_92) window was dropped
#:   before release): a large video is lazy only where no member household
#:   reads the space through a GFS; the GFS path is for followers.
#: * **v_84** (2026-11-07) — **Ask to join a global space through the GFS**.
#:   A household that found a global space in a GFS directory and is not
#:   paired with its host gets the host's sealing keys from that GFS
#:   (``POST /gfs/spaces/{id}/contact``, signed, capability
#:   ``space_contact``; bound to the listed ``owning_instance`` end to end)
#:   and seals ``SPACE_JOIN_REQUEST_BOOTSTRAP`` (person, name, message) to it
#:   over ``POST /gfs/envelope``. The host files an ordinary pending request
#:   under the applicant's id (keeping the applicant's relay contact,
#:   migration 0143); its admins' answer goes back sealed (``…_ANSWER``) —
#:   an approval carries a single-use invite token the applicant redeems
#:   over the §D2b bootstrap leg, seating it as a ``space_session`` member
#:   like any member reached through the relay. **Fallback**: a host below
#:   v_84 drops the body; the applicant's request stays "Requested" until it
#:   expires (7 days), as an unanswered paired request does. Not space-sync
#:   relevant. Labelled "Ask to join a global space through the GFS".
#: * **v_85** (2026-11-08) — **file hashes in space content**. Every space
#:   item with files (posts, comments, calendar covers, gallery items, bazaar
#:   listings, moderation submissions) carries ``files`` (author file
#:   name → ``{h}``, SHA-256) + ``files_suite: "sha256"`` inside its
#:   encrypted payload, and so does each §25.6 record the host (or a
#:   delegated admin) streams — computed from its own copy, pre-v_85 content
#:   included. ``SPACE_MEDIA_BLOB`` carries ``h`` + ``h_suite``. A receiver
#:   stores a hashed file content-addressed (``sc-`` = H(space, h)) and
#:   refuses bytes that do not hash to ``h``. **Fallback**: the map reaches
#:   only v_85 households (``broadcast_to_space_members`` and the moderation
#:   submission leave it out below — a moderation release check refuses a
#:   key it does not classify); an older household keeps the sender-bound
#:   ``sd-`` names, as an unhashed item does here. Space-sync relevant
#:   (records carry ``files``): a line in ``SYNC_RECORD_LINES``. Labelled
#:   "Space pictures and files checked against their hash".
#: * **v_86** (2026-11-08) — **trusted file fills**. A household that holds
#:   a live space row whose hash map lists ``h`` takes the missing file
#:   ``sc(S, h)`` (bytes checked against ``h``, never replacing a file) from
#:   the row's author household or a TRUSTED one — the host, a delegated
#:   admin, a live ``admin`` or ``moderator`` seat (content authority) —
#:   and from nobody else; never for a deleted row. Unhashed files keep the
#:   owner-only fill (#1311); rows still come only from the host / a
#:   delegated admin. A trusted non-host household's replay
#:   (``SPACE_SYNC_RESUME`` / §319.6 resync) ships the hashed files of
#:   other people's rows to a v_86 requester (≤ 50 files / 32 MiB); its
#:   full §25.6 catch-up and a plain member household's ship only their
#:   own people's files. **Fallback**: a requester below v_86
#:   gets no helper fills (the host still fills; a v_85 receiver would take
#:   them, an older one stores them under a name no row shows); a helper
#:   below v_86 ships none. No sync-stream record change. Labelled
#:   "Admins and moderators fill in missing space pictures". Since v_92 a
#:   helper's replay ships only its own people's rows and files; other
#:   people's files ride only ``SPACE_MEDIA_WANTED`` (v_92 requesters), so
#:   no code gates on ``MIN_FOR_TRUSTED_FILE_FILLS`` any more (kept for
#:   history; the receiver's fill rule stands).
#: * **v_87** (2026-11-08) — **mesh-sized media through the GFS relay**.
#:   A ``SPACE_MEDIA_BLOB`` / ``DM_MEDIA_BLOB`` chunk to a household seated
#:   from an invite link (``space_session``) whose GFS proved the signed
#:   ``envelope_media`` capability goes as ONE binary ``\x00SHR`` body to
#:   ``POST /gfs/envelope``: the chunk's binary inbox body (``\x00SHM``, the
#:   v_81 frame) sealed to the recipient's key-wrap key (kem-suite byte,
#:   ``federation/gfs_relay_media.py``), padded to a size bucket, 512 KiB
#:   chunks (~517 KiB on the wire). The GFS pushes it unchanged as a binary
#:   WebSocket message to a socket whose hello listed ``envelope_media``; the
#:   receiver opens it and runs the inbox's §24.11 media tail. A relay reader
#:   whose GFS keeps no space media cache now gets the space's pictures this
#:   way instead of none. **Fallback**: a peer below v_87, or a GFS without
#:   ``envelope_media``, gets JSON chunks of ``RELAY_JSON_CHUNK_BYTES``
#:   (96 KiB), which fit the JSON relay's envelope cap. Not space-scoped, no
#:   sync-stream change. Labelled "Members reached through a GFS get pictures
#:   in full-size pieces". **Large space events ride the same frame**
#:   (owner decision 2026-11-13: a household behind a GFS keeps size parity
#:   with local federation; no new version — v_81..v_94 ship together): a
#:   space event whose sealed envelope does not fit a JSON envelope on the
#:   relay (~191 KiB) — a large page, a pending item, a §25.6
#:   ``space_sync_chunk`` holding one — goes to a household reached only
#:   through a GFS (relay seat or mailbox) as ONE such frame: the same event
#:   type, signature, encryption and ``msg_id``, the payload JSON as the
#:   frame's bytes (``FederationService.relay_event_frame``). The receiver
#:   takes a framed event of ``SPACE_SESSION_ALLOWED_EVENT_TYPES`` and runs
#:   every §24.11 step on its real payload. A framed sync chunk carries its record's
#:   ciphertext raw (``federation/relay_event_body.py``), so ONE bound holds
#:   live and by sync: a payload over 515,998 bytes (~503 KiB: the frame's
#:   bound less a chunk's wrapper) is refused at the sender, and a page or
#:   description that large with 413 where it is saved; so is a large event to a peer below
#:   v_87 or through a GFS without ``envelope_media`` (WARNING, never
#:   queued).
#: * **v_88** (2026-11-08) — per-space GFS mailboxes (GFS redesign PR 2,
#:   #1333). Never released: v_89 replaced it before any release, so no
#:   household speaks it and nothing gates on it any more.
#: * **v_89** (2026-11-09) — **one GFS mailbox per household, reachable by
#:   every member** (GFS redesign PR 3). A household that reaches a space
#:   through a GFS owns ONE anonymous mailbox at that GFS, shared by every
#:   space it reaches there (owner decision 2026-11-09). Each household
#:   signs a member key card (``{instance_id, identity_pk, keywrap_pk,
#:   keywrap_sig, proto_version, rev, mailbox | null, sig_suite, sig}``) and
#:   gives it to the host once — in the sealed redeem / ACK, else
#:   ``SPACE_MEMBER_CARD``. The host passes the cards on to writer-seat
#:   member households (every seat since v_96) in ``SPACE_MAILBOX_DIRECTORY`` (a bounded
#:   snapshot to a newcomer, deltas after). A member seats a carded
#:   household lazily, so ANY member's fan-out reaches its mailbox, and a
#:   GFS-reached household takes a mailbox frame only from a sender whose
#:   card it holds for that space. The directory flags GFS-reached
#:   households (``gfs_reached``): a paired or mesh member connected to
#:   that GFS mints its own ONE mailbox there too, so a GFS-only member
#:   reaches it with the host offline. A member with no connection to that
#:   GFS goes through the host as a three-hop ``SPACE_ROUTED`` sealed to
#:   the target's key-wrap key. **Fallback**: a peer below v_89 gets no card,
#:   no directory and no mailbox; the host keeps today's instance-addressed
#:   relay to it. No sync-stream record change. Labelled "Every member
#:   reaches households that reach a space through a GFS".
#: * **v_90** (2026-11-09) — **one GFS publish mode: always anonymous**
#:   (owner decision 2026-11-09, BREAKING, no compat path). The trusted /
#:   strict ``SpaceFeatures.gfs_publish_mode`` is gone, with the identified
#:   ``POST /gfs/member-publish`` and ``POST /gfs/channels/publish``, the
#:   ``publish_mode`` on both epoch notices, the channel cert and the
#:   identified space-media upload kinds. A seed holder delivers the
#:   per-epoch writer group key (``writer_key``, unchanged shape) in EVERY
#:   publicly readable space and the channel writer key in EVERY private
#:   channel grant — only to a v_90 household holding a publishing scope —
#:   and a member publishes ANONYMOUSLY or not at all. **Breaking**:
#:   households below v_90 can no longer publish over the GFS; their posts
#:   still reach members directly and followers via the host relay. No
#:   sync-stream record change. Labelled "Posting over a GFS without naming
#:   the household".
#: * **v_91** (2026-11-10) — **one upload for many GFS mailboxes**. A space
#:   event whose final bytes are the same for every member household
#:   seated behind one GFS (``space_session`` mailbox seats) goes up ONCE
#:   to ``POST /gfs/envelope/multi`` with the list of mailbox ids, when
#:   that GFS proves the signed ``envelope_multi`` capability. The body is
#:   sealed once under a fresh random key wrapped to each recipient
#:   mailbox's key-wrap key (``mr-wrap-aesgcm-256``,
#:   ``federation/multi_recipient.py``); its inner
#:   envelope is signed by the sender and lists one audience tag per
#:   intended household (``to_instance = "*:" + tags``). Only
#:   ``MULTI_EVENT_TYPES`` are grouped; single-recipient items stay
#:   individually sealed. **Fallback**: a member below v_91, a GFS without
#:   ``envelope_multi``, a group of one or a failed upload gets today's
#:   per-recipient mailbox frame. Not space-scoped, no sync-stream record
#:   change. Labelled "Space updates reach households behind a GFS in one
#:   upload".
#: * **v_92** (2026-11-10) — **older space pictures arrive when a member
#:   opens them**: the new event ``SPACE_MEDIA_WANTED`` ``{space_id, files:
#:   [{item, name}]}`` (≤ 50 entries, ``name`` the ``sc-`` content name). A
#:   member household that views a hashed file of a live item it holds but
#:   whose bytes never reached it asks the space's host, then — after a
#:   fixed wait — one trusted (admin / moderator) household at a time, at
#:   most three providers; each answers with ordinary ``SPACE_MEDIA_BLOB``
#:   pushes under the v_86 file gate and a per-(requester, space) budget
#:   (``services/space_media_wanted.py``). It replaces the never-released
#:   v_87 relay media refill, and a member's v_83 GFS on-demand ask is kept
#:   only for a file it holds under a non-content (``sg-``) name. Every hashed file is stored under its content name on
#:   every path (GFS-described ones too), which changes how a receiver
#:   names streamed records' files — a ``SYNC_RECORD_LINES`` entry. With it
#:   (no wire change): a full catch-up ships the files of the last 30 days
#:   only, at most 200 per stream, to every member alike (GFS-reached
#:   too), and a resume reaches back at most 30 days; while a space's host
#:   does not answer a round's BEGIN, the member asks ONE trusted helper
#:   for the existing ``SPACE_SYNC_RESUME`` (its own people's rows + hashed
#:   fills). Also with it (``MIN_FOR_SYNC_ITEM_STATE``, same sync line):
#:   the host's §25.6 stream carries the item state a lost live event
#:   leaves behind — poll ``votes``, schedule ``responses`` /
#:   ``finalized_slot_id``, calendar ``rsvps``, post ``reaction_stamps``,
#:   bazaar ``bids``, a held comment's newer edit, and the new ``timetables_deleted``
#:   resource; a v_92 receiver takes them from the host only and keeps its
#:   own people's votes, answers, RSVPs, reactions and bids (bar what the
#:   live rule lets another household change). Answers and RSVPs are last
#:   writer wins (``responded_at`` / ``updated_at``, ``responses_at`` /
#:   ``rsvps_at``: the host's read time), reaction stamps pass the live
#:   skew + emoji rules, and every list is capped so one record fits one
#:   chunk (``votes_partial`` / ``responses_partial`` / ``rsvps_partial``:
#:   a cut list deletes nothing). A requester below v_92 is sent the older
#:   record shapes.
#:   **Fallback**: a provider below v_92 is skipped (the file waits for the
#:   §25.6 catch-up); a helper below v_92 is never sent a resume (no
#:   helper at v_92: wait for the host); a v_83–v_91 relay reader still
#:   asks its GFS. Space-
#:   scoped. Labelled "Older space pictures arrive when you open them".
#: * **v_93** (2026-11-11) — **reactions on space posts reach every member
#:   household** (owner decision 2026-11-11). New event
#:   ``SPACE_POST_REACTION`` ``{space_id, post_id, user_id, emoji, action,
#:   at}``, fanned out by the reactor's household with
#:   ``broadcast_to_space_members`` (paired, mesh, mailbox seat — it rides a
#:   v_91 multi frame). ``at`` is the reaction's own stamp: a receiver
#:   applies it only over an older stamp for that (post, user, emoji) — the
#:   v_49 stamps of migration 0075 — so apply is order-independent, a
#:   re-delivery is a no-op and a late add never brings back a removal; the
#:   same stamp rides the v_49 ``space_item``, so a household that gets both
#:   applies one. The reactor must hold a live writer seat on the sender, or
#:   a follower seat there while ``allow_subscriber_react`` is on. A person
#:   holds five reactions per post (receivers show the five newest by
#:   stamp; no post-wide emoji cap); a sender queues only the latest toggle
#:   per reaction. A missed one heals from the host's v_92
#:   ``reaction_stamps``; a removal travels only as its stamp, kept 30 days
#:   (no sync change).
#:   **Fallback**: a member household below v_93 is skipped — it keeps
#:   showing only its own people's reactions (plus the host's on a
#:   catch-up). Space-scoped. Labelled "Reactions on space posts reach
#:   every household".
#: * **v_94** (2026-11-12) — **one merge rule for changes to existing space
#:   items** (owner decision 2026-11-12; ``domain/item_merge.py``): a stamp
#:   per (item, author[, key]), the newest wins, a removal is kept as a
#:   stamp. Poll votes move onto it: ``SPACE_POLL_VOTE_CAST`` gains ``at``
#:   (the stamp the voter's household wrote with the selection; additive,
#:   sent to every member household). Once a household has applied a
#:   poll's close no vote or retraction counts there, whatever its stamp;
#:   ``SPACE_POLL_CLOSED`` is unchanged (no stamp, it only turns on). The
#:   §25.6 ``polls`` record toward a v_94 requester carries
#:   ``vote_stamps`` (``{voter: [stamp, [option_id, …]]}``, ≤ 1000 voters)
#:   in place of ``votes``: merged per voter while the poll is open; once
#:   it is closed on the host, the host's votes are what every household
#:   shows for other households' people (migration 0146). Sync line 94.
#:   **Fallback**: a vote from a household below v_94 carries no
#:   ``at`` and is stamped with its envelope's timestamp (so it is ordered
#:   by when it was sent, never dropped); a requester below v_94 keeps
#:   getting the ``votes`` list; a host below v_94 sends ``votes``, which a
#:   v_94 receiver applies as before v_94 (it replaces everybody's votes
#:   but its own people's). Space-scoped. Labelled "Poll votes count the
#:   same in every household". Ships in the same build (no new version,
#:   v_81..v_94 ship together): **the signing seed reaches an admin on every
#:   path** (owner decision 2026-11-15) — ``SPACE_ADMIN_KEY_SHARE`` joins the
#:   seat vocabulary (never a multi frame), so an admin household reached
#:   only through a GFS holds the seed like a paired one
#:   (:data:`FederationCapability.MIN_FOR_RELAY_ADMIN_KEY_SHARE`); the
#:   receiver takes it only with a live admin seat of its own; the owner
#:   host refuses seed-signed roster gossip from anyone else that keeps or
#:   sets an admin seat (only the owner makes admins); an admin's
#:   ``authority_epoch_echo`` carries ``seed_held`` so a lost share is
#:   re-sent. **Fallback**: a link-seated admin below v_94 is skipped
#:   (WARNING) and acts through the host.
#:   same in every household". Also in this batch: ONE space cover / icon
#:   cap for every member; an over-cap image is refused from a sender at
#:   ``MIN_FOR_CAPPED_SPACE_IMAGES`` (v_81, the first unreleased line) and
#:   re-encoded from the released v_80 line; the host repairs a member's
#:   roster only on a ``roster_digest`` mismatch (``MIN_FOR_ROSTER_DIGEST``,
#:   v_81). Wire otherwise unchanged.
#: * **v_95** (2026-11-21) — **signed sync pages** (``docs/protocol/
#:   sync-pages.md``, Phases 2 and 3): the space authority signs a commitment to
#:   the space's state (256 bucket hashes under one root, suite
#:   ``sha256-b256-c1``, authority event ``space_sync_page``). A
#:   ``SPACE_SYNC_BEGIN`` carries ``page`` (the page the requester holds);
#:   the new :data:`FederationEventType.SPACE_SYNC_PAGE` carries the page
#:   with its full vector, sealed under the space content key — pushed by
#:   the signer to every member household at most hourly (one multi upload
#:   per GFS), and sent to one household whose BEGIN names an older page
#:   than the last pushed one; only to households at v_95. Members store
#:   the newest page and tell whether they are behind, also while the host
#:   is offline; the BEGIN's ``buckets`` asks the acting host for bucket
#:   listings (``__listing__`` chunks before the sentinel). Phase 3: while
#:   no host answers, the same BEGIN to any member household at v_95 adds
#:   ``rows: true`` and ``have`` (leaf prefixes), and the member ends its
#:   stream with the listings and ``__rows__`` of the buckets it holds
#:   unchanged — every row verified against the signed page. One new event
#:   type (v_95 was never released), no record change, no
#:   ``SYNC_RECORD_LINES`` entry.
#:   **Fallback**: a household below v_95 is sent no page (the fan-out's
#:   ``min_proto_version``); a provider below v_95 sends none and the
#:   requester's status keeps the v_94
#:   rules. Not space-scoped. Labelled "Space sync status, even without the
#:   host".
#: * **v_96** (2026-11-23) — **subscriber seats** (``docs/protocol/
#:   spaces.md`` "Followers (v_96)", principles sign-off "members know who
#:   follows"): a follower is a member with the read-only ``subscriber``
#:   role on every path — the same roster, gossip and delivery as any
#:   member; a follow is an auto-approved join. A writer cert gains a
#:   signed ``reader`` field (a follower that may comment or react), and
#:   the follower switches decide what a reader cert may carry. Global
#:   spaces use the opaque channel for members and followers alike; the
#:   member directory serves a follower household like a member's (its
#:   card to the host, the directory to it), so its traffic rides the GFS
#:   mailboxes. No new event type. Breaking — no follower back-compat.
#:   **Fallback**: a peer below v_96 cannot follow and is issued no reader
#:   cert (it could not verify one: the signature covers ``reader``); a
#:   follower household below v_96 gets no cert and no writer key. A
#:   member household below v_96 refuses a follower's relayed comment or
#:   reaction. Also at v_96 (``MIN_FOR_SESSION_SYNC_REFUSAL``): a
#:   household seated from an invite link takes the host's capacity
#:   refusal of its sync BEGIN (``SPACE_SYNC_DIRECT_FAILED``, at most one
#:   per space per 10 min); an older one gets silence, as before.
#:   Space-scoped. Labelled "Follow spaces with one seat on every path".
#: * **v_96** (2026-11-23) — **moment reach** (``docs/protocol/momentum.md``,
#:   "Reach"): a person chooses how far their moments go (1–5 hops, default
#:   3, capped by the household's ``moments.reach_max``; a protected account
#:   stays at 1). The reach rides inside the encrypted ``MOMENT_CREATED`` /
#:   ``MOMENT_DELETED`` payload under the origin signature: reach 1 is the
#:   v_38 ``no_relay`` mark (``moment-origin:v2:``), reach 2 / 4 / 5 a
#:   ``reach: N`` field (``moment-origin:v3:`` = the v1 fields plus
#:   ``reach``), reach 3 nothing new (v1, byte for byte). Deletes carry the
#:   same mark (a protected account's delete is now ``no_relay``, never
#:   relayed). Relays forward only while ``hop < reach`` (at most
#:   ``MOMENT_MAX_HOPS`` = 5, also the viewer's ``moments.max_hops`` 1–5,
#:   default 3; ``MAX_RETURN_TOKENS`` = 4; a relay's return token keeps its
#:   own hop and the moment's reach, so the per-source reaction rate applies
#:   to a last-hop neighbour and a truncated chain dies at the first relay);
#:   a hop-4 / hop-5 copy (create, delete, totals)
#:   goes only to a v_96 household that looks that far — the additive
#:   ``moment_look_hops`` field of ``INSTANCE_CAPABILITIES_UPDATED`` (the
#:   widest ``max_hops`` of its non-protected people, said as at least 3,
#:   re-sent on change, from a directly paired household only, kept
#:   in memory by the receiver and re-learned after its restart by asking
#:   every v_96 peer for its capabilities, ``INSTANCE_RESYNC_REQUEST``
#:   scope ``capabilities``; not heard = no hop-4–5 copy, decision C).
#:   Relays clamp a relayed copy's hop to ≥ 2, relay a closer
#:   copy at most once more (a wave toward lookers never uses up the wave
#:   to every household), pass totals on only for a moment they relayed
#:   or hold within its reach, and queue relayed creates / totals under an
#:   outbox key evicted first. No new event type, no record change, no
#:   ``SYNC_RECORD_LINES`` entry (no sync stream carries moments).
#:   **Fallback**: a household below v_96 is never sent a reach-2 moment,
#:   its delete or its totals, nor a relayed copy carrying ``reach``; reach
#:   1 keeps the v_38 ``no_relay`` gate; reach 4–5 goes to every paired
#:   household (an older one relays it verbatim up to hop 3; an older one
#:   further away can't verify the v3 bytes and drops it); an older
#:   household gets no hop-4–5 copy and ignores ``moment_look_hops`` (its
#:   upgrade resync asks for it once it reaches v_96). Not space-scoped. Labelled "Choose how far
#:   your moments go".
#: * **v_97** (2026-11-27) — **space items** (``docs/protocol/
#:   space-items.md``, owner-approved design 2026-11-27): every content
#:   change travels as one sealed, author-signed item (v2 inner,
#:   ``space-item-author:v2:``; host statements — roster, bans, config,
#:   keys — stay on the guaranteed per-household path by design),
#:   received through one door (``SpaceItemDispatch``) that runs the same
#:   gates and handler as the event it replaces. New event types
#:   ``SPACE_ITEM`` (a mesh space's item to a member household) and
#:   ``SPACE_MENTION_NOTE`` (the same item to a mentioned household). A GFS
#:   space carries its items only on its channel (GFS capability
#:   ``channel_ring``). An item stores the very rows its event stores (no
#:   page suite bump); v_97 is a ``SYNC_RECORD_LINES`` entry because a GFS
#:   space's streamed records now carry their files' descriptors.
#:   **Fallback**: a member household below v_97 gets the legacy event
#:   (``broadcast_to_space_members`` splits the audience); the legacy
#:   fan-out stays until a minimum-version floor exists (none today).
#:   Space-scoped. Labelled
#:   "Space content travels as one space item". Same release (owner
#:   2026-11-28): households met only through a GFS and seated together in
#:   a shared space may open a direct WebRTC link on demand (its RTC
#:   signalling as sealed events through the relay), used for single-reader
#:   file fetches (``MIN_FOR_DIRECT_SEAT_LINK``); a v_96 seat keeps the GFS.
#:   A file in pieces (> 8 MiB) may come over such a link piece by piece
#:   (``MIN_FOR_DIRECT_PIECES``: a ``piece`` request on
#:   ``SPACE_MEDIA_WANTED``, the sealed piece + its proof back as
#:   ``SPACE_MEDIA_BLOB`` chunks); an older holder is not asked for one.
#: * **v_98** (2026-11-29) — **direct links without a seat** (owner-approved
#:   design D2 2026-11-29, ``docs/protocol/media.md``): two member households
#:   of a space that reach each other only over the mesh (no row for each
#:   other) may hold a direct link. No row, no new event type: the RTC
#:   offer / answer / ICE travel as ordinary ``SPACE_ROUTED`` inners (sealed
#:   to the target's ephemeral key, origin-signed), and the link carries
#:   only one-hop ``SPACE_ROUTED`` envelopes (``[origin, target]``). Every
#:   routed leg to a v_98 target carries ``sent_at`` bound into its AEAD
#:   (±300 s, the replay fix).
#:   Answers to a direct file request are sealed under a per-request reply
#:   key (``reply_key_suite``) when the holder holds no row for the reader.
#:   **Fallback**: a household below v_98 (by its mesh claim) is never
#:   dialled; its files keep the mesh route. Space-scoped. Labelled "Files
#:   directly between unpaired space members".
#: * **v_99** (2026-12-02) — **mesh hardening** (no new event type, no new
#:   row, no migration). Labelled "Safer message routing between households"
#:   (slug ``safer_routing``) — one label for every v_99 mesh-hardening
#:   item; not in the per-space banner. Items:
#:
#:   - ``MIN_FOR_ROUTED_RETRY_BOUND`` — a routed retransmit carries its
#:     ``retry_of`` box only to a target at v_99, and always binds it into
#:     the body's AAD (``|retry_of=<id>``), so a relay on both paths that
#:     strips the box leaves a body that does not open; the target claims
#:     route ids per origin (``routed:<origin>:<route_id>``), so a household
#:     that learned a route id as a relay cannot pre-claim it. **Fallback**:
#:     a target below v_99, or of unknown version (no row, no mesh claim),
#:     gets no ``retry_of`` at all (#1467 never shipped in a release), so a
#:     relay-on-both-paths duplicate stays possible there, as in every
#:     release so far.
#:   - ``MIN_FOR_ROUTE_QUEUED_NACK`` — a relay whose own leg of a flagged
#:     (``hop_nack``) envelope was only QUEUED (429 / throttle / outbox / GFS
#:     ``202``) walks ``SPACE_ROUTE_STALE`` with ``reason="hop_queued"``
#:     back to the origin, which keeps its pending record for the queue's
#:     life — so the target's late signed stale nack still re-routes and
#:     retransmits instead of being dropped. **Fallback**: a hop below v_99
#:     is never sent one (the nack ends there); the origin keeps its
#:     route-cache window and a late nack heals only by §25.6 sync, as
#:     before.
OURS: int = 99


class FederationCapability:
    """Named ``proto_version`` thresholds for sender-side gating.

    Callers reference these constants instead of magic numbers so the
    intent of each gate is searchable. Adding a feature: append a new
    constant whose value equals the ``proto_version`` that introduced
    it, and document it in ``docs/protocol/capabilities.md``.
    """

    #: Minimum proto_version where event payloads carry ``tz``. Senders
    #: include the field unconditionally (the receiver defaults to UTC
    #: at any version), so this constant is informational — kept as a
    #: worked example of how the next feature should be wired.
    MIN_FOR_CALENDAR_TZ = 2

    #: Minimum proto_version where ``DM_MESSAGE`` may carry the media-
    #: attachment fields (``file_name`` / ``mime_type`` /
    #: ``file_size_bytes`` / ``media_blob_id``) AND where the receiver
    #: knows how to handle the follow-up ``DM_MEDIA_BLOB`` event.
    #: Sub-v_3 peers fall back to a synthesised ``type='text'`` message
    #: ("📎 cat.jpg — sender needs to upgrade…") so the bubble still
    #: carries useful information instead of vanishing — see the
    #: :mod:`socialhome.federation.compat.dm_media_v3` transform.
    MIN_FOR_DM_MEDIA_SYNC = 3

    #: Minimum proto_version where the receiver knows
    #: :data:`FederationEventType.LOCAL_HOME_LOCATION_CHANGED`.
    #: Senders gate the broadcast on this; pre-v_5 peers are skipped
    #: silently (they'll learn the coords on next re-pair or via the
    #: peer-accept body if the operator unpairs / re-pairs).
    MIN_FOR_HOME_LOCATION_BROADCAST = 5

    #: Minimum proto_version where the issuer knows the
    #: ``SPACE_INVITE_TOKEN_REDEEM`` family + the multi-hop
    #: ``_ROUTED`` variants + ``SPACE_FIND_ROUTE`` route discovery.
    #: No fallback — the coordinator 422s the SPA on sub-v_6 issuers
    #: rather than waste the 10 s timeout. The receiver-side guard
    #: also doubles as protection against pasting a code minted by
    #: an instance that's been downgraded since.
    MIN_FOR_SPACE_INVITE_REDEEM = 6

    #: Minimum proto_version where the receiver registers a handler
    #: for :data:`FederationEventType.SPACE_KEY_EXCHANGE_REKEY`. Sub-
    #: v_7 peers silently drop the new event and stay on their cached
    #: epoch key, which means they fail-decrypt every subsequent post
    #: encrypted under the rotated epoch. The host emits unconditionally
    #: — gating on this constant would silently revert forward
    #: secrecy.
    MIN_FOR_SPACE_KEY_REKEY = 7

    #: Minimum proto_version where the receiver knows
    #: :data:`FederationEventType.SPACE_MEMBER_ROLE_CHANGED`. Sub-v_8
    #: peers silently drop the event and keep showing the
    #: pre-change role until a §25.6 sync refresh. Best-effort —
    #: a stale role badge is benign.
    MIN_FOR_REMOTE_MEMBER_ROLE = 8

    #: Minimum proto_version where the host knows
    #: :data:`FederationEventType.SPACE_REMOTE_ADMIN_KICK`. Sub-v_9
    #: hosts silently drop the kick command; the actor sees their UI
    #: succeed but the host never applies the change. Operators must
    #: upgrade hosts together with members.
    MIN_FOR_REMOTE_ADMIN_KICK = 9

    #: Minimum proto_version where the receiver knows
    #: :data:`FederationEventType.BAZAAR_LISTING_CREATED`. Sub-v_10
    #: peers silently drop the event and only see the wrapper post's
    #: caption — the listing details (price, photos, mode, status)
    #: never reach them. Best-effort: gating skips the send to older
    #: peers so they never see broken-looking partial data; they just
    #: see the post like today.
    MIN_FOR_BAZAAR_LISTING = 10

    #: Minimum proto_version where the receiver knows
    #: :data:`FederationEventType.BAZAAR_LISTING_UPDATED`. Sub-v_11
    #: peers silently drop status updates; their UI keeps showing
    #: "active" for a listing the seller marked sold/expired/cancelled
    #: until the next §25.6 catch-up sync repairs it. Best-effort.
    MIN_FOR_BAZAAR_STATUS = 11

    #: Minimum proto_version where the receiver knows
    #: :data:`FederationEventType.BAZAAR_BID_PLACED` /
    #: :data:`BAZAAR_OFFER_ACCEPTED`. Sub-v_12 peers don't see
    #: cross-household bids — a remote bidder's local UI shows their
    #: own bid, but the seller's host never receives it so the seller
    #: can't accept / mark sold. Best-effort gating.
    MIN_FOR_BAZAAR_BIDS = 12

    #: Minimum proto_version where the provider knows how to handle
    #: ``SPACE_SYNC_BEGIN {prefer_direct: false}`` (Part C HTTPS
    #: fallback). Sub-v_13 providers accept the BEGIN but never start
    #: streaming because their ``_handle_space_sync_begin`` only acted
    #: on ``prefer_direct=True``. The requester-side
    #: ``_handle_space_sync_direct_failed`` gates the relay retry on
    #: this so an older peer just doesn't get the fallback — direct
    #: works against them as before (still useful on same-LAN +
    #: modest-NAT pairs), cross-NAT pairs require both sides on v_13+.
    MIN_FOR_SYNC_HTTPS_FALLBACK = 13

    #: Minimum proto_version where the peer accepts media as binary
    #: frames on the ``fed-media-v1`` DataChannel. The sender gates the
    #: binary path on this AND on the peer being a CONFIRMED direct peer
    #: (the channel is point-to-point — mesh-only space members never use
    #: it). Sub-v_14 peers transparently fall back to the JSON
    #: ``DM_MEDIA_BLOB`` / ``SPACE_MEDIA_BLOB`` path inside
    #: :meth:`FederationService.send_media_chunk`, so the gate degrades
    #: throughput, never correctness.
    MIN_FOR_MEDIA_CHANNEL = 14

    #: Minimum proto_version where the host knows
    #: :data:`FederationEventType.SPACE_REMOTE_ADMIN_ACTION` — the generic
    #: cross-household admin mutation (config edit, ban / unban, archive /
    #: unarchive). The remote admin's :class:`SpaceService` gates the
    #: forward on this; a sub-v_15 host has no handler, so rather than
    #: mutate the local stub (which would silently diverge from the host),
    #: the forward raises :class:`SpacePermissionError`. Force-upgrade:
    #: operators must upgrade the host before remote admins can run these
    #: actions. (The v_9 :data:`SPACE_REMOTE_ADMIN_KICK` stays separate for
    #: back-compat — a v_9..v_14 host still honours kicks.)
    MIN_FOR_REMOTE_ADMIN_ACTION = 15

    #: Minimum proto_version where the host knows the multi-admin approval
    #: workflow — the ``propose`` / ``vote`` verbs on
    #: :data:`FederationEventType.SPACE_REMOTE_ADMIN_ACTION` and the
    #: :data:`SPACE_ADMIN_PROPOSAL_UPDATED` mirror broadcast. A remote
    #: admin's :class:`SpaceApprovalService` gates the forward on this and
    #: raises against an older host rather than dropping the proposal.
    MIN_FOR_ADMIN_PROPOSALS = 16

    #: Minimum proto_version where the peer accepts ``APP_SESSION`` /
    #: ``APP_MESSAGE`` and runs a Social Home App federation bridge. The
    #: dedicated ``fed-app-v1`` binary DataChannel is the fast path;
    #: sub-v_17 peers transparently receive the ``APP_MESSAGE`` JSON event
    #: over ``fed-v1`` / HTTPS instead (same fallback shape as the v_14
    #: media channel). Session control (``APP_SESSION``) always rides the
    #: event path, so an app session degrades gracefully to older peers.
    MIN_FOR_APP_CHANNEL = 17

    #: Minimum proto_version where the peer routes ``APP_SESSION`` /
    #: ``APP_MESSAGE`` to a *specific* user via the ``to_user`` field and
    #: accepts the ``from_user`` display hint. Sub-v_18 peers receive the
    #: legacy household-addressed shape (no ``to_user``) and the local
    #: bridge fans the event to all local users (the prior behaviour).
    MIN_FOR_APP_USER_ROUTING = 18

    #: Minimum proto_version where the peer registers a handler for
    #: :data:`FederationEventType.INSTANCE_RESYNC_REQUEST` — a peer can ask
    #: us to re-broadcast our capabilities, a space's content, or a space's
    #: calendar for a named scope. The operator-triggered sender gates on
    #: this and 409s the request against a sub-v_19 peer (which has no
    #: handler) rather than firing into the void. Instance-level, not a
    #: shared-space feature — a peer lacking it doesn't degrade any space —
    #: so it is deliberately kept out of the per-space compatibility banner.
    MIN_FOR_INSTANCE_RESYNC = 19

    #: Minimum proto_version where the peer (as host) replies
    #: :data:`FederationEventType.SPACE_SYNC_REJECTED` to a non-member
    #: ``SPACE_SYNC_BEGIN`` instead of silently dropping it, and (as member)
    #: handles that event by archiving its local copy read-only. Best-effort
    #: backstop: sub-v_20 peers silently drop the non-member sync request as
    #: before, so a sub-v_20 member relies on the normal ``SPACE_DISSOLVED``
    #: broadcast / outbox and may keep an orphaned stub until it arrives.
    MIN_FOR_SPACE_SYNC_REJECTED = 20

    #: Minimum proto_version where the target signs the ephemeral X25519
    #: key it ships in :data:`FederationEventType.SPACE_ROUTE_FOUND`
    #: (``target_identity_pk`` + ``target_eph_sig``) so the origin can
    #: bind the key to the target's identity before sealing space content
    #: under it. Fail-closed, no fallback: a patched origin drops any
    #: ROUTE_FOUND whose signature is missing / forged / signed by an
    #: identity that doesn't derive to the requested target, so a sub-v_21
    #: target is unreachable via mesh discovery until it upgrades. Closes
    #: the relay-MITM where a confirmed peer substituted its own key.
    MIN_FOR_AUTHENTICATED_ROUTE_DISCOVERY = 21

    #: Minimum proto_version where the admin household registers a handler
    #: for :data:`FederationEventType.SPACE_ADMIN_KEY_SHARE` — the
    #: delegated-admin signing-seed share. The owner gates the send on
    #: this; a sub-v_22 admin household has no handler, so the owner SKIPS
    #: the send and logs at WARNING (the admin can't sign space-authority
    #: events offline yet) rather than shipping a signing seed at a peer
    #: that would drop it. Fail-closed, no fallback — there is no safe
    #: degraded way to distribute a private key to a peer that can't
    #: validate it.
    MIN_FOR_SPACE_ADMIN_KEY_SHARE = 22

    #: Minimum proto_version where the member household registers handlers
    #: for the authority-signed roster gossip
    #: (:data:`FederationEventType.SPACE_MEMBER_JOINED` /
    #: :data:`SPACE_MEMBER_LEFT`) so its local roster converges peer-to-peer.
    #: The host gates the broadcast on this; a sub-v_23 household is skipped
    #: silently and keeps learning the roster via the §D1b snapshot / §25.6
    #: sync path (today's behaviour) — best-effort, so a lag is benign (a
    #: stale member list until the next sync) rather than a hard failure.
    MIN_FOR_SPACE_ROSTER_GOSSIP = 23

    #: Minimum proto_version where the member household verifies a
    #: **space-authority-signed** :data:`FederationEventType.SPACE_CONFIG_CHANGED`
    #: against ``spaces.identity_public_key`` and so accepts a config edit from
    #: a NON-owner seed-holder (a delegated admin) — the foundational gate for
    #: owner-offline config. The owner / seed-holder gates the signed broadcast
    #: on this; a sub-v_24 household has no authority-verify path, so it falls
    #: back to the legacy owner-only gate (a delegated admin's offline edit is
    #: dropped there until the owner re-broadcasts / §25.6 sync reconciles).
    #: Owner-originated edits still apply on a sub-v_24 peer via the legacy
    #: ``from_instance == owner`` path (back-compat). Best-effort, space-scoped.
    MIN_FOR_ADMIN_AUTHORITATIVE_OPS = 24

    #: Minimum proto_version where the peer accepts the per-user identity
    #: binding (the user's public key + dual-signed assertion) carried on
    #: :data:`FederationEventType.USERS_SYNC` / :data:`USER_UPDATED`. The
    #: sender gates the extra field on this; a sub-v_25 peer receives the
    #: legacy user shape (no per-user identity key) and keeps addressing
    #: users by ``user_id`` exactly as before — best-effort, the legacy
    #: ``user_id`` field is unaffected. Per-user surface (not space-scoped):
    #: its lag affects only the two households exchanging the roster, so it
    #: is intentionally excluded from the per-space compatibility banner.
    MIN_FOR_USER_IDENTITY_KEY = 25

    #: Minimum proto_version where the peer accepts the identity_anchor field
    #: on :data:`FederationEventType.USERS_SYNC` / :data:`USER_UPDATED` that
    #: anchors ``user_id`` derivation to an immutable identifier (UUID for new
    #: users, frozen username for existing users) instead of the current
    #: username. The sender gates the extra field on this; a sub-v_26 peer
    #: receives the legacy user shape (no identity_anchor) and derives user_id
    #: from username exactly as before — best-effort, the legacy ``user_id``
    #: field is unaffected. Per-user surface (not space-scoped): its lag affects
    #: only the two households exchanging the roster, so it is intentionally
    #: excluded from the per-space compatibility banner.
    MIN_FOR_IDENTITY_ANCHOR = 26

    #: Minimum proto_version where the peer accepts the move-out link —
    #: :data:`FederationEventType.USER_MOVED` (old-home push of a dual-consent
    #: move-link) and :data:`USER_IDENTITY_RESOLVE` (pull backstop) that redirect
    #: ``old_id@old_home`` → ``new_id@new_home`` while ``user_id`` stays
    #: household-scoped. The sender gates the push / resolve on this; a sub-v_27
    #: peer is not pushed (and can't resolve), so it keeps the stale contact (no
    #: data loss, no auto-follow) — best-effort. Per-user surface (not
    #: space-scoped): its lag affects only the households tracking the moved
    #: user, so it is intentionally excluded from the per-space compatibility
    #: banner.
    MIN_FOR_USER_MOVE = 27

    #: Minimum proto_version where a hop knows
    #: :data:`FederationEventType.SPACE_ROUTE_STALE` — the signed nack a
    #: ``SPACE_ROUTED`` target sends back along the reverse path when it
    #: has no cached ephemeral private half for the pub an envelope was
    #: sealed under (post-restart). A hop forwards / emits the nack only
    #: to a peer ≥ v_28; a sub-v_28 hop drops it and behaviour is
    #: today's — the origin keeps sealing under the stale key until
    #: ``route_discovery.ROUTE_CACHE_TTL_S`` expires, then rediscovers.
    #: Best-effort: the nack shortens the outage, its absence never
    #: loses data. Space-scoped (the stuck envelopes carry space
    #: content), so it appears in the per-space compatibility banner.
    MIN_FOR_ROUTE_STALE_NACK = 28

    #: Minimum proto_version where the issuing household understands the
    #: §D2b invite-link **bootstrap** redeem — a sealed, self-authenticating
    #: redeem envelope relayed by instance id, from a household that is
    #: neither a confirmed peer nor mesh-reachable. Gated on the version the
    #: public invite blob advertises rather than on ``peer_supports``: there
    #: is no ``remote_instances`` row for a stranger, so the blob is the only
    #: place the version can come from. A sub-v_29 issuer has no handler and
    #: would silently drop the envelope, so the redeemer refuses up front with
    #: the unchanged "pair with them, or with one of their household's peers"
    #: message instead of waiting out a timeout.
    MIN_FOR_INVITE_BOOTSTRAP_REDEEM = 29

    #: Minimum proto_version where a peer's ``space_remote_members.role``
    #: CHECK admits ``'subscriber'`` (migration 0054), i.e. where a roster
    #: event about a **cross-household Follower** can be applied at all.
    #: Below it the receiver's ``apply_member_event`` raises IntegrityError
    #: on the INSERT and the whole roster mutation is lost — including the
    #: tombstone of a LEFT, which the version guard then refuses to re-apply.
    #: Losing a removal is worse than never learning about the seat, so the
    #: host skips a subscriber-roled roster event for sub-v_30 households
    #: instead of shipping something they cannot store.
    MIN_FOR_REMOTE_SUBSCRIBER_ROLE = 30

    #: Minimum proto_version where a household signs the ``SPACE_ROUTED``
    #: envelopes it originates (``origin_identity_pk`` / ``origin_sig`` /
    #: ``origin_sig_suite`` inside the sealed blob, #692). Used **only** at
    #: the receiving endpoint, and only to decide what an *unsigned* inner
    #: event means: a claimed origin at v_31+ that ships no signature is a
    #: forgery and is dropped, while a claimed origin the receiver knows to
    #: be older is the legacy window and is accepted at INFO. Senders never
    #: gate on it — they always sign, because the extra fields are
    #: wire-additive (a pre-v_31 endpoint reads the sealed blob by name and
    #: ignores them) and because an origin routinely has no
    #: ``remote_instances`` row for a mesh-only target to gate against.
    MIN_FOR_ROUTED_ORIGIN_SIGNATURE = 31

    #: Minimum proto_version that handles
    #: :data:`FederationEventType.SPACE_ROSTER_SNAPSHOT` (v_32). The host
    #: sends a roster snapshot only to households at or above it.
    MIN_FOR_ROSTER_SNAPSHOT = 32

    #: Minimum proto_version that handles the gallery-album lifecycle
    #: events (:data:`FederationEventType.SPACE_GALLERY_ALBUM_CREATED` /
    #: ``_UPDATED`` / ``_DELETED``, v_33). Informational for senders — the
    #: events are sent ungated (see the v_33 history entry); it labels the
    #: gap in the per-space compatibility banner.
    MIN_FOR_GALLERY_ALBUM_SYNC = 33

    #: Minimum proto_version that mints owner-bound space album ids and
    #: refuses a claim of one for anybody but its creator (v_34).
    #: Informational — senders never gate on it (older receivers store the
    #: id as an opaque string); it labels the gap in the per-space
    #: compatibility banner: a behind household's new albums keep the
    #: first-come rule.
    MIN_FOR_OWNER_BOUND_ALBUM_ID = 34

    #: Minimum proto_version where a household signs the ``MOMENT_CREATED``
    #: / ``MOMENT_DELETED`` events it originates (``origin_sig`` et al.
    #: inside the payload, v_35). Used **only** at the receiver, and only
    #: to decide what an *unsigned relayed* moment means: a claimed origin
    #: at v_35+ that ships no signature is a forgery and is dropped, while
    #: an origin the receiver knows to be older is the legacy window.
    #: Senders never gate on it — the fields are wire-additive, and a relay
    #: target is routinely a household the origin holds no row for.
    MIN_FOR_MOMENT_ORIGIN_SIGNATURE = 35

    #: Minimum proto_version that mints owner-bound ids for every federated
    #: row with an owner — space posts, comments, gallery items, calendar
    #: events, tasks, pages, stickies and moments — and refuses a claim of
    #: one for anybody but its creator (v_36). Informational, like
    #: :attr:`MIN_FOR_OWNER_BOUND_ALBUM_ID`: senders never gate on it; it
    #: labels the gap in the per-space compatibility banner (a behind
    #: household's new rows keep today's first-come rules).
    MIN_FOR_OWNER_BOUND_CONTENT_ID = 36

    #: Minimum proto_version that understands cross-household group
    #: conversations (v_37): ``DM_GROUP_ROSTER`` / ``DM_GROUP_LEAVE`` and the
    #: group-call ``to_user`` routing. The authority household refuses to
    #: seat a person whose household is below it, and never ships it a
    #: roster; a callee-to-callee call answer / ICE candidate only goes to a
    #: household at or above it (an older one would hand it to the caller).
    MIN_FOR_CROSS_HOUSEHOLD_GROUP_DM = 37

    #: Minimum proto_version that honours a ``no_relay`` moment (v_38): it
    #: never relays one and refuses one that arrives through a relay. A
    #: protected account's moments go only to households at or above it.
    MIN_FOR_MOMENT_NO_RELAY = 38

    #: Minimum proto_version that knows space timetables (v_39):
    #: ``SPACE_TIMETABLE_UPSERTED`` / ``SPACE_TIMETABLE_DELETED`` and the
    #: ``timetables`` sync resource. The outbound skips a member household
    #: below it — its members just don't see the Timetable tab.
    MIN_FOR_SPACE_TIMETABLE = 39

    #: Minimum proto_version that knows task ``priority`` / ``labels`` and
    #: the shared task wire codec (v_40). Informational — senders never
    #: gate on it: the fields always ride inside the sealed payload and a
    #: v_39 receiver ignores them. Receivers read its absence (no
    #: ``priority`` key) as "v_39 sender" and keep the fields it lost.
    #: The same version federates space task lists (``SPACE_TASK_LIST_*``,
    #: ungated: a v_39 receiver drops the unknown events).
    MIN_FOR_TASK_PRIORITY_LABELS = 40

    #: Minimum proto_version that knows the space ``moderator`` seat (v_41).
    #: The host refuses to promote a user whose home household is below it,
    #: and sends households below it ``SPACE_MEMBER_ROLE_CHANGED`` with
    #: ``role: "member"`` instead of ``"moderator"``.
    MIN_FOR_SPACE_MODERATOR_ROLE = 41

    #: Minimum proto_version that enforces per-feature access levels on its
    #: own users' writes and names ``actor_user_id`` on collaborative writes
    #: (v_42). A features PATCH that raises a level while a member household
    #: is below it answers 409 ``PEERS_TOO_OLD`` unless forced.
    MIN_FOR_CONTENT_ACCESS_ENFORCEMENT = 42

    #: Minimum proto_version that holds and reviews moderation items for
    #: other households (v_43): ``SPACE_MODERATION_SUBMITTED`` /
    #: ``SPACE_MODERATION_DECIDED`` and the content events' ``moderation``
    #: approval block. Submissions skip an approver household below it; a
    #: host below it refuses a stub's submit (409 ``HOST_TOO_OLD``); a level
    #: newly set to ``MODERATED`` while a member household is below it
    #: answers 409 ``PEERS_TOO_OLD`` unless forced.
    MIN_FOR_FEDERATED_MODERATION = 43

    #: Minimum proto_version that verifies an owner-signed space
    #: ``authority_cert`` and re-pins the space authority key from it (v_44):
    #: :data:`FederationEventType.SPACE_AUTHORITY_ROTATED`, the cert on
    #: ``SPACE_ADMIN_KEY_SHARE`` / ``space_meta`` / ``SPACE_ROSTER_SNAPSHOT``.
    #: The owner sends the rotation bundle and the new seed only to
    #: households at or above it; one below it stays on the old key and gets
    #: the owner's config and rekeys unsigned.
    MIN_FOR_SPACE_AUTHORITY_ROTATION = 44

    #: Minimum proto_version that triages a space's reports as the space's
    #: (v_45): ``SPACE_REPORT`` with ``space_id`` and
    #: ``SPACE_REPORT_DECIDED``. Neither is sent to a household below it.
    MIN_FOR_SPACE_REPORT_SCOPE = 45
    #: Minimum proto_version that echoes its held space authority epochs to
    #: the owner on ``SPACE_SYNC_BEGIN`` (``authority_epoch_echo``) and
    #: applies a bundle's ``forgotten_key_epoch`` (v_46). A member sends the
    #: echo only to an owner at or above it; the owner's reaction (a resent
    #: or fresh ``SPACE_AUTHORITY_ROTATED``) is its own signed state.
    MIN_FOR_AUTHORITY_EPOCH_ECHO = 46
    #: Minimum proto_version whose host applies a forwarded
    #: ``SPACE_REMOTE_ADMIN_ACTION`` ``set_member_role`` (v_47). An older
    #: host drops the unknown action silently, so a stub refuses the role
    #: change (409 ``HOST_TOO_OLD``) rather than claim it was sent.
    MIN_FOR_FORWARDED_ROLE_CHANGE = 47

    #: Host-sequenced space pages (v_48): members propose to the host, the
    #: host sequences (``seq``) and broadcasts the canonical version with its
    #: conflict list. Under an older host pages stay last write wins.
    MIN_FOR_HOST_SEQUENCED_PAGES = 48

    #: Space writer certificates (v_49): a seed holder delivers each writer
    #: household its authority-signed ``writer_cert`` per content epoch, and
    #: an author's relayed item carries it. Older households get no cert and
    #: their items keep the host-signed relay path.
    MIN_FOR_MEMBER_GFS_PUBLISH = 49

    #: Strict member publish (v_50): a seed holder delivers the space's
    #: per-epoch writer group key next to the writer cert, only to a v_50
    #: publish-capable household of a strict space. Older households get no
    #: key, so their items take the host path. (Historical: strict mode is
    #: gone since v_90 — the key now goes to v_90 households only.)
    MIN_FOR_STRICT_MEMBER_PUBLISH = 50

    #: Private-space channels (v_51): a seed holder delivers each member
    #: household of a private space with link-joined members its per-epoch
    #: ``gfs_channel`` grant. Older households get none and keep the host
    #: path.
    MIN_FOR_PRIVATE_CHANNELS = 51

    #: v_52 — a member household's admin mints, lists and revokes the invite
    #: links of a space hosted elsewhere: forwarded to the host
    #: (``SPACE_REMOTE_ADMIN_ACTION`` ``create_invite_link`` /
    #: ``list_invite_links`` / ``revoke_invite_link``), answered with
    #: ``SPACE_INVITE_LINK_FORWARD_RESULT``. Below it every forward is refused
    #: up front (409 ``HOST_TOO_OLD``).
    MIN_FOR_FORWARDED_INVITE_LINK = 52

    #: v_53 — shared-GFS route discovery (``GFS_RELAY_PROBE`` /
    #: ``GFS_RELAY_PROBE_ACK``). Only a peer at or above it is probed; an
    #: older peer holds no relay routes, so the paired relay fallback never
    #: engages for it. Per-pair, not space-scoped.
    MIN_FOR_GFS_RELAY_ROUTES = 53

    #: v_54 — a paired household sends its key-wrap key in
    #: ``INSTANCE_CAPABILITIES_UPDATED`` once its admin turns the GFS
    #: fallback on for the pair, so a pair made without a GFS reach can
    #: opt in later. Below it the peer never sends its key: the switch is
    #: reported as not available. Per-pair, not space-scoped.
    MIN_FOR_GFS_RELAY_KEY_EXCHANGE = 54

    #: v_55 — space chat (``SPACE_CHAT_MESSAGE_CREATED`` / ``_UPDATED`` /
    #: ``_DELETED`` / ``SPACE_CHAT_REACTION`` and the ``chat_messages``
    #: catch-up resource). A member household below it is sent none of
    #: them. Space-scoped: a lagging member household misses the chat.
    MIN_FOR_SPACE_CHAT = 55

    #: v_56 — the §25.6 ``calendar`` resource carries stored rows (a series
    #: once, with its rule) instead of expanded occurrences, and each sync
    #: chunk carries its ``chunk_index``. A requester below it gets the
    #: expanded occurrences and no index (``ExpandedCalendarExporter``).
    #: Per-requester: not space-scoped (a lagging household degrades only
    #: its own copy of the calendar).
    MIN_FOR_SYNC_SERIES_ROWS = 56

    #: v_57 — a seed holder delivers the writer group key in a TRUSTED
    #: publicly readable space too, so the member publishes anonymously to
    #: every GFS on the owner's signed list (including servers it never
    #: connected to). Below it a member gets no key in a trusted space and
    #: keeps publishing identified to its own servers. Not space-scoped (as
    #: v_50): a lagging household still publishes, through fewer servers.
    #: (Historical: since v_90 the key, and the anonymous publish, need
    #: :attr:`MIN_FOR_ANON_MEMBER_PUBLISH_ONLY`.)
    MIN_FOR_MULTI_GFS_PUBLISH = 57

    #: v_58 — a §25.6 ``members`` record's ``picture_hash: null`` is an
    #: authoritative per-space picture reset when the provider seats the
    #: member (the member's own household). Read by the
    #: RECEIVER about the provider: below it the ``null`` is ignored (it may
    #: be the pre-#910 roster-upsert wipe). Not space-scoped.
    MIN_FOR_MEMBER_PICTURE_RESET_SYNC = 58

    #: v_59 — a ``SPACE_DIRECTORY_SYNC`` entry marks a local community
    #: (``local_community`` + ``radius_km``) — no centre, no verdict; a join
    #: to one carries the joiner's home rounded to ~1 km
    #: (``join_location``). Sender-gated: an older peer's snapshot omits
    #: the fields. Not space-scoped.
    MIN_FOR_LOCAL_COMMUNITY_AREA = 59

    #: v_60 — the ``author_profile`` ``space_item``: an author's public
    #: profile for a space's GFS followers. Gated on the space's known member
    #: households (followers are anonymous); space-scoped.
    MIN_FOR_SPACE_AUTHOR_PROFILE = 60

    #: v_61 — a new GFS follower's targeted author-profile bundle. Nothing
    #: is gated on it between households (the bundle goes host → follower
    #: through the GFS); it names the version that reads bundles. Retired
    #: with v_96 (followers are members and read names from the roster).
    MIN_FOR_FOLLOWER_PROFILE_BUNDLE = 61

    #: v_62 — public moments encrypted from the GFS under the author's
    #: moment content key, sealed to each follower household. Nothing is
    #: gated on it between households (author → GFS → follower); it names
    #: the version that opens encrypted public moments.
    MIN_FOR_ENCRYPTED_PUBLIC_MOMENTS = 62

    #: v_63 — a public moment's photo / video as one encrypted,
    #: content-addressed blob on the GFS. Nothing is gated on it between
    #: households; it names the version that fetches moment media.
    MIN_FOR_ENCRYPTED_MOMENT_MEDIA = 63

    #: v_64 — a public moment's sealed, signed ``sent_at``; followers refuse
    #: a replayed envelope. Nothing is gated on it between households; it
    #: names the version that sends and checks it.
    MIN_FOR_PUBLIC_MOMENT_SENT_AT = 64

    #: v_65 — author-chosen moment lifetime (1–30 days), clamped to 30 days
    #: by receivers, with the 48 h create / changed-only delete relay rules.
    #: Nothing is gated on it (the signed ``expires_at`` is not new and a
    #: relayed broadcast can't be gated); it names the version that clamps.
    MIN_FOR_LONG_LIVED_MOMENTS = 65

    #: v_66 — a moment's delete reaches every copy, even later: 30-day
    #: outbox retries on the mesh, signed delete certificates kept 30 days on
    #: a GFS that proved ``moment_delete_log``. Nothing on the wire is gated
    #: on it (the GFS capability gates the certificate); it names the
    #: version that keeps deletes queued and reads certificates — and so,
    #: locally, the paired origin household whose moments a person may save
    #: (decision 6b, ``MomentService.can_save``).
    MIN_FOR_LATE_MOMENT_DELETES = 66

    #: v_67 — reactions reach authors further away: the reactor sends a
    #: sealed ``MOMENT_REACTION_ROUTED`` to the neighbour it got the moment
    #: from, only when that neighbour is at least this version (it opens its
    #: return token and passes the reaction one hop back).
    MIN_FOR_ROUTED_MOMENT_REACTIONS = 67

    #: v_68 — reactions reach authors followed through a GFS: a public
    #: moment's sealed body carries the author household's key-wrap key and
    #: a follower posts its sealed reaction to the GFS the moment came
    #: through. Gated on the GFS's signed ``moment_reactions`` capability and
    #: the key's presence, never on ``peer_supports`` (no pairing); this
    #: constant names the version.
    MIN_FOR_GFS_MOMENT_REACTIONS = 68

    #: v_69 — everyone sees the full reaction count: the author's household
    #: sends ``MOMENT_REACTIONS_COUNTED`` (and relays pass it on) only to a
    #: peer at least this version; an older one would drop the unknown event.
    #: The GFS path is gated on the GFS's signed ``moment_counts`` capability
    #: and the follower's declared ``ops``, never on ``peer_supports``.
    MIN_FOR_MOMENT_REACTION_COUNTS = 69

    #: v_70 — a highlight taken away stays away: the receiver remembers a
    #: removal and the newest audience by the author's ``occurred_at``
    #: (``highlight_stamps``). A change of today's highlight audience that
    #: takes people away from a household below this version is refused
    #: (409 ``HIGHLIGHT_AUDIENCE_PEER_TOO_OLD``); widening is never gated.
    MIN_FOR_HIGHLIGHT_AUDIENCE_CHANGE = 70

    #: v_71 — the host tells a reporter's household that the space report
    #: it filed was reviewed (``SPACE_REPORT_ANSWERED``: no verdict, no
    #: moderator). A household below it is sent nothing.
    MIN_FOR_REMOTE_REPORT_ANSWER = 71

    #: v_72 — an uninstalled app tells opponents their games ended: one
    #: bundled ``APP_SESSION {verb: "close", reason: "ended", sessions}``
    #: per household. A household below it gets ``declined`` / ``withdrawn``
    #: for pending invites only, nothing for games being played.
    MIN_FOR_APP_SESSION_ENDED = 72

    #: v_73 — offers on fixed-price / negotiable listings cross households:
    #: ``BAZAAR_OFFER_MADE`` to the seller's household,
    #: ``BAZAAR_OFFER_UPDATED`` (accepted / rejected / withdrawn) between the
    #: seller's and the offerer's. A household below it is sent nothing —
    #: the offer stays where it was made.
    MIN_FOR_BAZAAR_OFFERS = 73
    #: v_74 — "Ask the seller": ``BAZAAR_THREAD_MESSAGE`` to the other
    #: person's household only. Judged by
    #: :meth:`FederationService.space_member_supports` (the seller's
    #: household may be mesh-only or link-joined). A seller's household
    #: below it is sent nothing; the buyer's open answers 409
    #: ``SELLER_HOUSEHOLD_TOO_OLD``.
    MIN_FOR_BAZAAR_THREAD = 74
    #: v_75 — a listing's questions and answers:
    #: ``BAZAAR_LISTING_FAQ_UPDATED`` from the seller's household to every
    #: member household, and the ``faq`` field of the §25.6 ``bazaar``
    #: record. A member household below it is sent nothing — its people see
    #: the listing without its questions and answers.
    MIN_FOR_BAZAAR_FAQ = 75
    #: v_76 — group games (tables): the ``group_*`` verbs of
    #: ``APP_SESSION`` between a table's hub and each player's household.
    #: A household below it is never offered a seat; nothing is sent to it.
    MIN_FOR_APP_GROUPS = 76
    #: v_77 — games in a space: ``SPACE_APP_TABLE`` (cards) and
    #: ``SPACE_APP_SESSION`` (a space table's ``group_*`` verbs), and the
    #: ``allowed_apps`` features key. A member household below it is sent
    #: neither — its people don't see the space's games.
    MIN_FOR_SPACE_APP_TABLES = 77
    #: v_78 — app engines (the first: the gift draw): the sealed
    #: ``engine`` verb of ``APP_SESSION``. A table with a household below
    #: it can't start a draw.
    MIN_FOR_APP_ENGINES = 78
    #: v_79 — a space photo's caption, day taken and album move:
    #: ``SPACE_GALLERY_ITEM_UPDATED`` to every member household at or above
    #: it (:meth:`FederationService.space_member_supports`, so mesh-only
    #: members count). A member household below it is sent nothing — its
    #: copy keeps the old caption / day / album until it upgrades and the
    #: host's next sync stream brings the values (sync line 79).
    MIN_FOR_SPACE_GALLERY_ITEM_EDIT = 79
    #: v_80 — a ``media_refs`` descriptor (the item's pictures in a GFS
    #: media cache) on space posts / calendar events / gallery items and
    #: their §25.6 records, toward a member household seated from an invite
    #: link at or above it (:meth:`FederationService.peer_supports`). Below
    #: it: no descriptor (live, the old ``SPACE_MEDIA_BLOB`` push). Since
    #: v_92 every member is pushed (relay frames or JSON chunks); the outbox
    #: skips a push only while the member's GFS is known to hold the file.
    MIN_FOR_SPACE_MEDIA_REFS = 80
    #: v_81 — media chunks to a CONFIRMED direct peer ride
    #: the peer's inbox URL as one binary ``fed-media-v1`` body when no
    #: media channel is open (:meth:`FederationService.send_media_chunk`).
    #: Below it: the JSON (base64) chunk on the inbox, as before.
    MIN_FOR_MEDIA_HTTPS = 81
    #: v_82 — a page's files (cover + body pictures) ship with the host's
    #: versions to member households at or above it (``SPACE_MEDIA_BLOB``,
    #: and ``media_refs`` toward a link-joined member), and a proposer ships
    #: a draft's new files to a host at or above it. Below it: no page file.
    MIN_FOR_PAGE_MEDIA = 82
    #: v_83 — space media on demand: a reader asks a GFS for a blob it
    #: missed and a holder re-uploads or streams it on request. Since v_92
    #: only followers use it (a member asks with ``SPACE_MEDIA_WANTED``), so
    #: the household side no longer reads this constant: a large video is
    #: uploaded lazily only where no member household reads the space
    #: through a GFS. Kept for the version history.
    MIN_FOR_SPACE_MEDIA_ON_DEMAND = 83
    #: v_84 — a host at or above it takes an "Ask to join" sealed to it over
    #: the GFS relay from a household it never paired with
    #: (``SPACE_JOIN_REQUEST_BOOTSTRAP``) and answers it the same way. No peer
    #: row to gate on (the GFS directory carries no version): an older host
    #: drops the body and the request expires unanswered.
    MIN_FOR_GFS_JOIN_REQUEST = 84
    #: v_85 — space items and §25.6 records carry their files' SHA-256
    #: (``files`` + ``files_suite``), ``SPACE_MEDIA_BLOB`` carries ``h``: a
    #: receiver stores hashed files content-addressed and checks the bytes.
    #: Only a household at or above it is sent the map.
    MIN_FOR_CONTENT_FILE_HASHES = 85
    #: v_86 — a household at or above it takes a hashed file of a row it
    #: holds from a trusted household (host, delegated admin, admin or
    #: moderator seat) as well as from the row's author: a trusted non-host
    #: provider ships other people's hashed files only to it. Since v_92 no
    #: code gates on it: a helper ships other people's files only on a
    #: ``SPACE_MEDIA_WANTED``, which only a v_92 requester sends (kept for
    #: history).
    MIN_FOR_TRUSTED_FILE_FILLS = 86
    #: v_87 — a household at or above it opens binary media frames from the
    #: GFS relay (``\x00SHR``): a link-joined peer gets 512 KiB media
    #: chunks through a GFS proving ``envelope_media``.
    #: The same frame carries a space event too large for a JSON relay
    #: envelope (the payload as its bytes), so this is also the gate for
    #: large events toward a household behind a GFS.
    MIN_FOR_RELAY_MEDIA = 87
    #: v_89 — a household at or above it owns one GFS mailbox (shared by
    #: its spaces), reads member key cards in a sealed redeem / ACK and in
    #: ``SPACE_MEMBER_CARD`` / ``SPACE_MAILBOX_DIRECTORY``, seats carded
    #: members lazily and takes a three-hop host ``SPACE_ROUTED``. Cards and
    #: directories go only to a household at or above it.
    MIN_FOR_MAILBOX_MEMBER_MESH = 89
    #: v_90 — one GFS publish mode, always anonymous: a seed holder hands
    #: the writer group key (publicly readable spaces) and the channel
    #: writer key (private channels) only to a household at or above it,
    #: and a seed holder skips its relay copy of a post only for an author
    #: at or above it. Below it a household publishes nothing over a GFS
    #: (members get its posts directly, followers via the host relay). Not
    #: space-scoped: a lagging household still posts, through the host.
    MIN_FOR_ANON_MEMBER_PUBLISH_ONLY = 90
    #: v_91 — a household at or above it opens multi-recipient mailbox
    #: frames (``mr_suite`` seal, audience-tagged ``to_instance``): a
    #: sender groups its mailbox seats behind one GFS proving
    #: ``envelope_multi`` into ONE ``POST /gfs/envelope/multi`` upload.
    MIN_FOR_MULTI_MAILBOX = 91
    #: v_92 — a household at or above it answers ``SPACE_MEDIA_WANTED`` (a
    #: member's request for files of live items it holds) and, as a member,
    #: asks with it instead of its GFS's v_83 on-demand path: a requester
    #: names only providers at or above it, and a GFS relay reader at or
    #: above it is no longer counted as "asks its GFS" by the uploader.
    MIN_FOR_SPACE_MEDIA_WANTED = 92
    #: v_92 — a §25.6 requester at or above it is streamed the item state
    #: a lost live event leaves behind: poll votes, schedule answers and
    #: picks, calendar RSVPs, post reaction stamps, bazaar bids and timetable
    #: tombstones (``timetables_deleted``); below it the provider sends the
    #: older record shapes and no ``timetables_deleted`` (it drops those
    #: fields anyway). A ``SYNC_RECORD_LINES`` entry (92).
    MIN_FOR_SYNC_ITEM_STATE = 92
    #: v_93 — a member household at or above it is sent, and applies,
    #: ``SPACE_POST_REACTION`` (a reaction on a space post, added or
    #: removed). An older one is skipped by the fan-out.
    MIN_FOR_SPACE_POST_REACTIONS = 93
    #: v_94 — a §25.6 requester at or above it is streamed a poll's
    #: ``vote_stamps`` (each voter's selection with its stamp) instead of
    #: the ``votes`` list, and merges them by the one rule
    #: (``domain/item_merge.py``). Live, the stamp (``at`` on
    #: ``SPACE_POLL_VOTE_CAST``) is additive and goes to everyone. A
    #: ``SYNC_RECORD_LINES`` entry (94).
    MIN_FOR_ITEM_MERGE_STAMPS = 94
    #: v_94 — a household seated from an invite link or the GFS directory
    #: (``InstanceSource.SPACE_SESSION``) at or above it takes
    #: ``SPACE_ADMIN_KEY_SHARE`` over the GFS relay: an admin reached only
    #: through a GFS holds the space signing seed like any other admin
    #: (owner decision 2026-11-15). No new version — v_81..v_94 ship
    #: together. Below it the owner skips the share (WARNING) and the admin
    #: acts through the host.
    MIN_FOR_RELAY_ADMIN_KEY_SHARE = 94
    #: v_81 (shipped with v_94, see its history entry) — a household at or
    #: above it sends a space's cover / icon within the one cap
    #: (``SPACE_COVER_MAX_BYTES`` / ``SPACE_ICON_MAX_BYTES``, owner decision
    #: 2026-11-15), so an image over it from such a sender is refused. Below
    #: it (the released v_80 line sent paired members up to 256 KiB) the
    #: receiver re-encodes the image instead. Wire unchanged.
    MIN_FOR_CAPPED_SPACE_IMAGES = 81
    #: v_81 (shipped with v_94) — a member household at or above it sends a
    #: ``roster_digest`` on every BEGIN to its host; a BEGIN without one
    #: from it asks for no roster repair (only an older one's echo does).
    MIN_FOR_ROSTER_DIGEST = 81
    #: v_95 — a §25.6 requester at or above it is sent the provider's newest
    #: signed sync page on the sentinel (``page_sealed``) when its BEGIN's
    #: ``page`` is older, and sends that ``page`` itself only to a provider
    #: at or above it. Below it: today's sentinel, Phase-1 status rules.
    MIN_FOR_SYNC_PAGES = 95
    #: v_96 — a household at or above it can follow a space (an
    #: auto-approved join with role ``subscriber``), is sent a signed
    #: ``reader`` writer cert / subscriber grant, and holds follower seats
    #: like any seat (every household of the space sees who follows — the
    #: sign-off "members know who follows"). Below it: the peer cannot
    #: follow and gets no reader cert; a behind member keeps the federation
    #: content path.
    MIN_FOR_SUBSCRIBER_SEATS = 96
    #: v_96 — moment reach: a reach-2 moment (its delete, its totals) and a
    #: relayed copy carrying a signed ``reach`` go only to a household at or
    #: above it. Reach 1 keeps :attr:`MIN_FOR_MOMENT_NO_RELAY`; reach 4–5
    #: from the origin goes to every peer.
    MIN_FOR_MOMENT_REACH = 96
    #: v_96 — a household seated from an invite link takes the host's
    #: capacity refusal of its sync BEGIN (``SPACE_SYNC_DIRECT_FAILED`` with
    #: ``too_many_sessions`` / ``node_capacity`` / ``rate_limited``, at most
    #: one per space per 10 min); an older one refuses the event at its
    #: peer-class step, so it gets nothing, as before.
    MIN_FOR_SESSION_SYNC_REFUSAL = 96
    #: v_97 — space items: ``SPACE_ITEM`` / ``SPACE_MENTION_NOTE`` and the
    #: v2 inner (``docs/protocol/space-items.md``). A member household at or
    #: above it gets a content change as one item; one
    #: below it the legacy event.
    MIN_FOR_SPACE_ITEMS = 97
    #: v_97 (owner 2026-11-28) — households met only through a GFS may
    #: hold a direct WebRTC link (signalled through the GFS relay), used for
    #: single-reader file fetches (``services/space_media_direct``).
    MIN_FOR_DIRECT_SEAT_LINK = 97
    #: v_97 (coordinator 2026-11-28, the owner's routing rule) — a holder
    #: at or above it answers a ``piece`` request on ``SPACE_MEDIA_WANTED``
    #: (one sealed piece of a file over 8 MiB + its proof, as
    #: ``SPACE_MEDIA_BLOB`` chunks over the direct link). Below it the
    #: requester takes the pieces from the GFS cache / v_83.
    MIN_FOR_DIRECT_PIECES = 97
    #: v_98 (owner 2026-11-29) — a direct link between two member
    #: households we hold no row for each other: RTC signalling as routed
    #: inners, one-hop ``SPACE_ROUTED`` on the link, a per-request reply key
    #: for direct file answers. Judged by the mesh claim
    #: (:meth:`FederationService.space_member_supports`); below it a
    #: household is never dialled.
    MIN_FOR_MESH_DIRECT = 98
    #: v_98 (owner 2026-11-29, the replay fix) — every routed leg names when
    #: its origin sealed it (``sealed.sent_at``, bound into the AAD); the
    #: target refuses one outside ±300 s and remembers the route ids it
    #: took. Sent only to a target at v_98 (an older one would fail the tag).
    MIN_FOR_ROUTED_SENT_AT = 98
    #: v_99 (2026-12-02, mesh hardening) — a routed retransmit names the
    #: route it repeats (``sealed.retry_of``) and binds it into the body's
    #: AAD, so a relay cannot strip it to have the item taken twice. Sent
    #: only to a target at v_99; an older or unknown-version target gets no
    #: ``retry_of``. Labelled "Safer message routing between households"
    #: (shared by every v_99 mesh-hardening item); not in the per-space
    #: banner.
    MIN_FOR_ROUTED_RETRY_BOUND = 99
    #: v_99 (2026-12-02, mesh hardening) — a relay whose leg of a flagged
    #: envelope was only queued tells the origin (``SPACE_ROUTE_STALE``
    #: ``reason="hop_queued"``), which keeps its pending record for the
    #: queue's life. Sent and walked back only to a hop at v_99. Shares the
    #: v_99 label (no entry of its own in :data:`CAPABILITY_FEATURES`).
    MIN_FOR_ROUTE_QUEUED_NACK = 99

    # v_4 (§11 pairing-via-inbox) intentionally has no named constant
    # here. Capability exchange happens *after* pairing completes, so
    # there is no point in the codepath where ``peer_supports(...,
    # min_version=4)`` could change behaviour — the sender always
    # emits the new shape, and v_3 receivers can't pair at all
    # (the legacy ``/api/pairing/peer-{accept,confirm}`` routes are
    # gone). The bump in :data:`OURS` plus the version-history entry
    # in the module docstring is the entire public surface.


#: Single source of truth mapping each ``MIN_FOR_*`` threshold to a short
#: plain-language feature label (what the user gets, not the mechanism),
#: for the admin compatibility panel. The labels reach the SPA as English
#: text, next to the stable slugs of :data:`CAPABILITY_FEATURE_KEYS` that the
#: SPA translates. Built FROM the :class:`FederationCapability` constants so the
#: version numbers live in exactly one place — adding a feature means
#: appending one ``(FederationCapability.MIN_FOR_X, "Label")`` tuple here.
#: v_4 (pairing-via-inbox) has no entry for the same reason it has no
#: named constant: it's a pre-capability-exchange bump with no gated field.
CAPABILITY_FEATURES: list[tuple[int, str]] = [
    (FederationCapability.MIN_FOR_CALENDAR_TZ, "Event times in the right time zone"),
    (FederationCapability.MIN_FOR_DM_MEDIA_SYNC, "Photos and files in direct messages"),
    (
        FederationCapability.MIN_FOR_HOME_LOCATION_BROADCAST,
        "Sharing your home location",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_INVITE_REDEEM,
        "Invite links for other households",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_KEY_REKEY,
        "New space keys when someone leaves",
    ),
    (
        FederationCapability.MIN_FOR_REMOTE_MEMBER_ROLE,
        "Roles for members from other households",
    ),
    (
        FederationCapability.MIN_FOR_REMOTE_ADMIN_KICK,
        "Removing members from other households",
    ),
    (FederationCapability.MIN_FOR_BAZAAR_LISTING, "Bazaar listings"),
    (FederationCapability.MIN_FOR_BAZAAR_STATUS, "Marking bazaar items as sold"),
    (FederationCapability.MIN_FOR_BAZAAR_BIDS, "Bids and offers in the bazaar"),
    (
        FederationCapability.MIN_FOR_SYNC_HTTPS_FALLBACK,
        "Syncing when a direct link fails",
    ),
    (FederationCapability.MIN_FOR_MEDIA_CHANNEL, "Faster photo and video transfer"),
    (
        FederationCapability.MIN_FOR_REMOTE_ADMIN_ACTION,
        "Admin actions from other households",
    ),
    (
        FederationCapability.MIN_FOR_ADMIN_PROPOSALS,
        "Changes that need several admins to agree",
    ),
    (FederationCapability.MIN_FOR_APP_CHANNEL, "Apps that work across households"),
    (FederationCapability.MIN_FOR_APP_USER_ROUTING, "Apps that reach the right person"),
    (
        FederationCapability.MIN_FOR_INSTANCE_RESYNC,
        "Asking a household to send updates again",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_SYNC_REJECTED,
        "Fixing spaces that got out of step",
    ),
    (
        FederationCapability.MIN_FOR_AUTHENTICATED_ROUTE_DISCOVERY,
        "Finding a safe path through other households",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_ADMIN_KEY_SHARE,
        "Admins running a space without the owner",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP,
        "Member lists shared between households",
    ),
    (
        FederationCapability.MIN_FOR_ADMIN_AUTHORITATIVE_OPS,
        "Admins changing settings while the owner is away",
    ),
    (
        FederationCapability.MIN_FOR_USER_IDENTITY_KEY,
        "Checking each person's identity",
    ),
    (
        FederationCapability.MIN_FOR_IDENTITY_ANCHOR,
        "Stable identity when a username changes",
    ),
    (
        FederationCapability.MIN_FOR_INVITE_BOOTSTRAP_REDEEM,
        "Joining by link without being connected",
    ),
    (
        FederationCapability.MIN_FOR_USER_MOVE,
        "Moving to another household",
    ),
    (
        FederationCapability.MIN_FOR_ROUTE_STALE_NACK,
        "Noticing when a path through other households breaks",
    ),
    (
        FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE,
        "Followers from other households",
    ),
    (
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE,
        "Checking who sent a passed-on message",
    ),
    (
        FederationCapability.MIN_FOR_ROSTER_SNAPSHOT,
        "Up-to-date member lists for every household",
    ),
    (
        FederationCapability.MIN_FOR_GALLERY_ALBUM_SYNC,
        "Shared gallery albums",
    ),
    (
        FederationCapability.MIN_FOR_OWNER_BOUND_ALBUM_ID,
        "Albums tied to their creator",
    ),
    (
        FederationCapability.MIN_FOR_MOMENT_ORIGIN_SIGNATURE,
        "Checked moments from other households",
    ),
    (
        FederationCapability.MIN_FOR_OWNER_BOUND_CONTENT_ID,
        "Posts tied to their creator",
    ),
    (
        FederationCapability.MIN_FOR_CROSS_HOUSEHOLD_GROUP_DM,
        "Cross-household group chats",
    ),
    (
        FederationCapability.MIN_FOR_MOMENT_NO_RELAY,
        "Moments that are never passed on",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_TIMETABLE,
        "Space timetables",
    ),
    (
        FederationCapability.MIN_FOR_TASK_PRIORITY_LABELS,
        "Task priority and labels",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
        "Space moderators",
    ),
    (
        FederationCapability.MIN_FOR_CONTENT_ACCESS_ENFORCEMENT,
        "Admin-only space features",
    ),
    (
        FederationCapability.MIN_FOR_FEDERATED_MODERATION,
        "Reviewing posts from other households",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_AUTHORITY_ROTATION,
        "Locking out removed admins",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_REPORT_SCOPE,
        "Space reports for moderators",
    ),
    (
        FederationCapability.MIN_FOR_AUTHORITY_EPOCH_ECHO,
        "Catching up on missed security updates",
    ),
    (
        FederationCapability.MIN_FOR_FORWARDED_ROLE_CHANGE,
        "Role changes from member households",
    ),
    (
        FederationCapability.MIN_FOR_HOST_SEQUENCED_PAGES,
        "Shared pages without lost edits",
    ),
    (
        FederationCapability.MIN_FOR_MEMBER_GFS_PUBLISH,
        "Members can post without the host",
    ),
    (
        FederationCapability.MIN_FOR_STRICT_MEMBER_PUBLISH,
        "Anonymous posting through the GFS",
    ),
    (
        FederationCapability.MIN_FOR_PRIVATE_CHANNELS,
        "Private spaces through the GFS",
    ),
    (
        FederationCapability.MIN_FOR_FORWARDED_INVITE_LINK,
        "Invite links from member households",
    ),
    (
        FederationCapability.MIN_FOR_GFS_RELAY_ROUTES,
        "Reaching a paired household through a shared GFS",
    ),
    (
        FederationCapability.MIN_FOR_GFS_RELAY_KEY_EXCHANGE,
        "Turning on the GFS fallback for an existing connection",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_CHAT,
        "Chat in spaces",
    ),
    (
        FederationCapability.MIN_FOR_SYNC_SERIES_ROWS,
        "Recurring events in space catch-up",
    ),
    (
        FederationCapability.MIN_FOR_MULTI_GFS_PUBLISH,
        "Posting to every GFS a space is listed on",
    ),
    (
        FederationCapability.MIN_FOR_MEMBER_PICTURE_RESET_SYNC,
        "Removed profile pictures in space catch-up",
    ),
    (FederationCapability.MIN_FOR_LOCAL_COMMUNITY_AREA, "Local communities"),
    (
        FederationCapability.MIN_FOR_SPACE_AUTHOR_PROFILE,
        "Names for a space's followers",
    ),
    (
        FederationCapability.MIN_FOR_FOLLOWER_PROFILE_BUNDLE,
        "Names for new followers right away",
    ),
    (
        FederationCapability.MIN_FOR_ENCRYPTED_PUBLIC_MOMENTS,
        "Public moments encrypted from the GFS",
    ),
    (
        FederationCapability.MIN_FOR_ENCRYPTED_MOMENT_MEDIA,
        "Photos and videos in public moments",
    ),
    (
        FederationCapability.MIN_FOR_PUBLIC_MOMENT_SENT_AT,
        "Time-stamped public moments",
    ),
    (
        FederationCapability.MIN_FOR_LONG_LIVED_MOMENTS,
        "Choose how long followers keep your moments",
    ),
    (
        FederationCapability.MIN_FOR_LATE_MOMENT_DELETES,
        "Deletes reach every copy of a moment",
    ),
    (
        FederationCapability.MIN_FOR_ROUTED_MOMENT_REACTIONS,
        "Reactions reach authors further away",
    ),
    (
        FederationCapability.MIN_FOR_GFS_MOMENT_REACTIONS,
        "Reactions reach authors you follow through a GFS",
    ),
    (
        FederationCapability.MIN_FOR_MOMENT_REACTION_COUNTS,
        "Everyone sees the full reaction count",
    ),
    (
        FederationCapability.MIN_FOR_HIGHLIGHT_AUDIENCE_CHANGE,
        "A highlight taken away stays away",
    ),
    (
        FederationCapability.MIN_FOR_REMOTE_REPORT_ANSWER,
        "Reporters in other households hear their report was reviewed",
    ),
    (
        FederationCapability.MIN_FOR_APP_SESSION_ENDED,
        "Games end cleanly when the other household removes the app",
    ),
    (
        FederationCapability.MIN_FOR_BAZAAR_OFFERS,
        "Offers reach sellers in other households",
    ),
    (
        FederationCapability.MIN_FOR_BAZAAR_THREAD,
        "Ask the seller about a listing",
    ),
    (
        FederationCapability.MIN_FOR_BAZAAR_FAQ,
        "Questions and answers on listings",
    ),
    (
        FederationCapability.MIN_FOR_APP_GROUPS,
        "Games for groups of players",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_APP_TABLES,
        "Games in a space",
    ),
    (
        FederationCapability.MIN_FOR_APP_ENGINES,
        "Gift draws",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_GALLERY_ITEM_EDIT,
        "Edit photos in a space",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_MEDIA_REFS,
        "Pictures in a space for members who joined by link",
    ),
    (
        FederationCapability.MIN_FOR_MEDIA_HTTPS,
        "Lighter photo and file transfers",
    ),
    (
        FederationCapability.MIN_FOR_PAGE_MEDIA,
        "Pictures in a space's pages",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_MEDIA_ON_DEMAND,
        "Older space pictures come back on view",
    ),
    (
        FederationCapability.MIN_FOR_GFS_JOIN_REQUEST,
        "Ask to join a global space through the GFS",
    ),
    (
        FederationCapability.MIN_FOR_CONTENT_FILE_HASHES,
        "Space pictures and files checked against their hash",
    ),
    (
        FederationCapability.MIN_FOR_TRUSTED_FILE_FILLS,
        "Admins and moderators fill in missing space pictures",
    ),
    (
        FederationCapability.MIN_FOR_RELAY_MEDIA,
        "Members reached through a GFS get pictures in full-size pieces",
    ),
    (
        FederationCapability.MIN_FOR_MAILBOX_MEMBER_MESH,
        "Every member reaches households that reach a space through a GFS",
    ),
    (
        FederationCapability.MIN_FOR_ANON_MEMBER_PUBLISH_ONLY,
        "Posting over a GFS without naming the household",
    ),
    (
        FederationCapability.MIN_FOR_MULTI_MAILBOX,
        "Space updates reach households behind a GFS in one upload",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED,
        "Older space pictures arrive when you open them",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_POST_REACTIONS,
        "Reactions on space posts reach every household",
    ),
    (
        FederationCapability.MIN_FOR_ITEM_MERGE_STAMPS,
        "Poll votes count the same in every household",
    ),
    (
        FederationCapability.MIN_FOR_SYNC_PAGES,
        "Space sync status, even without the host",
    ),
    (
        FederationCapability.MIN_FOR_SUBSCRIBER_SEATS,
        "Follow spaces with one seat on every path",
    ),
    (
        FederationCapability.MIN_FOR_MOMENT_REACH,
        "Choose how far your moments go",
    ),
    (
        FederationCapability.MIN_FOR_SPACE_ITEMS,
        "Space content travels as one space item",
    ),
    (
        FederationCapability.MIN_FOR_MESH_DIRECT,
        "Files directly between unpaired space members",
    ),
    (
        FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND,
        "Safer message routing between households",
    ),
]


#: A stable snake_case slug for every :data:`CAPABILITY_FEATURES` entry,
#: keyed by its label (one version may bring more than one feature — v_96
#: brought subscriber seats and moment reach — so the threshold alone does
#: not name a feature; the comment above each slug names its threshold). The slugs reach the SPA next to
#: the English labels (``lacking_feature_keys`` / ``lagging_feature_keys``),
#: which translates them as ``capability.<slug>``. **They are an API contract:
#: never rename one.** Adding a feature means one tuple in
#: :data:`CAPABILITY_FEATURES` plus one slug here (a test pins the set, and
#: that both cover the same labels).
CAPABILITY_FEATURE_KEYS: dict[str, str] = {
    # MIN_FOR_CALENDAR_TZ
    "Event times in the right time zone": "calendar_time_zones",
    # MIN_FOR_DM_MEDIA_SYNC
    "Photos and files in direct messages": "photos_in_dms",
    # MIN_FOR_HOME_LOCATION_BROADCAST
    "Sharing your home location": "home_location_sharing",
    # MIN_FOR_SPACE_INVITE_REDEEM
    "Invite links for other households": "invite_links_other_households",
    # MIN_FOR_SPACE_KEY_REKEY
    "New space keys when someone leaves": "space_rekey_on_leave",
    # MIN_FOR_REMOTE_MEMBER_ROLE
    "Roles for members from other households": "remote_member_roles",
    # MIN_FOR_REMOTE_ADMIN_KICK
    "Removing members from other households": "remote_member_removal",
    # MIN_FOR_BAZAAR_LISTING
    "Bazaar listings": "bazaar_listings",
    # MIN_FOR_BAZAAR_STATUS
    "Marking bazaar items as sold": "bazaar_sold_status",
    # MIN_FOR_BAZAAR_BIDS
    "Bids and offers in the bazaar": "bazaar_bids",
    # MIN_FOR_SYNC_HTTPS_FALLBACK
    "Syncing when a direct link fails": "sync_https_fallback",
    # MIN_FOR_MEDIA_CHANNEL
    "Faster photo and video transfer": "fast_media_transfer",
    # MIN_FOR_REMOTE_ADMIN_ACTION
    "Admin actions from other households": "remote_admin_actions",
    # MIN_FOR_ADMIN_PROPOSALS
    "Changes that need several admins to agree": "admin_proposals",
    # MIN_FOR_APP_CHANNEL
    "Apps that work across households": "cross_household_apps",
    # MIN_FOR_APP_USER_ROUTING
    "Apps that reach the right person": "app_user_routing",
    # MIN_FOR_INSTANCE_RESYNC
    "Asking a household to send updates again": "household_resync",
    # MIN_FOR_SPACE_SYNC_REJECTED
    "Fixing spaces that got out of step": "space_sync_repair",
    # MIN_FOR_AUTHENTICATED_ROUTE_DISCOVERY
    "Finding a safe path through other households": "safe_route_discovery",
    # MIN_FOR_SPACE_ADMIN_KEY_SHARE
    "Admins running a space without the owner": "admin_key_share",
    # MIN_FOR_SPACE_ROSTER_GOSSIP
    "Member lists shared between households": "roster_gossip",
    # MIN_FOR_ADMIN_AUTHORITATIVE_OPS
    "Admins changing settings while the owner is away": "admin_ops_without_owner",
    # MIN_FOR_USER_IDENTITY_KEY
    "Checking each person's identity": "user_identity_keys",
    # MIN_FOR_IDENTITY_ANCHOR
    "Stable identity when a username changes": "identity_anchor",
    # MIN_FOR_USER_MOVE
    "Moving to another household": "user_move",
    # MIN_FOR_ROUTE_STALE_NACK
    "Noticing when a path through other households breaks": "route_break_notice",
    # MIN_FOR_INVITE_BOOTSTRAP_REDEEM
    "Joining by link without being connected": "invite_link_bootstrap",
    # MIN_FOR_REMOTE_SUBSCRIBER_ROLE
    "Followers from other households": "remote_followers",
    # MIN_FOR_ROUTED_ORIGIN_SIGNATURE
    "Checking who sent a passed-on message": "routed_origin_check",
    # MIN_FOR_ROSTER_SNAPSHOT
    "Up-to-date member lists for every household": "roster_snapshot",
    # MIN_FOR_GALLERY_ALBUM_SYNC
    "Shared gallery albums": "gallery_albums",
    # MIN_FOR_OWNER_BOUND_ALBUM_ID
    "Albums tied to their creator": "album_owner_binding",
    # MIN_FOR_MOMENT_ORIGIN_SIGNATURE
    "Checked moments from other households": "moment_origin_check",
    # MIN_FOR_OWNER_BOUND_CONTENT_ID
    "Posts tied to their creator": "content_owner_binding",
    # MIN_FOR_CROSS_HOUSEHOLD_GROUP_DM
    "Cross-household group chats": "cross_household_group_chats",
    # MIN_FOR_MOMENT_NO_RELAY
    "Moments that are never passed on": "moment_no_relay",
    # MIN_FOR_SPACE_TIMETABLE
    "Space timetables": "space_timetables",
    # MIN_FOR_TASK_PRIORITY_LABELS
    "Task priority and labels": "task_priority_labels",
    # MIN_FOR_SPACE_MODERATOR_ROLE
    "Space moderators": "space_moderators",
    # MIN_FOR_CONTENT_ACCESS_ENFORCEMENT
    "Admin-only space features": "admin_only_features",
    # MIN_FOR_FEDERATED_MODERATION
    "Reviewing posts from other households": "federated_moderation",
    # MIN_FOR_SPACE_AUTHORITY_ROTATION
    "Locking out removed admins": "removed_admin_lockout",
    # MIN_FOR_SPACE_REPORT_SCOPE
    "Space reports for moderators": "space_reports",
    # MIN_FOR_AUTHORITY_EPOCH_ECHO
    "Catching up on missed security updates": "security_update_catch_up",
    # MIN_FOR_FORWARDED_ROLE_CHANGE
    "Role changes from member households": "forwarded_role_changes",
    # MIN_FOR_HOST_SEQUENCED_PAGES
    "Shared pages without lost edits": "shared_pages_no_lost_edits",
    # MIN_FOR_MEMBER_GFS_PUBLISH
    "Members can post without the host": "member_publish",
    # MIN_FOR_STRICT_MEMBER_PUBLISH
    "Anonymous posting through the GFS": "anonymous_gfs_posting",
    # MIN_FOR_PRIVATE_CHANNELS
    "Private spaces through the GFS": "private_gfs_spaces",
    # MIN_FOR_FORWARDED_INVITE_LINK
    "Invite links from member households": "forwarded_invite_links",
    # MIN_FOR_GFS_RELAY_ROUTES
    "Reaching a paired household through a shared GFS": "shared_gfs_relay",
    # MIN_FOR_GFS_RELAY_KEY_EXCHANGE
    "Turning on the GFS fallback for an existing connection": "gfs_fallback_later",
    # MIN_FOR_SPACE_CHAT
    "Chat in spaces": "space_chat",
    # MIN_FOR_SYNC_SERIES_ROWS
    "Recurring events in space catch-up": "synced_recurring_events",
    # MIN_FOR_MULTI_GFS_PUBLISH
    "Posting to every GFS a space is listed on": "multi_gfs_posting",
    # MIN_FOR_MEMBER_PICTURE_RESET_SYNC
    "Removed profile pictures in space catch-up": "synced_picture_resets",
    # MIN_FOR_LOCAL_COMMUNITY_AREA
    "Local communities": "local_communities",
    # MIN_FOR_SPACE_AUTHOR_PROFILE
    "Names for a space's followers": "follower_author_names",
    # MIN_FOR_FOLLOWER_PROFILE_BUNDLE
    "Names for new followers right away": "follower_names_on_join",
    # MIN_FOR_ENCRYPTED_PUBLIC_MOMENTS
    "Public moments encrypted from the GFS": "encrypted_public_moments",
    # MIN_FOR_ENCRYPTED_MOMENT_MEDIA
    "Photos and videos in public moments": "public_moment_media",
    # MIN_FOR_PUBLIC_MOMENT_SENT_AT
    "Time-stamped public moments": "public_moment_sent_at",
    # MIN_FOR_LONG_LIVED_MOMENTS
    "Choose how long followers keep your moments": "follower_moment_retention",
    # MIN_FOR_LATE_MOMENT_DELETES
    "Deletes reach every copy of a moment": "late_moment_deletes",
    # MIN_FOR_ROUTED_MOMENT_REACTIONS
    "Reactions reach authors further away": "routed_moment_reactions",
    # MIN_FOR_GFS_MOMENT_REACTIONS
    "Reactions reach authors you follow through a GFS": "gfs_moment_reactions",
    # MIN_FOR_MOMENT_REACTION_COUNTS
    "Everyone sees the full reaction count": "moment_reaction_counts",
    # MIN_FOR_HIGHLIGHT_AUDIENCE_CHANGE
    "A highlight taken away stays away": "highlight_audience_change",
    # MIN_FOR_REMOTE_REPORT_ANSWER
    "Reporters in other households hear their report was reviewed": "remote_report_answers",
    # MIN_FOR_APP_SESSION_ENDED
    "Games end cleanly when the other household removes the app": "app_games_end_on_uninstall",
    # MIN_FOR_BAZAAR_OFFERS
    "Offers reach sellers in other households": "bazaar_offers",
    # MIN_FOR_BAZAAR_THREAD
    "Ask the seller about a listing": "bazaar_ask_the_seller",
    # MIN_FOR_BAZAAR_FAQ
    "Questions and answers on listings": "bazaar_listing_faq",
    # MIN_FOR_APP_GROUPS
    "Games for groups of players": "app_groups",
    # MIN_FOR_SPACE_APP_TABLES
    "Games in a space": "space_app_tables",
    # MIN_FOR_APP_ENGINES
    "Gift draws": "app_engines",
    # MIN_FOR_SPACE_GALLERY_ITEM_EDIT
    "Edit photos in a space": "space_gallery_item_edits",
    # MIN_FOR_SPACE_MEDIA_REFS
    "Pictures in a space for members who joined by link": "space_media_refs",
    # MIN_FOR_MEDIA_HTTPS
    "Lighter photo and file transfers": "lighter_media_transfers",
    # MIN_FOR_PAGE_MEDIA
    "Pictures in a space's pages": "space_page_media",
    # MIN_FOR_SPACE_MEDIA_ON_DEMAND
    "Older space pictures come back on view": "space_media_on_demand",
    # MIN_FOR_GFS_JOIN_REQUEST
    "Ask to join a global space through the GFS": "gfs_join_requests",
    # MIN_FOR_CONTENT_FILE_HASHES
    "Space pictures and files checked against their hash": "content_file_hashes",
    # MIN_FOR_TRUSTED_FILE_FILLS
    "Admins and moderators fill in missing space pictures": "trusted_file_fills",
    # MIN_FOR_RELAY_MEDIA
    "Members reached through a GFS get pictures in full-size pieces": "relay_media",
    # MIN_FOR_MAILBOX_MEMBER_MESH
    "Every member reaches households that reach a space through a GFS": "mailbox_member_mesh",
    # MIN_FOR_ANON_MEMBER_PUBLISH_ONLY
    "Posting over a GFS without naming the household": "anonymous_gfs_posting_only",
    # MIN_FOR_MULTI_MAILBOX
    "Space updates reach households behind a GFS in one upload": "multi_mailbox",
    # MIN_FOR_SPACE_MEDIA_WANTED
    "Older space pictures arrive when you open them": "space_media_wanted",
    # MIN_FOR_SPACE_POST_REACTIONS
    "Reactions on space posts reach every household": "space_post_reactions",
    # MIN_FOR_ITEM_MERGE_STAMPS
    "Poll votes count the same in every household": "poll_vote_stamps",
    # MIN_FOR_SYNC_PAGES
    "Space sync status, even without the host": "sync_pages",
    # MIN_FOR_SUBSCRIBER_SEATS
    "Follow spaces with one seat on every path": "subscriber_seats",
    # MIN_FOR_MOMENT_REACH
    "Choose how far your moments go": "moment_reach",
    # MIN_FOR_SPACE_ITEMS
    "Space content travels as one space item": "space_items",
    # MIN_FOR_MESH_DIRECT
    "Files directly between unpaired space members": "mesh_direct",
    # MIN_FOR_ROUTED_RETRY_BOUND, MIN_FOR_ROUTE_QUEUED_NACK (v_99, mesh hardening)
    "Safer message routing between households": "safer_routing",
}


def features_missing_below(version: int) -> list[str]:
    """Return the feature labels a peer at ``version`` lacks vs :data:`OURS`.

    A feature is "missing" when its introducing ``min_version`` is strictly
    greater than the peer's advertised ``proto_version``. A peer at
    :data:`OURS` (or higher) lacks nothing; a peer at ``1`` lacks every
    labelled feature. Ordered by version so the SPA renders oldest-gap
    first.
    """
    return [label for ver, label in sorted(CAPABILITY_FEATURES) if ver > version]


def feature_keys_missing_below(version: int) -> list[str]:
    """The :data:`CAPABILITY_FEATURE_KEYS` slugs of
    :func:`features_missing_below`, in the same order."""
    return [
        CAPABILITY_FEATURE_KEYS[label]
        for ver, label in sorted(CAPABILITY_FEATURES)
        if ver > version
    ]


#: The ``MIN_FOR_*`` thresholds whose feature is **shared-space scoped** — a
#: behind member household breaks them for the *whole* space, so a space-admin
#: banner should warn until that household upgrades. Built FROM the
#: :class:`FederationCapability` constants (never literal ints) so the version
#: numbers stay single-sourced.
#:
#: Intentionally EXCLUDED (not space features — they're per-pair / per-user
#: surfaces whose lag affects only the two parties involved, not the space):
#:
#: * ``MIN_FOR_CALENDAR_TZ`` — informational tz field, fail-soft at any version.
#: * ``MIN_FOR_DM_MEDIA_SYNC`` — direct-message media, a 1:1 surface.
#: * ``MIN_FOR_HOME_LOCATION_BROADCAST`` — per-pair home-location sharing.
#: * ``MIN_FOR_APP_CHANNEL`` / ``MIN_FOR_APP_USER_ROUTING`` — Social Home Apps
#:   ride a per-pair / per-user session, not a space content surface.
#: * ``MIN_FOR_USER_IDENTITY_KEY`` — per-user identity binding on the user
#:   roster (USERS_SYNC / USER_UPDATED); its lag affects only the two
#:   households exchanging the roster, not a shared space.
#: * ``MIN_FOR_MOMENT_ORIGIN_SIGNATURE`` — moments are household-broadcast
#:   posts, not space content.
#: * ``MIN_FOR_CROSS_HOUSEHOLD_GROUP_DM`` — group conversations are not
#:   spaces; a behind household only keeps its own people out of groups.
#: * ``MIN_FOR_MOMENT_NO_RELAY`` — moments are household-broadcast posts;
#:   a behind household only misses a protected account's moments.
#: * ``MIN_FOR_MOMENT_REACH`` — moments are household-broadcast posts; a
#:   behind household only misses reach-2 moments (and relays reach-4–5
#:   ones no further than hop 3).
#: * ``MIN_FOR_REMOTE_REPORT_ANSWER`` — a host → reporter's-household note;
#:   a behind household only keeps its own reporters from hearing back, the
#:   space works the same for everyone else.
#: * ``MIN_FOR_APP_SESSION_ENDED`` — Social Home Apps games are per-person
#:   sessions, not a space content surface.
#: * ``MIN_FOR_BAZAAR_THREAD`` — an "Ask the seller" thread is between two
#:   people; a behind household only keeps its own sellers from being
#:   asked, every other listing of the space works the same.
#: * ``MIN_FOR_APP_GROUPS`` — a table opened by picking people is not
#:   space content; a behind household only keeps its own people from
#:   being offered seats.
SPACE_SCOPED_MIN_VERSIONS: frozenset[int] = frozenset(
    {
        FederationCapability.MIN_FOR_SPACE_INVITE_REDEEM,
        FederationCapability.MIN_FOR_SPACE_KEY_REKEY,
        FederationCapability.MIN_FOR_REMOTE_MEMBER_ROLE,
        FederationCapability.MIN_FOR_REMOTE_ADMIN_KICK,
        FederationCapability.MIN_FOR_BAZAAR_LISTING,
        FederationCapability.MIN_FOR_BAZAAR_STATUS,
        FederationCapability.MIN_FOR_BAZAAR_BIDS,
        FederationCapability.MIN_FOR_BAZAAR_OFFERS,
        FederationCapability.MIN_FOR_SYNC_HTTPS_FALLBACK,
        FederationCapability.MIN_FOR_MEDIA_CHANNEL,
        FederationCapability.MIN_FOR_REMOTE_ADMIN_ACTION,
        FederationCapability.MIN_FOR_ADMIN_PROPOSALS,
        FederationCapability.MIN_FOR_AUTHENTICATED_ROUTE_DISCOVERY,
        FederationCapability.MIN_FOR_SPACE_ADMIN_KEY_SHARE,
        FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP,
        FederationCapability.MIN_FOR_ADMIN_AUTHORITATIVE_OPS,
        FederationCapability.MIN_FOR_ROUTE_STALE_NACK,
        FederationCapability.MIN_FOR_INVITE_BOOTSTRAP_REDEEM,
        FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE,
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE,
        FederationCapability.MIN_FOR_ROSTER_SNAPSHOT,
        FederationCapability.MIN_FOR_GALLERY_ALBUM_SYNC,
        FederationCapability.MIN_FOR_OWNER_BOUND_ALBUM_ID,
        FederationCapability.MIN_FOR_OWNER_BOUND_CONTENT_ID,
        FederationCapability.MIN_FOR_SPACE_TIMETABLE,
        FederationCapability.MIN_FOR_TASK_PRIORITY_LABELS,
        FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
        FederationCapability.MIN_FOR_CONTENT_ACCESS_ENFORCEMENT,
        FederationCapability.MIN_FOR_FEDERATED_MODERATION,
        FederationCapability.MIN_FOR_SPACE_AUTHORITY_ROTATION,
        FederationCapability.MIN_FOR_SPACE_REPORT_SCOPE,
        FederationCapability.MIN_FOR_AUTHORITY_EPOCH_ECHO,
        FederationCapability.MIN_FOR_FORWARDED_ROLE_CHANGE,
        FederationCapability.MIN_FOR_HOST_SEQUENCED_PAGES,
        FederationCapability.MIN_FOR_SPACE_CHAT,
        FederationCapability.MIN_FOR_SPACE_AUTHOR_PROFILE,
        # A behind member household's people see every listing without its
        # questions and answers.
        FederationCapability.MIN_FOR_BAZAAR_FAQ,
        # A behind member household's people don't see the space's games.
        FederationCapability.MIN_FOR_SPACE_APP_TABLES,
        # A behind member household keeps the old caption, day and album of
        # a space photo edited elsewhere until it upgrades.
        FederationCapability.MIN_FOR_SPACE_GALLERY_ITEM_EDIT,
        # A behind link-joined member household gets no pictures through
        # the GFS media cache.
        FederationCapability.MIN_FOR_SPACE_MEDIA_REFS,
        # A behind member household's people see the space's pages without
        # the pictures another household added.
        FederationCapability.MIN_FOR_PAGE_MEDIA,
        # A behind member household keeps sender-bound names: its people
        # see every picture, but the bytes are not checked against a hash.
        FederationCapability.MIN_FOR_CONTENT_FILE_HASHES,
        # A behind member household gets a missing picture filled only by
        # the host, not by the space's admins and moderators.
        FederationCapability.MIN_FOR_TRUSTED_FILE_FILLS,
        # A behind member household's people never get an older picture
        # that missed them when they open it (it waits for the catch-up),
        # and a behind host or helper answers no member's request.
        FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED,
        # A behind member household's people see only their own household's
        # reactions on the space's posts, and nobody else sees theirs.
        FederationCapability.MIN_FOR_SPACE_POST_REACTIONS,
        # A behind member household's poll votes are ordered by when they
        # were sent, not when they were made, and it takes the host's vote
        # list instead of merging it — a vote that raced another, or the
        # poll's close, can count differently there.
        FederationCapability.MIN_FOR_ITEM_MERGE_STAMPS,
        # A behind member household cannot verify a follower's reader cert,
        # so it refuses followers' relayed comments and reactions; its people
        # cannot follow.
        FederationCapability.MIN_FOR_SUBSCRIBER_SEATS,
        # A behind member household gets every change of the space as the
        # legacy event (no version floor ends that today); it cannot read a GFS
        # space's items on its channel.
        FederationCapability.MIN_FOR_SPACE_ITEMS,
        # A behind member household is never dialled without a row: a file
        # it holds keeps the mesh route, never a direct link.
        FederationCapability.MIN_FOR_MESH_DIRECT,
    }
)


#: Slugs of household features that share their version with a
#: shared-space feature: :data:`SPACE_SCOPED_MIN_VERSIONS` names thresholds,
#: and v_96 brought both subscriber seats (space-scoped) and moment reach
#: (moments are household broadcasts, see the exclusion list above).
HOUSEHOLD_FEATURE_KEYS: frozenset[str] = frozenset({"moment_reach"})


def _space_scoped(ver: int, label: str) -> bool:
    return (
        ver in SPACE_SCOPED_MIN_VERSIONS
        and CAPABILITY_FEATURE_KEYS[label] not in HOUSEHOLD_FEATURE_KEYS
    )


def space_features_missing_below(version: int) -> list[str]:
    """Space-scoped feature labels a member household at ``version`` lacks.

    Like :func:`features_missing_below`, but restricted to the
    :data:`SPACE_SCOPED_MIN_VERSIONS` subset — the features whose absence on
    one member household degrades the *whole* space. Powers the per-space
    version-compatibility banner (#319 ¶5). Ordered by version so the SPA
    renders the oldest gap first.
    """
    return [
        label
        for ver, label in sorted(CAPABILITY_FEATURES)
        if ver > version and _space_scoped(ver, label)
    ]


def space_feature_keys_missing_below(version: int) -> list[str]:
    """The :data:`CAPABILITY_FEATURE_KEYS` slugs of
    :func:`space_features_missing_below`, in the same order."""
    return [
        CAPABILITY_FEATURE_KEYS[label]
        for ver, label in sorted(CAPABILITY_FEATURES)
        if ver > version and _space_scoped(ver, label)
    ]
