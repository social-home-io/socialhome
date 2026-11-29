"""Tests for :class:`SpaceInviteTokenRedeemCoordinator` (§D2).

Covers both halves of the cross-instance round-trip:

* **Sender side** — ``request_redeem`` against an unpaired peer raises
  immediately; against a CONFIRMED peer ships REDEEM and parks an
  awaitable Future keyed on the nonce.
* **Issuer side** — ``_on_redeem`` consumes the token, seats the
  remote redeemer, and ships ACK; on a missing / expired / exhausted
  token (or storage error) ships DENY with a ``reason``.
* **Round-trip** — wire two coordinator instances against a shared
  in-memory federation bus so a REDEEM minted by one resolves the
  other's Future via the issuer's natural ACK.
* **Timeout** — when the issuer never responds the Future raises
  ``TimeoutError`` and the pending entry is cleaned up.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    derive_user_id,
    ed25519_public_key,
    generate_identity_keypair,
    generate_x25519_keypair,
    sign_ed25519,
)
from socialhome.domain.events import SpaceMemberJoined, SpaceRemoteSeatLive
from socialhome.domain.federation import (
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.domain.federation_capabilities import OURS, FederationCapability
from socialhome.domain.member_card import MemberCard
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatureAccess,
    SpaceFeatures,
    SpaceMember,
    SpacePermissionError,
    SpaceRole,
    SpaceType,
)
from socialhome.domain.writer_cert import WRITER_SCOPE_WRITE
from socialhome.federation import invite_token_redeem as itr
from socialhome.federation.invite_bootstrap import (
    KIND_REDEEM,
    KIND_REDEEM_ACK,
    BootstrapEnvelopeTooLarge,
    InviteBootstrapHint,
    sign_bootstrap_body,
)
from socialhome.federation.invite_token_redeem import (
    BOOTSTRAP_DENY_CLIENT_MESSAGE,
    BOOTSTRAP_INBOUND_LIMIT,
    BOOTSTRAP_INBOUND_WINDOW_S,
    BOOTSTRAP_PER_SENDER_LIMIT,
    BOOTSTRAP_PER_SENDER_WINDOW_S,
    BOOTSTRAP_TOO_LARGE_CLIENT_MESSAGE,
    REDEEM_DENY_REASON,
    SEATABLE_REMOTE_ROLES,
    SpaceInviteTokenRedeemCoordinator,
)
from socialhome.federation.keywrap_seal import seal_to_keywrap
from socialhome.federation.member_card import build_card
from socialhome.rate_limiter import RateLimiter
from socialhome.repositories.space_remote_member_repo import SpaceRemoteMember
from socialhome.services.gfs_relay_inbound import DEFERRED_RESPONSE, GfsRelayInbound
from socialhome.services.space_writer_cert_service import SpaceWriterCertService
from tests.local_area_budget import memory_budget

#: The redeeming household's identity key. Its person ``alice``'s user id
#: derives from it (P5 person-ID anchor): a host seats a redeemer only when
#: ``derive_user_id(redeemer household pk, anchor) == user_id``.
_REDEEMER_IDENTITY = generate_identity_keypair()
U_LOCAL = derive_user_id(_REDEEMER_IDENTITY.public_key, "alice")

# ── Test doubles ──────────────────────────────────────────────────────


@dataclass
class _FakeInstance:
    """Stand-in for :class:`RemoteInstance` carrying just the fields the
    coordinator inspects."""

    id: str
    status: PairingStatus = PairingStatus.CONFIRMED
    #: Carried over when a stale (non-CONFIRMED) row is replaced by a
    #: space-session seat — the peer may already hold this URL.
    local_inbox_id: str = "existing-inbox-id"
    #: A paired peer by default; ``SPACE_SESSION`` for a household seated
    #: through an invite link (its §D2 redeem rides the connection server).
    source: InstanceSource = InstanceSource.MANUAL


class _FakeFederationRepo:
    def __init__(self, instances: dict[str, _FakeInstance] | None = None):
        self._instances = instances or {}

    async def get_instance(self, instance_id):
        return self._instances.get(instance_id)


class _FakeUserRepo:
    def __init__(self, users: dict[str, object] | None = None):
        self._users = users or {}

    async def get_by_user_id(self, user_id):
        return self._users.get(user_id)

    async def list_by_ids(self, ids):
        return [self._users[i] for i in ids if i in self._users]


class _FakeSpaceRepo:
    """In-memory ``space_repo`` slice.

    Holds an `invite_tokens` dict the test pre-seeds; ``consume_invite_token``
    decrements ``uses_remaining`` atomically and returns the row (or None on
    expired / exhausted). ``add_space_instance`` + ``is_banned`` round-trip
    via plain attributes so tests can assert on them.
    """

    def __init__(self):
        self.tokens: dict[str, dict] = {}
        self.space_instances: list[tuple[str, str]] = []
        self.bans: set[tuple[str, str]] = set()
        #: P7b household bans: (space_id, instance_id).
        self.household_bans: set[tuple[str, str]] = set()
        # Which pending invitations a seated redeem expired (migration 0093).
        self.expired_except: tuple[str, frozenset[str]] | None = None
        # Allow tests to force an exception out of consume_invite_token.
        self.consume_should_raise: Exception | None = None
        # §D1b stub bookkeeping — the coordinator now seats a local
        # stub + membership row after a successful redeem. Tests can
        # assert on these dicts.
        self.spaces: dict = {}
        self.members: list = []
        # Pre-seed ``get`` returns; tests that drive the issuer-side
        # _on_redeem should populate this so the ACK can carry meta.
        self.space_rows_for_get: dict = {}
        #: Tokens a rolled-back redeem handed a use back to.
        self.released: list[str] = []
        #: space_id → owner user_id the ACK roster named (migration 0070).
        self.owner_user_ids: dict[str, str] = {}
        #: Join requests (a local community's edge review) and the
        #: (space, user, household) approvals an admin gave.
        self.join_requests: list[dict] = []
        self.approved: set[tuple[str, str, str]] = set()

    async def set_owner_user_id(self, space_id, user_id):
        self.owner_user_ids[space_id] = user_id

    # ── Join requests (a local community's edge review) ─────────────
    async def save_join_request(self, space_id, user_id, **kw):
        rows = self.join_requests
        rid = kw.get("request_id") or f"rid-{len(rows) + 1}"
        rows.append(
            {
                "id": rid,
                "space_id": space_id,
                "user_id": user_id,
                "status": "pending",
                **kw,
            }
        )
        return rid

    async def list_pending_join_requests(self, space_id):
        return [
            r
            for r in self.join_requests
            if r["space_id"] == space_id and r["status"] == "pending"
        ]

    async def has_approved_join_request(
        self, space_id, user_id, *, remote_applicant_instance_id, within_days
    ):
        return (space_id, user_id, remote_applicant_instance_id) in self.approved

    async def get_live_invite_token(self, token):
        """Read-only peek — mirrors the repo's "live" predicate exactly and
        must never move ``uses_remaining``."""
        row = self.tokens.get(token)
        if row is None or row.get("expired") or row["uses_remaining"] <= 0:
            return None
        return {
            "token": token,
            "space_id": row["space_id"],
            "created_by": row["created_by"],
            "uses_remaining": row["uses_remaining"],
            "expires_at": row.get("expires_at"),
            "role": row.get("role", SpaceRole.MEMBER.value),
        }

    async def consume_invite_token(
        self, token, *, redeemer_user_id=None, redeemer_instance_id=None
    ):
        if self.consume_should_raise is not None:
            raise self.consume_should_raise
        row = self.tokens.get(token)
        if row is None:
            return None
        if row.get("expired"):
            return None
        if row["uses_remaining"] <= 0:
            return None
        # Mirrors the real repo: the §13.7 ban is folded into the same
        # atomic statement, so a banned redeemer never moves the counter.
        if (
            redeemer_user_id is not None
            and (
                row["space_id"],
                redeemer_user_id,
            )
            in self.bans
        ):
            return None
        if (
            redeemer_instance_id is not None
            and (row["space_id"], redeemer_instance_id) in self.household_bans
        ):
            return None
        row["uses_remaining"] -= 1
        return {
            "space_id": row["space_id"],
            "created_by": row["created_by"],
            "uses_remaining": row["uses_remaining"],
            "expires_at": row.get("expires_at"),
            # Migration 0053 — the seat the issuer minted the link for.
            "role": row.get("role", SpaceRole.MEMBER.value),
            # Migration 0079 — the link's type.
            "via": row.get("via", "gfs"),
            # The GFS connection the link was parked on, if any.
            "gfs_id": row.get("gfs_id"),
            # Migration 0143 — the household an approval's token is bound to.
            "bound_instance_id": row.get("bound_instance_id"),
        }

    async def release_invite_token_use(self, token):
        row = self.tokens.get(token)
        if row is None:
            return
        self.released.append(token)
        row["uses_remaining"] += 1

    async def get_invite_token_space_id(self, token):
        row = self.tokens.get(token)
        return row["space_id"] if row is not None else None

    async def get_invite_token_role(self, space_id, token):
        row = self.tokens.get(token)
        if row is None or row["space_id"] != space_id:
            return None
        return row.get("role") or "member"

    async def add_space_instance(self, space_id, instance_id):
        self.space_instances.append((space_id, instance_id))

    async def is_banned(self, space_id, user_id):
        return (space_id, user_id) in self.bans

    async def is_household_banned(self, space_id, instance_id):
        return (space_id, instance_id) in self.household_bans

    async def get(self, space_id):
        return self.space_rows_for_get.get(space_id)

    async def save(self, space):
        self.spaces[space.id] = space
        return space

    async def save_member(self, member):
        self.members.append(member)

    async def get_member(self, space_id, user_id):
        for m in self.members:
            if m.space_id == space_id and m.user_id == user_id:
                return m
        return None

    async def list_members(self, space_id):
        return [m for m in self.members if getattr(m, "space_id", None) == space_id]

    async def list_local_member_user_ids(self, space_id):
        # Every seat this fake saves is one of its household's own people.
        return [m.user_id for m in await self.list_members(space_id)]

    # ── Migration 0093 (owner statement / inviting admin) ─────────────
    async def get_space_seed(self, space_id):
        return None

    async def get_invited_by(self, space_id):
        return None

    async def set_invited_by(self, space_id, instance_id):
        pass

    async def set_owner_statement(self, space_id, statement_json):
        pass

    async def list_member_instances(self, space_id):
        return [i for s, i in self.space_instances if s == space_id]

    async def remove_space_instance(self, space_id, instance_id):
        self.space_instances = [
            p for p in self.space_instances if p != (space_id, instance_id)
        ]

    async def expire_remote_invitations_except(self, space_id, keep_instance_ids):
        self.expired_except = (space_id, keep_instance_ids)

    async def purge(self, space_id):
        self.spaces.pop(space_id, None)
        self.space_rows_for_get.pop(space_id, None)


class _FakeRemoteMemberRepo:
    def __init__(self):
        self.added: list[dict] = []
        self.removed: list[tuple[str, str, str]] = []
        self.roles: list[tuple[str, str, str, str]] = []

        #: ``(space, instance, user) -> seat kwargs`` — the live roster.
        self.live: dict[tuple[str, str, str], dict] = {}

    async def add(self, **kwargs):
        self.added.append(kwargs)
        key = (kwargs["space_id"], kwargs["instance_id"], kwargs["user_id"])
        self.live[key] = kwargs

    async def set_role(self, space_id, instance_id, user_id, role):
        self.roles.append((space_id, instance_id, user_id, role))
        key = (space_id, instance_id, user_id)
        if key in self.live:
            self.live[key] = {**self.live[key], "role": role}

    async def remove(self, space_id, instance_id, user_id):
        self.removed.append((space_id, instance_id, user_id))
        self.live.pop((space_id, instance_id, user_id), None)

    async def get(self, space_id, instance_id, user_id):
        row = self.live.get((space_id, instance_id, user_id))
        if row is None:
            return None
        return SimpleNamespace(
            space_id=space_id,
            instance_id=instance_id,
            user_id=user_id,
            role=row.get("role", SpaceRole.MEMBER.value),
        )

    async def list_for_space(self, space_id):
        return []


class _FakeFederationService:
    """Captures outbound ``send_event`` calls for assertion."""

    def __init__(
        self,
        *,
        peer_min_version: int = 99,
        own_instance_id: str = "self",
        identity=None,
    ):
        self._event_registry = _FakeRegistry()
        self.sent: list[dict] = []
        # Tests can lower this to simulate a pre-v_6 issuer; the
        # coordinator's outbound gate checks ``peer_supports`` before
        # sending REDEEM, so a v_5 issuer should be 422'd up front.
        self._peer_min_version = peer_min_version
        self._own_instance_id = own_instance_id
        self.identity = identity or generate_identity_keypair()
        #: ``instance_id -> Ed25519 identity pk`` this node has pinned,
        #: read by the v_31 routed origin-authentication check.
        self.identity_pks: dict[str, bytes] = {}
        #: Events handed to ``record_mesh_member_claim`` (migration 0078).
        self.mesh_claims: list = []

    async def record_mesh_member_claim(self, event, *, notify=True):
        self.mesh_claims.append((event, notify))
        return True

    @property
    def own_instance_id(self) -> str:
        return self._own_instance_id

    @property
    def own_identity_seed(self) -> bytes:
        return self.identity.private_key

    @property
    def own_identity_pk(self) -> bytes:
        return self.identity.public_key

    async def peer_identity_public_key(self, instance_id: str) -> bytes | None:
        return self.identity_pks.get(instance_id)

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        self.sent.append(
            {
                "to": to_instance_id,
                "event_type": event_type,
                "payload": payload,
            }
        )

        # Returning a SimpleNamespace mimics DeliveryResult enough for
        # the coordinator's needs — it never inspects the return value.
        return SimpleNamespace(ok=True, instance_id=to_instance_id)

    async def peer_supports(self, instance_id, *, min_version):
        return self._peer_min_version >= min_version

    def space_write_gates(self, *, hold_for_seat: bool = True) -> list:
        # A recording stand-in: the real composition is pinned by
        # tests/protocol/test_space_item_equivalence.py.
        self.hold_for_seat = hold_for_seat
        return self.post_decrypt_gate_steps(include_ban_check=True)

    def post_decrypt_gate_steps(self, *, include_ban_check: bool = False) -> list:
        """§24.11 gates the routed handler runs on an unwrapped inner
        event. No repos wired in these fixtures → nothing to enforce."""
        return []


class _FakeRegistry:
    def __init__(self):
        self.bindings: dict = {}

    def register(self, event_type, handler):
        self.bindings.setdefault(event_type, []).append(handler)


class _LinkedFederationService(_FakeFederationService):
    """A ``send_event`` shim that, instead of stashing the envelope,
    delivers it straight into a paired coordinator's registry so the
    round-trip test can run without any real transport.
    """

    def __init__(self, *, own_instance_id: str = "self", identity=None):
        super().__init__(own_instance_id=own_instance_id, identity=identity)
        self.peer: SpaceInviteTokenRedeemCoordinator | None = None
        self.from_instance: str = ""
        self.to_instance: str = ""

    async def peer_identity_public_key(self, instance_id: str) -> bytes | None:
        # The linked peer is a paired household: its key is pinned.
        if self.peer is not None and instance_id == self.to_instance:
            return self.peer._federation.own_identity_pk  # type: ignore[attr-defined]
        return await super().peer_identity_public_key(instance_id)

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        self.sent.append(
            {
                "to": to_instance_id,
                "event_type": event_type,
                "payload": payload,
            }
        )
        if self.peer is None:
            return SimpleNamespace(ok=False, instance_id=to_instance_id)
        ev = FederationEvent(
            msg_id="m-" + event_type.value,
            event_type=event_type,
            from_instance=self.from_instance,
            to_instance=to_instance_id,
            timestamp="2026-05-22T00:00:00Z",
            payload=payload,
        )
        # Dispatch on the peer's registry in a background task so the
        # caller's ``await`` returns immediately (mirrors the real
        # transport's fire-and-forget shape).
        peer_reg = self.peer._federation._event_registry  # type: ignore[attr-defined]
        handlers = peer_reg.bindings.get(event_type, [])
        for handler in handlers:
            await handler(ev)
        return SimpleNamespace(ok=True, instance_id=to_instance_id)


# ── Coordinator factory ───────────────────────────────────────────────


def _make_user(user_id: str = U_LOCAL, *, identity_anchor: str | None = None):
    return SimpleNamespace(
        username="alice",
        display_name="Alice",
        public_key="pk-alice",
        user_id=user_id,
        identity_anchor=identity_anchor,
        person_anchor=identity_anchor or "alice",
    )


def _make_coordinator(
    *,
    federation=None,
    space_repo=None,
    remote_members=None,
    user_repo=None,
    federation_repo=None,
    timeout: float = 10.0,
    child_protection=None,
):
    bus = AsyncMock()
    bus.publish = AsyncMock()
    return SpaceInviteTokenRedeemCoordinator(
        bus=bus,
        federation_service=federation or _FakeFederationService(),
        space_repo=space_repo or _FakeSpaceRepo(),
        space_remote_member_repo=remote_members or _FakeRemoteMemberRepo(),
        user_repo=user_repo or _FakeUserRepo({U_LOCAL: _make_user()}),
        federation_repo=federation_repo or _FakeFederationRepo(),
        timeout=timeout,
        child_protection_service=child_protection,
        local_area_budget=memory_budget(),
    )


def _a_space(space_id, *, owner_instance_id="issuer-1", min_age=0):
    """A minimal host space the issuer ships in the ACK's space_meta."""
    return Space(
        id=space_id,
        name="Shared",
        owner_instance_id=owner_instance_id,
        owner_username="owner",
        identity_public_key="aa" * 32,
        config_sequence=1,
        # The connection-server option is ON: the bootstrap tests redeem
        # through the relay (an OFF private space refuses that).
        features=SpaceFeatures(private_gfs=True),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
        min_age=min_age,
    )


# ── Sender-side tests ─────────────────────────────────────────────────


async def test_redeem_against_unpaired_issuer_raises():
    """An issuer with no CONFIRMED ``RemoteInstance`` row rejects
    immediately — the SPA should pair first."""
    coord = _make_coordinator(federation_repo=_FakeFederationRepo({}))
    with pytest.raises(SpacePermissionError) as exc:
        await coord.request_redeem(
            "tkn",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="peer-1",
        )
    assert "not a confirmed peer" in str(exc.value)


async def test_redeem_against_pending_issuer_raises():
    """A peer in PENDING_SENT — i.e. handshake half-done — is not yet
    eligible to receive REDEEM events."""
    fr = _FakeFederationRepo(
        {"peer-1": _FakeInstance("peer-1", status=PairingStatus.PENDING_SENT)},
    )
    coord = _make_coordinator(federation_repo=fr)
    with pytest.raises(SpacePermissionError):
        await coord.request_redeem(
            "tkn",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="peer-1",
        )


async def test_redeem_missing_local_user_raises():
    """If the redeemer's local user row vanished between auth and
    redeem, surface a permission-shape error rather than a 500."""
    fr = _FakeFederationRepo({"peer-1": _FakeInstance("peer-1")})
    coord = _make_coordinator(federation_repo=fr, user_repo=_FakeUserRepo({}))
    with pytest.raises(SpacePermissionError):
        await coord.request_redeem(
            "tkn",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="peer-1",
        )


# ── Round-trip tests ──────────────────────────────────────────────────


def _wire_pair(
    token_row: dict,
    *,
    redeemer_banned: bool = False,
    sender_child_protection=None,
):
    """Create a sender + issuer coordinator pair linked through
    ``_LinkedFederationService`` so the round-trip runs in-memory.

    Returns ``(sender, issuer, sender_fed, issuer_fed)``.
    """
    sender_fed = _LinkedFederationService(identity=_REDEEMER_IDENTITY)
    issuer_fed = _LinkedFederationService()
    issuer_repo = _FakeSpaceRepo()
    issuer_repo.tokens["good-token"] = token_row
    if redeemer_banned:
        issuer_repo.bans.add((token_row["space_id"], U_LOCAL))
    issuer_members = _FakeRemoteMemberRepo()

    sender = _make_coordinator(
        federation=sender_fed,
        federation_repo=_FakeFederationRepo(
            {"issuer-1": _FakeInstance("issuer-1")},
        ),
        child_protection=sender_child_protection,
    )
    issuer = _make_coordinator(
        federation=issuer_fed,
        space_repo=issuer_repo,
        remote_members=issuer_members,
        user_repo=_FakeUserRepo({}),
    )
    sender.attach_to(sender_fed)
    issuer.attach_to(issuer_fed)
    sender_fed.peer = issuer
    sender_fed.from_instance = "sender-1"
    sender_fed.to_instance = "issuer-1"
    issuer_fed.peer = sender
    issuer_fed.from_instance = "issuer-1"
    issuer_fed.to_instance = "sender-1"
    return (sender, issuer, sender_fed, issuer_fed, issuer_repo, issuer_members)


async def test_redeem_round_trip_success():
    """A live token + CONFIRMED peer → ACK arrives, sender's Future
    resolves with ``{space_id, role}``. Issuer's side seats the
    redeemer as a SpaceRemoteMember and adds the receiver's
    space_instance row."""
    sender, _issuer, _sf, _if, issuer_repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-1",
            "created_by": "owner",
            "uses_remaining": 1,
        },
    )
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result == {"space_id": "sp-1", "role": "member"}
    # Issuer seated the redeemer with the identity we shipped.
    assert len(issuer_members.added) == 1
    seat = issuer_members.added[0]
    assert seat["space_id"] == "sp-1"
    assert seat["instance_id"] == "sender-1"
    assert seat["user_id"] == U_LOCAL
    assert seat["user_pk"] == "pk-alice"
    assert seat["display_name"] == "Alice"
    # Issuer also registered the receiver as a space_instance + token
    # is now exhausted.
    assert ("sp-1", "sender-1") in issuer_repo.space_instances
    assert issuer_repo.tokens["good-token"]["uses_remaining"] == 0


async def test_redeem_round_trip_persists_local_space_instance():
    """On ACK the receiver adds its own ``space_instances`` row so the
    issuer's household will receive subsequent fan-outs."""
    sender, _issuer, *_rest = _wire_pair(
        {
            "space_id": "sp-2",
            "created_by": "owner",
            "uses_remaining": 1,
        },
    )
    # The sender's space_repo (separate from the issuer's) should
    # learn the (space_id, issuer_instance_id) mapping after ACK.
    sender_repo = sender._spaces  # type: ignore[attr-defined]
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert ("sp-2", "issuer-1") in sender_repo.space_instances


async def test_redeem_seats_local_stub_and_membership_from_ack_meta():
    """Core §D1b fix: when the issuer's ACK carries space_meta, the
    redeemer's side seats a local stub + membership so /api/spaces shows
    the space. Regression — _on_redeem_ack used to drop space_meta, so this
    block never ran and a cross-household invite-link redeem surfaced
    nothing locally."""
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-meta", "created_by": "owner", "uses_remaining": 1},
    )
    # Seed the issuer's space so its ACK ships a space_meta snapshot.
    issuer_repo.space_rows_for_get["sp-meta"] = _a_space("sp-meta")
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    sender_repo = sender._spaces  # type: ignore[attr-defined]
    # Stub + membership now seated locally (were never created before).
    assert "sp-meta" in sender_repo.spaces
    assert any(
        m.space_id == "sp-meta" and m.user_id == U_LOCAL for m in sender_repo.members
    )
    assert ("sp-meta", "issuer-1") in sender_repo.space_instances
    # A redeem is the user's accept: pending private invitations from any
    # other household for this space can no longer be joined (0093).
    assert sender_repo.expired_except == ("sp-meta", frozenset({"issuer-1"}))


def _joins_announced(coordinator) -> list[tuple[str, str, str]]:
    """The ``SpaceMemberJoined`` events *coordinator* published."""
    return [
        (ev.space_id, ev.user_id, ev.role)
        for ev in (c.args[0] for c in coordinator._bus.publish.await_args_list)
        if isinstance(ev, SpaceMemberJoined)
    ]


async def test_a_redeem_announces_the_new_local_member():
    """The joiner side of a redeem says "a local person is a member now"
    with the event a host-side seat publishes. Nothing did: a household
    that joined a publicly readable space took its fan-out seat on the
    space's connection servers (``GfsMemberPublishService`` reacts to this
    event) only on its next reconnect, and received nothing published
    through them until then."""
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-meta", "created_by": "owner", "uses_remaining": 2},
    )
    issuer_repo.space_rows_for_get["sp-meta"] = _a_space("sp-meta")
    await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert _joins_announced(sender) == [("sp-meta", U_LOCAL, "member")]

    # A second redeem for a person already seated announces nothing more.
    await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert _joins_announced(sender) == [("sp-meta", U_LOCAL, "member")]


async def test_a_redeem_that_seats_nobody_announces_nobody():
    """No snapshot in the ACK (an old issuer): no stub, no membership row,
    so no join to announce."""
    sender, *_rest = _wire_pair(
        {"space_id": "sp-1", "created_by": "owner", "uses_remaining": 1},
    )
    await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert sender._spaces.members == []  # type: ignore[attr-defined]
    assert _joins_announced(sender) == []


async def test_a_bootstrap_redeem_announces_the_new_local_member():
    """The same for a household seated from a link through a connection
    server alone — the one that has no other way to the space."""
    env = _bootstrap_pair()
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert _joins_announced(env.redeemer) == [("space-1", U_LOCAL, "member")]


async def test_redeem_blocks_underage_minor_and_seats_nothing():
    """§CP.F1 — a protected minor redeeming a link to a remote 18+ space is
    refused locally: nothing is seated (no stub, membership, or
    space_instance) and a SpacePermissionError (→ 403) propagates."""
    cp = SimpleNamespace(is_age_allowed=AsyncMock(return_value=False))
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-18", "created_by": "owner", "uses_remaining": 1},
        sender_child_protection=cp,
    )
    issuer_repo.space_rows_for_get["sp-18"] = _a_space("sp-18", min_age=18)
    with pytest.raises(SpacePermissionError, match="18"):
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    sender_repo = sender._spaces  # type: ignore[attr-defined]
    assert sender_repo.spaces == {}
    assert sender_repo.members == []
    assert sender_repo.space_instances == []  # not even the routing mapping
    cp.is_age_allowed.assert_awaited_once_with(U_LOCAL, 18)


async def test_redeem_coerces_out_of_set_min_age_no_crash():
    """A malicious issuer shipping a non-conforming min_age (e.g. 15) must
    not crash the redeemer — it coerces to 0 (no restriction) and seats."""
    cp = SimpleNamespace(is_age_allowed=AsyncMock(return_value=True))
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-bad", "created_by": "owner", "uses_remaining": 1},
        sender_child_protection=cp,
    )
    issuer_repo.space_rows_for_get["sp-bad"] = _a_space("sp-bad", min_age=15)
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    # Coerced to 0 before the gate — is_age_allowed called with 0, seated.
    cp.is_age_allowed.assert_awaited_once_with(U_LOCAL, 0)
    assert "sp-bad" in sender._spaces.spaces  # type: ignore[attr-defined]


async def test_redeem_allows_old_enough_minor():
    """A 16-year-old minor IS seated into a 13+ space — is_age_allowed True."""
    cp = SimpleNamespace(is_age_allowed=AsyncMock(return_value=True))
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-13", "created_by": "owner", "uses_remaining": 1},
        sender_child_protection=cp,
    )
    issuer_repo.space_rows_for_get["sp-13"] = _a_space("sp-13", min_age=13)
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert "sp-13" in sender._spaces.spaces  # type: ignore[attr-defined]


async def test_redeem_refuses_when_space_owned_by_another_host():
    """§D1b anti-hijack — a redeem ACK whose space_id collides with a space
    we already hold under a DIFFERENT host is refused: nothing seated, 403.
    Guards against a malicious issuer clobbering our config + content key."""
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-own", "created_by": "owner", "uses_remaining": 1},
    )
    issuer_repo.space_rows_for_get["sp-own"] = _a_space("sp-own")
    # We already hold sp-own locally, owned by a DIFFERENT host.
    sender._spaces.space_rows_for_get["sp-own"] = _a_space(  # type: ignore[attr-defined]
        "sp-own",
        owner_instance_id="the-real-host",
    )
    # …and a member here already joined it (migration 0093: only a stub
    # nobody accepted yet gives way to another owner).
    accepted = SpaceMember(
        space_id="sp-own", user_id="u-earlier", role="member", joined_at="t"
    )
    sender._spaces.members.append(accepted)  # type: ignore[attr-defined]
    with pytest.raises(SpacePermissionError, match="conflicts"):
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert sender._spaces.members == [accepted]  # type: ignore[attr-defined]
    assert sender._spaces.space_instances == []  # type: ignore[attr-defined]


async def test_an_unproven_claim_never_replaces_another_stub():
    """Migration 0093 — a space this household already joined under another
    owner is never taken over by a later join: the redeem is refused and the
    earlier row stays (first accepted join wins)."""
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-own", "created_by": "owner", "uses_remaining": 1},
    )
    issuer_repo.space_rows_for_get["sp-own"] = _a_space("sp-own")
    sender._spaces.space_rows_for_get["sp-own"] = _a_space(  # type: ignore[attr-defined]
        "sp-own",
        owner_instance_id="an-earlier-claimant",
    )
    with pytest.raises(SpacePermissionError, match="conflicts"):
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert "sp-own" not in sender._spaces.spaces  # type: ignore[attr-defined]


async def test_redeem_with_expired_token_sends_deny():
    """An issuer-side ``consume_invite_token`` miss → DENY with a
    user-visible reason → receiver's Future raises
    ``SpacePermissionError`` carrying that reason."""
    sender, _issuer, _sf, _if, _issuer_repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-3",
            "created_by": "owner",
            "uses_remaining": 1,
            "expired": True,
        },
    )
    with pytest.raises(SpacePermissionError) as exc:
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert str(exc.value) == REDEEM_DENY_REASON
    # No member should have been seated.
    assert issuer_members.added == []


async def test_redeem_with_no_remaining_uses_sends_deny():
    """A token already burned through its uses_remaining → DENY,
    receiver raises with the same reason."""
    sender, _issuer, _sf, _if, _repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-4",
            "created_by": "owner",
            "uses_remaining": 0,
        },
    )
    with pytest.raises(SpacePermissionError):
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert issuer_members.added == []


async def test_redeem_with_banned_redeemer_sends_deny():
    """A live token can still be vetoed by an issuer-side ban."""
    sender, _issuer, _sf, _if, _repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-5",
            "created_by": "owner",
            "uses_remaining": 1,
        },
        redeemer_banned=True,
    )
    with pytest.raises(SpacePermissionError) as exc:
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert str(exc.value) == REDEEM_DENY_REASON
    assert issuer_members.added == []


async def test_redeem_with_unknown_token_sends_deny():
    """A token the issuer's repo doesn't recognise → DENY."""
    sender, _issuer, _sf, _if, _repo, _members = _wire_pair(
        # _wire_pair seeds "good-token"; we'll redeem a *different*
        # token below so the consume returns None.
        {
            "space_id": "sp-x",
            "created_by": "owner",
            "uses_remaining": 1,
        },
    )
    with pytest.raises(SpacePermissionError):
        await sender.request_redeem(
            "unknown-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )


async def test_redeem_issuer_storage_error_sends_deny():
    """If ``consume_invite_token`` raises on the issuer side, send DENY
    rather than leaving the receiver hanging."""
    sender, _issuer, _sf, _if, issuer_repo, _members = _wire_pair(
        {
            "space_id": "sp-6",
            "created_by": "owner",
            "uses_remaining": 1,
        },
    )
    issuer_repo.consume_should_raise = RuntimeError("disk full")
    with pytest.raises(SpacePermissionError) as exc:
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert str(exc.value) == REDEEM_DENY_REASON


# ── Timeout tests ─────────────────────────────────────────────────────


async def test_redeem_timeout_raises_timeout_error():
    """When the issuer never sends ACK / DENY, the Future resolves with
    ``TimeoutError`` and the pending dict is cleaned up so a late ACK
    won't trip an assertion."""
    fed = _FakeFederationService()  # absorbs send_event; never ACKs back
    coord = _make_coordinator(
        federation=fed,
        federation_repo=_FakeFederationRepo(
            {"issuer-1": _FakeInstance("issuer-1")},
        ),
        timeout=0.05,
    )
    with pytest.raises(TimeoutError):
        await coord.request_redeem(
            "any-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    # Pending registry is drained — a late ACK is a no-op.
    assert coord._pending == {}


# ── Attach / wiring tests ─────────────────────────────────────────────


async def test_attach_to_registers_three_handlers():
    """`attach_to` wires the three event-type → handler bindings."""
    coord = _make_coordinator()
    reg = _FakeRegistry()

    class _FakeFedSvc:
        def __init__(self):
            self._event_registry = reg

    coord.attach_to(_FakeFedSvc())  # type: ignore[arg-type]
    assert FederationEventType.SPACE_INVITE_TOKEN_REDEEM in reg.bindings
    assert FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK in reg.bindings
    assert FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY in reg.bindings


async def test_late_ack_after_timeout_is_noop():
    """A delayed ACK for a nonce that already timed out must not raise
    — the receiver may simply have moved on."""
    coord = _make_coordinator()
    ev = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        from_instance="issuer-1",
        to_instance="sender-1",
        timestamp="2026-05-22T00:00:00Z",
        payload={"redeem_nonce": "stale", "space_id": "sp-x"},
    )
    await coord._on_redeem_ack(ev)  # no exception


async def test_redeem_missing_nonce_in_payload_skipped():
    """A REDEEM with no nonce — likely a malformed peer — is dropped."""
    fed = _FakeFederationService()
    coord = _make_coordinator(federation=fed)
    ev = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        from_instance="peer-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={"invite_token": "tkn"},  # no redeem_nonce
    )
    await coord._on_redeem(ev)
    assert fed.sent == []  # no DENY shipped — we can't key it


async def test_redeem_missing_redeemer_user_id_sends_deny():
    """A REDEEM with a nonce but no redeemer_user_id → DENY (we have
    enough info to reply, but not enough to seat anyone)."""
    fed = _FakeFederationService()
    coord = _make_coordinator(federation=fed)
    ev = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        from_instance="peer-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={"redeem_nonce": "n1", "invite_token": "tkn"},
    )
    await coord._on_redeem(ev)
    assert len(fed.sent) == 1
    assert (
        fed.sent[0]["event_type"] is FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY
    )


async def test_redeem_deny_with_no_reason_uses_default():
    """A DENY shipped without a ``reason`` still resolves the Future
    with a non-empty SpacePermissionError."""
    coord = _make_coordinator()
    loop = asyncio.get_event_loop()
    fut: asyncio.Future = loop.create_future()
    coord._pending["n1"] = fut
    # Every path that mints a nonce records who it was addressed to;
    # ``_on_redeem_deny`` fails closed without it.
    coord._pending_issuer["n1"] = "issuer-1"
    ev = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
        from_instance="issuer-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={"redeem_nonce": "n1"},
    )
    await coord._on_redeem_deny(ev)
    with pytest.raises(SpacePermissionError) as exc:
        fut.result()
    assert str(exc.value)  # non-empty


# ── Edge-case coverage tests for late ACK / DENY paths + storage errors ──


async def test_redeem_deny_missing_nonce_is_silent_noop():
    """A DENY envelope missing ``redeem_nonce`` is dropped silently —
    can't resolve a Future without an id to look up. Belt-and-suspenders
    for malformed inbound traffic."""
    coord = _make_coordinator()
    ev = FederationEvent(
        msg_id="m-no-nonce",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
        from_instance="issuer-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={"reason": "no nonce attached"},
    )
    # Should not raise.
    await coord._on_redeem_deny(ev)


async def test_redeem_deny_with_no_matching_future_is_silent_noop():
    """A late DENY (after the receiver's Future already timed out and
    was purged) is dropped silently — there's nobody waiting."""
    coord = _make_coordinator()
    # No future registered for nonce 'gone'.
    ev = FederationEvent(
        msg_id="m-late-deny",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
        from_instance="issuer-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={"redeem_nonce": "gone", "reason": "too late"},
    )
    await coord._on_redeem_deny(ev)


async def test_redeem_ack_missing_nonce_is_silent_noop():
    """ACK without a nonce can't resolve any Future. Silent drop."""
    coord = _make_coordinator()
    ev = FederationEvent(
        msg_id="m-ack-no-nonce",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        from_instance="issuer-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={"space_id": "s-x"},
    )
    await coord._on_redeem_ack(ev)


async def test_a_banned_redeemer_never_burns_a_use():
    """The ban is inside the atomic consume now.

    It used to be a second query AFTER the consume, with no refund: a
    banned household could spend a twenty-use invite link in twenty
    requests, and the distinct "banned from this space" reason told it its
    own ban status one attempt at a time. Both halves are closed here —
    the counter does not move, and the reason is the same opaque string
    every other denial ships.
    """
    fed = _FakeFederationService()
    repo = _FakeSpaceRepo()
    repo.tokens["tok-banned"] = {
        "space_id": "s-banned",
        "created_by": "u-issuer",
        "uses_remaining": 20,
    }
    repo.bans.add(("s-banned", "u-x"))
    coord = _make_coordinator(federation=fed, space_repo=repo)

    for attempt in range(3):
        ev = FederationEvent(
            msg_id=f"m-redeem-banned-{attempt}",
            event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
            from_instance="receiver-1",
            to_instance="me",
            timestamp="2026-05-22T00:00:00Z",
            payload={
                "redeem_nonce": f"n-banned-{attempt}",
                "invite_token": "tok-banned",
                "redeemer_user_id": "u-x",
            },
        )
        await coord._on_redeem(ev)

    assert repo.tokens["tok-banned"]["uses_remaining"] == 20
    denies = [
        s
        for s in fed.sent
        if s["event_type"] == FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY
    ]
    assert len(denies) == 3
    assert {d["payload"]["reason"] for d in denies} == {REDEEM_DENY_REASON}


async def test_every_deny_path_is_byte_identical():
    """No oracle: unknown token, expired, exhausted, banned and an issuer
    storage fault must be indistinguishable on the wire."""
    reasons = set()

    async def _deny_reason_for(repo, *, user_id="u-x"):
        fed = _FakeFederationService()
        coord = _make_coordinator(federation=fed, space_repo=repo)
        await coord._on_redeem(
            FederationEvent(
                msg_id="m-oracle",
                event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
                from_instance="receiver-1",
                to_instance="me",
                timestamp="2026-05-22T00:00:00Z",
                payload={
                    "redeem_nonce": "n-oracle",
                    "invite_token": "tok",
                    "redeemer_user_id": user_id,
                },
            ),
        )
        denies = [
            s
            for s in fed.sent
            if s["event_type"] == FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY
        ]
        assert len(denies) == 1
        return denies[0]["payload"]["reason"]

    # Unknown token.
    reasons.add(await _deny_reason_for(_FakeSpaceRepo()))

    # Expired.
    expired = _FakeSpaceRepo()
    expired.tokens["tok"] = {
        "space_id": "s",
        "created_by": "o",
        "uses_remaining": 1,
        "expired": True,
    }
    reasons.add(await _deny_reason_for(expired))

    # Exhausted.
    spent = _FakeSpaceRepo()
    spent.tokens["tok"] = {"space_id": "s", "created_by": "o", "uses_remaining": 0}
    reasons.add(await _deny_reason_for(spent))

    # Banned.
    banned = _FakeSpaceRepo()
    banned.tokens["tok"] = {"space_id": "s", "created_by": "o", "uses_remaining": 5}
    banned.bans.add(("s", "u-x"))
    reasons.add(await _deny_reason_for(banned))

    # Issuer storage fault.
    broken = _FakeSpaceRepo()
    broken.tokens["tok"] = {"space_id": "s", "created_by": "o", "uses_remaining": 5}
    broken.consume_should_raise = RuntimeError("storage down")
    reasons.add(await _deny_reason_for(broken))

    assert reasons == {REDEEM_DENY_REASON}


async def test_issuer_seat_failure_sends_deny():
    """A storage error during ``add_remote_member`` / ``add_space_instance``
    ships a DENY rather than half-committing state. Mirrors the
    is_banned-raises path."""
    fed = _FakeFederationService()
    space_repo = _FakeSpaceRepo()
    space_repo.tokens["tok-seat-fail"] = {
        "space_id": "s-seat",
        "created_by": "u-issuer",
        "uses_remaining": 1,
    }

    class _ExplodingMembers(_FakeRemoteMemberRepo):
        async def add(self, **kwargs):
            raise RuntimeError("FK violation")

    coord = _make_coordinator(
        federation=fed,
        space_repo=space_repo,
        remote_members=_ExplodingMembers(),
    )
    ev = FederationEvent(
        msg_id="m-redeem-seat",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        from_instance="receiver-1",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "redeem_nonce": "n-seat",
            "invite_token": "tok-seat-fail",
            "redeemer_user_id": "u-y",
        },
    )
    await coord._on_redeem(ev)
    deny = [
        s
        for s in fed.sent
        if s["event_type"] == FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY
    ]
    assert len(deny) == 1
    assert deny[0]["payload"]["reason"] == REDEEM_DENY_REASON


async def test_send_deny_swallows_transport_errors():
    """A failed DENY ship-back is logged but doesn't propagate — the
    receiver's timeout is the same observable outcome and a raise here
    would leave the issuer's task crashing on every malformed inbound.
    """

    class _ExplodingFed(_FakeFederationService):
        async def send_event(self, **kwargs):
            raise RuntimeError("transport down")

    coord = _make_coordinator(federation=_ExplodingFed())
    # Should not raise.
    await coord._send_deny("issuer-1", "n-explode", "test reason")


# ── Mesh-routing tests ────────────────────────────────────────────────


class _FakeRouteService:
    """Stand-in for :class:`RouteDiscoveryService` used by the redeem
    coordinator when the issuer isn't a direct peer.

    Returns whatever ``discover_route`` was preconfigured to surface;
    the matching ``lookup_target_eph_priv`` resolves the priv for
    the pub the test minted.
    """

    def __init__(self):
        self._result: tuple[list[str], str] | None = None
        self._eph_store: dict[str, str] = {}
        #: Hex identity pk the real service pins on the cached route at
        #: discovery; the coordinator hands it to ``send_routed`` so the
        #: origin holds a ``SPACE_ROUTE_STALE`` nack against it.
        self.pinned_identity_pk: str | None = None

    def configure(self, path: list[str], pub_b64: str, priv_b64: str) -> None:
        self._result = (path, pub_b64)
        self._eph_store[pub_b64] = priv_b64

    async def discover_route(self, target_instance_id):
        return self._result

    def cached_target_identity_pk(self, target_instance_id) -> str | None:
        return self.pinned_identity_pk

    def lookup_target_eph_priv(self, pub_b64: str) -> str | None:
        return self._eph_store.get(pub_b64)


async def test_redeem_via_mesh_pins_the_issuer_identity_pk():
    """The routed REDEEM carries the identity pk discovery pinned for the
    issuer, so a later ``SPACE_ROUTE_STALE`` nack is checked against the
    key WE verified rather than the origin's empty-pin fallback (same shape
    as ``FederationService.send_with_mesh_fallback``)."""
    route_svc = _FakeRouteService()
    route_svc.configure(["self", "issuer-1"], "eph-pub", "eph-priv")
    route_svc.pinned_identity_pk = "ab" * 32
    routed_handler = AsyncMock()
    sender = _make_coordinator(federation_repo=_FakeFederationRepo(), timeout=0.01)
    sender._route_service = route_svc
    sender._routed_handler = routed_handler
    with pytest.raises(TimeoutError):
        await sender.request_redeem(
            "tkn", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
        )
    routed_handler.send_routed.assert_awaited_once()
    kwargs = routed_handler.send_routed.await_args.kwargs
    assert kwargs["path"] == ["self", "issuer-1"]
    assert kwargs["target_eph_pk_b64"] == "eph-pub"
    assert kwargs["target_identity_pk"] == "ab" * 32


async def test_redeem_via_mesh_without_a_pin_sends_the_empty_fallback():
    """No pinned route (cache raced out between discovery and send) → the
    documented ``""`` fallback, never ``None``."""
    route_svc = _FakeRouteService()
    route_svc.configure(["self", "issuer-1"], "eph-pub", "eph-priv")
    routed_handler = AsyncMock()
    sender = _make_coordinator(federation_repo=_FakeFederationRepo(), timeout=0.01)
    sender._route_service = route_svc
    sender._routed_handler = routed_handler
    with pytest.raises(TimeoutError):
        await sender.request_redeem(
            "tkn", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
        )
    assert routed_handler.send_routed.await_args.kwargs["target_identity_pk"] == ""


async def test_redeem_round_trip_via_mesh_routing():
    """End-to-end: origin's issuer is *not* a direct peer; the redeem
    coordinator runs route discovery (mocked), wraps REDEEM inside
    SPACE_ROUTED, ships along the discovered path, the issuer unwraps
    the inner event, processes the token, and ships an ACK as another
    SPACE_ROUTED with direction=reply. The origin unseals the ACK and
    resolves the in-flight Future with ``{space_id, role}``.

    Demonstrates that relays never see plaintext: assert the on-wire
    SPACE_ROUTED payload bears no resemblance to the redeem fields.
    """
    from socialhome.federation import routed_crypto
    from socialhome.federation.routed_envelope import SpaceRoutedHandler

    # ── Sender side ───────────────────────────────────────────────────
    sender_fed = _LinkedFederationService(
        own_instance_id="sender-1", identity=_REDEEMER_IDENTITY
    )
    # Crucially, the sender's federation_repo has NO entry for
    # "issuer-1" — so direct-peer path is rejected and the mesh path
    # is taken.
    sender_repo = _FakeFederationRepo()
    sender_route_svc = _FakeRouteService()
    # ``send_routed`` ships against ``path[1]`` — make that the issuer
    # directly (single-hop mesh). The forward leg lands at the issuer,
    # the reply leg comes straight back.
    target_priv, target_pub = routed_crypto.generate_ephemeral_keypair()
    sender_route_svc.configure(["sender-1", "issuer-1"], target_pub, target_priv)

    # ── Issuer side ───────────────────────────────────────────────────
    issuer_fed = _LinkedFederationService(own_instance_id="issuer-1")
    issuer_repo = _FakeSpaceRepo()
    issuer_repo.tokens["good-token"] = {
        "space_id": "sp-routed",
        "created_by": "owner",
        "uses_remaining": 1,
    }
    issuer_repo.space_rows_for_get["sp-routed"] = _a_space("sp-routed")
    issuer_members = _FakeRemoteMemberRepo()
    # The issuer's route service holds the priv for the pub it would
    # have minted in case 4 of FIND_ROUTE. We seed it here so the
    # routed handler can unseal the inbound forward leg.
    issuer_route_svc = _FakeRouteService()
    issuer_route_svc._eph_store[target_pub] = target_priv

    # ── Wire SpaceRoutedHandlers (forward = sender→issuer, reply = issuer→sender) ──
    # Each handler re-dispatches the unwrapped inner event through
    # the local federation registry so coordinator handlers
    # (_on_redeem*) fire — same shape as production
    # ``FederationService._dispatch_event``.
    sender_routed = SpaceRoutedHandler(
        federation_service=sender_fed,  # type: ignore[arg-type]
        federation_repo=_FakeFederationRepo(),  # type: ignore[arg-type]
        event_dispatcher=lambda ev: _dispatch_via_registry(sender_fed, ev),
        target_eph_lookup=sender_route_svc.lookup_target_eph_priv,
    )
    issuer_routed = SpaceRoutedHandler(
        federation_service=issuer_fed,  # type: ignore[arg-type]
        federation_repo=_FakeFederationRepo(),  # type: ignore[arg-type]
        event_dispatcher=lambda ev: _dispatch_via_registry(issuer_fed, ev),
        target_eph_lookup=issuer_route_svc.lookup_target_eph_priv,
    )

    # Each side pins the other's identity key, the way a
    # ``remote_instances`` row does — that is what the v_31 routed
    # origin-authentication check verifies ``path[0]`` against.
    sender_fed.identity_pks["issuer-1"] = issuer_fed.identity.public_key
    issuer_fed.identity_pks["sender-1"] = sender_fed.identity.public_key

    # ── Coordinators ──────────────────────────────────────────────────
    sender = _make_coordinator(
        federation=sender_fed,
        federation_repo=sender_repo,
    )
    sender._route_service = sender_route_svc
    sender._routed_handler = sender_routed
    issuer = _make_coordinator(
        federation=issuer_fed,
        space_repo=issuer_repo,
        remote_members=issuer_members,
        user_repo=_FakeUserRepo({}),
    )
    issuer._route_service = issuer_route_svc
    issuer._routed_handler = issuer_routed
    sender.attach_to(sender_fed)
    issuer.attach_to(issuer_fed)

    # The sender's SpaceRoutedHandler ships SPACE_ROUTED via
    # ``sender_fed.send_event``. Re-route those into the issuer's
    # SpaceRoutedHandler (and vice-versa for the reply leg).
    # ``_LinkedFederationService`` dispatches via the peer
    # coordinator's registry — register SPACE_ROUTED there too.
    sender_fed._event_registry.bindings[FederationEventType.SPACE_ROUTED] = [
        sender_routed._on_routed,
    ]
    issuer_fed._event_registry.bindings[FederationEventType.SPACE_ROUTED] = [
        issuer_routed._on_routed,
    ]
    sender_fed.peer = issuer
    sender_fed.from_instance = "sender-1"
    sender_fed.to_instance = "issuer-1"
    issuer_fed.peer = sender
    issuer_fed.from_instance = "issuer-1"
    issuer_fed.to_instance = "sender-1"

    # ── Run the round-trip ────────────────────────────────────────────
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result == {"space_id": "sp-routed", "role": "member"}

    # The mesh-routed redeem seats the person and says so (the fan-out
    # seat on the space's connection servers hangs off this event).
    assert _joins_announced(sender) == [("sp-routed", U_LOCAL, "member")]

    # The sender's outbound was wrapped in SPACE_ROUTED, not a bare
    # SPACE_INVITE_TOKEN_REDEEM.
    outbound = [
        s
        for s in sender_fed.sent
        if s["event_type"] is FederationEventType.SPACE_ROUTED
    ]
    assert outbound, "redeem coordinator did not ship via SPACE_ROUTED"
    # Plaintext leak check: the on-wire envelope must not contain the
    # invite_token or redeemer_user_id verbatim.
    import json as _json

    wire = _json.dumps(outbound[0]["payload"], sort_keys=True)
    assert "good-token" not in wire
    assert U_LOCAL not in wire
    # The reply leg ships SPACE_ROUTED back with direction=reply.
    reply = [
        s
        for s in issuer_fed.sent
        if s["event_type"] is FederationEventType.SPACE_ROUTED
        and s["payload"].get("direction") == "reply"
    ]
    assert reply, "issuer did not ship ACK via SPACE_ROUTED reply leg"
    # Issuer seated the redeemer + token consumed.
    assert len(issuer_members.added) == 1
    assert issuer_repo.tokens["good-token"]["uses_remaining"] == 0
    # The mesh redeem carries the redeemer's version + identity-key claim
    # INSIDE the seal (no relay reads it), and the issuer hands the
    # unwrapped, origin-authenticated event to ``record_mesh_member_claim``
    # once the seat is committed — that raise sends the household its
    # roster snapshot with the writer cert.
    # (The identity key itself is no secret — v_31 ships it as
    # ``origin_identity_pk`` beside the seal — but the claim fields are inside.)
    assert "member_proto_version" not in wire
    assert "member_identity_pk" not in wire
    assert len(issuer_fed.mesh_claims) == 1
    claimed, notify = issuer_fed.mesh_claims[0]
    assert notify is True
    assert claimed.routed_path == ["sender-1", "issuer-1"]
    assert claimed.payload["member_proto_version"] == OURS
    assert claimed.payload["member_identity_pk"] == sender_fed.identity.public_key.hex()


async def test_a_direct_redeem_carries_no_mesh_claim():
    """A paired issuer learns our version on the direct path; the claim is
    only for the mesh."""
    fed = _FakeFederationService()
    fed_repo = _FakeFederationRepo(
        {"issuer-1": _FakeInstance("issuer-1", status=PairingStatus.CONFIRMED)}
    )
    users = _FakeUserRepo({U_LOCAL: _make_user()})
    coord = _make_coordinator(
        federation=fed, federation_repo=fed_repo, user_repo=users, timeout=0.01
    )
    with pytest.raises(TimeoutError):
        await coord.request_redeem(
            "tok", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
        )
    assert "member_proto_version" not in fed.sent[0]["payload"]


async def _noop_dispatcher(_ev):
    pass


async def _dispatch_via_registry(fed_svc, ev):
    """Re-dispatch a synthesised event through ``fed_svc``'s
    registry — emulates what FederationService._dispatch_event does
    in production for the unwrap step."""
    handlers = fed_svc._event_registry.bindings.get(ev.event_type, [])
    for h in handlers:
        await h(ev)


async def test_redeem_against_sub_v6_issuer_raises_with_upgrade_hint():
    """Pre-v_6 issuers can't process SPACE_INVITE_TOKEN_REDEEM. Fail
    fast with a clear "upgrade" message rather than ship the envelope
    into a 10 s timeout."""
    fed = _FakeFederationService(peer_min_version=5)
    fed_repo = _FakeFederationRepo(
        {
            "issuer-1": _FakeInstance("issuer-1", status=PairingStatus.CONFIRMED),
        }
    )
    users = _FakeUserRepo({U_LOCAL: _make_user()})
    coord = _make_coordinator(
        federation=fed,
        federation_repo=fed_repo,
        user_repo=users,
    )
    with pytest.raises(SpacePermissionError) as exc:
        await coord.request_redeem(
            "tok",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert (
        "older protocol" in str(exc.value).lower()
        or "upgrade" in str(exc.value).lower()
    )
    # No envelope shipped — the gate fired before send_event.
    assert not fed.sent


# ── §D2b bootstrap redeem (no pre-existing relationship) ──────────────


class _FakeKeyManager:
    """Reversible stand-in for the KEK wrapper — hex, not encryption."""

    def encrypt(self, raw: bytes) -> str:
        return raw.hex()

    def decrypt(self, blob: str) -> bytes:
        return bytes.fromhex(blob)


class _Party:
    """One household's identity + key-wrap material for the §D2b path."""

    def __init__(self, display_name: str, identity=None) -> None:
        ident = identity or generate_identity_keypair()
        self.seed = ident.private_key
        self.identity_pk = ident.public_key
        self.instance_id = derive_instance_id(ident.public_key)
        kw = generate_x25519_keypair()
        self.keywrap_priv = kw.private_key
        self.keywrap_pub = kw.public_key
        self.keywrap_sig = b64url_encode(sign_ed25519(self.seed, kw.public_key))
        self.display_name = display_name


class _RelayBus:
    """In-process stand-in for the connection server.

    Holds one coordinator per instance id and hands each sealed envelope
    straight to the addressed one. Records every envelope so tests can
    assert on what a real relay would have been able to see.
    """

    def __init__(self) -> None:
        self.coordinators: dict = {}
        self.envelopes: list[tuple[str, dict]] = []
        #: The connection server each blob was addressed through — the
        #: redeemer hands its request to the server that served the
        #: invite blob, the issuer answers on the one it arrived on.
        self.gfs_urls: list[str] = []
        self.deliver = True
        #: Envelopes to these instances are refused (a 413 / network
        #: failure on the relay — ``send_sealed_envelope`` returns False).
        self.refuse_to: set[str] = set()
        #: Envelopes to these instances are ACCEPTED by the relay but never
        #: arrive (lost after acceptance — the joiner's socket dropped).
        self.lose_to: set[str] = set()

    def sender_for(self, _from_instance: str):
        bus = self

        class _Sender:
            async def send_sealed_envelope(
                self,
                *,
                to_instance_id,
                envelope,
                gfs_url="",
            ):
                bus.envelopes.append((to_instance_id, envelope))
                bus.gfs_urls.append(gfs_url)
                if not bus.deliver or to_instance_id in bus.refuse_to:
                    return False
                if to_instance_id in bus.lose_to:
                    return True
                target = bus.coordinators.get(to_instance_id)
                if target is None:
                    return False
                # A real connection server pushes the blob down the
                # socket it holds, so the receiver learns which server
                # carried it — and answers on that one.
                await target.handle_frame(envelope, gfs_url=gfs_url)
                return True

        return _Sender()


class _BootstrapFederationService(_FakeFederationService):
    """``_FakeFederationService`` plus the identity + replay surface the
    bootstrap path reads."""

    def __init__(self, party: _Party) -> None:
        super().__init__(own_instance_id=party.instance_id)
        self._party = party
        self._seen: set[str] = set()

    @property
    def own_identity_pk(self) -> bytes:
        return self._party.identity_pk

    @property
    def own_identity_seed(self) -> bytes:
        return self._party.seed

    async def note_replay_id(self, msg_id: str) -> bool:
        if msg_id in self._seen:
            return True
        self._seen.add(msg_id)
        return False


class _BootstrapFederationRepo(_FakeFederationRepo):
    def __init__(self, party: _Party, instances=None):
        super().__init__(instances)
        self.party = party
        self.saved: list = []

    async def get_local_identity(self):
        return {"display_name": self.party.display_name}

    async def save_instance(self, instance):
        self.saved.append(instance)
        self._instances[instance.id] = instance


def _hint_for(
    party: _Party,
    *,
    space_id="space-1",
    token="tok-1",
    proto=OURS,
    gfs_url="https://gfs.example.org",
):
    return InviteBootstrapHint(
        gfs_url=gfs_url,
        invite_token=token,
        space_id=space_id,
        instance_id=party.instance_id,
        identity_pk=party.identity_pk.hex(),
        keywrap_pk=party.keywrap_pub.hex(),
        keywrap_sig=party.keywrap_sig,
        proto_version=proto,
        display_hint=party.display_name,
    )


class _NoGfsConnections:
    async def list_active(self):
        return []


def _relay_inbound(coordinator, federation, party: _Party) -> GfsRelayInbound:
    return GfsRelayInbound(
        federation=federation,
        keywrap_private_key=party.keywrap_priv,
        invite_coordinator=coordinator,
        gfs_connection_repo=_NoGfsConnections(),
    )


def _bootstrap_pair(
    *,
    min_age=0,
    banned=False,
    token_uses=1,
    expired=False,
    role=SpaceRole.MEMBER.value,
):
    """Wire a redeemer + an issuer coordinator over a fake relay."""
    relay = _RelayBus()
    redeemer_party = _Party("Redeemer household", _REDEEMER_IDENTITY)
    issuer_party = _Party("Issuer household")

    r_fed = _BootstrapFederationService(redeemer_party)
    i_fed = _BootstrapFederationService(issuer_party)
    r_repo = _BootstrapFederationRepo(redeemer_party)
    i_repo = _BootstrapFederationRepo(issuer_party)

    r_spaces = _FakeSpaceRepo()
    i_spaces = _FakeSpaceRepo()
    i_spaces.tokens["tok-1"] = {
        "space_id": "space-1",
        "created_by": "u-owner",
        "uses_remaining": token_uses,
        "expired": expired,
        "role": role,
    }
    i_spaces.space_rows_for_get["space-1"] = _a_space(
        "space-1",
        owner_instance_id=issuer_party.instance_id,
        min_age=min_age,
    )
    if banned:
        i_spaces.bans.add(("space-1", U_LOCAL))

    redeemer = _make_coordinator(
        federation=r_fed,
        federation_repo=r_repo,
        space_repo=r_spaces,
    )
    i_members = _FakeRemoteMemberRepo()
    issuer = _make_coordinator(
        federation=i_fed,
        federation_repo=i_repo,
        space_repo=i_spaces,
        remote_members=i_members,
        # The redeemer's user is not one of the issuer's own people.
        user_repo=_FakeUserRepo({}),
    )
    for coord, party in ((redeemer, redeemer_party), (issuer, issuer_party)):
        coord.attach_bootstrap(
            relay_sender=relay.sender_for(party.instance_id),
            keywrap_private_key=party.keywrap_priv,
            keywrap_public_key=party.keywrap_pub,
            keywrap_sig=party.keywrap_sig,
            key_manager=_FakeKeyManager(),
        )
    # The socket's inbound leg: opens the blob, routes bootstrap bodies to
    # the coordinator (relayed §24.11 envelopes to the pipeline).
    redeemer_inbound = _relay_inbound(redeemer, r_fed, redeemer_party)
    issuer_inbound = _relay_inbound(issuer, i_fed, issuer_party)
    relay.coordinators[redeemer_party.instance_id] = redeemer_inbound
    relay.coordinators[issuer_party.instance_id] = issuer_inbound
    return SimpleNamespace(
        relay=relay,
        redeemer=redeemer,
        issuer=issuer,
        redeemer_inbound=redeemer_inbound,
        issuer_inbound=issuer_inbound,
        redeemer_party=redeemer_party,
        issuer_party=issuer_party,
        redeemer_repo=r_repo,
        issuer_repo=i_repo,
        redeemer_spaces=r_spaces,
        issuer_spaces=i_spaces,
        issuer_members=i_members,
        hint=_hint_for(issuer_party),
    )


async def test_bootstrap_redeem_round_trip_seats_the_space():
    """A stranger's invite link joins the space with no pairing."""
    env = _bootstrap_pair()
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["space_id"] == "space-1"
    assert result["role"] == SpaceRole.MEMBER.value
    # Issuer seated us; we seated the issuer's space mapping.
    assert (
        "space-1",
        env.redeemer_party.instance_id,
    ) in env.issuer_spaces.space_instances
    assert (
        "space-1",
        env.issuer_party.instance_id,
    ) in env.redeemer_spaces.space_instances
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 0


async def test_bootstrap_seats_a_space_scoped_instance_on_both_sides():
    """The row must be ``space_session``, never a full social peer."""
    env = _bootstrap_pair()
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    for repo in (env.redeemer_repo, env.issuer_repo):
        assert len(repo.saved) == 1
        row = repo.saved[0]
        assert row.source is InstanceSource.SPACE_SESSION
        assert row.status is PairingStatus.CONFIRMED
        # No address is exchanged on this path by design.
        assert row.remote_inbox_url == ""


async def test_bootstrap_session_keys_mirror_across_the_pair():
    env = _bootstrap_pair()
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    km = _FakeKeyManager()
    r_row = env.redeemer_repo.saved[0]
    i_row = env.issuer_repo.saved[0]
    assert km.decrypt(r_row.key_self_to_remote) == km.decrypt(i_row.key_remote_to_self)
    assert km.decrypt(i_row.key_self_to_remote) == km.decrypt(r_row.key_remote_to_self)


async def test_bootstrap_relay_sees_only_the_recipient():
    """Identity-free routing envelope (#677)."""
    env = _bootstrap_pair()
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert env.relay.envelopes
    for to_instance, envelope in env.relay.envelopes:
        assert set(envelope) == {"to_instance", "sealed"}
        blob = json.dumps(envelope)
        assert "tok-1" not in blob
        assert "space-1" not in blob
        assert U_LOCAL not in blob
        # The sender never appears — only the addressee.
        senders = {env.redeemer_party.instance_id, env.issuer_party.instance_id}
        assert senders - {to_instance} != set()
        assert (senders - {to_instance}).pop() not in blob


async def test_bootstrap_rejected_when_issuer_is_too_old():
    """Sub-v_29 issuer → the unchanged "pair with them" message.

    Pinned to the capability, not to ``OURS - 1``: later versions keep
    shipping and the gate is still the version that introduced the
    bootstrap handler.
    """
    env = _bootstrap_pair()
    stale_hint = _hint_for(
        env.issuer_party,
        proto=FederationCapability.MIN_FOR_INVITE_BOOTSTRAP_REDEEM - 1,
    )
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=stale_hint,
        )
    assert "no route to issuer — pair with them" in str(exc.value)
    assert env.relay.envelopes == []


async def test_bootstrap_unknown_token_denies_and_seats_nothing():
    env = _bootstrap_pair()
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "no-such-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE
    assert env.issuer_repo.saved == []
    assert env.issuer_spaces.space_instances == []


async def test_bootstrap_expired_token_denies():
    env = _bootstrap_pair(expired=True)
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE


async def test_bootstrap_exhausted_token_denies():
    env = _bootstrap_pair(token_uses=0)
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE


async def test_bootstrap_banned_redeemer_denies():
    env = _bootstrap_pair(banned=True)
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE


async def test_bootstrap_age_gate_blocks_underage_redeemer():
    """§CP.F1 — the host's min_age rides the ACK and gates seating."""
    cp = SimpleNamespace(is_age_allowed=AsyncMock(return_value=False))
    env = _bootstrap_pair(min_age=18)
    env.redeemer._child_protection = cp
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert "restricted to users aged 18+" in str(exc.value)
    # Nothing seated locally — not even the space-session instance row.
    assert env.redeemer_repo.saved == []
    assert env.redeemer_spaces.space_instances == []


async def test_bootstrap_replayed_envelope_is_rejected():
    env = _bootstrap_pair(token_uses=2)
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    first_to, first_env = env.relay.envelopes[0]
    assert first_to == env.issuer_party.instance_id
    with pytest.raises(ValueError, match="Replay detected"):
        await env.issuer_inbound.handle_frame(first_env)
    # The replay must not have consumed a second use.
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1


async def test_bootstrap_spoofed_identity_is_rejected():
    """§4.1.2 — a body claiming somebody else's instance_id is refused."""
    env = _bootstrap_pair()
    victim = _Party("Victim")
    body = {
        "kind": KIND_REDEEM,
        "invite_token": "tok-1",
        "space_id": "space-1",
        "redeem_nonce": "n" * 32,
        "ts": datetime.now(UTC).isoformat(),
        "instance_id": victim.instance_id,  # not ours
        "identity_pk": env.redeemer_party.identity_pk.hex(),
        "keywrap_pk": env.redeemer_party.keywrap_pub.hex(),
        "keywrap_sig": env.redeemer_party.keywrap_sig,
        "display_name": "spoofed",
        "redeemer_user_id": "u-evil",
        "redeemer_display_name": "Evil",
        "redeemer_public_key": None,
    }
    signed = sign_bootstrap_body(body, identity_seed=env.redeemer_party.seed)
    envelope = {
        "to_instance": env.issuer_party.instance_id,
        "sealed": seal_to_keywrap(
            recipient_keywrap_pub=env.issuer_party.keywrap_pub,
            plaintext=json.dumps(signed).encode(),
        ),
    }
    with pytest.raises(ValueError, match="does not match identity_pk"):
        await env.issuer_inbound.handle_frame(envelope)
    # Fail-closed: the token was never consumed.
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1
    assert env.issuer_repo.saved == []


async def test_bootstrap_unbound_keywrap_key_is_rejected():
    """We must not seal a space snapshot to a key nobody vouched for."""
    env = _bootstrap_pair()
    attacker_kw = generate_x25519_keypair()
    body = {
        "kind": KIND_REDEEM,
        "invite_token": "tok-1",
        "space_id": "space-1",
        "redeem_nonce": "n" * 32,
        "ts": datetime.now(UTC).isoformat(),
        "instance_id": env.redeemer_party.instance_id,
        "identity_pk": env.redeemer_party.identity_pk.hex(),
        "keywrap_pk": attacker_kw.public_key.hex(),
        "keywrap_sig": env.redeemer_party.keywrap_sig,
        "display_name": "sneaky",
        "redeemer_user_id": U_LOCAL,
        "redeemer_display_name": "Ada",
        "redeemer_public_key": None,
    }
    signed = sign_bootstrap_body(body, identity_seed=env.redeemer_party.seed)
    envelope = {
        "to_instance": env.issuer_party.instance_id,
        "sealed": seal_to_keywrap(
            recipient_keywrap_pub=env.issuer_party.keywrap_pub,
            plaintext=json.dumps(signed).encode(),
        ),
    }
    with pytest.raises(ValueError, match="not bound to its identity"):
        await env.issuer_inbound.handle_frame(envelope)
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1


async def test_bootstrap_reply_from_another_household_is_dropped():
    """The reply leg is pinned to the identity the invite blob named."""
    env = _bootstrap_pair()
    imposter = _Party("Imposter")
    # Park a pending redeem by hand so we can aim a reply at its nonce.
    loop = asyncio.get_event_loop()
    fut = loop.create_future()
    env.redeemer._pending["n1"] = fut
    env.redeemer._bootstrap_hints["n1"] = env.hint
    body = {
        "kind": KIND_REDEEM_ACK,
        "redeem_nonce": "n1",
        "space_id": "space-1",
        "role": "member",
        "ts": datetime.now(UTC).isoformat(),
        "instance_id": imposter.instance_id,
        "identity_pk": imposter.identity_pk.hex(),
        "keywrap_pk": imposter.keywrap_pub.hex(),
        "keywrap_sig": imposter.keywrap_sig,
        "display_name": "Imposter",
    }
    signed = sign_bootstrap_body(body, identity_seed=imposter.seed)
    envelope = {
        "to_instance": env.redeemer_party.instance_id,
        "sealed": seal_to_keywrap(
            recipient_keywrap_pub=env.redeemer_party.keywrap_pub,
            plaintext=json.dumps(signed).encode(),
        ),
    }
    with pytest.raises(ValueError, match="did not address"):
        await env.redeemer_inbound.handle_frame(envelope)
    assert not fut.done()


async def test_bootstrap_relay_failure_surfaces_as_permission_error():
    env = _bootstrap_pair()
    env.relay.deliver = False
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert "GFS" in str(exc.value)


async def test_bootstrap_not_offered_without_a_hint():
    """Without the invite blob there is nothing to address — unchanged."""
    env = _bootstrap_pair()
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
        )
    assert "not a confirmed peer" in str(exc.value)


async def test_bootstrap_hint_for_a_different_issuer_is_ignored():
    env = _bootstrap_pair()
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="some-other-household",
            bootstrap=env.hint,
        )
    assert "not a confirmed peer" in str(exc.value)


async def test_bootstrap_does_not_overwrite_an_existing_relationship():
    """A real pairing must never be re-keyed by an invite link."""
    env = _bootstrap_pair()
    existing = _FakeInstance(env.redeemer_party.instance_id)
    env.issuer_repo._instances[env.redeemer_party.instance_id] = existing
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert env.issuer_repo.saved == []
    assert env.issuer_repo._instances[env.redeemer_party.instance_id] is existing


async def test_a_stale_unconfirmed_row_is_upgraded_to_a_relay_seat():
    """ "Never re-key an existing relationship" must mean an existing
    *relationship*, not an existing ROW.

    A household can already have a non-CONFIRMED ``remote_instances`` row
    for us — an abandoned QR pairing left at ``pending_sent``, a
    handshake that timed out. The
    seat used to early-return on ANY row, so it wrote no session keys, no
    ``relay_via`` and no key-wrap key: the redeem ACKed, both sides
    believed they were seated, and then every single envelope failed
    because the transport had nothing to seal to. Silent, and only
    visible as "the space is there but nothing ever arrives".
    """
    env = _bootstrap_pair()
    stale = _FakeInstance(
        env.redeemer_party.instance_id,
        status=PairingStatus.PENDING_SENT,
    )
    env.issuer_repo._instances[env.redeemer_party.instance_id] = stale

    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )

    saved = [i for i in env.issuer_repo.saved if i.id == env.redeemer_party.instance_id]
    assert saved, "the stale row must be replaced by a usable relay seat"
    seat = saved[-1]
    assert seat.status is PairingStatus.CONFIRMED
    assert seat.source is InstanceSource.SPACE_SESSION
    # The three things the relay transport reads on every send.
    assert seat.remote_keywrap_pk
    assert seat.relay_via
    assert seat.key_self_to_remote and seat.key_remote_to_self
    # The inbox URL the peer may already hold survives the replacement.
    assert seat.local_inbox_id == "existing-inbox-id"


async def test_bootstrap_inbound_is_rate_limited_process_wide():
    """The relay hands us blobs from anyone — cap them before the unseal.
    Over the ceiling a frame is held (never opened yet), not dropped: the
    GFS already handed it over."""
    env = _bootstrap_pair()
    limiter = RateLimiter()
    env.issuer._rate_limiter = limiter
    env.issuer_inbound._rate_limiter = limiter
    for _ in range(BOOTSTRAP_INBOUND_LIMIT):
        assert limiter.is_allowed(
            "invite-bootstrap:inbound",
            limit=BOOTSTRAP_INBOUND_LIMIT,
            window_s=BOOTSTRAP_INBOUND_WINDOW_S,
        )
    result = await env.issuer_inbound.handle_frame(
        {"to_instance": env.issuer_party.instance_id, "sealed": {}},
    )
    assert result == DEFERRED_RESPONSE
    assert env.issuer_inbound.deferred_count == 1
    await env.issuer_inbound.stop()


async def test_bootstrap_inbound_is_rate_limited_per_sender():
    """One household can't burn the whole process-wide budget."""
    env = _bootstrap_pair(token_uses=5)
    limiter = RateLimiter()
    env.issuer._rate_limiter = limiter
    bucket = f"invite-bootstrap:sender:{env.redeemer_party.instance_id}"
    for _ in range(BOOTSTRAP_PER_SENDER_LIMIT):
        assert limiter.is_allowed(
            bucket,
            limit=BOOTSTRAP_PER_SENDER_LIMIT,
            window_s=BOOTSTRAP_PER_SENDER_WINDOW_S,
        )
    body = sign_bootstrap_body(
        {
            "kind": KIND_REDEEM,
            "invite_token": "tok-1",
            "space_id": "space-1",
            "redeem_nonce": "n" * 32,
            "ts": datetime.now(UTC).isoformat(),
            "instance_id": env.redeemer_party.instance_id,
            "identity_pk": env.redeemer_party.identity_pk.hex(),
            "keywrap_pk": env.redeemer_party.keywrap_pub.hex(),
            "keywrap_sig": env.redeemer_party.keywrap_sig,
            "display_name": "Redeemer",
            "redeemer_user_id": U_LOCAL,
            "redeemer_display_name": "Ada",
            "redeemer_public_key": None,
        },
        identity_seed=env.redeemer_party.seed,
    )
    envelope = {
        "to_instance": env.issuer_party.instance_id,
        "sealed": seal_to_keywrap(
            recipient_keywrap_pub=env.issuer_party.keywrap_pub,
            plaintext=json.dumps(body).encode(),
        ),
    }
    with pytest.raises(ValueError, match="per-sender rate limit"):
        await env.issuer_inbound.handle_frame(envelope)
    # Throttled before the token was touched.
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 5


async def test_bootstrap_both_legs_travel_through_the_blob_s_server():
    """The redeemer hands its request to the connection server that served
    the invite blob, and the issuer answers on the same one — a household
    paired with several servers must not reply somewhere the requester
    isn't listening."""
    env = _bootstrap_pair()
    hint = _hint_for(env.issuer_party, gfs_url="https://relay-b.example")
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=hint,
    )
    assert env.relay.gfs_urls == ["https://relay-b.example"] * 2


# ── Invite-link roles (migration 0053) ────────────────────────────────


async def test_redeem_of_an_admin_link_seats_a_member_and_files_an_elevation():
    """An ``admin`` link no longer grants admin straight through (owner
    decision, 2026-09-19). The host seats the redeeming household as a
    MEMBER and files a pending elevation for the owner to approve; the ACK
    tells the redeemer their admin role is pending."""
    sender, issuer, _sf, _if, _repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-admin",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.ADMIN.value,
        },
    )
    spaces = _RecordingSpaceService()
    issuer.attach_space_service(spaces)
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.MEMBER.value
    assert result["pending_role"] == SpaceRole.ADMIN.value
    assert issuer_members.added[0]["role"] == SpaceRole.MEMBER.value
    assert len(spaces.elevations) == 1
    assert spaces.elevations[0]["user_id"] == U_LOCAL
    assert spaces.elevations[0]["remote_instance_id"] == "sender-1"


async def test_an_admin_seated_by_link_never_receives_the_signing_seed():
    """An admin met through a public link gets the ROLE and nothing else.

    The space's signing seed is the authority to act AS the space, and
    the connection server pins a space's authority key TOFU-immutably —
    so if this household later turns out to be the wrong one to trust,
    the seed cannot be rotated away from it. A link is not an
    acquaintance: anyone who saw the URL could be holding it. The seat
    is therefore a delegated admin WITHOUT authority — its actions ride
    ``SPACE_REMOTE_ADMIN_ACTION`` to the host, which signs them. The
    seed still travels on an explicit promotion
    (``set_remote_member_role``), which is a deliberate act about a
    household the owner already knows.
    """
    sender, issuer, _sf, _if, _repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-seed",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.ADMIN.value,
        },
    )
    spaces = _RecordingSpaceService()
    issuer.attach_space_service(spaces)
    # Nothing on the coordinator may even be able to ship a seed.
    assert not hasattr(issuer, "attach_admin_seed_sharer")

    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )

    # The redeem seats a MEMBER — no admin, so no seed even in principle.
    # Approving the pending elevation later promotes via
    # ``set_remote_member_role``, whose relay-only guard still withholds the
    # seed from a link-joined household (covered by the service-level test).
    assert result["role"] == SpaceRole.MEMBER.value
    assert result["pending_role"] == SpaceRole.ADMIN.value
    assert issuer_members.added[0]["role"] == SpaceRole.MEMBER.value
    assert len(spaces.elevations) == 1


async def test_subscriber_link_seats_a_follower_across_households():
    """A Follower link redeemed by ANOTHER household seats that household
    as ``role='subscriber'`` on the host, and tells the redeemer so.

    This is the flagship case for a follower link: hand it to a stranger
    so they can *read* the space. It used to fail closed because
    ``space_remote_members.role`` admitted member|admin only; migration
    0054 gave a remote reader a row shape, so the redeem runs through
    like any other and the seat the ISSUER minted is what lands.
    """
    sender, _issuer, _sf, _if, _repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    # Seated on the host in ONE write, role included. The add-then-
    # set_role dance it replaced could be interrupted between its two
    # halves and leave a Follower sitting as a full member.
    assert len(issuer_members.added) == 1
    assert issuer_members.added[0]["role"] == SpaceRole.SUBSCRIBER.value
    assert issuer_members.roles == []


def _public_space(space_id: str, *, allow_subscribers: bool) -> Space:
    return Space(
        id=space_id,
        name="Open",
        owner_instance_id="issuer-1",
        owner_username="owner",
        identity_public_key="aa" * 32,
        config_sequence=1,
        features=SpaceFeatures(allow_subscribers=allow_subscribers),
        space_type=SpaceType.GLOBAL,
        join_mode=JoinMode.INVITE_ONLY,
    )


async def test_a_follow_redeem_is_refused_once_the_space_takes_no_followers():
    """v_96 — the follower seat of a public / global space is re-checked
    when it is written: ``allow_subscribers`` went off between the
    approval and the redeem → denied, the use handed back, nobody seated.
    Only the follow's own token (bound to the household, minted by the
    approval) is gated — see the explicit-link test below."""
    sender, _issuer, _sf, _if, repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-pub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
            "bound_instance_id": "sender-1",
        },
    )
    repo.space_rows_for_get["sp-pub"] = _public_space("sp-pub", allow_subscribers=False)
    with pytest.raises(SpacePermissionError):
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert issuer_members.added == []
    assert repo.released == ["good-token"]
    assert repo.tokens["good-token"]["uses_remaining"] == 1


async def test_a_follow_redeem_seats_while_the_space_takes_followers():
    sender, _issuer, _sf, _if, repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-pub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
            "bound_instance_id": "sender-1",
        },
    )
    repo.space_rows_for_get["sp-pub"] = _public_space("sp-pub", allow_subscribers=True)
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    assert issuer_members.added[0]["role"] == SpaceRole.SUBSCRIBER.value


async def test_an_explicit_follower_link_seats_whatever_the_switch():
    """invites.md: a ``subscriber`` link works regardless of
    ``allow_subscribers`` — that switch governs walk-up follows; an explicit
    (unbound) link is the owner's decision for one link."""
    sender, _issuer, _sf, _if, repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-pub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    repo.space_rows_for_get["sp-pub"] = _public_space("sp-pub", allow_subscribers=False)
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    assert issuer_members.added[0]["role"] == SpaceRole.SUBSCRIBER.value


async def test_a_member_redeem_of_a_space_without_followers_is_unaffected():
    """The re-check is about the follower seat only."""
    sender, _issuer, _sf, _if, repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-pub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.MEMBER.value,
        },
    )
    repo.space_rows_for_get["sp-pub"] = _public_space("sp-pub", allow_subscribers=False)
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.MEMBER.value
    assert issuer_members.added[0]["role"] == SpaceRole.MEMBER.value


async def test_a_follow_redeem_of_a_private_space_link_is_not_gated():
    """A private space's follower link is the owner's own grant."""
    sender, _issuer, _sf, _if, repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-priv",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    repo.space_rows_for_get["sp-priv"] = _a_space("sp-priv")
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    assert issuer_members.added[0]["role"] == SpaceRole.SUBSCRIBER.value


async def test_a_follower_link_spends_a_use_like_any_other():
    """The seat is honoured, so the consume is the only thing deciding
    whether a use is spent — there is no pre-consume refusal left to
    leave the counter untouched."""
    sender, _issuer, _sf, _if, repo, _members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 20,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert repo.tokens["good-token"]["uses_remaining"] == 19


async def test_an_unseatable_role_is_refused_without_seating_anything():
    """The two CHECKs (0053/0080 mint, 0054/0065 seat) agree on member|
    admin|moderator|subscriber. A row carrying anything else — a seat minted by a future
    version, or a hand-edited DB — is refused rather than written: a
    role we cannot gate must never become a seat we cannot revoke."""
    sender, _issuer, _sf, _if, _repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": "overlord",
        },
    )
    with pytest.raises(SpacePermissionError):
        await sender.request_redeem(
            "good-token",
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    assert issuer_members.added == []
    assert issuer_members.roles == []


async def test_bootstrap_redeem_of_a_follower_link_seats_a_subscriber():
    """The §D2b stranger path shares ``_consume_seat_and_build_ack``, so
    a household that has never federated with us can hold a read-only
    seat too — the whole point of publishing a Follower link."""
    env = _bootstrap_pair(role=SpaceRole.SUBSCRIBER.value)
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    assert env.issuer_members.added[0]["role"] == SpaceRole.SUBSCRIBER.value
    assert env.issuer_members.roles == []


async def test_bootstrap_redeem_of_an_admin_link_seats_a_member_and_files_an_elevation():
    """The §D2b stranger path shares ``_consume_seat_and_build_ack``, so a
    stranger who redeems an admin link over the connection server is also
    seated as a MEMBER with a pending elevation — never admin straight
    through."""
    env = _bootstrap_pair(role=SpaceRole.ADMIN.value)
    spaces = _RecordingSpaceService()
    env.issuer.attach_space_service(spaces)
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["role"] == SpaceRole.MEMBER.value
    assert result["pending_role"] == SpaceRole.ADMIN.value
    assert env.issuer_members.added[0]["role"] == SpaceRole.MEMBER.value
    assert env.issuer_members.roles == []
    assert len(spaces.elevations) == 1


# ─── §D2: an ACK is only an ACK from the household we addressed ───────


async def test_a_redeem_ack_from_a_household_we_did_not_address_is_ignored():
    """``redeem_nonce`` addresses an in-flight redeem, not an identity.

    Any confirmed peer can send us a SPACE_INVITE_TOKEN_REDEEM_ACK, and
    without a pin one of them could answer a redeem aimed at somebody
    else — resolving our Future with ITS ``space_meta``, which is what
    the local seating then writes: a stub space, a membership row and a
    roster, all sourced from a household we never asked. The §D2b
    bootstrap leg already pins its reply to the issuer the invite blob
    named; this is the same pin for the paired leg.
    """
    sender, _issuer, _sf, _if, _repo, _members = _wire_pair(
        {"space_id": "sp-pin", "created_by": "owner", "uses_remaining": 1},
    )
    loop = asyncio.get_event_loop()
    fut: asyncio.Future = loop.create_future()
    sender._pending["nonce-1"] = fut
    sender._pending_issuer["nonce-1"] = "issuer-1"

    await sender._on_redeem_ack(
        SimpleNamespace(
            from_instance="an-unrelated-peer",
            payload={
                "redeem_nonce": "nonce-1",
                "space_id": "sp-theirs",
                "role": SpaceRole.ADMIN.value,
                "space_meta": {"id": "sp-theirs"},
            },
        ),
    )

    assert not fut.done()


async def test_a_redeem_deny_from_a_household_we_did_not_address_is_ignored():
    """Same pin on the refusal leg — otherwise any peer can cancel
    somebody else's redeem by guessing nothing more than a nonce it
    happens to observe."""
    sender, _issuer, _sf, _if, _repo, _members = _wire_pair(
        {"space_id": "sp-pin", "created_by": "owner", "uses_remaining": 1},
    )
    loop = asyncio.get_event_loop()
    fut: asyncio.Future = loop.create_future()
    sender._pending["nonce-2"] = fut
    sender._pending_issuer["nonce-2"] = "issuer-1"

    await sender._on_redeem_deny(
        SimpleNamespace(
            from_instance="an-unrelated-peer",
            payload={"redeem_nonce": "nonce-2", "reason": "nope"},
        ),
    )

    assert not fut.done()


async def test_the_addressed_issuer_still_resolves_the_redeem():
    """The other side of the pin: the household we actually addressed
    resolves the Future exactly as before."""
    sender, _issuer, _sf, _if, _repo, _members = _wire_pair(
        {"space_id": "sp-pin", "created_by": "owner", "uses_remaining": 1},
    )
    loop = asyncio.get_event_loop()
    fut: asyncio.Future = loop.create_future()
    sender._pending["nonce-3"] = fut
    sender._pending_issuer["nonce-3"] = "issuer-1"

    await sender._on_redeem_ack(
        SimpleNamespace(
            from_instance="issuer-1",
            payload={
                "redeem_nonce": "nonce-3",
                "space_id": "sp-pin",
                "role": SpaceRole.MEMBER.value,
            },
        ),
    )

    assert fut.result()["space_id"] == "sp-pin"


# ─── The host tells the other member households about the new seat ────


class _RecordingSpaceService:
    """The two host-side seams the coordinator uses: roster gossip and the
    pending admin/mod elevation an admin link files instead of granting
    admin straight through."""

    def __init__(self) -> None:
        self.joined: list[dict] = []
        self.elevations: list[dict] = []
        self.revoked: list[tuple[str, bool]] = []
        self.unlocked: list[str] = []

    async def broadcast_remote_member_joined(self, space_id, **kwargs):
        self.joined.append({"space_id": space_id, **kwargs})

    async def file_admin_elevation_request(self, space_id, user_id, **kwargs):
        self.elevations.append({"space_id": space_id, "user_id": user_id, **kwargs})

    async def revoke_space_session_if_orphaned(self, instance_id, *, notify=True):
        self.revoked.append((instance_id, notify))
        return True

    async def enable_private_gfs_for_legacy_link(self, space_id, *, gfs_id=None):
        self.unlocked.append(space_id)
        self.unlocked_via = [*getattr(self, "unlocked_via", []), gfs_id]
        return True


async def test_a_redeem_tells_existing_member_households_about_the_seat():
    """Peers need a row for the new household, or every peer-side gate
    passes.

    The §24.11 space-writer gate is lenient about a household it holds NO
    row for (roster convergence). The redeem path used to seat the
    redeemer on the host and tell nobody else, so every other member
    household held exactly nothing for the follower — and the leniency
    that exists for a lagging mirror became the rule for a household we
    had deliberately seated as a reader.
    """
    sender, issuer, _sf, _if, _repo, _members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    spaces = _RecordingSpaceService()
    issuer.attach_space_service(spaces)
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert spaces.joined == [
        {
            "space_id": "sp-sub",
            "instance_id": "sender-1",
            "user_id": U_LOCAL,
            "user_pk": "pk-alice",
            "display_name": "Alice",
            "role": SpaceRole.SUBSCRIBER.value,
            # The ACK already carries a fresh roster; no snapshot on redeem.
            "send_snapshot": False,
        }
    ]


async def test_an_admin_redeem_gossips_the_member_seat_and_files_an_elevation():
    """An ``admin`` link gossips ``member`` — peers store the seat the
    household actually holds until the owner approves the elevation, which
    is filed separately. (A ``member``/``subscriber`` link gossips its own
    role unchanged; only ``admin`` is downgraded pending approval.)"""
    sender, issuer, _sf, _if, _repo, _members = _wire_pair(
        {
            "space_id": "sp-admin",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.ADMIN.value,
        },
    )
    spaces = _RecordingSpaceService()
    issuer.attach_space_service(spaces)
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert [j["role"] for j in spaces.joined] == [SpaceRole.MEMBER.value]
    assert len(spaces.elevations) == 1


async def test_a_failed_gossip_never_fails_the_redeem():
    """The seat is already durable when the gossip runs; a broadcast that
    raises must not turn a completed redeem into a DENY."""

    class _Exploding:
        async def broadcast_remote_member_joined(self, *a, **kw):
            raise RuntimeError("no seed")

    sender, issuer, _sf, _if, _repo, members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    issuer.attach_space_service(_Exploding())
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    assert members.added[0]["role"] == SpaceRole.SUBSCRIBER.value


async def test_the_redeem_works_without_a_space_service_attached():
    """Legacy boot paths / unit fixtures that never attach one keep
    today's host-only behaviour rather than crashing."""
    sender, _issuer, _sf, _if, _repo, members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    result = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert result["role"] == SpaceRole.SUBSCRIBER.value
    assert len(members.added) == 1


async def test_the_ack_roster_mirrors_a_follower_with_its_own_role():
    """The redeemer seats the host's roster from the ACK snapshot. A
    ``subscriber`` entry has to stay a subscriber: that row is what the
    redeemer's own §24.11 gate later reads to refuse the follower
    household's writes — mirrored as ``member`` it refuses nothing."""
    coord = _make_coordinator()
    members = coord._remote_members
    spaces = coord._spaces
    await coord._seat_local_after_ack(
        {
            "space_id": "sp-1",
            "role": SpaceRole.MEMBER.value,
            "space_meta": {
                "name": "Shared",
                "owner_instance_id": "issuer-1",
                "owner_username": "owner",
                "identity_public_key": "aa" * 32,
                "roster": [
                    {
                        "user_id": "u-follower",
                        "instance_id": "peer-9",
                        "display_name": "Fran",
                        "role": SpaceRole.SUBSCRIBER.value,
                    },
                    {
                        "user_id": "u-boss",
                        "instance_id": "peer-9",
                        "display_name": "Boss",
                        "role": "overlord",
                    },
                    {
                        "user_id": "u-owner",
                        "instance_id": "issuer-1",
                        "display_name": "Owner",
                        "role": SpaceRole.OWNER.value,
                    },
                ],
            },
        },
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert spaces is not None
    roles = {entry["user_id"]: entry["role"] for entry in members.added}
    assert roles == {
        "u-follower": SpaceRole.SUBSCRIBER.value,
        "u-boss": "member",
        "u-owner": "member",  # no remote ``owner`` row shape …
    }
    # … so the owner's seat is recorded on the stub instead (migration 0070).
    assert spaces.owner_user_ids == {"sp-1": "u-owner"}


async def test_the_gossip_runs_before_the_redeemer_joins_space_instances():
    """Ordering is load-bearing, not incidental.

    ``broadcast_to_space_members`` targets ``space_instances``, so
    gossiping BEFORE the redeemer's row exists is what keeps the event
    aimed at the households that were already in the space. The redeemer
    has no local space row yet — it builds one from the ACK's
    ``space_meta`` — so a gossip that reached it would land for an
    unknown space and be dropped with a warning.
    """
    sender, issuer, _sf, _if, repo, _members = _wire_pair(
        {
            "space_id": "sp-sub",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.SUBSCRIBER.value,
        },
    )
    order: list[str] = []

    class _Ordered:
        async def broadcast_remote_member_joined(self, space_id, **kwargs):
            order.append(f"gossip:{len(repo.space_instances)}")

    issuer.attach_space_service(_Ordered())
    original = repo.add_space_instance

    async def _tracked(space_id, instance_id):
        order.append("space_instance")
        await original(space_id, instance_id)

    repo.add_space_instance = _tracked
    await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    # The gossip ran first, and at that moment the redeemer was not yet
    # a fan-out target.
    assert order == ["gossip:0", "space_instance"]
    assert repo.space_instances == [("sp-sub", "sender-1")]


# ─── The issuer commits a redeem only once the ACK is on its way ──────
#
# The issuer used to spend the token, seat the joiner and gossip the seat
# BEFORE it knew the ACK could reach the joiner. A reply the connection
# server refused (413, network) or one the issuer had to answer with
# ``REDEEM_DENY_REASON_TOO_LARGE`` left a phantom member on the host, a
# burnt link and a retry that failed.


def _seat_live_publishes(coord) -> list:
    return [
        c.args[0]
        for c in coord._bus.publish.await_args_list  # type: ignore[attr-defined]
        if isinstance(c.args[0], SpaceRemoteSeatLive)
    ]


def _atomic_pair(**kwargs):
    env = _bootstrap_pair(**kwargs)
    env.redeemer._timeout = 0.2
    env.spaces = _RecordingSpaceService()
    env.issuer.attach_space_service(env.spaces)
    return env


async def _redeem(env):
    return await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )


async def test_a_refused_ack_leaves_no_seat_and_keeps_the_link_usable():
    env = _atomic_pair()
    env.relay.refuse_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    # Nothing survives on the host: no seat, no fan-out target, no gossip,
    # no seat-live event — and the use came back.
    assert env.issuer_members.live == {}
    assert env.issuer_spaces.space_instances == []
    assert env.spaces.joined == []
    assert _seat_live_publishes(env.issuer) == []
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1
    # The space-scoped instance row seated for the reply is dropped once
    # nothing justifies it (and without telling a household that never
    # joined).
    assert env.spaces.revoked == [(env.redeemer_party.instance_id, False)]

    # The link still works once the relay does.
    env.relay.refuse_to.clear()
    result = await _redeem(env)
    assert result["space_id"] == "space-1"
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 0
    assert list(env.issuer_members.live) == [
        ("space-1", env.redeemer_party.instance_id, U_LOCAL),
    ]
    assert len(env.spaces.joined) == 1


async def test_a_too_large_deny_leaves_no_seat(monkeypatch):
    """The issuer cannot fit the space into the relay at all: the joiner is
    told so, and the host keeps neither the seat nor the spent use."""
    real_seal = itr.seal_bootstrap_envelope

    def _seal(*, body, **kw):
        if body.get("kind") == KIND_REDEEM_ACK:
            raise BootstrapEnvelopeTooLarge("roster too big")
        return real_seal(body=body, **kw)

    monkeypatch.setattr(itr, "seal_bootstrap_envelope", _seal)
    env = _atomic_pair()
    with pytest.raises(SpacePermissionError) as exc:
        await _redeem(env)
    assert str(exc.value) == BOOTSTRAP_TOO_LARGE_CLIENT_MESSAGE
    assert env.issuer_members.live == {}
    assert env.issuer_spaces.space_instances == []
    assert env.spaces.joined == []
    assert _seat_live_publishes(env.issuer) == []
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1


async def test_a_lost_ack_is_answered_again_on_retry():
    """The relay accepted the ACK but it never reached the joiner. The
    issuer has committed, so the retry must not be a DENY for a spent
    link: the already-seated household gets the ACK again, and nothing is
    spent or gossiped twice."""
    env = _atomic_pair()
    env.relay.lose_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 0
    assert len(env.spaces.joined) == 1

    env.relay.lose_to.clear()
    result = await _redeem(env)
    assert result["space_id"] == "space-1"
    assert result["role"] == SpaceRole.MEMBER.value
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 0
    assert env.issuer_spaces.released == []
    assert len(env.spaces.joined) == 1
    assert len(env.issuer_members.added) == 1
    # The joiner seated the space from the re-sent snapshot.
    assert "space-1" in env.redeemer_spaces.spaces


async def test_a_moderator_re_redeeming_the_link_keeps_their_seat():
    """M3 — a household promoted to ``moderator`` after joining re-redeems
    its link (a lost ACK, a reinstall): the re-ACK answers with the seat
    it holds, ``moderator``, and nothing is consumed or re-seated."""
    env = _atomic_pair()
    env.relay.lose_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    key = ("space-1", env.redeemer_party.instance_id, U_LOCAL)
    env.issuer_members.live[key]["role"] = SpaceRole.MODERATOR.value
    env.relay.lose_to.clear()
    result = await _redeem(env)
    assert result["role"] == SpaceRole.MODERATOR.value
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 0
    assert len(env.issuer_members.added) == 1
    assert env.issuer_members.live[key]["role"] == SpaceRole.MODERATOR.value


async def test_a_member_redeeming_a_follower_link_keeps_the_member_seat():
    """P1 F3 (v_96): no path moves a live writer seat to a follower seat —
    so none needs a rotation for it. A member household redeeming a
    ``subscriber`` link is answered from the seat it holds; nothing is
    consumed, re-seated or demoted."""
    env = _atomic_pair()
    await _redeem(env)
    key = ("space-1", env.redeemer_party.instance_id, U_LOCAL)
    assert env.issuer_members.live[key]["role"] == SpaceRole.MEMBER.value
    env.issuer_spaces.tokens["tok-2"] = {
        **env.issuer_spaces.tokens["tok-1"],
        "uses_remaining": 1,
        "role": SpaceRole.SUBSCRIBER.value,
    }
    ack, reason, reservation = await env.issuer._consume_seat_and_build_ack(
        token="tok-2",
        redeemer_instance_id=env.redeemer_party.instance_id,
        redeemer_user_id=U_LOCAL,
        redeemer_identity_pk=_REDEEMER_IDENTITY.public_key,
        redeemer_anchor="alice",
        redeemer_pk=None,
        redeemer_display=None,
        bootstrap=True,
    )
    assert reason is None and reservation is None
    assert ack is not None and ack["role"] == SpaceRole.MEMBER.value
    assert len(env.issuer_members.added) == 1
    assert env.issuer_members.live[key]["role"] == SpaceRole.MEMBER.value
    assert env.issuer_spaces.tokens["tok-2"]["uses_remaining"] == 1


# ── P5 person-ID anchor: a redeem proves the person it names ──────────
#
# The redeemer names its own user id, so a household must not take a seat
# under somebody else's (and then act as that person's household). The
# redeem carries the person's identity anchor inside the sealed / encrypted
# payload; the host seats only when ``derive_user_id(the redeeming
# household's pinned key, anchor) == redeemer_user_id`` — checked first,
# answered with the same opaque DENY as every other refusal.

#: A third household's person: their id derives from that household's key,
#: never from the redeemer's.
_VICTIM_IDENTITY = generate_identity_keypair()
U_VICTIM = derive_user_id(_VICTIM_IDENTITY.public_key, "alice")


def _naming(env_or_coord, user_id: str, *, identity_anchor: str | None = None):
    """Make the redeeming coordinator's local user ``alice`` answer for
    ``user_id`` (a household naming an id that is not its own)."""
    coord = getattr(env_or_coord, "redeemer", env_or_coord)
    coord._users = _FakeUserRepo(
        {user_id: _make_user(user_id, identity_anchor=identity_anchor)}
    )


def _strip_redeem_anchor(monkeypatch) -> None:
    """Drop ``redeemer_anchor`` from every bootstrap redeem body before it
    is sealed — a redeemer that sends none."""
    real = itr.seal_bootstrap_envelope

    def _seal(*, body, **kw):
        return real(
            body={k: v for k, v in body.items() if k != "redeemer_anchor"}, **kw
        )

    monkeypatch.setattr(itr, "seal_bootstrap_envelope", _seal)


@pytest.mark.parametrize(
    "case", ["somebody-elses-id", "wrong-anchor", "missing-anchor"]
)
async def test_a_bootstrap_redeem_seats_only_a_proven_person(case, monkeypatch):
    """§D2b: a redeem naming a user id that does not derive from the
    redeeming household's key (the sealed body's ``identity_pk``) with the
    anchor it carries — somebody else's id, a wrong anchor, or none — is
    refused with the generic DENY: nothing seated, the use untouched."""
    env = _atomic_pair()
    if case == "somebody-elses-id":
        _naming(env, U_VICTIM)
    elif case == "wrong-anchor":
        _naming(env, U_LOCAL, identity_anchor="bob")
    else:
        _strip_redeem_anchor(monkeypatch)
    with pytest.raises(SpacePermissionError) as exc:
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_VICTIM if case == "somebody-elses-id" else U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE
    assert env.issuer_members.added == []
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1


async def test_a_uuid_anchored_person_is_proven_by_their_anchor():
    """A person minted from a uuid anchor (not their username) is proven by
    that anchor: ``identity_anchor or username`` — the minting rule."""
    env = _atomic_pair()
    anchor = "0d6f5c8e-anchor"
    uid = derive_user_id(_REDEEMER_IDENTITY.public_key, anchor)
    _naming(env, uid, identity_anchor=anchor)
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=uid,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["role"] == SpaceRole.MEMBER.value
    assert ("space-1", env.redeemer_party.instance_id, uid) in env.issuer_members.live


@pytest.mark.parametrize("legacy_squat", [None, "live", "tombstoned"])
async def test_the_real_person_still_joins_after_a_squat(legacy_squat):
    """P4's first-come rule let a household that redeemed a link under
    somebody's id first lock that person out for good (tombstones counted,
    no admin unblock). With the proof a squat is refused outright, and a
    legacy pre-proof squat seat — live or removed — no longer blocks the
    real person's own household."""
    env = _atomic_pair()
    env.issuer_spaces.tokens["tok-1"]["uses_remaining"] = 2
    squatter_party = _Party("Squatter")
    squatter_fed = _BootstrapFederationService(squatter_party)
    squatter = _make_coordinator(
        federation=squatter_fed,
        federation_repo=_BootstrapFederationRepo(squatter_party),
        space_repo=_FakeSpaceRepo(),
        timeout=0.2,
    )
    squatter.attach_bootstrap(
        relay_sender=env.relay.sender_for(squatter_party.instance_id),
        keywrap_private_key=squatter_party.keywrap_priv,
        keywrap_public_key=squatter_party.keywrap_pub,
        keywrap_sig=squatter_party.keywrap_sig,
        key_manager=_FakeKeyManager(),
    )
    env.relay.coordinators[squatter_party.instance_id] = _relay_inbound(
        squatter, squatter_fed, squatter_party
    )
    # The squatter names the real person's id (U_LOCAL derives from the
    # redeemer household's key, not the squatter's).
    with pytest.raises(SpacePermissionError) as exc:
        await squatter.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE
    assert env.issuer_members.added == []
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 2
    if legacy_squat is not None:
        # A seat a pre-proof host gave the squatter under that id.
        seat = {
            "space_id": "space-1",
            "instance_id": squatter_party.instance_id,
            "user_id": U_LOCAL,
            "user_pk": None,
            "display_name": None,
            "role": SpaceRole.MEMBER.value,
        }
        env.issuer_members.added.append(seat)
        if legacy_squat == "live":
            env.issuer_members.live[
                ("space-1", squatter_party.instance_id, U_LOCAL)
            ] = seat
    result = await _redeem(env)
    assert result["role"] == SpaceRole.MEMBER.value
    assert ("space-1", env.redeemer_party.instance_id, U_LOCAL) in (
        env.issuer_members.live
    )


@pytest.mark.parametrize(
    "case", ["somebody-elses-id", "wrong-anchor", "missing-anchor"]
)
async def test_an_event_redeem_seats_only_a_proven_person(case):
    """§D2 (paired): the same proof against the sender's pinned key."""
    sender, _issuer, sender_fed, _if, repo, members = _wire_pair(
        {"space_id": "sp-p5", "created_by": "owner", "uses_remaining": 1},
    )
    uid = U_LOCAL
    if case == "somebody-elses-id":
        uid = U_VICTIM
        _naming(sender, U_VICTIM)
    elif case == "wrong-anchor":
        _naming(sender, U_LOCAL, identity_anchor="bob")
    else:
        real_send = sender_fed.send_event

        async def _send(*, payload, **kw):
            payload = {k: v for k, v in payload.items() if k != "redeemer_anchor"}
            return await real_send(payload=payload, **kw)

        sender_fed.send_event = _send
    with pytest.raises(SpacePermissionError) as exc:
        await sender.request_redeem(
            "good-token", viewer_user_id=uid, issuer_instance_id="issuer-1"
        )
    assert str(exc.value) == REDEEM_DENY_REASON
    assert members.added == []
    assert repo.tokens["good-token"]["uses_remaining"] == 1


@pytest.mark.parametrize("state", ["unknown", "seated", "tombstoned", "banned"])
async def test_an_unproven_redeem_is_answered_alike_whatever_the_roster(state):
    """No probing signal: a redeem for an id the sender cannot prove gets
    the same DENY (same payload, same untouched use) whether that id holds a
    seat, held one, is banned, or is unknown — the proof is checked before
    any roster, ban or token read could differ."""
    sender, _issuer, _sf, issuer_fed, repo, members = _wire_pair(
        {"space_id": "sp-probe", "created_by": "owner", "uses_remaining": 3},
    )
    _naming(sender, U_VICTIM)
    seat = {
        "space_id": "sp-probe",
        "instance_id": "victim-household",
        "user_id": U_VICTIM,
        "user_pk": None,
        "display_name": None,
        "role": SpaceRole.MEMBER.value,
    }
    if state == "seated":
        await members.add(**seat)
    elif state == "tombstoned":
        members.added.append(seat)
    elif state == "banned":
        repo.bans.add(("sp-probe", U_VICTIM))
    added_before = list(members.added)
    with pytest.raises(SpacePermissionError) as exc:
        await sender.request_redeem(
            "good-token", viewer_user_id=U_VICTIM, issuer_instance_id="issuer-1"
        )
    assert str(exc.value) == REDEEM_DENY_REASON
    [deny] = [
        e
        for e in issuer_fed.sent
        if e["event_type"] == FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY
    ]
    assert {k: v for k, v in deny["payload"].items() if k != "redeem_nonce"} == {
        "reason": REDEEM_DENY_REASON
    }
    assert members.added == added_before
    assert repo.tokens["good-token"]["uses_remaining"] == 3
    assert repo.released == []


async def test_a_re_ack_that_is_refused_rolls_nothing_back():
    """A retry by an already-seated household whose re-ACK the relay
    refuses must not un-seat the household it seated the first time."""
    env = _atomic_pair()
    env.relay.lose_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    env.relay.lose_to.clear()
    env.relay.refuse_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    assert list(env.issuer_members.live) == [
        ("space-1", env.redeemer_party.instance_id, U_LOCAL),
    ]
    assert env.issuer_spaces.released == []
    assert env.spaces.revoked == []


async def test_a_seated_but_banned_household_gets_no_re_ack():
    env = _atomic_pair()
    env.relay.lose_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    env.relay.lose_to.clear()
    env.issuer_spaces.bans.add(("space-1", U_LOCAL))
    with pytest.raises(SpacePermissionError) as exc:
        await _redeem(env)
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE


async def test_a_seated_household_banned_as_a_household_gets_no_re_ack():
    """P7b — the re-ACK judges the household ban too (a seat that outlived
    a household ban for a moment is never re-answered)."""
    env = _atomic_pair()
    env.relay.lose_to.add(env.redeemer_party.instance_id)
    with pytest.raises(TimeoutError):
        await _redeem(env)
    env.relay.lose_to.clear()
    env.issuer_spaces.household_bans.add(("space-1", env.redeemer_party.instance_id))
    with pytest.raises(SpacePermissionError) as exc:
        await _redeem(env)
    assert str(exc.value) == BOOTSTRAP_DENY_CLIENT_MESSAGE


async def test_concurrent_redeems_of_a_single_use_link_seat_one_household():
    """Two strangers race for the last use: exactly one is seated and the
    other is denied — the atomic consume holds even though the commit now
    waits for the ACK to leave."""
    env = _atomic_pair()
    other_party = _Party("Second redeemer")
    other_fed = _BootstrapFederationService(other_party)
    # The second household's own person (their id derives from its key).
    other_uid = derive_user_id(other_party.identity_pk, "alice")
    other = _make_coordinator(
        federation=other_fed,
        federation_repo=_BootstrapFederationRepo(other_party),
        space_repo=_FakeSpaceRepo(),
        user_repo=_FakeUserRepo({other_uid: _make_user(other_uid)}),
        timeout=0.2,
    )
    other.attach_bootstrap(
        relay_sender=env.relay.sender_for(other_party.instance_id),
        keywrap_private_key=other_party.keywrap_priv,
        keywrap_public_key=other_party.keywrap_pub,
        keywrap_sig=other_party.keywrap_sig,
        key_manager=_FakeKeyManager(),
    )
    env.relay.coordinators[other_party.instance_id] = _relay_inbound(
        other,
        other_fed,
        other_party,
    )

    async def _redeem_as(coord, uid):
        return await coord.request_redeem(
            "tok-1",
            viewer_user_id=uid,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )

    results = await asyncio.gather(
        _redeem_as(env.redeemer, U_LOCAL),
        _redeem_as(other, other_uid),
        return_exceptions=True,
    )
    oks = [r for r in results if isinstance(r, dict)]
    denies = [r for r in results if isinstance(r, SpacePermissionError)]
    assert len(oks) == 1
    assert len(denies) == 1
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 0
    assert len(env.issuer_members.live) == 1
    assert len(env.spaces.joined) == 1


async def test_a_retry_over_the_event_path_is_acked_again():
    """The §D2 path shares the retry rule: a paired household whose first
    ACK went missing is answered again rather than refused for a spent
    link."""
    sender, _issuer, _sf, _if, repo, members = _wire_pair(
        {"space_id": "sp-retry", "created_by": "owner", "uses_remaining": 1},
    )
    first = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    again = await sender.request_redeem(
        "good-token",
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    assert first == again == {"space_id": "sp-retry", "role": "member"}
    assert repo.tokens["good-token"]["uses_remaining"] == 0
    assert len(members.added) == 1


# ── v_49 writer cert in the redeem ACK ──────────────────────────────────


class _FakeWriterCerts:
    """Issues a marker cert naming the household it is asked for; records
    every cert handed to :meth:`accept`."""

    def __init__(self):
        self.accepted: list[tuple[str, object]] = []
        self.asked: list[tuple[str, str]] = []

    async def cert_for_peer(self, space_id, instance_id, *, epoch=None):
        self.asked.append((space_id, instance_id))
        return {"for": instance_id, "space": space_id}

    async def accept(self, space_id, raw):
        self.accepted.append((space_id, raw))
        return True

    async def channel_grant_for_peer(self, space_id, instance_id, *, epoch=None):
        return {"channel_for": instance_id}

    async def accept_channel_grant(self, space_id, raw):
        self.accepted.append((space_id, raw))
        return True


async def test_redeem_ack_carries_the_redeemers_own_writer_cert():
    sender, issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-meta", "created_by": "owner", "uses_remaining": 1},
    )
    issuer_repo.space_rows_for_get["sp-meta"] = _a_space("sp-meta")
    issuer_certs, sender_certs = _FakeWriterCerts(), _FakeWriterCerts()
    issuer.attach_writer_certs(issuer_certs)
    sender.attach_writer_certs(sender_certs)
    await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    # Issued for the redeeming household only, and stored by it — the
    # cert and (v_51) its private-space channel grant.
    assert issuer_certs.asked == [("sp-meta", "sender-1")]
    assert sender_certs.accepted == [
        ("sp-meta", {"for": "sender-1", "space": "sp-meta"}),
        ("sp-meta", {"channel_for": "sender-1"}),
    ]


async def test_redeem_ack_without_a_cert_service_carries_none():
    sender, _issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-meta", "created_by": "owner", "uses_remaining": 1},
    )
    issuer_repo.space_rows_for_get["sp-meta"] = _a_space("sp-meta")
    sender_certs = _FakeWriterCerts()
    sender.attach_writer_certs(sender_certs)
    await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert sender_certs.accepted == []


async def test_bootstrap_ack_carries_the_link_joined_households_cert():
    """A link-joined household (§D2b) gets its cert in the relayed ACK —
    issued after its space-session row exists, so the v_49 gate can read
    the version it advertised."""
    env = _bootstrap_pair()
    issuer_certs, redeemer_certs = _FakeWriterCerts(), _FakeWriterCerts()
    seated_first: list[bool] = []

    async def _cert_for_peer(space_id, instance_id, *, epoch=None):
        seated_first.append(any(r.id == instance_id for r in env.issuer_repo.saved))
        return {"for": instance_id}

    issuer_certs.cert_for_peer = _cert_for_peer  # type: ignore[method-assign]
    env.issuer.attach_writer_certs(issuer_certs)
    env.redeemer.attach_writer_certs(redeemer_certs)
    await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert seated_first == [True]
    # v_51 — the link-joined household also gets its private-space channel
    # grant in the relayed ACK (when the channel exists).
    assert redeemer_certs.accepted == [
        ("space-1", {"for": env.redeemer_party.instance_id}),
        ("space-1", {"channel_for": env.redeemer_party.instance_id}),
    ]


# ── Private spaces: the connection-server option and the link type ─────


def _set_space(env, **features):
    space = env.issuer_spaces.space_rows_for_get["space-1"]
    env.issuer_spaces.space_rows_for_get["space-1"] = replace(
        space, features=replace(space.features, **features)
    )


@pytest.mark.security
async def test_bootstrap_into_a_private_space_with_the_option_off_is_refused():
    """A private space whose owner never turned the connection server on
    seats nobody through the relay — and the link keeps its use."""
    env = _bootstrap_pair()
    _set_space(env, private_gfs=False)
    with pytest.raises(SpacePermissionError):
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert env.issuer_spaces.space_instances == []
    assert env.issuer_members.added == []
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1
    assert env.issuer_repo.saved == []


@pytest.mark.security
async def test_bootstrap_of_an_internal_link_is_refused_even_with_the_option_on():
    """The issuer's key-wrap key is the same on every code it minted, so a
    holder of an internal token could graft it onto a relayed redeem — the
    issuer refuses it by the token's own type."""
    env = _bootstrap_pair()
    env.issuer_spaces.tokens["tok-1"]["via"] = "internal"
    with pytest.raises(SpacePermissionError):
        await env.redeemer.request_redeem(
            "tok-1",
            viewer_user_id=U_LOCAL,
            issuer_instance_id=env.issuer_party.instance_id,
            bootstrap=env.hint,
        )
    assert env.issuer_members.added == []
    assert env.issuer_spaces.tokens["tok-1"]["uses_remaining"] == 1


async def test_bootstrap_into_a_public_space_is_unchanged():
    env = _bootstrap_pair()
    _set_space(env, private_gfs=False)
    space = env.issuer_spaces.space_rows_for_get["space-1"]
    env.issuer_spaces.space_rows_for_get["space-1"] = replace(
        space, space_type=SpaceType.PUBLIC
    )
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["space_id"] == "space-1"


def _internal_pair(
    *, sender_source: InstanceSource, private_gfs: bool = True, space_service=None
):
    sender, issuer, _sf, _if, issuer_repo, issuer_members = _wire_pair(
        {
            "space_id": "sp-1",
            "created_by": "owner",
            "uses_remaining": 1,
            "via": "internal",
        },
    )
    issuer._federation_repo = _FakeFederationRepo(
        {"sender-1": _FakeInstance("sender-1", source=sender_source)}
    )
    issuer_repo.space_rows_for_get["sp-1"] = replace(
        _a_space("sp-1"),
        features=replace(_a_space("sp-1").features, private_gfs=private_gfs),
    )
    if space_service is not None:
        issuer.attach_space_service(space_service)
    return sender, issuer_repo, issuer_members


async def test_an_internal_link_redeems_for_a_paired_household():
    sender, _issuer_repo, issuer_members = _internal_pair(
        sender_source=InstanceSource.MANUAL, private_gfs=False
    )
    result = await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert result["space_id"] == "sp-1"
    assert len(issuer_members.added) == 1


@pytest.mark.security
async def test_an_internal_link_is_refused_over_the_relay_from_a_link_joined_household():
    """A household seated through an invite link (another space) has no
    route to us but the connection-server relay: its plain §D2 redeem of an
    internal link would ride the relay, so it is refused."""
    sender, issuer_repo, issuer_members = _internal_pair(
        sender_source=InstanceSource.SPACE_SESSION
    )
    with pytest.raises(SpacePermissionError):
        await sender.request_redeem(
            "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
        )
    assert issuer_members.added == []
    assert issuer_repo.tokens["good-token"]["uses_remaining"] == 1


@pytest.mark.security
async def test_a_relayed_redeem_into_an_off_private_space_is_refused():
    sender, issuer_repo, issuer_members = _internal_pair(
        sender_source=InstanceSource.SPACE_SESSION, private_gfs=False
    )
    issuer_repo.tokens["good-token"]["via"] = "gfs"
    with pytest.raises(SpacePermissionError):
        await sender.request_redeem(
            "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
        )
    assert issuer_members.added == []


# ── Grandfathered (pre-0079) links of a private space left OFF ─────────


@pytest.mark.security
async def test_a_grandfathered_link_still_redeems_over_the_relay_and_turns_it_on():
    """Owner decision 2026-10-04: a live pre-0079 link of a private space
    the migration left OFF stays redeemable over the relay; the first
    household that joins through it turns ``private_gfs`` ON on the host."""
    env = _bootstrap_pair()
    _set_space(env, private_gfs=False)
    env.issuer_spaces.tokens["tok-1"]["via"] = "gfs_legacy"
    # The link was parked on this GFS connection: the channel's first server.
    env.issuer_spaces.tokens["tok-1"]["gfs_id"] = "gfs-park"
    recorder = _RecordingSpaceService()
    env.issuer.attach_space_service(recorder)
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["space_id"] == "space-1"
    assert recorder.unlocked == ["space-1"]
    assert recorder.unlocked_via == ["gfs-park"]
    # Unlocked only once the joiner is a fan-out target (its grants follow).
    assert ("space-1", env.redeemer_party.instance_id) in (
        env.issuer_spaces.space_instances
    )


async def test_a_grandfathered_link_redeemed_directly_does_not_turn_it_on():
    """A paired household needs no connection server: its direct redeem of
    a grandfathered link seats it and leaves the option OFF."""
    recorder = _RecordingSpaceService()
    sender, issuer_repo, issuer_members = _internal_pair(
        sender_source=InstanceSource.MANUAL, private_gfs=False, space_service=recorder
    )
    issuer_repo.tokens["good-token"]["via"] = "gfs_legacy"
    result = await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert result["space_id"] == "sp-1"
    assert len(issuer_members.added) == 1
    assert recorder.unlocked == []


# ── Moderator invite links ─────────────────────────────────────────────


def _moderator_pair():
    sender, issuer, _sender_fed, issuer_fed, repo, members = _wire_pair(
        {
            "space_id": "sp-mod",
            "created_by": "owner",
            "uses_remaining": 1,
            "role": SpaceRole.MODERATOR.value,
        },
    )
    spaces = _RecordingSpaceService()
    issuer.attach_space_service(spaces)
    return SimpleNamespace(
        sender=sender,
        issuer=issuer,
        issuer_fed=issuer_fed,
        repo=repo,
        members=members,
        spaces=spaces,
    )


async def test_a_paired_redeem_of_a_moderator_link_seats_a_moderator():
    """A moderator seat needs no seed and no settings authority, so a
    moderator link seats straight through — no pending elevation — and the
    seat is gossiped as ``moderator`` like a promoted one."""
    env = _moderator_pair()
    result = await env.sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert result == {"space_id": "sp-mod", "role": SpaceRole.MODERATOR.value}
    assert env.members.added[0]["role"] == SpaceRole.MODERATOR.value
    assert env.spaces.elevations == []
    assert [j["role"] for j in env.spaces.joined] == [SpaceRole.MODERATOR.value]
    assert SpaceRole.MODERATOR.value in SEATABLE_REMOTE_ROLES


async def test_a_redeemer_below_the_moderator_version_is_seated_as_a_member(caplog):
    """A household below v_41 could not store a moderator seat. The link is
    honoured as a member seat — never a failure — and the host logs it."""
    env = _moderator_pair()
    env.issuer_fed._peer_min_version = (
        FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE - 1
    )
    with caplog.at_level("INFO", logger=itr.__name__):
        result = await env.sender.request_redeem(
            "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
        )
    assert result == {"space_id": "sp-mod", "role": SpaceRole.MEMBER.value}
    assert env.members.added[0]["role"] == SpaceRole.MEMBER.value
    assert [j["role"] for j in env.spaces.joined] == [SpaceRole.MEMBER.value]
    assert env.spaces.elevations == []
    assert env.repo.tokens["good-token"]["uses_remaining"] == 0
    assert "seated as a member" in caplog.text


async def test_a_link_joined_redeem_of_a_moderator_link_seats_a_moderator():
    """A link-joined (§D2b) household may hold a moderator seat — it acts
    through the host, and a moderator needs no seed — so the stranger path
    seats one directly, same as a promotion of such a household would."""
    env = _bootstrap_pair(role=SpaceRole.MODERATOR.value)
    spaces = _RecordingSpaceService()
    env.issuer.attach_space_service(spaces)
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["role"] == SpaceRole.MODERATOR.value
    assert "pending_role" not in result
    assert env.issuer_members.added[0]["role"] == SpaceRole.MODERATOR.value
    assert spaces.elevations == []
    # The joiner seated itself as a moderator on its own stub.
    (seat,) = [m for m in env.redeemer_spaces.members if m.user_id == U_LOCAL]
    assert seat.role == SpaceRole.MODERATOR.value


async def test_a_link_joined_redeemer_below_v41_is_seated_as_a_member(monkeypatch):
    """The §D2b leg has no peer row yet: the version the redeemer put in
    its sealed, identity-signed request decides."""
    monkeypatch.setattr(
        itr, "OURS", FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE - 1
    )
    env = _bootstrap_pair(role=SpaceRole.MODERATOR.value)
    result = await env.redeemer.request_redeem(
        "tok-1",
        viewer_user_id=U_LOCAL,
        issuer_instance_id=env.issuer_party.instance_id,
        bootstrap=env.hint,
    )
    assert result["role"] == SpaceRole.MEMBER.value
    assert env.issuer_members.added[0]["role"] == SpaceRole.MEMBER.value


def _mesh_redeem_event(identity_pk: bytes, version: int, *, routed=True):
    origin = derive_instance_id(identity_pk)
    return FederationEvent(
        msg_id="m-1",
        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        from_instance=origin,
        to_instance="issuer-1",
        timestamp="2026-10-04T00:00:00Z",
        payload={
            "member_proto_version": version,
            "member_identity_pk": identity_pk.hex(),
        },
        routed_path=[origin, "issuer-1"] if routed else None,
    )


@pytest.mark.parametrize(
    ("version", "routed", "expected"),
    [
        (FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE, True, True),
        (FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE - 1, True, False),
        # Not unwrapped from SPACE_ROUTED: the claim is not
        # origin-authenticated and is ignored (no row → unknown → member).
        (FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE, False, False),
    ],
)
async def test_a_mesh_redeemer_is_judged_by_its_mesh_claim(version, routed, expected):
    """A mesh-only redeemer has no ``remote_instances`` row; the version
    claim sealed inside its routed REDEEM decides."""
    coord = _make_coordinator(federation=_FakeFederationService(peer_min_version=0))
    pk = generate_identity_keypair().public_key
    event = _mesh_redeem_event(pk, version, routed=routed)
    assert await coord._redeemer_may_moderate(event, None) is expected


async def test_a_moderator_link_seat_writes_under_moderated_posting():
    """The seat a moderator link lands in is a moderator seat for the
    writer certificate too: under ``MODERATED`` posting the ACK's cert
    carries ``write`` scope (a plain member's would be ``comment``)."""
    env = _moderator_pair()
    seed = b"\x07" * 32
    env.repo.space_rows_for_get["sp-mod"] = replace(
        _a_space("sp-mod"),
        identity_public_key=ed25519_public_key(seed).hex(),
        features=SpaceFeatures(
            private_gfs=True, posts_access=SpaceFeatureAccess.MODERATED
        ),
    )
    members = env.members
    sender_pk = env.sender._federation.identity.public_key

    class _Spaces:
        async def get(self, space_id):
            return await env.repo.get(space_id)

        async def get_space_seed(self, space_id):
            return seed

        async def list_members(self, space_id):
            return []

    class _Remote:
        async def list_for_instance(
            self, space_id, instance_id, *, include_tombstoned=True
        ):
            return [
                SpaceRemoteMember(
                    space_id=s, instance_id=i, user_id=u, role=row["role"]
                )
                for (s, i, u), row in members.live.items()
                if s == space_id and i == instance_id
            ]

    class _Keys:
        async def get_latest(self, space_id):
            return SimpleNamespace(epoch=1, created_at=None)

    class _Fed:
        async def space_member_supports(self, instance_id, *, min_version):
            return True

        async def peer_identity_public_key(self, instance_id):
            return sender_pk if instance_id == "sender-1" else None

        async def mesh_member_identity_pk(self, instance_id):
            return None

    certs = SpaceWriterCertService(
        space_repo=_Spaces(),
        remote_member_repo=_Remote(),
        space_key_repo=_Keys(),
        own_instance_id="issuer-1",
        own_identity_pk=b"\x01" * 32,
    )
    certs.attach_federation(_Fed())
    env.issuer.attach_writer_certs(certs)
    sender_certs = _FakeWriterCerts()
    env.sender.attach_writer_certs(sender_certs)
    await env.sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    (cert,) = [raw for _sid, raw in sender_certs.accepted if "scope" in raw]
    assert cert["scope"] == WRITER_SCOPE_WRITE
    assert cert["writer_user_ids"] == [U_LOCAL]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(41, 41), ("52", 52), (None, 1), (0, 1), (True, 1), ("x", 1), ([1], 1)],
)
def test_a_claimed_proto_version_fails_closed(raw, expected):
    """A §D2b request's ``proto_version`` that is absent or malformed reads
    as v1, so the moderator gate seats a member rather than raising."""
    assert itr._int_or_one(raw) == expected


async def test_a_redeem_seats_under_the_space_services_seating_lock():
    """M1: a redeem and a private-invite accept for one space id share the
    space service's per-space lock — the redeem's local seat waits for it."""
    coord = _make_coordinator()
    held = asyncio.Lock()
    coord.attach_space_service(SimpleNamespace(seating_lock=lambda sid: held))
    assert coord._seating_lock("sp-x") is held
    await held.acquire()
    task = asyncio.create_task(
        coord._seat_local_after_ack(
            {"space_id": "sp-x"},
            viewer_user_id=U_LOCAL,
            issuer_instance_id="issuer-1",
        )
    )
    await asyncio.sleep(0.02)
    assert not task.done()
    held.release()
    await task


def test_without_a_space_service_the_seating_lock_is_per_space():
    coord = _make_coordinator()
    assert coord._seating_lock("a") is coord._seating_lock("a")
    assert coord._seating_lock("a") is not coord._seating_lock("b")


async def test_the_joiner_is_seated_before_it_takes_its_channel_grant():
    """Taking the grant subscribes at once, and a household with no seat in
    the space asks for none — so the joiner's own member row is written
    BEFORE its channel grant is taken, or its first seat is lost."""
    sender, issuer, *_rest, issuer_repo, _im = _wire_pair(
        {"space_id": "sp-meta", "created_by": "owner", "uses_remaining": 1},
    )
    issuer_repo.space_rows_for_get["sp-meta"] = _a_space("sp-meta")
    issuer_certs, sender_certs = _FakeWriterCerts(), _FakeWriterCerts()
    seated: list[bool] = []

    async def _grant(space_id, raw):
        seated.append(await sender._spaces.get_member(space_id, U_LOCAL) is not None)
        return True

    sender_certs.accept_channel_grant = _grant  # type: ignore[method-assign]
    issuer.attach_writer_certs(issuer_certs)
    sender.attach_writer_certs(sender_certs)
    await sender.request_redeem(
        "good-token", viewer_user_id=U_LOCAL, issuer_instance_id="issuer-1"
    )
    assert seated == [True]


# ── P9 step up: a follower redeeming a member token becomes a member ──


async def _follower_then_member_token(env) -> tuple:
    env.issuer_spaces.tokens["tok-1"]["role"] = SpaceRole.SUBSCRIBER.value
    await _redeem(env)
    key = ("space-1", env.redeemer_party.instance_id, U_LOCAL)
    assert env.issuer_members.live[key]["role"] == SpaceRole.SUBSCRIBER.value
    env.issuer_spaces.tokens["tok-2"] = {
        **env.issuer_spaces.tokens["tok-1"],
        "uses_remaining": 1,
        "role": SpaceRole.MEMBER.value,
    }
    ack, reason, reservation = await env.issuer._consume_seat_and_build_ack(
        token="tok-2",
        redeemer_instance_id=env.redeemer_party.instance_id,
        redeemer_user_id=U_LOCAL,
        redeemer_identity_pk=_REDEEMER_IDENTITY.public_key,
        redeemer_anchor="alice",
        redeemer_pk=None,
        redeemer_display=None,
        bootstrap=True,
    )
    return key, ack, reason, reservation


async def test_a_follower_redeeming_a_member_token_steps_up_to_member():
    """Owner 2026-11-26 (step up): an approved join of a follower — the
    bound member token its host minted, or any member link — makes the held
    follower seat a member seat. Before, the redeem re-ACKed the follower
    seat and the approval did nothing."""
    env = _atomic_pair()
    key, ack, reason, reservation = await _follower_then_member_token(env)
    assert reason is None and reservation is not None
    assert ack is not None and ack["role"] == SpaceRole.MEMBER.value
    assert env.issuer_members.live[key]["role"] == SpaceRole.MEMBER.value
    assert env.issuer_spaces.tokens["tok-2"]["uses_remaining"] == 0
    assert reservation.prior_role == SpaceRole.SUBSCRIBER.value


async def test_a_failed_step_up_ack_leaves_the_follower_seat():
    """A step up whose ACK could not be delivered is rolled back to the
    follower seat it was — never un-seated."""
    env = _atomic_pair()
    key, _ack, _reason, reservation = await _follower_then_member_token(env)
    await env.issuer._rollback_redeem(reservation)
    assert env.issuer_members.live[key]["role"] == SpaceRole.SUBSCRIBER.value
    assert env.issuer_spaces.tokens["tok-2"]["uses_remaining"] == 1


async def test_a_follower_redeeming_a_follower_link_is_answered_from_its_seat():
    """Only a writer token steps up; a follower link again is the re-ACK."""
    env = _atomic_pair()
    env.issuer_spaces.tokens["tok-1"]["role"] = SpaceRole.SUBSCRIBER.value
    await _redeem(env)
    env.issuer_spaces.tokens["tok-2"] = {
        **env.issuer_spaces.tokens["tok-1"],
        "uses_remaining": 1,
    }
    ack, reason, reservation = await env.issuer._consume_seat_and_build_ack(
        token="tok-2",
        redeemer_instance_id=env.redeemer_party.instance_id,
        redeemer_user_id=U_LOCAL,
        redeemer_identity_pk=_REDEEMER_IDENTITY.public_key,
        redeemer_anchor="alice",
        redeemer_pk=None,
        redeemer_display=None,
        bootstrap=True,
    )
    assert reason is None and reservation is None
    assert ack is not None and ack["role"] == SpaceRole.SUBSCRIBER.value
    assert env.issuer_spaces.tokens["tok-2"]["uses_remaining"] == 1


@pytest.mark.parametrize(
    "token_over",
    # (A token bound to another household is refused by the real
    # repository's atomic UPDATE, covered in tests/repositories.)
    [{"uses_remaining": 0}],
)
async def test_a_follower_replaying_a_dead_member_token_stays_a_follower(token_over):
    """Step-up review M-5: the step up falls through to the atomic consume,
    the only thing between a follower and a writer seat — a spent token or
    one bound to another household is denied, and the follower seat stays."""
    env = _atomic_pair()
    env.issuer_spaces.tokens["tok-1"]["role"] = SpaceRole.SUBSCRIBER.value
    await _redeem(env)
    key = ("space-1", env.redeemer_party.instance_id, U_LOCAL)
    env.issuer_spaces.tokens["tok-2"] = {
        **env.issuer_spaces.tokens["tok-1"],
        "uses_remaining": 1,
        "role": SpaceRole.MEMBER.value,
        **token_over,
    }
    ack, reason, reservation = await env.issuer._consume_seat_and_build_ack(
        token="tok-2",
        redeemer_instance_id=env.redeemer_party.instance_id,
        redeemer_user_id=U_LOCAL,
        redeemer_identity_pk=_REDEEMER_IDENTITY.public_key,
        redeemer_anchor="alice",
        redeemer_pk=None,
        redeemer_display=None,
        bootstrap=True,
    )
    assert ack is None and reason is not None and reservation is None
    assert env.issuer_members.live[key]["role"] == SpaceRole.SUBSCRIBER.value


async def test_a_step_up_ack_keeps_our_seats_own_fields_and_announces_it():
    """Final review M1: the ACK of a follower's step up re-seats our own
    person as a member over the follower seat — keeping its per-space name
    and opt-ins — and publishes SpaceMemberJoined (a new writer seat)."""
    coord = _make_coordinator()
    spaces = coord._spaces
    spaces.members.append(
        SpaceMember(
            space_id="sp-1",
            user_id=U_LOCAL,
            role=SpaceRole.SUBSCRIBER.value,
            joined_at="2026-01-01T00:00:00+00:00",
            space_display_name="Fanny",
            location_share_enabled=True,
        )
    )
    await coord._seat_local_after_ack(
        {
            "space_id": "sp-1",
            "role": SpaceRole.MEMBER.value,
            "space_meta": {
                "name": "Shared",
                "owner_instance_id": "issuer-1",
                "owner_username": "owner",
                "identity_public_key": "aa" * 32,
                "roster": [],
            },
        },
        viewer_user_id=U_LOCAL,
        issuer_instance_id="issuer-1",
    )
    saved = spaces.members[-1]
    assert saved.role == SpaceRole.MEMBER.value
    assert saved.space_display_name == "Fanny"
    assert saved.location_share_enabled is True
    assert saved.joined_at == "2026-01-01T00:00:00+00:00"
    published = [c.args[0] for c in coord._bus.publish.await_args_list]
    assert any(type(e).__name__ == "SpaceMemberJoined" for e in published)


# ─── v_98: mesh seats ─────────────────────────────────────────────────────


def _party_card(party: _Party) -> MemberCard:
    return build_card(
        instance_id=party.instance_id,
        identity_seed=party.seed,
        identity_pk=party.identity_pk,
        keywrap_pk=party.keywrap_pub,
        keywrap_sig=party.keywrap_sig,
        proto_version=FederationCapability.MIN_FOR_MESH_SEAT,
        rev=1,
        mailbox=None,
    )


async def test_a_mesh_seat_holds_the_same_keys_on_both_sides():
    """Both households seat each other from the other's card (v_98): the
    static-static keys mirror whichever side seats first, and each row says
    it is a mesh seat (sent to over the mesh while no link is up)."""
    env = _bootstrap_pair()
    await env.redeemer.seat_directory_member(
        _party_card(env.issuer_party), via_mesh=True
    )
    await env.issuer.seat_directory_member(
        _party_card(env.redeemer_party), via_mesh=True
    )
    km = _FakeKeyManager()
    r_row = env.redeemer_repo.saved[0]
    i_row = env.issuer_repo.saved[0]
    for row in (r_row, i_row):
        assert row.source is InstanceSource.SPACE_SESSION
        assert row.status is PairingStatus.CONFIRMED
        assert row.seat_via_mesh is True
        assert row.relay_via is None and row.remote_inbox_url == ""
        assert row.proto_version == FederationCapability.MIN_FOR_MESH_SEAT
    assert km.decrypt(r_row.key_self_to_remote) == km.decrypt(i_row.key_remote_to_self)
    assert km.decrypt(i_row.key_self_to_remote) == km.decrypt(r_row.key_remote_to_self)


async def test_a_directory_seat_is_no_mesh_seat():
    env = _bootstrap_pair()
    await env.redeemer.seat_directory_member(_party_card(env.issuer_party))
    assert env.redeemer_repo.saved[0].seat_via_mesh is False
