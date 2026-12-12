"""Tests for socialhome.services.space_service."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import io
import itertools
import logging
import os
import random
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nbjson
import pytest
from PIL import Image

from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    ed25519_public_key,
    generate_identity_keypair,
)
from socialhome.db.database import AsyncDatabase
from socialhome.domain.errors import (
    ImageTooLargeError,
    ImageUnreadableError,
    InvalidMediaRefError,
    SpaceNotPublishableError,
    TierChangeRequiredError,
)
from socialhome.domain.events import (
    CommentDeleted,
    PeerProtoVersionRaised,
    SpaceAdminAuthorityRevoked,
    SpaceConfigChanged,
    SpaceDelegationBlocked,
    SpaceJoinRequested,
    SpaceMemberJoined,
    SpaceMemberLeft,
    SpaceModerationQueued,
    SpacePostCreated,
    SpaceRemoteSeatLive,
)
from socialhome.domain.federation import (
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.domain.federation import FederationEventType as _RosterFET
from socialhome.domain.federation_capabilities import (
    FederationCapability,
    space_feature_keys_missing_below,
)
from socialhome.domain.federation_retention import roster_snapshot_key_prefix
from socialhome.domain.media_constraints import (
    SPACE_COVER_MAX_BYTES,
    SPACE_ICON_MAX_BYTES,
)
from socialhome.domain.post import Comment, CommentType, FileMeta, PostType
from socialhome.domain.relay_media_frame import SPACE_CONFIG_ITEM_MAX_BYTES as _CFG_MAX
from socialhome.domain.space import (
    AlreadyMemberError,
    ContentAction,
    ContentQueuedForReview,
    HostTooOldError,
    HostUnreachableError,
    HouseholdUpgradeRequiredError,
    InviteOnlyError,
    JoinMode,
    OwnerStillActiveError,
    OwnerTransferFollowerError,
    OwnerTransferNotLocalError,
    OwnerTransferSelfError,
    PeersTooOldError,
    PrivateGfsOffError,
    ReviewRequiredError,
    Space,
    SpaceFeatureAccess,
    SpaceFeatures,
    SpaceMember,
    SpacePermissionError,
    SpaceRole,
    SpaceType,
    SubscriberReadOnlyError,
    mirrorable_remote_role,
)
from socialhome.domain.space_app_table import SpaceAppNotAllowedError
from socialhome.domain.space_key import SpaceKey
from socialhome.domain.space_roster_digest import (
    ROSTER_DIGEST_SUITE_SHA256,
    roster_digest,
    roster_digest_wire,
)
from socialhome.domain.writer_cert import WriterCert, WriterEntitlement
from socialhome.federation.gfs_relay_transport import RELAY_MAX_ENVELOPE_BYTES
from socialhome.federation.owner_bound_id import (
    SPACE_COMMENT_KIND,
    SPACE_POST_KIND,
    OwnerBinding,
    check_owner_bound_id,
)
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.key_manager import KeyManager
from socialhome.media import image_processor as ip_mod
from socialhome.repositories.cp_repo import SqliteCpRepo
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services import space_service as ss_mod
from socialhome.services.child_protection_service import ChildProtectionService
from socialhome.services.gfs_connection_service import GfsConnectionError
from socialhome.services.space_crypto_service import SpaceContentEncryption
from socialhome.services.space_moderation_service import SpaceModerationService
from socialhome.services.space_post_moderation import PostModerationHandler
from socialhome.services.space_service import (
    ROSTER_SNAPSHOT_PART_BYTES,
    SPACE_CATEGORIES,
    SpaceService,
    UnfittableImages,
    apply_space_cover_from_metadata,
    apply_space_icon_from_metadata,
    apply_space_images_from_config_change,
    build_space_snapshot_for_federation,
    config_item_bytes,
    keep_local_space_state,
    normalize_category,
    sender_caps_space_images,
    space_metadata_fields,
    stub_space_from_metadata,
)
from socialhome.services.space_service import config_within_limit as _within
from socialhome.services.space_writer_cert_service import (
    SpaceWriterCertService,
)
from socialhome.services.user_service import UserService


@pytest.fixture
async def stack(tmp_dir):
    """Full service stack for space service tests."""
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        """INSERT INTO instance_identity(instance_id, identity_private_key,
           identity_public_key, routing_secret) VALUES(?,?,?,?)""",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    from socialhome.infrastructure.key_manager import KeyManager

    km = KeyManager(b"\x09" * 32)
    bus = EventBus()
    user_repo = SqliteUserRepo(db)
    space_repo = SqliteSpaceRepo(db, key_manager=km)
    space_post_repo = SqliteSpacePostRepo(db)
    user_svc = UserService(user_repo, bus, own_instance_public_key=kp.public_key)
    space_svc = SpaceService(
        space_repo, space_post_repo, user_repo, bus, own_instance_id=iid
    )
    moderation = SpaceModerationService(
        space_repo, user_repo=user_repo, bus=bus, own_instance_id=iid
    )
    space_svc.attach_moderation(moderation)
    moderation.register("posts", ContentAction.CREATE, PostModerationHandler(space_svc))

    class Stack:
        pass

    s = Stack()
    s.mod = moderation
    s.db = db
    s.bus = bus
    s.user_svc = user_svc
    s.space_svc = space_svc
    s.space_repo = space_repo
    s.space_post_repo = space_post_repo
    s.iid = iid
    s.km = km

    async def provision_user(username, **kw):
        return await user_svc.provision(username=username, display_name=username, **kw)

    s.provision_user = provision_user
    yield s
    await db.shutdown()


async def _uid(stack, username: str) -> str:
    user = await stack.space_svc._users.get(username)
    assert user is not None
    return user.user_id


async def _queue_post(stack, space_id: str, **kw):
    """A post that must go to the review queue; returns the queue item."""
    with pytest.raises(ContentQueuedForReview) as exc:
        await stack.space_svc.create_post(space_id, **kw)
    return exc.value.item


async def _list_pending(stack, space_id: str, *, actor_username: str):
    return await stack.mod.list_items(
        space_id, actor_user_id=await _uid(stack, actor_username)
    )


async def _approve(stack, space_id: str, item_id: str, *, actor_username: str):
    result = await stack.mod.approve(
        space_id, item_id, actor_user_id=await _uid(stack, actor_username)
    )
    got = await stack.space_post_repo.get(result.post_id)
    assert got is not None
    return got[1]


async def _reject(
    stack, space_id: str, item_id: str, *, actor_username: str, reason=None
):
    await stack.mod.reject(
        space_id,
        item_id,
        actor_user_id=await _uid(stack, actor_username),
        reason=reason,
    )


async def test_create_and_dissolve(stack):
    """Creating a space adds the owner as a member; dissolving removes the space."""
    _a = await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="Family")
    assert space.name == "Family"
    members = await stack.space_repo.list_members(space.id)
    assert any(m.role == "owner" for m in members)
    await stack.space_svc.dissolve_space(space.id, actor_username="anna")
    # The space and its seats are gone: even its owner has nothing to read.
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.list_feed(space.id, viewer_user_id=_a.user_id)


async def test_create_space_starts_with_feed_chat_calendar(stack):
    """Owner decision 3: a new space has feed + chat + calendar; the rest is
    opt-in (the SPA's "What is it for?" card or Settings adds them)."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Book club")
    stored = await stack.space_repo.get(space.id)
    for f in (space.features, stored.features):
        assert (f.chat, f.calendar) == (True, True)
        assert not any(
            (f.todo, f.pages, f.gallery, f.stickies, f.bazaar, f.location, f.timetable)
        )


async def test_create_space_keeps_explicit_features(stack):
    """A caller that names the features gets exactly those."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna", name="All on", features=SpaceFeatures()
    )
    assert space.features == SpaceFeatures()


async def test_member_management(stack):
    """add_member and remove_member adjust the member count correctly."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    members = await stack.space_repo.list_members(space.id)
    assert len(members) == 2
    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=b.user_id
    )
    members = await stack.space_repo.list_members(space.id)
    assert len(members) == 1


async def test_ban_and_unban(stack):
    """ban removes the member; unban clears the ban record."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.ban(space.id, actor_username="anna", user_id=b.user_id)
    assert await stack.space_repo.is_banned(space.id, b.user_id)
    assert await stack.space_repo.get_member(space.id, b.user_id) is None
    await stack.space_svc.unban(space.id, actor_username="anna", user_id=b.user_id)
    assert not await stack.space_repo.is_banned(space.id, b.user_id)


async def test_invite_local_user_creates_pending_then_accept_seats(stack):
    """``invite_local_user`` creates a row in ``space_invitations``
    with status='pending'; the invitee is NOT yet a member. After
    ``accept_local_invite`` they're seated and the row flips to
    ``accepted``. Mirrors the §D1b cross-household flow Pascal
    asked for parity with."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    invitation_id = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    pending = await stack.space_repo.list_pending_local_invites_for(b.user_id)
    assert any(r["id"] == invitation_id for r in pending)
    assert await stack.space_repo.get_member(space.id, b.user_id) is None
    member = await stack.space_svc.accept_local_invite(
        invitation_id,
        user_id=b.user_id,
    )
    assert member.user_id == b.user_id
    assert await stack.space_repo.get_member(space.id, b.user_id) is not None
    # Pending list is empty post-accept.
    assert await stack.space_repo.list_pending_local_invites_for(b.user_id) == []


async def test_invite_local_user_idempotent(stack):
    """Re-inviting the same user on the same space returns the
    existing pending row instead of stacking duplicates."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    first = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    second = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    assert first == second
    pending = await stack.space_repo.list_pending_local_invites_for(b.user_id)
    assert len(pending) == 1


async def test_invite_local_user_refuses_existing_member(stack):
    """Inviting a user who's already a member is a 409-shape error
    (SpacePermissionError) so the route can map it cleanly."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    with pytest.raises(SpacePermissionError, match="already a member"):
        await stack.space_svc.invite_local_user(
            space.id,
            actor_username="anna",
            user_id=b.user_id,
        )


async def test_invite_local_user_refuses_banned_user(stack):
    """A banned user can't be invited; the invitee isn't given a
    prompt for a space they couldn't satisfy."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_repo.ban_member(
        space.id,
        b.user_id,
        banned_by="anna",
    )
    with pytest.raises(SpacePermissionError) as exc:
        await stack.space_svc.invite_local_user(
            space.id,
            actor_username="anna",
            user_id=b.user_id,
        )
    assert exc.value.banned is True


async def test_invite_local_user_requires_admin(stack):
    """Non-admin members can't invite — same gate as the existing
    add_member path."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    c = await stack.provision_user("carl")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.invite_local_user(
            space.id,
            actor_username="bob",
            user_id=c.user_id,
        )


async def test_accept_local_invite_rejects_wrong_user(stack):
    """An invite addressed to bob cannot be accepted by carl."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    c = await stack.provision_user("carl")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    invitation_id = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    with pytest.raises(SpacePermissionError, match="different user"):
        await stack.space_svc.accept_local_invite(
            invitation_id,
            user_id=c.user_id,
        )


async def test_accept_local_invite_unknown_id_raises(stack):
    """A bogus invitation id surfaces as KeyError so the route maps
    to 404."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    with pytest.raises(KeyError):
        await stack.space_svc.accept_local_invite(
            "no-such-id",
            user_id=b.user_id,
        )


async def test_decline_local_invite_marks_declined(stack):
    """Declining a pending invite flips status without seating the
    user; a second decline is a no-op."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    invitation_id = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    await stack.space_svc.decline_local_invite(
        invitation_id,
        user_id=b.user_id,
    )
    assert await stack.space_repo.get_member(space.id, b.user_id) is None
    row = await stack.space_repo.get_invitation(invitation_id)
    assert row["status"] == "declined"
    # Idempotent — second decline doesn't toggle back to pending or
    # error out.
    await stack.space_svc.decline_local_invite(
        invitation_id,
        user_id=b.user_id,
    )
    row = await stack.space_repo.get_invitation(invitation_id)
    assert row["status"] == "declined"


async def test_accept_local_invite_refuses_already_accepted(stack):
    """Re-accepting a row that's already been accepted is a
    permission error — not a second seat."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    invitation_id = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=b.user_id,
    )
    await stack.space_svc.accept_local_invite(invitation_id, user_id=b.user_id)
    with pytest.raises(SpacePermissionError, match="already 'accepted'"):
        await stack.space_svc.accept_local_invite(
            invitation_id,
            user_id=b.user_id,
        )


async def test_local_invite_methods_refuse_remote_row(stack):
    """``accept_local_invite`` and ``decline_local_invite`` must
    refuse rows that belong to the cross-household flow — those go
    through ``/api/remote_invites/{token}/{decision}`` instead."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    invitation_id = await stack.space_repo.save_remote_invitation(
        space_id=space.id,
        invited_by="anna",
        remote_instance_id="peer-iid",
        remote_user_id=b.user_id,
        invite_token="tok-x",
    )
    with pytest.raises(SpacePermissionError, match="cross-household"):
        await stack.space_svc.accept_local_invite(
            invitation_id,
            user_id=b.user_id,
        )
    with pytest.raises(SpacePermissionError, match="cross-household"):
        await stack.space_svc.decline_local_invite(
            invitation_id,
            user_id=b.user_id,
        )


async def test_invite_flow(stack):
    """Invite token can be created and accepted; expired token is rejected."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    tok = await stack.space_svc.create_invite_token(
        space.id, actor_username="anna", uses=1
    )
    m = await stack.space_svc.accept_invite_token(tok, user_id=b.user_id)
    assert m.role == "member"
    with pytest.raises(KeyError):
        await stack.space_svc.accept_invite_token(tok, user_id="uid-x")


async def test_set_role(stack):
    """set_role updates a member's role in the space."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=b.user_id, role="admin"
    )
    m = await stack.space_repo.get_member(space.id, b.user_id)
    assert m.role == "admin"


async def test_non_owner_cannot_dissolve(stack):
    """Non-owner dissolving a space raises SpacePermissionError."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.dissolve_space(space.id, actor_username="bob")


async def test_space_location_post_round_trip(stack):
    """Space-scoped location post: lat/lon truncated to 4dp at the
    service boundary, label preserved, post persisted."""
    from socialhome.domain.post import LocationData

    a = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.LOCATION,
        location=LocationData(lat=52.5200123456, lon=4.0600987, label="Marina"),
    )
    assert p is not None
    assert p.location is not None
    assert p.location.lat == 52.5200
    assert p.location.lon == 4.0601
    assert p.location.label == "Marina"


async def test_delete_space_post_removes_media_files(stack, tmp_dir):
    """Deleting a space image post unlinks its media file(s) from disk."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    (media_dir / "sp.webp").write_bytes(b"x")
    p = await svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.IMAGE,
        image_urls=["api/media/sp.webp"],
    )
    assert (media_dir / "sp.webp").exists()
    await svc.delete_post(p.id, actor_user_id=a.user_id)
    assert not (media_dir / "sp.webp").exists()


async def test_deleting_a_post_keeps_files_another_post_still_uses(stack, tmp_dir):
    """A post can name a file that belongs to a different post (in this
    space or another). Deleting it — even as a moderator — only removes
    files nothing else references."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    other = await svc.create_space(owner_username="anna", name="Other")
    (media_dir / "victim.webp").write_bytes(b"x")
    (media_dir / "own.webp").write_bytes(b"x")
    victim = await svc.create_post(
        other.id,
        author_user_id=a.user_id,
        type=PostType.IMAGE,
        image_urls=["api/media/victim.webp"],
    )
    borrowing = await svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.IMAGE,
        image_urls=["api/media/victim.webp", "api/media/own.webp"],
    )
    await svc.delete_post(borrowing.id, actor_user_id=a.user_id)
    assert (media_dir / "victim.webp").exists()
    assert not (media_dir / "own.webp").exists()
    # Once the last post using it is gone, the file goes too.
    await svc.delete_post(victim.id, actor_user_id=a.user_id)
    assert not (media_dir / "victim.webp").exists()


async def test_deleting_a_post_without_a_reference_check_keeps_files(stack, tmp_dir):
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    (media_dir / "sp.webp").write_bytes(b"x")
    p = await svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.IMAGE,
        image_urls=["api/media/sp.webp"],
    )
    await svc.delete_post(p.id, actor_user_id=a.user_id)
    assert (media_dir / "sp.webp").exists()


async def test_space_location_post_requires_coords(stack):
    """LOCATION without a LocationData payload is a 422 / ValueError."""
    a = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    with pytest.raises(ValueError, match="lat/lon"):
        await stack.space_svc.create_post(
            space.id,
            author_user_id=a.user_id,
            type=PostType.LOCATION,
        )


async def test_space_location_post_label_capped(stack):
    """Label longer than LOCATION_LABEL_MAX (80) raises ValueError."""
    from socialhome.domain.post import LocationData

    a = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    with pytest.raises(ValueError, match="label exceeds"):
        await stack.space_svc.create_post(
            space.id,
            author_user_id=a.user_id,
            type=PostType.LOCATION,
            location=LocationData(lat=10.0, lon=20.0, label="x" * 81),
        )


async def test_space_post_with_moderation(stack):
    """Moderated space queues regular member posts; admin posts go through directly."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    await _queue_post(
        stack,
        space.id,
        author_user_id=b.user_id,
        type=PostType.TEXT,
        content="pending",
    )
    direct = await stack.space_svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.TEXT,
        content="admin ok",
    )
    assert direct is not None


async def test_approve_moderation_item_persists_post(stack):
    """Approving a queued post persists it and marks the queue item APPROVED."""
    from socialhome.domain.space import ModerationStatus

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    # Bob's post goes to the queue.
    await _queue_post(
        stack,
        space.id,
        author_user_id=b.user_id,
        type=PostType.TEXT,
        content="hello",
    )
    pending = await _list_pending(
        stack,
        space.id,
        actor_username="anna",
    )
    assert len(pending) == 1
    approved_post = await _approve(
        stack,
        space.id,
        pending[0].id,
        actor_username="anna",
    )
    assert approved_post.content == "hello"
    assert approved_post.author == b.user_id
    # Item is now APPROVED; no longer listed as pending.
    assert (
        await _list_pending(
            stack,
            space.id,
            actor_username="anna",
        )
        == []
    )
    # The queued row should be loadable with its new status.
    item = await stack.space_svc._spaces.get_moderation_item(pending[0].id)
    assert item is not None and item.status is ModerationStatus.APPROVED
    assert item.reviewed_by == a.user_id


async def test_reject_moderation_item_records_reason(stack):
    from socialhome.domain.space import ModerationStatus

    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    await _queue_post(
        stack,
        space.id,
        author_user_id=b.user_id,
        type=PostType.TEXT,
        content="spam",
    )
    pending = await _list_pending(
        stack,
        space.id,
        actor_username="anna",
    )
    await _reject(
        stack,
        space.id,
        pending[0].id,
        actor_username="anna",
        reason="off-topic",
    )
    item = await stack.space_svc._spaces.get_moderation_item(pending[0].id)
    assert item is not None
    assert item.status is ModerationStatus.REJECTED
    assert item.rejection_reason == "off-topic"


async def test_moderation_requires_admin(stack):
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    await _queue_post(
        stack,
        space.id,
        author_user_id=b.user_id,
        type=PostType.TEXT,
        content="x",
    )
    pending = await _list_pending(
        stack,
        space.id,
        actor_username="anna",
    )
    with pytest.raises(SpacePermissionError):
        await _approve(
            stack,
            space.id,
            pending[0].id,
            actor_username="bob",
        )
    with pytest.raises(SpacePermissionError):
        await _list_pending(
            stack,
            space.id,
            actor_username="bob",
        )


async def test_double_decide_raises_already_decided(stack):
    from socialhome.domain.space import ModerationAlreadyDecidedError

    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    await _queue_post(
        stack,
        space.id,
        author_user_id=b.user_id,
        type=PostType.TEXT,
        content="x",
    )
    pending = await _list_pending(
        stack,
        space.id,
        actor_username="anna",
    )
    await _approve(
        stack,
        space.id,
        pending[0].id,
        actor_username="anna",
    )
    with pytest.raises(ModerationAlreadyDecidedError):
        await _approve(
            stack,
            space.id,
            pending[0].id,
            actor_username="anna",
        )
    with pytest.raises(ModerationAlreadyDecidedError):
        await _reject(
            stack,
            space.id,
            pending[0].id,
            actor_username="anna",
        )


async def test_space_post_admin_only(stack):
    """ADMIN_ONLY space rejects regular member posts with SpacePermissionError."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.ADMIN_ONLY),
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_post(
            space.id,
            author_user_id=b.user_id,
            type=PostType.TEXT,
            content="denied",
        )


async def _seat_remote_space_with_posts_access(stack, *, actor, posts_access):
    """Create a stub for a space hosted ELSEWHERE with the given ``posts_access``,
    seat ``actor`` locally as a non-admin MEMBER. Returns the space id."""
    from socialhome.domain.space import (
        JoinMode,
        Space,
        SpaceFeatures,
        SpaceMember,
        SpaceRole,
        SpaceType,
    )

    actor_user = await stack.provision_user(actor)
    space = Space(
        id="sp-remote-posts",
        name="RemotePosts",
        owner_instance_id="inst-remote-owner",  # hosted elsewhere, != stack.iid
        owner_username="remoteowner",
        identity_public_key="aa" * 32,
        config_sequence=2,
        features=SpaceFeatures(posts_access=posts_access),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )
    await stack.space_repo.save(space)
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id,
            user_id=actor_user.user_id,
            role=SpaceRole.MEMBER,
            joined_at="2025-01-01T00:00:00",
        )
    )
    return space.id, actor_user.user_id


class _RecordingModerationFederation:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, list[str]]] = []

    async def submission_targets(self, space) -> list[str]:
        return [space.owner_instance_id]

    async def send_submitted(self, space, item, targets) -> None:
        self.submitted.append((item.id, list(targets)))

    async def send_decided(self, space, item, **kwargs) -> None:
        return None

    def forget_household(self, space_id, instance_id) -> None:
        return None

    async def check_reaches_host(self, space, item) -> None:
        return None

    async def display_name(self, space_id, user_id):
        return None

    async def is_remote_writer(self, space_id, user_id):
        return False

    async def send_release_request(self, space, item, *, decided_by):
        return None

    async def reviewer_households(self, space):
        return [space.owner_instance_id]

    async def remote_role(self, space_id, user_id):
        return None


async def test_remote_stub_moderated_post_queues_for_the_reviewers(stack):
    """v_43: on a member household's stub a plain member's post under
    MODERATED is held for review like every other feature's item — stored
    here (the author's pending strip) and sent to the reviewer households;
    nothing reaches the feed."""
    sid, uid = await _seat_remote_space_with_posts_access(
        stack, actor="bob", posts_access=SpaceFeatureAccess.MODERATED
    )
    fed = _RecordingModerationFederation()
    stack.mod.attach_federation(fed)
    queued: list[SpaceModerationQueued] = []
    stack.space_svc._bus.subscribe(SpaceModerationQueued, queued.append)

    with pytest.raises(ContentQueuedForReview) as exc:
        await stack.space_svc.create_post(
            sid,
            author_user_id=uid,
            type=PostType.TEXT,
            content="hello from remote member",
        )
    item = exc.value.item
    assert fed.submitted == [(item.id, ["inst-remote-owner"])]
    assert [q.item.id for q in queued] == [item.id]
    assert await stack.space_svc.get_space_post(sid, item.payload["target_id"]) is None


async def test_remote_stub_admin_only_post_is_refused_locally(stack):
    """A member household's stub enforces the host's ADMIN_ONLY posts level
    from its own federated features — the member's post never leaves."""
    from socialhome.domain.space import AccessAdminOnlyError

    sid, uid = await _seat_remote_space_with_posts_access(
        stack, actor="bob", posts_access=SpaceFeatureAccess.ADMIN_ONLY
    )

    with pytest.raises(AccessAdminOnlyError):
        await stack.space_svc.create_post(
            sid,
            author_user_id=uid,
            type=PostType.TEXT,
            content="remote member post",
        )
    assert await stack.space_post_repo.list_feed(sid) == []


async def test_transfer_ownership(stack):
    """Transferring ownership makes the new owner's role 'owner' and demotes the old one."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="Family")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    await stack.space_svc.transfer_ownership(
        space.id,
        actor_username="anna",
        to_user_id=bob.user_id,
    )
    anna_member = await stack.space_repo.get_member(space.id, anna.user_id)
    bob_member = await stack.space_repo.get_member(space.id, bob.user_id)
    assert bob_member.role == "owner"
    assert anna_member.role == "admin"


async def test_transfer_ownership_moves_owner_username_and_announces(stack):
    """The space row names the new owner and one OWNERSHIP_TRANSFERRED
    config change goes out — what member households learn it from."""
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="Family")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    seen: list[SpaceConfigChanged] = []

    async def _grab(ev: SpaceConfigChanged) -> None:
        seen.append(ev)

    stack.bus.subscribe(SpaceConfigChanged, _grab)
    await stack.space_svc.transfer_ownership(
        space.id, actor_username="anna", to_user_id=bob.user_id
    )
    assert (await stack.space_repo.get(space.id)).owner_username == "bob"
    transferred = [e for e in seen if e.event_type == "ownership_transferred"]
    assert len(transferred) == 1
    assert transferred[0].payload == {"new_owner_user_id": bob.user_id}


async def test_transfer_ownership_refuses_self(stack):
    anna = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Family")
    with pytest.raises(OwnerTransferSelfError):
        await stack.space_svc.transfer_ownership(
            space.id, actor_username="anna", to_user_id=anna.user_id
        )
    assert (await stack.space_repo.get_member(space.id, anna.user_id)).role == "owner"


async def test_transfer_ownership_refuses_follower(stack):
    """A follower holds a ``subscriber`` seat — never handed ownership."""
    anna = await stack.provision_user("anna")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    with pytest.raises(OwnerTransferFollowerError):
        await stack.space_svc.transfer_ownership(
            space.id, actor_username="anna", to_user_id=fan.user_id
        )
    assert (await stack.space_repo.get_member(space.id, anna.user_id)).role == "owner"
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == (
        "subscriber"
    )


async def test_transfer_ownership_refuses_member_of_another_household(stack):
    """A remote seat can't own the space: the authority key stays with the
    hosting household, so the refusal names the rule (not a bare 404)."""
    anna = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    remote = SqliteSpaceRemoteMemberRepo(stack.db)
    stack.space_svc._remote_members = remote
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="Remote Rita",
    )
    with pytest.raises(OwnerTransferNotLocalError):
        await stack.space_svc.transfer_ownership(
            space.id, actor_username="anna", to_user_id="ru1"
        )
    assert (await stack.space_repo.get_member(space.id, anna.user_id)).role == "owner"


async def test_transfer_ownership_refused_on_a_stub(stack):
    """Fail closed: a space hosted on another household never moves
    ownership here, even with a (malformed) local owner seat."""
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='other-household' WHERE id=?",
        (space.id,),
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.transfer_ownership(
            space.id, actor_username="anna", to_user_id=bob.user_id
        )
    assert (await stack.space_repo.get_member(space.id, bob.user_id)).role == "member"


async def _orphan_setup(stack):
    """anna (owner) and bob (member) in a space; carol is a household admin."""
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    await stack.provision_user("carol", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="Family")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    return space, bob


async def test_reassign_refused_while_the_owner_is_active(stack):
    space, bob = await _orphan_setup(stack)
    with pytest.raises(OwnerStillActiveError):
        await stack.space_svc.reassign_orphaned_ownership(
            space.id, actor_username="carol", to_user_id=bob.user_id
        )


async def test_reassign_after_the_owner_left(stack):
    """The owner's account was deactivated: a household admin hands the
    space to a local member; the departed owner keeps a plain seat."""
    space, bob = await _orphan_setup(stack)
    anna = await stack.space_svc._users.get("anna")
    await stack.user_svc.deprovision("anna")
    owner_active, rows = await stack.space_svc.ownership_candidates(
        space.id, actor_username="carol"
    )
    assert owner_active is False
    assert [u.user_id for _, u in rows] == [bob.user_id]
    await stack.space_svc.reassign_orphaned_ownership(
        space.id, actor_username="carol", to_user_id=bob.user_id
    )
    assert (await stack.space_repo.get_member(space.id, bob.user_id)).role == "owner"
    assert (await stack.space_repo.get_member(space.id, anna.user_id)).role == "member"
    assert (await stack.space_repo.get(space.id)).owner_username == "bob"


async def test_reassign_needs_a_household_admin(stack):
    space, bob = await _orphan_setup(stack)
    await stack.user_svc.deprovision("anna")
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.reassign_orphaned_ownership(
            space.id, actor_username="bob", to_user_id=bob.user_id
        )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.ownership_candidates(space.id, actor_username="bob")


async def test_reassign_keeps_the_transfer_rules(stack):
    """A follower or a member from another household can't be made owner
    this way either."""
    await stack.provision_user("anna")
    fan = await stack.provision_user("fan")
    await stack.provision_user("carol", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    remote = SqliteSpaceRemoteMemberRepo(stack.db)
    stack.space_svc._remote_members = remote
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="Rita",
    )
    await stack.user_svc.deprovision("anna")
    with pytest.raises(OwnerTransferFollowerError):
        await stack.space_svc.reassign_orphaned_ownership(
            space.id, actor_username="carol", to_user_id=fan.user_id
        )
    with pytest.raises(OwnerTransferNotLocalError):
        await stack.space_svc.reassign_orphaned_ownership(
            space.id, actor_username="carol", to_user_id="ru1"
        )


async def test_reassign_refused_on_a_stub(stack):
    space, bob = await _orphan_setup(stack)
    await stack.user_svc.deprovision("anna")
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='other-household' WHERE id=?",
        (space.id,),
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.reassign_orphaned_ownership(
            space.id, actor_username="carol", to_user_id=bob.user_id
        )


async def test_transfer_to_a_deactivated_member_is_refused(stack):
    space, bob = await _orphan_setup(stack)
    await stack.user_svc.deprovision("bob")
    with pytest.raises(OwnerTransferNotLocalError):
        await stack.space_svc.transfer_ownership(
            space.id, actor_username="anna", to_user_id=bob.user_id
        )


async def test_transfer_ownership_non_owner_refused(stack):
    """An admin who isn't the owner can't hand the space on."""
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    cleo = await stack.provision_user("cleo")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    for u in (bob, cleo):
        await stack.space_svc.add_member(
            space.id, actor_username="anna", user_id=u.user_id
        )
    await stack.space_repo.set_role(space.id, bob.user_id, SpaceRole.ADMIN)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.transfer_ownership(
            space.id, actor_username="bob", to_user_id=cleo.user_id
        )
    assert (await stack.space_repo.get(space.id)).owner_username == "anna"


async def test_join_request_approve(stack):
    """Open space: request to join, then admin approves, user becomes a member."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Open",
        join_mode=JoinMode.REQUEST,
        space_type=SpaceType.PUBLIC,
    )
    req_id = await stack.space_svc.request_join(space.id, user_id=bob.user_id)
    member = await stack.space_svc.approve_join_request(req_id, actor_username="anna")
    assert member.user_id == bob.user_id
    assert member.role == "member"


async def test_join_request_deny(stack):
    """Denied join request does not add the user to the space."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Open",
        join_mode=JoinMode.REQUEST,
        space_type=SpaceType.PUBLIC,
    )
    req_id = await stack.space_svc.request_join(space.id, user_id=bob.user_id)
    await stack.space_svc.deny_join_request(req_id, actor_username="anna")
    members = await stack.space_repo.list_members(space.id)
    assert bob.user_id not in {m.user_id for m in members}


async def _request_space(stack):
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Req",
        join_mode=JoinMode.REQUEST,
        space_type=SpaceType.PUBLIC,
    )
    return space, bob


async def test_inline_approve_of_a_plain_request_seats_the_member(stack):
    space, bob = await _request_space(stack)
    rid = await stack.space_svc.request_join(space.id, user_id=bob.user_id)
    member = await stack.space_svc.approve_join_request(
        rid, actor_username="anna", via="inline"
    )
    assert member.user_id == bob.user_id


async def test_inline_approve_of_a_flagged_request_changes_nothing(stack):
    space, bob = await _request_space(stack)
    rid = await stack.space_repo.save_join_request(
        space.id, bob.user_id, area_verdict="edge"
    )
    with pytest.raises(ReviewRequiredError) as exc:
        await stack.space_svc.approve_join_request(
            rid, actor_username="anna", via="inline"
        )
    assert exc.value.status == 409
    assert exc.value.code == "REVIEW_REQUIRED"
    assert exc.value.params == {"flags": "edge"}
    assert (await stack.space_repo.get_join_request(rid))["status"] == "pending"
    # The review page decides it.
    member = await stack.space_svc.approve_join_request(
        rid, actor_username="anna", via="review"
    )
    assert member.user_id == bob.user_id


async def test_inline_approve_rechecks_the_pairing_now(stack):
    """A remote applicant's household counts as paired only while the pair
    is confirmed — and as unpaired without a federation repo (fail closed)."""
    space, _bob = await _request_space(stack)
    rid = await stack.space_repo.save_join_request(
        space.id, "remote-kim", remote_applicant_instance_id="kim-house"
    )
    row = await stack.space_repo.get_join_request(rid)
    svc = stack.space_svc
    svc._federation_repo = None
    assert await svc._join_request_flags(space, row) == ("unpaired",)
    peers: dict = {}
    svc._federation_repo = SimpleNamespace(
        get_instance=AsyncMock(side_effect=peers.get)
    )
    assert await svc._join_request_flags(space, row) == ("unpaired",)
    peers["kim-house"] = SimpleNamespace(status=PairingStatus.PENDING_RECEIVED)
    assert await svc._join_request_flags(space, row) == ("unpaired",)
    peers["kim-house"] = SimpleNamespace(status=PairingStatus.CONFIRMED)
    assert await svc._join_request_flags(space, row) == ()


async def test_an_unknown_approval_source_is_refused(stack):
    space, bob = await _request_space(stack)
    rid = await stack.space_svc.request_join(space.id, user_id=bob.user_id)
    with pytest.raises(ValueError):
        await stack.space_svc.approve_join_request(
            rid, actor_username="anna", via="sideways"
        )
    assert (await stack.space_repo.get_join_request(rid))["status"] == "pending"


async def test_invite_only_rejects_join_request(stack):
    """Invite-only space rejects join requests with SpacePermissionError."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Private",
        join_mode=JoinMode.INVITE_ONLY,
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.request_join(space.id, user_id=bob.user_id)


async def test_update_config_branches(stack):
    """update_config handles name, description+emoji, features, join_mode, retention."""
    _anna = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Original")

    updated = await stack.space_svc.update_config(
        space.id, actor_username="anna", name="Renamed"
    )
    assert updated.name == "Renamed"

    updated2 = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        description="A great space",
        emoji="🏠",
    )
    assert updated2.description == "A great space"

    new_features = SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED)
    updated3 = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=new_features,
    )
    assert updated3.features.posts_access == SpaceFeatureAccess.MODERATED

    updated4 = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        join_mode=JoinMode.OPEN,
    )
    assert updated4.join_mode == JoinMode.OPEN

    updated5 = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        retention_days=30,
    )
    assert updated5.retention_days == 30

    updated6 = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        retention_days=0,
    )
    assert updated6.retention_days is None


async def test_update_config_persists_delegated_admin_authority(stack):
    """update_config with features enabling delegated_admin_authority persists
    and reloads True (Phase 1a flag plumbing — no key-share behaviour yet)."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Deleg")
    # Default is OFF on a fresh space.
    assert space.features.delegated_admin_authority is False

    updated = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    assert updated.features.delegated_admin_authority is True

    reloaded = await stack.space_repo.get(space.id)
    assert reloaded is not None
    assert reloaded.features.delegated_admin_authority is True


async def test_delegated_admin_authority_flip_is_owner_only(stack):
    """Toggling delegated_admin_authority is OWNER-only — a non-owner local
    admin cannot enact the owner's delegation policy (which distributes the
    space signing seed). Other config edits by that admin still work."""
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="Deleg")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=bob.user_id, role=SpaceRole.ADMIN
    )

    # Admin bob may edit normal config…
    await stack.space_svc.update_config(
        space.id, actor_username="bob", description="bob edited"
    )
    # …but must NOT be able to flip delegated_admin_authority on.
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.update_config(
            space.id,
            actor_username="bob",
            features=SpaceFeatures(delegated_admin_authority=True),
        )
    reloaded = await stack.space_repo.get(space.id)
    assert reloaded is not None
    assert reloaded.features.delegated_admin_authority is False


async def _seat_remote_delegated_space(stack, *, actor, seed=None):
    """Create a stub for a space hosted ELSEWHERE with delegated_admin_authority
    ON, seat ``actor`` locally as ADMIN, and (optionally) store a space seed.
    Returns the space id."""
    from socialhome.domain.space import (
        JoinMode,
        Space,
        SpaceFeatures,
        SpaceMember,
        SpaceRole,
        SpaceType,
    )

    actor_user = await stack.provision_user(actor)
    space = Space(
        id="sp-remote-deleg",
        name="Remote",
        owner_instance_id="inst-remote-owner",  # hosted elsewhere
        owner_username="remoteowner",
        identity_public_key="aa" * 32,
        config_sequence=3,
        features=SpaceFeatures(delegated_admin_authority=True),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )
    await stack.space_repo.save(space)
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id,
            user_id=actor_user.user_id,
            role=SpaceRole.ADMIN,
            joined_at="2025-01-01T00:00:00",
        )
    )
    if seed is not None:
        await stack.space_repo.set_space_seed(space.id, seed)
    return space.id


async def test_delegated_admin_with_seed_executes_locally(stack):
    """v_24: a seed-holding delegated admin editing a REMOTE-owned space with
    delegation ON executes the edit LOCALLY (no forward) and broadcasts an
    authority-signed SPACE_CONFIG_CHANGED that verifies against the space key."""
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.crypto import generate_space_keypair
    from socialhome.domain.federation import FederationEventType
    from socialhome.services.space_crypto_service import (
        strip_authority_sig_fields,
        verify_authority_event,
    )

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    # Replace the stub's pubkey with the seed's real public half so the
    # broadcast signature verifies.
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())

    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.broadcast_to_space_members = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=True)
    fed.send_with_mesh_fallback = AsyncMock()
    stack.space_svc._federation = fed
    # Wire the outbound so the bus event turns into a federation broadcast.
    from socialhome.services.space_config_outbound import SpaceConfigOutbound

    SpaceConfigOutbound(
        bus=stack.space_svc._bus,
        federation_service=fed,
        space_repo=stack.space_repo,
    ).wire()

    await stack.space_svc.update_config(sid, actor_username="anna", name="LocalEdit")

    # NOT forwarded as a remote-admin action.
    forwarded = [
        c
        for c in fed.broadcast_to_space_members.await_args_list
        if c.args[1] is FederationEventType.SPACE_REMOTE_ADMIN_ACTION
    ]
    assert forwarded == []
    # Applied locally + sequence bumped.
    reloaded = await stack.space_repo.get(sid)
    assert reloaded.name == "LocalEdit"
    assert reloaded.config_sequence == 4
    # An authority-signed SPACE_CONFIG_CHANGED went out and verifies.
    cfg = [
        c
        for c in fed.broadcast_to_space_members.await_args_list
        if c.args[1] is FederationEventType.SPACE_CONFIG_CHANGED
    ]
    assert len(cfg) == 1
    meta = cfg[0].args[2]["space_meta"]
    assert verify_authority_event(
        event_type="space_config_changed",
        space_id=sid,
        payload=strip_authority_sig_fields(meta),
        authority_sig=meta["authority_sig"],
        authority_sig_suite=meta["authority_sig_suite"],
        space_public_key=kp.public_key,
    )


async def test_delegated_admin_without_seed_forwards(stack):
    """Delegation ON but NO seed held → keep today's forward-to-host behaviour
    (Phase 6 gates that behind owner approval). No local authoritative edit."""
    from unittest.mock import AsyncMock, MagicMock

    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=None)

    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.peer_supports = AsyncMock(return_value=True)
    fed.send_with_mesh_fallback = AsyncMock()
    fed.broadcast_to_space_members = AsyncMock()
    stack.space_svc._federation = fed

    await stack.space_svc.update_config(sid, actor_username="anna", name="Forwarded")

    # The forward path ships a SPACE_REMOTE_ADMIN_ACTION to the host…
    assert fed.send_with_mesh_fallback.await_count >= 1
    # …and the local stub is NOT authoritatively mutated by us.
    reloaded = await stack.space_repo.get(sid)
    assert reloaded.name == "Remote"
    assert reloaded.config_sequence == 3


async def test_delegated_admin_retention_edit_also_forwards_to_host(stack):
    """The host's retention is the space's: it pins it against inbound config
    snapshots (a delegated admin's mirror may be stale). So a seed-holding
    delegated admin's retention change is applied to its mirror AND forwarded
    to the host as a remote-admin ``update_config`` carrying ONLY the
    retention fields; a delegated edit that doesn't touch retention forwards
    nothing."""
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.crypto import generate_space_keypair
    from socialhome.domain.federation import FederationEventType

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())
    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.broadcast_to_space_members = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=True)
    fed.send_with_mesh_fallback = AsyncMock()
    stack.space_svc._federation = fed

    await stack.space_svc.update_config(
        sid, actor_username="anna", name="Only a rename"
    )
    fed.send_with_mesh_fallback.assert_not_awaited()

    await stack.space_svc.update_config(
        sid,
        actor_username="anna",
        retention_days=14,
        retention_exempt_types=["poll"],
    )
    fed.send_with_mesh_fallback.assert_awaited_once()
    call = fed.send_with_mesh_fallback.await_args
    assert call.kwargs["event_type"] is FederationEventType.SPACE_REMOTE_ADMIN_ACTION
    assert call.kwargs["to_instance_id"] == "inst-remote-owner"
    assert call.kwargs["payload"]["action"] == "update_config"
    assert call.kwargs["payload"]["params"] == {
        "retention_days": 14,
        "retention_exempt_types": ["poll"],
    }
    reloaded = await stack.space_repo.get(sid)
    assert reloaded.retention_days == 14
    assert reloaded.retention_exempt_types == ("poll",)


async def test_delegated_admin_retention_edit_survives_an_unreachable_host(stack):
    """Owner-offline config: the retention side-copy to the host is best
    effort. A host the forward can't reach (no route — not queued) must not
    abort the delegated admin's authoritative local edit."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())
    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.broadcast_to_space_members = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=True)
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(
            instance_id="inst-remote-owner", ok=False, error="no_route"
        )
    )
    stack.space_svc._federation = fed

    await stack.space_svc.update_config(
        sid, actor_username="anna", name="Offline rename", retention_days=30
    )
    fed.send_with_mesh_fallback.assert_awaited_once()
    reloaded = await stack.space_repo.get(sid)
    assert reloaded.name == "Offline rename"
    assert reloaded.retention_days == 30


@pytest.mark.security
@pytest.mark.parametrize("tier", ["public", "global"])
async def test_delegated_admin_local_execute_rejects_space_type(stack, tier):
    """SECURITY (Defect 1): the v_24 delegated-admin local-execute path must NOT
    apply a publication-tier (space_type) change locally — tier changes are
    owner/quorum-gated (v_16) and the v_15 forward path deliberately excludes
    space_type. A seed-holding delegated admin flipping PRIVATE→PUBLIC/GLOBAL
    must be rejected, not executed locally with zero quorum."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())

    before = await stack.space_repo.get(sid)
    assert before.space_type is SpaceType.PRIVATE
    assert before.config_sequence == 3

    with pytest.raises(SpacePermissionError, match="publication tier"):
        await stack.space_svc.update_config(sid, actor_username="anna", space_type=tier)

    # Tier UNCHANGED and no local config bump leaked.
    after = await stack.space_repo.get(sid)
    assert after.space_type is SpaceType.PRIVATE
    assert after.config_sequence == 3


async def test_delegated_admin_local_execute_seq_author_recorded(stack):
    """Defect 2 (unit half): the v_24 local authoritative edit must record THIS
    household as the last-applied config author, matching what every receiver
    records from the signed payload — otherwise the editing admin's LWW
    tie-break key diverges from clean members'."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())

    await stack.space_svc.update_config(sid, actor_username="anna", name="LocalEdit")

    # The editing household recorded ITSELF as the config author.
    assert await stack.space_repo.get_config_author(sid) == stack.iid


async def test_delegated_admin_local_edit_converges_with_member(stack, tmp_dir):
    """SECURITY (Defect 2): a seed-holding delegated admin does a local edit
    reaching seq=N (admin as author), then ingests a concurrent peer's
    authority-signed SPACE_CONFIG_CHANGED at the SAME seq=N from a DIFFERENT
    author. The editing admin's row and a clean member household must converge
    to the SAME deterministic (seq, author) winner — regardless of which author
    sorts higher. Before the fix the admin's NULL author fell back to
    owner_instance_id, mis-ordering the tie-break and diverging permanently."""
    from dataclasses import replace as _replace
    from datetime import datetime

    from socialhome.crypto import generate_space_keypair
    from socialhome.db.database import AsyncDatabase
    from socialhome.domain.federation import FederationEvent, FederationEventType
    from socialhome.infrastructure.event_bus import EventBus
    from socialhome.repositories.conversation_repo import SqliteConversationRepo
    from socialhome.repositories.user_repo import SqliteUserRepo
    from socialhome.services.federation_inbound_service import (
        FederationInboundService,
    )
    from socialhome.services.space_crypto_service import (
        sign_authority_event,
        strip_authority_sig_fields,
    )

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())

    # The bug bites in the window stack.iid < peer_author < owner_instance_id:
    # the admin's NULL author falls back to owner_instance_id and DROPS the peer
    # edit, while a clean member (which recorded the admin's real iid) ACCEPTS
    # it. Pin a deterministic owner id strictly above the chosen peer_author so
    # the window exists regardless of the random stack.iid.
    owner_id = "z" * 40
    peer_author = stack.iid + "0"  # strictly > stack.iid (prefix extension)
    assert stack.iid < peer_author < owner_id

    # 1) Admin does a LOCAL authoritative edit → reaches seq=4, author=stack.iid.
    await stack.space_svc.update_config(sid, actor_username="anna", name="ByAdmin")
    assert (await stack.space_repo.get(sid)).config_sequence == 4
    # Pin a deterministic owner id strictly above the chosen peer_author AFTER
    # the local edit (``update_config`` re-saves the row from the snapshot it
    # read at entry, which would otherwise revert this). This guarantees the
    # divergence window exists regardless of the random stack.iid.
    edited = await stack.space_repo.get(sid)
    await stack.space_repo.save(_replace(edited, owner_instance_id=owner_id))
    # The local edit ticked a real config HLC (migration 0037). Stamp BOTH
    # federated edits with the SAME HLC equal to it so the config-LWW falls
    # back to the AUTHOR tie-break this test exercises — a genuinely-concurrent
    # pair sharing a clock at the same sequence, exactly the case the author
    # ordering must resolve deterministically.
    shared_hlc = edited.config_hlc

    # 2) A concurrent peer edit at the SAME seq=4 from a DIFFERENT author.
    def _signed_peer_event(space_id):
        meta = {
            "name": "ByPeer",
            "owner_instance_id": owner_id,
            "owner_username": "remoteowner",
            "identity_public_key": "ignored-by-stub",
            "config_sequence": 4,
            "config_hlc": shared_hlc,
            "config_author_instance": peer_author,
            "space_type": "private",
            "join_mode": "invite_only",
            "features": SpaceFeatures(delegated_admin_authority=True).to_wire_dict(),
        }
        signed = sign_authority_event(
            event_type="space_config_changed",
            space_id=space_id,
            payload=strip_authority_sig_fields(meta),
            space_seed=kp.private_key,
        )
        meta.update(signed)
        return FederationEvent(
            msg_id="msg-peer",
            event_type=FederationEventType.SPACE_CONFIG_CHANGED,
            from_instance=peer_author,
            to_instance="self",
            timestamp=datetime.now(UTC).isoformat(),
            payload={
                "space_id": space_id,
                "sequence": 4,
                "event_type": "rename",
                "space_meta": meta,
            },
            space_id=space_id,
        )

    # Editing admin ingests the concurrent peer edit.
    admin_inbound = FederationInboundService(
        bus=stack.space_svc._bus,
        conversation_repo=SqliteConversationRepo(stack.db),
        space_post_repo=stack.space_post_repo,
        space_repo=stack.space_repo,
        user_repo=SqliteUserRepo(stack.db),
    )
    await admin_inbound._on_space_config_changed(_signed_peer_event(sid))
    admin_final = await stack.space_repo.get(sid)

    # 3) A clean member household: same starting stub (seq=3), applies BOTH the
    # admin's edit (seq=4, author=stack.iid) and the peer's (seq=4, peer_author).
    db2 = AsyncDatabase(tmp_dir / "member.db", batch_timeout_ms=10)
    await db2.startup()
    from socialhome.infrastructure.key_manager import KeyManager

    member_repo = SqliteSpaceRepo(db2, key_manager=KeyManager(b"\x07" * 32))
    member_inbound = FederationInboundService(
        bus=EventBus(),
        conversation_repo=SqliteConversationRepo(db2),
        space_post_repo=SqliteSpacePostRepo(db2),
        space_repo=member_repo,
        user_repo=SqliteUserRepo(db2),
    )
    await db2.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode,
                              config_sequence)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            sid,
            "Remote",
            owner_id,
            "remoteowner",
            kp.public_key.hex(),
            SpaceType.PRIVATE.value,
            JoinMode.INVITE_ONLY.value,
            3,
        ),
    )

    def _signed_admin_event(space_id):
        meta = {
            "name": "ByAdmin",
            "owner_instance_id": owner_id,
            "owner_username": "remoteowner",
            "identity_public_key": "ignored-by-stub",
            "config_sequence": 4,
            "config_hlc": shared_hlc,
            "config_author_instance": stack.iid,
            "space_type": "private",
            "join_mode": "invite_only",
            "features": SpaceFeatures(delegated_admin_authority=True).to_wire_dict(),
        }
        signed = sign_authority_event(
            event_type="space_config_changed",
            space_id=space_id,
            payload=strip_authority_sig_fields(meta),
            space_seed=kp.private_key,
        )
        meta.update(signed)
        return FederationEvent(
            msg_id="msg-admin",
            event_type=FederationEventType.SPACE_CONFIG_CHANGED,
            from_instance=stack.iid,
            to_instance="self",
            timestamp=datetime.now(UTC).isoformat(),
            payload={
                "space_id": space_id,
                "sequence": 4,
                "event_type": "rename",
                "space_meta": meta,
            },
            space_id=space_id,
        )

    # Clean member sees both edits (peer first, then admin's).
    await member_inbound._on_space_config_changed(_signed_peer_event(sid))
    await member_inbound._on_space_config_changed(_signed_admin_event(sid))
    member_final = await member_repo.get(sid)
    await db2.shutdown()

    # CONVERGENCE: the editing admin and a clean member agree on the winner.
    # Deterministic (seq, author): peer_author > stack.iid, so "ByPeer" wins on
    # BOTH. Before the fix the admin's NULL→owner_id fallback (owner_id >
    # peer_author) wrongly dropped the peer edit, leaving the admin on "ByAdmin"
    # while the clean member converged on "ByPeer" — permanent divergence.
    assert admin_final.name == member_final.name
    assert admin_final.name == "ByPeer"
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Exempt",
    )
    updated = await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        retention_exempt_types=["schedule", "poll", "", "  ", "poll"],
    )
    # Empty / whitespace / duplicate entries dropped; sorted tuple.
    assert updated.retention_exempt_types == ("poll", "schedule")


async def test_update_config_keeps_an_unknown_exempt_type(stack):
    """When in doubt, delete less: a well-formed type this build does not
    know (a newer household's post type) stays an exemption — it never
    matches a row here, and a re-save of the list never fails on it."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Exempt",
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        retention_exempt_types=["poll", "newtype"],
    )
    refreshed = await stack.space_svc._require_space(space.id)
    assert refreshed.retention_exempt_types == ("newtype", "poll")


async def test_update_config_rejects_a_malformed_exempt_type(stack):
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Exempt",
    )
    with pytest.raises(ValueError):
        await stack.space_svc.update_config(
            space.id,
            actor_username="anna",
            retention_exempt_types=["poll", "Not A Type!"],
        )
    refreshed = await stack.space_svc._require_space(space.id)
    assert refreshed.retention_exempt_types == ()


async def test_create_space_rejects_a_malformed_exempt_type(stack):
    await stack.provision_user("anna")
    with pytest.raises(ValueError):
        await stack.space_svc.create_space(
            owner_username="anna",
            name="Exempt",
            retention_exempt_types=["gal lery"],
        )


# ─── Delegated-admin ban/remove offline-of-owner (Phase 4b) ──────────────


async def _seat_target_member(stack, sid, *, username, role=None):
    """Seat ``username`` as a member of the (remote-owned) stub space ``sid``
    so the delegated admin has someone local to remove/ban. Returns the user."""
    from socialhome.domain.space import SpaceMember, SpaceRole

    user = await stack.provision_user(username)
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=sid,
            user_id=user.user_id,
            role=role or SpaceRole.MEMBER,
            joined_at="2025-01-02T00:00:00",
        )
    )
    return user


def _wire_local_fed_and_crypto(stack):
    """Wire a MagicMock federation + AsyncMock crypto onto the stack so a
    delegated-admin local-execute path can broadcast + rotate. Returns
    ``(fed, crypto)``."""
    from unittest.mock import AsyncMock, MagicMock

    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.broadcast_to_space_members = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=True)
    fed.send_with_mesh_fallback = AsyncMock()
    crypto = AsyncMock()
    crypto.rotate_epoch = AsyncMock(return_value=9)
    crypto.export_current_key = AsyncMock(return_value=(9, bytes(range(32))))
    stack.space_svc._federation = fed
    stack.space_svc.attach_space_crypto_service(crypto)
    return fed, crypto


async def test_delegated_admin_ban_offline_executes_locally(stack):
    """Phase 4b: a seed-holding delegated admin (delegation ON) bans a member
    while the owner is offline → the ban is applied LOCALLY (not forwarded), an
    authority-signed SPACE_MEMBER_LEFT gossip fires (verifies against the space
    pubkey), AND the forward-secret rekey rotation runs."""
    from socialhome.crypto import generate_space_keypair
    from socialhome.domain.federation import FederationEventType
    from socialhome.services.space_crypto_service import (
        strip_authority_sig_fields,
        verify_authority_event,
    )

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())
    target = await _seat_target_member(stack, sid, username="bob")
    fed, crypto = _wire_local_fed_and_crypto(stack)

    await stack.space_svc.ban(sid, actor_username="anna", user_id=target.user_id)

    # NOT forwarded as a remote-admin action.
    assert fed.send_with_mesh_fallback.await_count == 0
    # Member is tombstoned + banned locally.
    assert await stack.space_repo.get_member(sid, target.user_id) is None
    assert await stack.space_repo.is_banned(sid, target.user_id)
    # An authority-signed SPACE_MEMBER_LEFT went out + verifies against the space.
    left = [
        c
        for c in fed.broadcast_to_space_members.await_args_list
        if c.args[1] is FederationEventType.SPACE_MEMBER_LEFT
    ]
    assert len(left) == 1
    p = left[0].args[2]
    assert verify_authority_event(
        event_type="space_member_left",
        space_id=sid,
        payload=strip_authority_sig_fields(p),
        authority_sig=p["authority_sig"],
        authority_sig_suite=p["authority_sig_suite"],
        space_public_key=kp.public_key,
    )
    # Forward-secret rekey ran.
    crypto.rotate_epoch.assert_awaited_once_with(sid)
    assert any(
        c.args[1] is FederationEventType.SPACE_KEY_EXCHANGE_REKEY
        for c in fed.broadcast_to_space_members.await_args_list
    )


async def test_delegated_admin_remove_offline_executes_locally(stack):
    """Phase 4b: remove_member mirrors ban — a seed-holding delegated admin
    removes a member locally (no SPACE_REMOTE_ADMIN_KICK forward) + rotates."""
    from socialhome.crypto import generate_space_keypair
    from socialhome.domain.federation import FederationEventType

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())
    target = await _seat_target_member(stack, sid, username="bob")
    fed, crypto = _wire_local_fed_and_crypto(stack)

    await stack.space_svc.remove_member(
        sid, actor_username="anna", user_id=target.user_id
    )

    # NOT forwarded as a remote-admin kick.
    kicks = [
        c
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_REMOTE_ADMIN_KICK
    ]
    assert kicks == []
    assert await stack.space_repo.get_member(sid, target.user_id) is None
    crypto.rotate_epoch.assert_awaited_once_with(sid)


async def test_delegated_admin_ban_without_seed_forwards_no_rotation(stack):
    """Delegation ON but NO seed held → ban forwards to the host (v_15) and does
    NOT rotate locally (the host owns the authoritative rotation)."""
    from unittest.mock import AsyncMock, MagicMock

    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=None)
    target = await _seat_target_member(stack, sid, username="bob")

    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.peer_supports = AsyncMock(return_value=True)
    fed.send_with_mesh_fallback = AsyncMock()
    fed.broadcast_to_space_members = AsyncMock()
    crypto = AsyncMock()
    crypto.rotate_epoch = AsyncMock(return_value=1)
    stack.space_svc._federation = fed
    stack.space_svc.attach_space_crypto_service(crypto)

    await stack.space_svc.ban(sid, actor_username="anna", user_id=target.user_id)

    # Forwarded; the local stub is NOT authoritatively mutated by us.
    assert fed.send_with_mesh_fallback.await_count >= 1
    crypto.rotate_epoch.assert_not_awaited()


async def test_delegated_admin_remove_tombstones_before_rotate(stack):
    """Forward secrecy ordering: on the delegated local-remove path the removed
    member is gone from ``space_members`` BEFORE the rekey rotation runs, so the
    member who lost access can't be counted into the new-key fan-out. Assert the
    member row is already deleted at the moment ``rotate_epoch`` is invoked."""
    from socialhome.crypto import generate_space_keypair
    from socialhome.domain.federation import FederationEventType

    kp = generate_space_keypair()
    sid = await _seat_remote_delegated_space(stack, actor="anna", seed=kp.private_key)
    await stack.space_repo.set_space_pubkey(sid, kp.public_key.hex())
    target = await _seat_target_member(stack, sid, username="bob")
    fed, crypto = _wire_local_fed_and_crypto(stack)

    gone_at_rotate = {}

    async def _capture(space_id):
        gone_at_rotate["bob_present"] = (
            await stack.space_repo.get_member(space_id, target.user_id) is not None
        )
        return 9

    crypto.rotate_epoch.side_effect = _capture

    await stack.space_svc.remove_member(
        sid, actor_username="anna", user_id=target.user_id
    )
    # Bob was already tombstoned by the time the rekey rotation ran.
    assert gone_at_rotate["bob_present"] is False
    assert any(
        c.args[1] is FederationEventType.SPACE_KEY_EXCHANGE_REKEY
        for c in fed.broadcast_to_space_members.await_args_list
    )


async def test_public_space_without_location_is_allowed(stack):
    """A public space may be created without a map location (lat/lon)."""
    await stack.provision_user("a")
    space = await stack.space_svc.create_space(
        owner_username="a",
        name="No-pin public",
        space_type=SpaceType.PUBLIC,
    )
    assert space.space_type.value == "public"
    assert space.lat is None and space.lon is None


async def test_create_space_takes_a_whole_area_or_none(stack):
    """A public space's area (local community) is centre + radius
    together — a lone pin is refused."""
    await stack.provision_user("a")
    with pytest.raises(ValueError):
        await stack.space_svc.create_space(
            owner_username="a", name="Pub", space_type=SpaceType.PUBLIC, lat=1.0
        )


async def test_non_member_cannot_post(stack):
    """Non-member posting raises SpacePermissionError."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_post(
            space.id,
            author_user_id=bob.user_id,
            type=PostType.TEXT,
            content="Unauthorised post",
        )


async def test_pin_unpin_alias(stack):
    """Sidebar pin, unpin, and space alias operations complete without error."""
    anna = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.pin(anna.user_id, space.id, position=1)
    await stack.space_svc.unpin(anna.user_id, space.id)
    await stack.space_svc.set_alias(space.id, username="anna", alias="home")
    assert True


# ─── Space post CRUD edge paths ──────────────────────────────────────────


async def test_space_edit_post_nonexistent(stack):
    """Editing a nonexistent space post raises KeyError."""
    with pytest.raises(KeyError):
        await stack.space_svc.edit_post("nope", editor_user_id="u", new_content="x")


async def test_space_post_writes_are_scoped_to_the_given_space(stack):
    """``space_id`` (the route's path space): another space's post is
    KeyError for edit and delete — unchanged — even for the owner of both;
    the right space, or no scope (internal callers), still works."""
    anna = await stack.provision_user("anna")
    a = await stack.space_svc.create_space(owner_username="anna", name="A")
    b = await stack.space_svc.create_space(owner_username="anna", name="B")
    p = await stack.space_svc.create_post(
        b.id, author_user_id=anna.user_id, type=PostType.TEXT, content="v1"
    )
    with pytest.raises(KeyError):
        await stack.space_svc.edit_post(
            p.id, editor_user_id=anna.user_id, new_content="x", space_id=a.id
        )
    with pytest.raises(KeyError):
        await stack.space_svc.delete_post(
            p.id, actor_user_id=anna.user_id, space_id=a.id
        )
    got = await stack.space_svc._posts.get(p.id)
    assert got is not None and got[1].content == "v1" and not got[1].deleted
    edited = await stack.space_svc.edit_post(
        p.id, editor_user_id=anna.user_id, new_content="v2", space_id=b.id
    )
    assert edited.content == "v2"
    await stack.space_svc.delete_post(p.id, actor_user_id=anna.user_id, space_id=b.id)
    got = await stack.space_svc._posts.get(p.id)
    assert got is not None and got[1].deleted


async def test_space_edit_post_author_allowed(stack):
    """Author can edit their own space post."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="v1"
    )
    updated = await stack.space_svc.edit_post(
        p.id, editor_user_id=bob.user_id, new_content="v2"
    )
    assert updated.content == "v2"


async def test_space_edit_post_non_admin_rejected(stack):
    """Non-author non-admin editing raises PermissionError."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    carl = await stack.provision_user("carl")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=carl.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(PermissionError):
        await stack.space_svc.edit_post(
            p.id, editor_user_id=carl.user_id, new_content="y"
        )


async def test_space_delete_post_self_no_moderated_flag(stack):
    """Self-deleting a space post does not set moderated flag."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    await stack.space_svc.delete_post(p.id, actor_user_id=anna.user_id)
    got = (await stack.space_post_repo.get(p.id))[1]
    assert got.deleted and not got.moderated


async def test_space_delete_post_admin_sets_moderated(stack):
    """Admin deleting another's post sets moderated flag."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    await stack.space_svc.delete_post(p.id, actor_user_id=anna.user_id)
    got = (await stack.space_post_repo.get(p.id))[1]
    assert got.deleted and got.moderated


async def test_space_delete_post_nonexistent(stack):
    """Deleting a nonexistent post raises KeyError."""
    with pytest.raises(KeyError):
        await stack.space_svc.delete_post("nope", actor_user_id="u")


async def test_space_delete_post_non_admin_rejected(stack):
    """Non-author non-admin cannot delete another's post."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    carl = await stack.provision_user("carl")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=carl.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(PermissionError):
        await stack.space_svc.delete_post(p.id, actor_user_id=carl.user_id)


async def test_space_reactions(stack):
    """Add and remove reaction on a space post."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    r = await stack.space_svc.add_reaction(
        p.id, space_id=s.id, user_id=anna.user_id, emoji=" 👍 "
    )
    assert "👍" in r.reactions
    r2 = await stack.space_svc.remove_reaction(
        p.id, space_id=s.id, user_id=anna.user_id, emoji="👍"
    )
    assert "👍" not in r2.reactions


async def test_a_space_reaction_no_other_household_would_take_is_rejected(stack):
    """v_93: receivers take an emoji of at most 32 characters, so a longer
    one would show in this household only."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(ValueError, match="emoji"):
        await stack.space_svc.add_reaction(
            p.id, space_id=s.id, user_id=anna.user_id, emoji="x" * 33
        )


async def test_a_reaction_stays_put_in_an_archived_space(stack):
    """v_93: an archived space is read-only to peers too — they refuse a
    reaction's removal like its add, so neither is taken here."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    await stack.space_svc.add_reaction(
        p.id, space_id=s.id, user_id=anna.user_id, emoji="👍"
    )
    await stack.space_svc.archive_space(s.id, actor_username="anna")
    for change in (stack.space_svc.add_reaction, stack.space_svc.remove_reaction):
        with pytest.raises(SpacePermissionError, match="(?i)archiv"):
            await change(p.id, space_id=s.id, user_id=anna.user_id, emoji="👍")
    held = await stack.space_post_repo.get(p.id)
    assert held[1].reactions == {"👍": frozenset({anna.user_id})}


async def test_space_reaction_empty_rejected(stack):
    """Empty emoji raises ValueError."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(ValueError, match="empty"):
        await stack.space_svc.add_reaction(
            p.id, space_id=s.id, user_id=anna.user_id, emoji=""
        )


async def test_space_comment_and_delete(stack):
    """Add comment, then admin deletes it."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    c = await stack.space_svc.add_comment(
        p.id, author_user_id=bob.user_id, content="nice"
    )
    await stack.space_svc.delete_comment(c.id, actor_user_id=anna.user_id)
    got = await stack.space_post_repo.get_comment(c.id)
    assert got.deleted


async def test_a_space_post_and_comment_id_commit_to_their_author(stack):
    """v_36: both federate, so their ids are owner-bound — they verify for
    their author in their space and for nobody else."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    c = await stack.space_svc.add_comment(
        p.id, author_user_id=anna.user_id, content="nice"
    )
    for kind, row_id, owner, other in (
        (SPACE_POST_KIND, p.id, bob.user_id, anna.user_id),
        (SPACE_COMMENT_KIND, c.id, anna.user_id, bob.user_id),
    ):
        assert (
            check_owner_bound_id(kind, row_id, space_id=s.id, owner_user_id=owner)
            is OwnerBinding.VALID
        )
        assert (
            check_owner_bound_id(kind, row_id, space_id=s.id, owner_user_id=other)
            is OwnerBinding.MISMATCH
        )


async def test_space_comment_non_member_rejected(stack):
    """Non-member cannot comment on a space post."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.add_comment(
            p.id, author_user_id=bob.user_id, content="nope"
        )


async def test_space_comment_on_deleted_post(stack):
    """Commenting on a deleted post raises KeyError."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    await stack.space_svc.delete_post(p.id, actor_user_id=anna.user_id)
    with pytest.raises(KeyError, match="deleted"):
        await stack.space_svc.add_comment(
            p.id, author_user_id=anna.user_id, content="late"
        )


async def test_space_comment_empty_content_rejected(stack):
    """Empty comment content raises ValueError."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(ValueError, match="content"):
        await stack.space_svc.add_comment(
            p.id, author_user_id=anna.user_id, content="  "
        )


async def test_space_delete_comment_nonexistent(stack):
    """Deleting a nonexistent comment raises KeyError."""
    with pytest.raises(KeyError):
        await stack.space_svc.delete_comment("nope", actor_user_id="u")


async def test_space_delete_comment_non_admin_rejected(stack):
    """Non-author non-admin cannot delete someone else's comment."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    carl = await stack.provision_user("carl")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=carl.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    c = await stack.space_svc.add_comment(
        p.id, author_user_id=bob.user_id, content="hi"
    )
    with pytest.raises(PermissionError):
        await stack.space_svc.delete_comment(c.id, actor_user_id=carl.user_id)


async def _follower_with_a_comment(stack):
    """A local follower of a space whose comment switch is on, their own
    comment, and the switch turned off again."""
    anna = await stack.provision_user("anna")
    fan = await stack.provision_user("fan")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.db.enqueue(
        "UPDATE spaces SET allow_subscriber_comment=1 WHERE id=?", (s.id,)
    )
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=s.id,
            user_id=fan.user_id,
            role=SpaceRole.SUBSCRIBER,
            joined_at="2026-11-17T00:00:00+00:00",
        )
    )
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    c = await stack.space_svc.add_comment(
        p.id, author_user_id=fan.user_id, content="hi"
    )
    return s, anna, fan, c


async def test_a_follower_edits_its_comment_only_under_the_switch(stack):
    """One rule for a comment and its edit: the author's seat must hold the
    comment right (a follower's is the space's switch) — every other
    household refuses the edit otherwise, so the copies would diverge. A
    moderator's delete is content authority and still works."""
    s, anna, fan, c = await _follower_with_a_comment(stack)
    edited = await stack.space_svc.edit_comment(
        c.id, editor_user_id=fan.user_id, new_content="hello"
    )
    assert edited.content == "hello"
    await stack.db.enqueue(
        "UPDATE spaces SET allow_subscriber_comment=0 WHERE id=?", (s.id,)
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.edit_comment(
            c.id, editor_user_id=fan.user_id, new_content="again"
        )
    held = await stack.space_post_repo.get_comment(c.id)
    assert held is not None and not held.deleted and held.content == "hello"
    # The owner still removes it.
    await stack.space_svc.delete_comment(c.id, actor_user_id=anna.user_id)
    held = await stack.space_post_repo.get_comment(c.id)
    assert held is not None and held.deleted


async def test_a_follower_cannot_delete_its_own_comment_with_the_switch_off(stack):
    """Owner 2026-11-28 (replacing F6): "If comments get disabled for
    followers, they also can't remove it anymore." The delete is refused
    with a coded error (403 SUBSCRIBER_READ_ONLY), never dropped silently;
    the comment stays and nothing goes out."""
    s, _anna, fan, c = await _follower_with_a_comment(stack)
    await stack.db.enqueue(
        "UPDATE spaces SET allow_subscriber_comment=0, allow_subscriber_react=0 "
        "WHERE id=?",
        (s.id,),
    )
    seen: list[CommentDeleted] = []
    stack.bus.subscribe(CommentDeleted, seen.append)
    with pytest.raises(SubscriberReadOnlyError):
        await stack.space_svc.delete_comment(c.id, actor_user_id=fan.user_id)
    held = await stack.space_post_repo.get_comment(c.id)
    assert held is not None and not held.deleted
    assert seen == []


async def test_a_follower_deletes_its_own_comment_while_the_switch_is_on(stack):
    """With the comment switch on a follower deletes its own comment; the
    delete goes out bound to the author, like a member's."""
    _s, _anna, fan, c = await _follower_with_a_comment(stack)
    seen: list[CommentDeleted] = []
    stack.bus.subscribe(CommentDeleted, seen.append)
    await stack.space_svc.delete_comment(c.id, actor_user_id=fan.user_id)
    held = await stack.space_post_repo.get_comment(c.id)
    assert held is not None and held.deleted
    assert [(e.actor_user_id, e.author_user_id) for e in seen] == [
        (fan.user_id, fan.user_id)
    ]


async def test_an_author_without_a_seat_cannot_change_their_comment(stack):
    """The same rule as writing one: no seat, no comment right — every
    other household would refuse the change anyway."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    c = await stack.space_svc.add_comment(
        p.id, author_user_id=bob.user_id, content="hi"
    )
    await stack.space_repo.delete_member(s.id, bob.user_id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.edit_comment(
            c.id, editor_user_id=bob.user_id, new_content="again"
        )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.delete_comment(c.id, actor_user_id=bob.user_id)


async def test_space_list_feed(stack):
    """list_feed returns posts scoped to the space."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="a"
    )
    await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="b"
    )
    feed = await stack.space_svc.list_feed(s.id, viewer_user_id=anna.user_id, limit=10)
    assert len(feed) == 2


async def test_space_create_post_type_not_allowed(stack):
    """Posting a disallowed type raises SpacePermissionError."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(allowed_post_types=("text",)),
    )
    with pytest.raises(SpacePermissionError, match="does not allow"):
        await stack.space_svc.create_post(
            s.id,
            author_user_id=anna.user_id,
            type="image",
            media_url="/img.webp",
        )


async def test_space_create_post_text_empty_rejected(stack):
    """Text post with empty content raises ValueError."""
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    with pytest.raises(ValueError, match="content"):
        await stack.space_svc.create_post(
            s.id,
            author_user_id=anna.user_id,
            type=PostType.TEXT,
            content="  ",
        )


async def test_public_space_coordinate_truncation(stack):
    """A local community's centre is stored truncated to 4 dp."""
    _anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(
        owner_username="anna",
        name="Pub",
        space_type=SpaceType.PUBLIC,
        join_mode=JoinMode.OPEN,
    )
    area = await stack.space_svc.set_local_area(
        s.id, actor_username="anna", lat=52.376543, lon=4.895678, radius_km=5
    )
    assert area is not None and (area.lat, area.lon) == (52.3765, 4.8957)
    got = await stack.space_svc._require_space(s.id)
    assert (got.lat, got.lon, got.radius_km) == (52.3765, 4.8957, 5.0)


# ── Helper function coverage ──────────────────────────────────────────────


def test_coerce_space_type_string():
    """String space type is coerced to enum."""
    from socialhome.domain.space import SpaceType
    from socialhome.services.space_service import _coerce_space_type

    assert _coerce_space_type("private") is SpaceType.PRIVATE
    assert _coerce_space_type(SpaceType.PUBLIC) is SpaceType.PUBLIC


def test_coerce_space_type_invalid():
    """Invalid space type string raises ValueError."""
    from socialhome.services.space_service import _coerce_space_type

    with pytest.raises(ValueError, match="invalid space type"):
        _coerce_space_type("bogus")


def test_coerce_join_mode_string():
    """String join mode is coerced to enum."""
    from socialhome.domain.space import JoinMode
    from socialhome.services.space_service import _coerce_join_mode

    assert _coerce_join_mode("open") is JoinMode.OPEN
    assert _coerce_join_mode(JoinMode.INVITE_ONLY) is JoinMode.INVITE_ONLY


def test_coerce_join_mode_invalid():
    """Invalid join mode raises ValueError."""
    from socialhome.services.space_service import _coerce_join_mode

    with pytest.raises(ValueError, match="invalid join mode"):
        _coerce_join_mode("bogus")


def test_coerce_post_type():
    """Post type coercion works for strings and enums."""
    from socialhome.services.space_service import _coerce_post_type

    assert _coerce_post_type("text") is PostType.TEXT
    assert _coerce_post_type(PostType.IMAGE) is PostType.IMAGE
    with pytest.raises(ValueError):
        _coerce_post_type("bogus")


def test_coerce_comment_type():
    """Comment type coercion works."""
    from socialhome.domain.post import CommentType
    from socialhome.services.space_service import _coerce_comment_type

    assert _coerce_comment_type("text") is CommentType.TEXT
    assert _coerce_comment_type(CommentType.IMAGE) is CommentType.IMAGE
    with pytest.raises(ValueError):
        _coerce_comment_type("bogus")


def test_validate_space_content_file():
    """File post without file_meta raises ValueError."""
    from socialhome.services.space_service import _validate_space_content

    with pytest.raises(ValueError, match="file_meta"):
        _validate_space_content(PostType.FILE, None, None)


def test_validate_space_content_text_empty():
    """Text post with empty content raises ValueError."""
    from socialhome.services.space_service import _validate_space_content

    with pytest.raises(ValueError, match="content"):
        _validate_space_content(PostType.TEXT, "   ", None)


def test_validate_text_length():
    """Over-length content raises ValueError."""
    from socialhome.services.space_service import _validate_text_length

    with pytest.raises(ValueError, match="maximum length"):
        _validate_text_length("x" * 10001, limit=10000)
    _validate_text_length(None, limit=100)  # None is OK


# ── More service edge paths ───────────────────────────────────────────────


async def test_space_create_unknown_owner(stack):
    """Creating space with unknown owner raises KeyError."""
    with pytest.raises(KeyError, match="owner"):
        await stack.space_svc.create_space(owner_username="ghost", name="X")


async def test_space_create_empty_name(stack):
    """Creating space with empty name raises ValueError."""
    await stack.provision_user("emp")
    with pytest.raises(ValueError, match="empty"):
        await stack.space_svc.create_space(owner_username="emp", name="  ")


async def test_space_update_unknown_actor(stack):
    """update_config with unknown actor raises KeyError."""
    _anna = await stack.provision_user("upd_anna")
    s = await stack.space_svc.create_space(owner_username="upd_anna", name="S")
    with pytest.raises(KeyError):
        await stack.space_svc.update_config(s.id, actor_username="ghost", name="X")


async def test_space_remove_member_unknown_actor(stack):
    """remove_member with unknown actor raises KeyError."""
    _anna = await stack.provision_user("rm_anna")
    s = await stack.space_svc.create_space(owner_username="rm_anna", name="S")
    with pytest.raises(KeyError):
        await stack.space_svc.remove_member(s.id, actor_username="ghost", user_id="x")


async def test_space_edit_post_deleted_rejected(stack):
    """Editing a deleted post raises KeyError."""
    anna = await stack.provision_user("edel_anna")
    s = await stack.space_svc.create_space(owner_username="edel_anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    await stack.space_svc.delete_post(p.id, actor_user_id=anna.user_id)
    with pytest.raises(KeyError, match="deleted"):
        await stack.space_svc.edit_post(
            p.id, editor_user_id=anna.user_id, new_content="y"
        )


async def test_space_comment_image_no_media(stack):
    """Image comment without media_url raises ValueError."""
    anna = await stack.provision_user("img_anna")
    s = await stack.space_svc.create_space(owner_username="img_anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(ValueError, match="media_url"):
        await stack.space_svc.add_comment(
            p.id, author_user_id=anna.user_id, comment_type="image"
        )


# ── Subscriptions (read-only membership) ──────────────────────────────────


async def test_subscribe_public_space_adds_subscriber_member(stack):
    """Subscribing to a public space inserts a ``role='subscriber'`` row in
    ``space_members`` — subscribers are read-only members under the hood."""
    owner = await stack.provision_user("owner1")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner1",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)

    member = await stack.space_repo.get_member(space.id, fan.user_id)
    assert member is not None
    assert member.role == "subscriber"
    # The space owner is still an owner, not demoted.
    owner_mem = await stack.space_repo.get_member(space.id, owner.user_id)
    assert owner_mem.role == "owner"


async def test_subscribe_private_space_rejected(stack):
    """Private / household spaces cannot be followed — joining requires
    an invite. To a caller with no seat a private space answers like an
    unknown id (``KeyError`` → 404, no existence oracle); a member is
    told why."""
    owner = await stack.provision_user("owner2")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner2", name="Priv", space_type=SpaceType.PRIVATE
    )
    with pytest.raises(KeyError):
        await stack.space_svc.follow_space(fan.user_id, space.id)
    with pytest.raises(KeyError):
        await stack.space_svc.follow_space(fan.user_id, "0" * 32)
    with pytest.raises(SpacePermissionError, match="public / global"):
        await stack.space_svc.follow_space(owner.user_id, space.id)


async def test_subscribe_is_idempotent(stack):
    """Double-subscribe does not error and does not create duplicate rows."""
    await stack.provision_user("owner3")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner3",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    await stack.space_svc.follow_space(fan.user_id, space.id)
    follows = await stack.space_svc.list_subscriptions(fan.user_id)
    assert len(follows) == 1


async def test_subscribe_does_not_demote_existing_member(stack):
    """An existing real member who calls follow stays at their current
    role — never gets demoted to subscriber."""
    await stack.provision_user("owner4")
    real = await stack.provision_user("real")
    space = await stack.space_svc.create_space(
        owner_username="owner4",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.add_member(
        space.id, actor_username="owner4", user_id=real.user_id
    )
    await stack.space_svc.follow_space(real.user_id, space.id)
    member = await stack.space_repo.get_member(space.id, real.user_id)
    assert member.role == "member"
    # Not listed as a subscriber.
    assert await stack.space_svc.list_subscriptions(real.user_id) == []


async def test_unsubscribe_removes_subscriber_only(stack):
    """Unsubscribe removes a ``role='subscriber'`` row; a real member is
    untouched (so unsubscribe can't be used to silently leave a space)."""
    await stack.provision_user("owner5")
    fan = await stack.provision_user("fan")
    real = await stack.provision_user("real")
    space = await stack.space_svc.create_space(
        owner_username="owner5",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    await stack.space_svc.add_member(
        space.id, actor_username="owner5", user_id=real.user_id
    )

    await stack.space_svc.unfollow_space(fan.user_id, space.id)
    assert await stack.space_repo.get_member(space.id, fan.user_id) is None

    await stack.space_svc.unfollow_space(real.user_id, space.id)
    still = await stack.space_repo.get_member(space.id, real.user_id)
    assert still is not None
    assert still.role == "member"


async def test_turning_followers_off_drops_local_subscriber_rows(stack):
    """F5: subscribers are exactly the readers the owner just withdrew from, so
    turning ``allow_subscribers`` off must remove their local rows too — not
    leave them reading the space out of the local DB while the connection
    server evicts their seat. Real members are untouched, and a
    ``SpaceMemberLeft`` is published for each so the SPA stays coherent."""
    from socialhome.domain.events import SpaceMemberLeft

    await stack.provision_user("owner_off")
    fan = await stack.provision_user("fan")
    real = await stack.provision_user("real")
    space = await stack.space_svc.create_space(
        owner_username="owner_off",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    await stack.space_svc.add_member(
        space.id, actor_username="owner_off", user_id=real.user_id
    )
    left: list[SpaceMemberLeft] = []
    stack.bus.subscribe(SpaceMemberLeft, left.append)

    await stack.space_svc.update_config(
        space.id,
        actor_username="owner_off",
        features=SpaceFeatures(allow_subscribers=False),
    )

    assert await stack.space_repo.get_member(space.id, fan.user_id) is None
    assert await stack.space_svc.list_subscriptions(fan.user_id) == []
    still = await stack.space_repo.get_member(space.id, real.user_id)
    assert still is not None and still.role == "member"
    assert [e.user_id for e in left] == [fan.user_id]


async def test_turning_followers_on_leaves_members_alone(stack):
    """F5 counterpart: the sweep is bound to the True→False edge — turning the
    flag ON (or any other config edit) touches nobody."""
    await stack.provision_user("owner_on")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner_on",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    await stack.space_svc.update_config(
        space.id,
        actor_username="owner_on",
        features=SpaceFeatures(allow_subscribers=True, bazaar=False),
    )
    assert await stack.space_repo.get_member(space.id, fan.user_id) is not None


async def test_list_subscriptions_only_returns_subscribers(stack):
    """``list_subscriptions`` filters out spaces where the user is a real
    member — only ``role='subscriber'`` rows are listed."""
    await stack.provision_user("owner6")
    u = await stack.provision_user("multi")
    pub = await stack.space_svc.create_space(
        owner_username="owner6",
        name="Pub",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    mem_space = await stack.space_svc.create_space(
        owner_username="owner6",
        name="Mem",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(u.user_id, pub.id)
    await stack.space_svc.add_member(
        mem_space.id, actor_username="owner6", user_id=u.user_id
    )
    follows = await stack.space_svc.list_subscriptions(u.user_id)
    assert [r["space_id"] for r in follows] == [pub.id]


async def test_subscriber_cannot_create_post(stack):
    """§ read-only membership: subscribers are rejected on post create."""
    await stack.provision_user("owner7")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner7",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    with pytest.raises(SpacePermissionError, match="subscribers can only read"):
        await stack.space_svc.create_post(
            space.id,
            author_user_id=fan.user_id,
            type=PostType.TEXT,
            content="should be blocked",
        )


async def test_subscriber_cannot_comment(stack):
    await stack.provision_user("owner8")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner8",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    post = await stack.space_svc.create_post(
        space.id,
        author_user_id=(await stack.user_svc.get("owner8")).user_id,
        type=PostType.TEXT,
        content="hi",
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    with pytest.raises(SpacePermissionError, match="subscribers can only read"):
        await stack.space_svc.add_comment(
            post.id, author_user_id=fan.user_id, content="reply"
        )


async def test_subscriber_cannot_react(stack):
    await stack.provision_user("owner9")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner9",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    post = await stack.space_svc.create_post(
        space.id,
        author_user_id=(await stack.user_svc.get("owner9")).user_id,
        type=PostType.TEXT,
        content="hi",
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    with pytest.raises(SpacePermissionError, match="subscribers can only read"):
        await stack.space_svc.add_reaction(
            post.id, space_id=space.id, user_id=fan.user_id, emoji="👍"
        )


async def test_subscribe_no_ops_for_an_existing_member_after_followers_off(stack):
    """An owner turning followers off must not turn an existing member's
    idempotent re-subscribe into an error — the "never demote" no-op runs
    ahead of the readability gate. Their GFS seat is dropped by the purge on
    the re-publish, not by raising here."""
    from dataclasses import replace

    await stack.provision_user("owner_seated")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner_seated",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    await stack.space_repo.save(
        replace(space, features=SpaceFeatures(allow_subscribers=False))
    )

    # No raise, and the existing subscriber row is untouched.
    await stack.space_svc.follow_space(fan.user_id, space.id)
    member = await stack.space_repo.get_member(space.id, fan.user_id)
    assert member is not None and member.role == "subscriber"

    # …but a NEW follower is refused.
    newcomer = await stack.provision_user("newcomer")
    with pytest.raises(SpacePermissionError, match="does not allow subscribers"):
        await stack.space_svc.follow_space(newcomer.user_id, space.id)


async def test_subscribe_banned_user_rejected(stack):
    await stack.provision_user("owner10")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner10",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    # Seed a ban row directly.
    await stack.space_repo.ban_member(
        space.id, fan.user_id, banned_by="owner10-uid", reason="test"
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.follow_space(fan.user_id, space.id)


async def test_update_config_publishes_location_mode_changed(stack):
    """Flipping ``features.location_mode`` publishes
    :class:`SpaceLocationModeChanged` so SpaceLocationOutbound can
    refire the latest presence under the new tier (§23.8.6)."""
    from socialhome.domain.events import SpaceLocationModeChanged

    captured: list[SpaceLocationModeChanged] = []

    async def _capture(ev: SpaceLocationModeChanged) -> None:
        captured.append(ev)

    stack.space_svc._bus.subscribe(SpaceLocationModeChanged, _capture)

    _a = await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Loc",
    )
    # Default mode is gps; flipping to zone_only must publish.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True, location_mode="zone_only"),
    )
    assert len(captured) == 1
    assert captured[0].space_id == space.id
    assert captured[0].new_mode == "zone_only"

    # Same mode again — no extra publish.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True, location_mode="zone_only"),
    )
    assert len(captured) == 1

    # Back to gps — publishes again.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True, location_mode="gps"),
    )
    assert len(captured) == 2
    assert captured[1].new_mode == "gps"


async def test_update_config_publishes_location_feature_enabled_on_off_to_on(stack):
    """Flipping ``feature_location`` from OFF→ON publishes
    :class:`SpaceLocationFeatureEnabled` exactly once."""
    from socialhome.domain.events import SpaceLocationFeatureEnabled

    captured: list[SpaceLocationFeatureEnabled] = []

    async def _capture(ev: SpaceLocationFeatureEnabled) -> None:
        captured.append(ev)

    stack.space_svc._bus.subscribe(SpaceLocationFeatureEnabled, _capture)

    anna = await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="LocSpace",
    )
    # Default feature_location=False → flip to True.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True),
    )
    assert len(captured) == 1
    assert captured[0].space_id == space.id
    assert captured[0].space_name == "LocSpace"
    assert captured[0].actor_user_id == anna.user_id


async def test_update_config_does_not_republish_on_idempotent_enable(stack):
    """Flipping ``feature_location`` True→True does NOT publish."""
    from socialhome.domain.events import SpaceLocationFeatureEnabled

    captured: list[SpaceLocationFeatureEnabled] = []

    async def _capture(ev: SpaceLocationFeatureEnabled) -> None:
        captured.append(ev)

    stack.space_svc._bus.subscribe(SpaceLocationFeatureEnabled, _capture)

    _anna = await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="IdempSpace",
    )
    # First enable — should publish.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True),
    )
    assert len(captured) == 1
    # Second enable (True→True) — must NOT publish again.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True),
    )
    assert len(captured) == 1


async def test_update_config_does_not_publish_on_off(stack):
    """Flipping ``feature_location`` True→False does NOT publish."""
    from socialhome.domain.events import SpaceLocationFeatureEnabled

    captured: list[SpaceLocationFeatureEnabled] = []

    async def _capture(ev: SpaceLocationFeatureEnabled) -> None:
        captured.append(ev)

    stack.space_svc._bus.subscribe(SpaceLocationFeatureEnabled, _capture)

    _anna = await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="OffSpace",
    )
    # Enable then immediately disable — should NOT publish on the disable.
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=True),
    )
    assert len(captured) == 1
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(location=False),
    )
    assert len(captured) == 1  # No additional publish


# ─── Forward-secrecy rotation (#121, PR #432) ──────────────────────────


async def test_remove_member_rotates_and_distributes_key(stack):
    """When the host removes a local member, the space epoch MUST
    rotate and the new key MUST federate to every remaining member
    household via SPACE_KEY_EXCHANGE_REKEY. Without rotation, the
    kicked member could keep decrypting future content with their
    cached at-rest key."""
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import FederationEventType

    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    space_crypto = AsyncMock()
    space_crypto.rotate_epoch = AsyncMock(return_value=7)
    space_crypto.export_current_key = AsyncMock(return_value=(7, bytes(range(32))))
    federation = AsyncMock()
    federation.broadcast_to_space_members = AsyncMock()
    stack.space_svc.attach_space_crypto_service(space_crypto)
    stack.space_svc._federation = federation

    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    space_crypto.rotate_epoch.assert_awaited_once_with(space.id)
    # Removal now also emits a SPACE_MEMBER_LEFT roster gossip (v_23), so the
    # rekey is one of the broadcasts — assert it fired with the right payload.
    rekey_calls = [
        c
        for c in federation.broadcast_to_space_members.await_args_list
        if c.args[1] is FederationEventType.SPACE_KEY_EXCHANGE_REKEY
    ]
    assert len(rekey_calls) == 1
    payload = rekey_calls[0].args[2]
    assert payload["space_id"] == space.id
    meta = payload["space_content_key"]
    assert meta["epoch"] == 7
    assert meta["key_suite"] == "aesgcm-256"
    # SECURITY (rekey authority gate): the owner host signs the rekey meta with
    # the space seed so receivers authenticate the rotator before importing.
    from socialhome.services.space_crypto_service import (
        strip_authority_sig_fields,
        verify_authority_event,
    )

    stored = await stack.space_repo.get(space.id)
    assert verify_authority_event(
        event_type="space_key_exchange_rekey",
        space_id=space.id,
        payload=strip_authority_sig_fields(meta),
        authority_sig=meta["authority_sig"],
        authority_sig_suite=meta["authority_sig_suite"],
        space_public_key=bytes.fromhex(stored.identity_public_key),
    )


async def test_ban_rotates_and_distributes_key(stack):
    """Ban is also a kick — same forward-secrecy guarantee applies."""
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import FederationEventType

    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    space_crypto = AsyncMock()
    space_crypto.rotate_epoch = AsyncMock(return_value=11)
    space_crypto.export_current_key = AsyncMock(return_value=(11, bytes(range(32))))
    federation = AsyncMock()
    federation.broadcast_to_space_members = AsyncMock()
    stack.space_svc.attach_space_crypto_service(space_crypto)
    stack.space_svc._federation = federation

    await stack.space_svc.ban(
        space.id, actor_username="anna", user_id=bob.user_id, reason="spam"
    )

    space_crypto.rotate_epoch.assert_awaited_once_with(space.id)
    # Ban now also emits a SPACE_MEMBER_LEFT roster gossip (v_23); assert the
    # rekey is among the broadcasts.
    assert any(
        c.args[1] is FederationEventType.SPACE_KEY_EXCHANGE_REKEY
        for c in federation.broadcast_to_space_members.await_args_list
    )


async def test_rotation_without_a_gfs_attached_completes(stack):
    """No GFS paired → nothing attached → rotation still completes. Since
    v_96 there is no GFS subscriber re-seal to attach at all: followers are
    member households and the rekey broadcast reaches them."""
    from unittest.mock import AsyncMock

    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    space_crypto = AsyncMock()
    space_crypto.rotate_epoch = AsyncMock(return_value=2)
    space_crypto.export_current_key = AsyncMock(return_value=(2, bytes(range(32))))
    federation = AsyncMock()
    federation.broadcast_to_space_members = AsyncMock()
    stack.space_svc.attach_space_crypto_service(space_crypto)
    stack.space_svc._federation = federation

    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    assert await stack.space_repo.get_member(space.id, bob.user_id) is None
    assert not hasattr(stack.space_svc, "attach_subscriber_key_outbound")


async def test_remove_member_without_crypto_attached_is_noop(stack):
    """Without ``SpaceContentEncryption`` wired (early boot / unit
    test stacks), removal still succeeds — the rotation helper just
    no-ops rather than crashing the kick."""
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    # Default stack has neither crypto nor federation attached.
    assert stack.space_svc._space_crypto is None
    assert stack.space_svc._federation is None
    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    members = await stack.space_repo.list_members(space.id)
    assert len(members) == 1


async def test_rotation_broadcast_failure_does_not_break_kick(stack):
    """If the federation broadcast fails mid-rotation, the kick MUST
    still succeed (the local member is gone). The next kick / ban
    retries rotation; sync handshake catches up missed peers."""
    from unittest.mock import AsyncMock

    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    space_crypto = AsyncMock()
    space_crypto.rotate_epoch = AsyncMock(return_value=3)
    space_crypto.export_current_key = AsyncMock(return_value=(3, bytes(range(32))))
    federation = AsyncMock()
    federation.broadcast_to_space_members = AsyncMock(
        side_effect=RuntimeError("transport down")
    )
    stack.space_svc.attach_space_crypto_service(space_crypto)
    stack.space_svc._federation = federation

    # Should not raise.
    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    members = await stack.space_repo.list_members(space.id)
    assert len(members) == 1


async def test_dissolve_hard_deletes_content_and_unlinks_media(tmp_dir):
    """Dissolving a space drops its content (FK cascade) and unlinks every
    media file it owned — posts + multi-image + gallery."""
    import pathlib
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.domain.federation import FederationEventType
    from socialhome.repositories.bazaar_repo import SqliteBazaarRepo
    from socialhome.repositories.gallery_repo import SqliteGalleryRepo

    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "hd.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        """INSERT INTO instance_identity(instance_id, identity_private_key,
           identity_public_key, routing_secret) VALUES(?,?,?,?)""",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    from socialhome.infrastructure.key_manager import KeyManager

    bus = EventBus()
    user_repo = SqliteUserRepo(db)
    space_repo = SqliteSpaceRepo(db, key_manager=KeyManager(b"\x0b" * 32))
    post_repo = SqliteSpacePostRepo(db)
    gallery = SqliteGalleryRepo(db)
    bazaar = SqliteBazaarRepo(db)
    user_svc = UserService(user_repo, bus, own_instance_public_key=kp.public_key)
    media = pathlib.Path(tmp_dir) / "media"
    media.mkdir()
    for name in (
        "pic.webp",
        "img2.webp",
        "gal.webp",
        "galthumb.webp",
        "baz.webp",
        "keep.webp",
    ):
        (media / name).write_bytes(b"X")
    svc = SpaceService(
        space_repo,
        post_repo,
        user_repo,
        bus,
        own_instance_id=iid,
        media_dir=media,
        media_refs=SqliteMediaReferenceRepo(db),
    )
    svc.attach_gallery_repo(gallery)
    svc.attach_bazaar_repo(bazaar)
    # Spy federation so we can assert SPACE_DISSOLVED is broadcast to members.
    fed = MagicMock()
    fed.broadcast_to_space_members = AsyncMock()
    svc._federation = fed

    anna = await user_svc.provision(username="anna", display_name="A", is_admin=True)
    space = await svc.create_space(owner_username="anna", name="Fam")
    await db.enqueue(
        """INSERT INTO space_posts(id, space_id, author, type, media_url,
           image_urls_json) VALUES(?,?,?,?,?,?)""",
        (
            "p1",
            space.id,
            anna.user_id,
            "image",
            "api/media/pic.webp",
            '["api/media/img2.webp"]',
        ),
    )
    await db.enqueue(
        "INSERT INTO gallery_albums(id, space_id, name) VALUES(?,?,?)",
        ("al1", space.id, "Album"),
    )
    await db.enqueue(
        """INSERT INTO gallery_items(id, album_id, uploaded_by, item_type,
           filename, thumbnail_filename, width, height)
           VALUES(?,?,?,?,?,?,?,?)""",
        ("gi1", "al1", anna.user_id, "photo", "gal.webp", "galthumb.webp", 1, 1),
    )
    # Bazaar listing: the wrapper post carries no image, so the photo
    # lives only on the listing row and would leak without bazaar
    # collection.
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type) VALUES(?,?,?,?)",
        ("pb", space.id, anna.user_id, "bazaar"),
    )
    await db.enqueue(
        """INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode,
           title, image_urls_json, end_time, currency)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            "pb",
            space.id,
            anna.user_id,
            "fixed",
            "Chair",
            '["api/media/baz.webp"]',
            "2030-01-01T00:00:00+00:00",
            "EUR",
        ),
    )

    # Sanity: media is collectable + files present pre-dissolve.
    refs = SqliteMediaReferenceRepo(db)
    assert set(await refs.space_files(space.id)) == {
        "pic.webp",
        "img2.webp",
        "gal.webp",
        "galthumb.webp",
        "baz.webp",
    }

    await svc.dissolve_space(space.id, actor_username="anna")

    # Members are told to hard-delete their copy too.
    fed.broadcast_to_space_members.assert_awaited_once()
    bcall = fed.broadcast_to_space_members.await_args
    assert bcall.args[0] == space.id
    assert bcall.args[1] == FederationEventType.SPACE_DISSOLVED
    assert bcall.args[2] == {"space_id": space.id}

    # Space + all content rows gone (cascade).
    with pytest.raises(SpacePermissionError):
        await svc.list_feed(space.id, viewer_user_id=anna.user_id)
    assert await refs.space_files(space.id) == []
    assert await space_repo.get(space.id) is None

    # Every owned media file unlinked; the unrelated file survives.
    for gone in ("pic.webp", "img2.webp", "gal.webp", "galthumb.webp", "baz.webp"):
        assert not (media / gone).exists(), gone
    assert (media / "keep.webp").exists()
    await db.shutdown()


async def test_archive_makes_space_read_only_and_reversible(stack):
    """Archive = soft + reversible: rows stay, the space is still readable,
    but content writes are rejected until unarchived."""
    a = await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="hi"
    )
    assert p is not None

    await stack.space_svc.archive_space(space.id, actor_username="anna")
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.archived is True
    # Still readable (rows retained, not hard-deleted).
    await stack.space_svc.list_feed(space.id, viewer_user_id=a.user_id)
    # Writes rejected.
    with pytest.raises(SpacePermissionError, match="archived"):
        await stack.space_svc.create_post(
            space.id, author_user_id=a.user_id, type=PostType.TEXT, content="no"
        )
    with pytest.raises(SpacePermissionError, match="archived"):
        await stack.space_svc.add_comment(p.id, author_user_id=a.user_id, content="no")
    with pytest.raises(SpacePermissionError, match="archived"):
        await stack.space_svc.add_reaction(
            p.id, space_id=space.id, user_id=a.user_id, emoji="👍"
        )

    # Reversible: unarchive restores read-write.
    await stack.space_svc.unarchive_space(space.id, actor_username="anna")
    assert (await stack.space_repo.get(space.id)).archived is False
    p2 = await stack.space_svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="again"
    )
    assert p2 is not None


async def test_archive_federates_via_space_meta(stack):
    """The archived flag rides the federation metadata snapshot so member
    households apply it through the normal config-change stub refresh."""
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.archive_space(space.id, actor_username="anna")
    refreshed = await stack.space_repo.get(space.id)

    meta = space_metadata_for_federation(refreshed)
    assert meta["archived"] is True
    stub = stub_space_from_metadata(
        space.id, host_instance_id=refreshed.owner_instance_id, meta=meta
    )
    assert stub.archived is True


async def test_allow_subscribers_flip_is_owner_only(stack):
    """Turning public readability on or off is OWNER-only, like
    ``delegated_admin_authority``: ``allow_subscribers`` decides whether
    strangers on a connection server may read the space, so a non-owner admin
    (local or a seed-holding remote one) must not be able to expose — or
    withdraw — the content. Other feature edits by that admin still work."""
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Broadcast", space_type=SpaceType.GLOBAL
    )
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=bob.user_id, role=SpaceRole.ADMIN
    )

    # Admin bob may edit a non-readability feature…
    await stack.space_svc.update_config(
        space.id,
        actor_username="bob",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    # …but must NOT be able to open the space to the public.
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.update_config(
            space.id,
            actor_username="bob",
            features=SpaceFeatures(allow_subscribers=True),
        )
    reloaded = await stack.space_repo.get(space.id)
    assert reloaded is not None
    assert reloaded.features.allow_subscribers is False

    # The owner can; and once on, the admin must not be able to turn it OFF
    # either (withdrawing the public stream is the owner's call too).
    await stack.space_svc.update_config(
        space.id, actor_username="anna", features=SpaceFeatures(allow_subscribers=True)
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.update_config(
            space.id,
            actor_username="bob",
            features=SpaceFeatures(allow_subscribers=False),
        )


async def test_delegated_admin_authority_federates_via_space_meta(stack):
    """The owner's delegated_admin_authority opt-in rides the federation
    metadata snapshot AND a joiner's stub carries it locally.

    Regression: a multi-node demo found the flag never crossed the wire —
    space_metadata_for_federation dropped it and stub_space_from_metadata
    defaulted it OFF, so a §D1b joiner / config-flip receiver never enabled
    delegation locally and rejected the space signing seed.
    """
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Deleg")
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.features.delegated_admin_authority is True

    # Fix A.2 — the metadata snapshot carries the flag.
    meta = space_metadata_for_federation(refreshed)
    assert meta["features"]["delegated_admin_authority"] is True

    # Fix A.3 — the receiver-side stub reads it back as True.
    stub = stub_space_from_metadata(
        space.id, host_instance_id=refreshed.owner_instance_id, meta=meta
    )
    assert stub.features.delegated_admin_authority is True


async def test_delegated_admin_authority_missing_from_meta_defaults_false(stack):
    """Fail-soft: an older sender omits delegated_admin_authority → the stub
    defaults it OFF (the strict, owner-must-opt-in contract)."""
    from socialhome.services.space_service import stub_space_from_metadata

    stub = stub_space_from_metadata(
        "sp-legacy",
        host_instance_id="h",
        meta={"name": "Legacy", "features": {}},
    )
    assert stub.features.delegated_admin_authority is False


async def test_min_age_federates_via_space_meta_and_persists(stack):
    """§CP.F1 — the host's age gate rides the federation metadata, the stub
    carries it, and a save()/get() round-trip persists it (so a member
    household's join paths can enforce the host's gate locally)."""
    import dataclasses

    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_repo.update_age_gate(space.id, min_age=18)
    # Seed a discovery category too (federates alongside min_age).
    fetched = await stack.space_repo.get(space.id)
    await stack.space_repo.save(dataclasses.replace(fetched, category="gaming"))
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.min_age == 18  # _row_to_space reads the column
    assert refreshed.category == "gaming"

    meta = space_metadata_for_federation(refreshed)
    assert meta["min_age"] == 18
    assert meta["category"] == "gaming"

    stub = stub_space_from_metadata(
        "remote-sp",
        host_instance_id="remote-host",
        meta=meta,
    )
    assert stub.min_age == 18
    assert stub.category == "gaming"
    # Persist the stub and confirm save()/get() round-trips min_age (the
    # gate reads it from the DB, so it must survive the upsert).
    await stack.space_repo.save(stub)
    seated = await stack.space_repo.get("remote-sp")
    assert seated.min_age == 18
    assert seated.category == "gaming"


async def test_min_age_missing_from_meta_defaults_to_zero(stack):
    """Fail-soft: an older sender omits min_age → stub defaults to 0 (no
    restriction), matching the pre-federation behaviour."""
    from socialhome.services.space_service import stub_space_from_metadata

    stub = stub_space_from_metadata(
        "sp-x",
        host_instance_id="h",
        meta={"name": "Legacy"},
    )
    assert stub.min_age == 0
    assert stub.category == "general"


async def test_config_hlc_federates_via_space_meta_and_persists(stack):
    """Migration 0037 — the config HLC rides the federation metadata, the stub
    reads it, and a save()/get() round-trip persists it (so a receiver adopts
    the winning edit's clock for a later causally-ordered local edit)."""
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    # A real config edit advances the HLC off "0-0".
    await stack.space_svc.update_config(space.id, actor_username="anna", name="S2")
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.config_hlc != "0-0"

    meta = space_metadata_for_federation(refreshed)
    assert meta["config_hlc"] == refreshed.config_hlc

    stub = stub_space_from_metadata(
        "remote-hlc",
        host_instance_id="remote-host",
        meta=meta,
    )
    assert stub.config_hlc == refreshed.config_hlc
    await stack.space_repo.save(stub)
    seated = await stack.space_repo.get("remote-hlc")
    assert seated.config_hlc == refreshed.config_hlc


async def test_stub_config_hlc_defaults_zero_when_meta_omits_it(stack):
    """Fail-soft: an older sender omits config_hlc → the stub defaults to the
    HLC zero "0-0" (ties under the LWW, falls back to the author tie-break)."""
    from socialhome.services.space_service import stub_space_from_metadata

    stub = stub_space_from_metadata(
        "sp-no-hlc",
        host_instance_id="h",
        meta={"name": "Legacy"},
    )
    assert stub.config_hlc == "0-0"


async def test_icon_hash_federates_via_space_meta(stack):
    """icon_hash rides the federation metadata + the stub carries it, so a
    member household renders the host's icon (after the bytes arrive via
    icon_webp_base64)."""
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_repo.set_icon_hash(space.id, "feedface")
    refreshed = await stack.space_repo.get(space.id)
    meta = space_metadata_for_federation(refreshed)
    assert meta["icon_hash"] == "feedface"
    stub = stub_space_from_metadata(
        space.id, host_instance_id=refreshed.owner_instance_id, meta=meta
    )
    assert stub.icon_hash == "feedface"


async def test_apply_space_icon_from_metadata_persists_bytes(stack):
    """The joiner-side helper decodes + persists the host's icon bytes."""
    import base64

    from socialhome.services.space_service import apply_space_icon_from_metadata

    class _IconRepo:
        def __init__(self):
            self.saved = None

        async def set(self, space_id, *, bytes_webp, hash, width, height):
            self.saved = (space_id, bytes_webp, hash)

    repo = _IconRepo()
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (1, 2, 3)).save(buf, format="WEBP")
    raw = buf.getvalue()
    await apply_space_icon_from_metadata(
        "sp-x",
        meta={
            "icon_hash": "abc123",
            "icon_webp_base64": base64.b64encode(raw).decode("ascii"),
        },
        icon_repo=repo,
    )
    assert repo.saved == ("sp-x", raw, "abc123")
    # No bytes → no write.
    repo2 = _IconRepo()
    await apply_space_icon_from_metadata(
        "sp-x", meta={"icon_hash": "h"}, icon_repo=repo2
    )
    assert repo2.saved is None
    # Bytes that are not a WebP icon → no write (bytes from another
    # household are validated before they are kept).
    repo3 = _IconRepo()
    await apply_space_icon_from_metadata(
        "sp-x",
        meta={
            "icon_hash": "h",
            "icon_webp_base64": base64.b64encode(b"RIFFwebp-icon").decode("ascii"),
        },
        icon_repo=repo3,
    )
    assert repo3.saved is None


@pytest.mark.parametrize(
    ("what", "cap", "dims"),
    [
        ("cover", SPACE_COVER_MAX_BYTES, (1200, 800)),
        ("icon", SPACE_ICON_MAX_BYTES, (256, 256)),
    ],
)
async def test_a_peers_image_over_the_one_cap_is_not_stored(
    stack, caplog, what, cap, dims
):
    """Item 3: a cover / icon over the one cap from another household is
    refused on every inbound path — the join snapshot (invitation accept,
    invite-link and join-request ACKs all seat through
    ``seat_join_stub`` → ``apply_space_*_from_metadata``) and an applied
    ``SPACE_CONFIG_CHANGED`` (live and the config catch-up). The image
    already held stays, and a WARNING says why."""
    held = _noise_webp(32, 32)
    big = _noise_webp(*dims)
    assert len(big) > cap
    meta = {
        f"{what}_hash": "new",
        f"{what}_webp_base64": base64.b64encode(big).decode("ascii"),
    }
    apply = (
        apply_space_cover_from_metadata
        if what == "cover"
        else apply_space_icon_from_metadata
    )
    repo = _RecordingImageRepo(held)
    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        stored = await apply("sp-x", meta=meta, **{f"{what}_repo": repo})
    assert stored is False
    assert repo.sets == [] and repo.webp == held
    assert "over the" in caplog.text
    repo = _RecordingImageRepo(held)
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    previous = dataclasses.replace(space, cover_hash="old", icon_hash="old")
    await apply_space_images_from_config_change(
        "sp-x",
        meta=meta,
        previous=previous,
        cover_repo=repo if what == "cover" else None,
        icon_repo=repo if what == "icon" else None,
    )
    assert repo.sets == [] and repo.webp == held
    # At the cap: stored.
    fits = _noise_webp(64, 64)
    assert len(fits) <= cap
    repo = _RecordingImageRepo(held)
    ok = {
        f"{what}_hash": "new",
        f"{what}_webp_base64": base64.b64encode(fits).decode("ascii"),
    }
    assert await apply("sp-x", meta=ok, **{f"{what}_repo": repo})
    assert repo.sets == [fits]


@pytest.mark.parametrize(
    ("what", "cap", "dims"),
    [
        ("cover", SPACE_COVER_MAX_BYTES, (700, 500)),
        ("icon", SPACE_ICON_MAX_BYTES, (256, 256)),
    ],
)
async def test_a_released_v80_hosts_big_image_is_stored_as_a_rendition(
    stack, caplog, what, cap, dims
):
    """Rollout (owner decision 2026-11-15): a host on the released v_80
    line sends a paired member covers of up to 256 KiB. Its image over the
    cap is not refused — re-encoded here, off the event loop, and the
    rendition (within the cap) stored, at INFO. A current host's over-cap
    image is still refused, and the held one kept."""

    async def _released():
        return False

    async def _current():
        return True

    big = _noise_webp(*dims)
    assert cap < len(big) <= 256 * 1024
    meta = {
        f"{what}_hash": "new",
        f"{what}_webp_base64": base64.b64encode(big).decode("ascii"),
    }
    apply = (
        apply_space_cover_from_metadata
        if what == "cover"
        else apply_space_icon_from_metadata
    )
    repo = _RecordingImageRepo(_noise_webp(32, 32))
    with caplog.at_level(logging.INFO, logger="socialhome.services.space_service"):
        assert await apply(
            "sp-x", meta=meta, sender_caps=_released, **{f"{what}_repo": repo}
        )
    (stored,) = repo.sets
    assert len(stored) <= cap and repo.hash == "new"
    assert Image.open(io.BytesIO(stored)).format == "WEBP"
    assert "re-encoded" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # The config-change path the same way.
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    previous = dataclasses.replace(space, cover_hash="old", icon_hash="old")
    repo = _RecordingImageRepo(_noise_webp(32, 32))
    await apply_space_images_from_config_change(
        "sp-x",
        meta=meta,
        previous=previous,
        cover_repo=repo if what == "cover" else None,
        icon_repo=repo if what == "icon" else None,
        sender_caps=_released,
    )
    assert len(repo.sets) == 1 and len(repo.sets[0]) <= cap
    # From a current host: refused, the held image kept.
    held = _noise_webp(32, 32)
    repo = _RecordingImageRepo(held)
    assert not await apply(
        "sp-x", meta=meta, sender_caps=_current, **{f"{what}_repo": repo}
    )
    assert repo.sets == [] and repo.webp == held


async def test_which_senders_cap_their_space_images():
    """The released v_80 line ships images over the cap; every later build
    caps them (``MIN_FOR_CAPPED_SPACE_IMAGES`` = v_81 — v_81–v_94 are
    unreleased and ship together). An unknown version reads as the released
    line (the lenient path)."""
    fed = MagicMock()
    versions = {"v80": 80, "v81": 81, "cur": 94}

    async def _supports(iid, *, min_version):
        return versions.get(iid, 0) >= min_version

    fed.space_member_supports = _supports
    assert await sender_caps_space_images(fed, "cur") is True
    assert await sender_caps_space_images(fed, "v81") is True
    assert await sender_caps_space_images(fed, "v80") is False
    assert await sender_caps_space_images(fed, "unknown") is False
    assert await sender_caps_space_images(None, "cur") is True


async def test_allowed_post_types_federate_via_space_meta(stack):
    """The per-space post-type allow-list rides the federation metadata so a
    member household enforces the same restriction when its users compose."""
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    restricted = space.features.with_allowed_post_types({"text", "image"})
    await stack.space_svc.update_config(
        space.id, actor_username="anna", features=restricted
    )
    refreshed = await stack.space_repo.get(space.id)
    assert set(refreshed.features.allowed_post_types) == {"text", "image"}

    meta = space_metadata_for_federation(refreshed)
    assert sorted(meta["features"]["allowed_post_types"]) == ["image", "text"]

    stub = stub_space_from_metadata(
        space.id, host_instance_id=refreshed.owner_instance_id, meta=meta
    )
    assert set(stub.features.allowed_post_types) == {"text", "image"}


def test_stub_space_defaults_all_post_types_when_meta_omits_them():
    """An older sender omits ``allowed_post_types`` → the receiver defaults
    to all types allowed (the pre-federation behaviour), never an accidental
    text-only lockdown."""
    from socialhome.domain.space import _ALL_POST_TYPES
    from socialhome.services.space_service import stub_space_from_metadata

    stub = stub_space_from_metadata(
        "sp-x",
        host_instance_id="inst-h",
        meta={"name": "X", "features": {"pages": True}},
    )
    assert stub.features.allowed_post_types == _ALL_POST_TYPES


def test_federation_features_pair_roundtrips_every_wire_field():
    """CI guard for the federation send/receive pair: every field
    ``SpaceFeatures.to_wire_dict`` carries survives
    ``space_metadata_for_federation`` → ``stub_space_from_metadata``.

    Fails the moment either function drops a feature field from the wire
    (the bug that silently lost ``delegated_admin_authority`` at the
    hand-rolled federation send site). Builds a Space whose features are
    ALL non-default so a dropped field round-trips to its default and the
    per-field assert breaks.
    """
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    features = SpaceFeatures(
        calendar=False,
        todo=False,
        location=True,
        location_mode="zone_only",
        stickies=False,
        pages=False,
        gallery=False,
        bazaar=False,
        posts_access=SpaceFeatureAccess.MODERATED,
        pages_access=SpaceFeatureAccess.ADMIN_ONLY,
        stickies_access=SpaceFeatureAccess.MODERATED,
        calendar_access=SpaceFeatureAccess.ADMIN_ONLY,
        tasks_access=SpaceFeatureAccess.MODERATED,
        allow_subscriber_comment=True,
        allow_subscriber_react=True,
        delegated_admin_authority=True,
        allowed_post_types=("image", "text"),
    )
    space = Space(
        id="sp-fed",
        name="Fed",
        owner_instance_id="host-inst",
        owner_username="anna",
        identity_public_key="pk",
        config_sequence=3,
        features=features,
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )

    meta = space_metadata_for_federation(space)
    stub = stub_space_from_metadata(
        space.id, host_instance_id=space.owner_instance_id, meta=meta
    )

    # Assert per-field equality for every key to_wire_dict carries, so a
    # future drop in EITHER half of the pair fails on the missing field.
    for field_name in features.to_wire_dict():
        assert getattr(stub.features, field_name) == getattr(features, field_name), (
            f"federation pair dropped feature field {field_name!r}"
        )
    # And the whole object round-trips.
    assert stub.features == features


# ─── C1 regression: roster_sequence round-trips into stubs ───────────────
#
# Commit 469f9d9 moved roster gossip's member_version/roster_version off
# config_sequence onto a dedicated roster_sequence — but never federated
# roster_sequence into receiver stubs. stub_space_from_metadata defaulted it
# to 0, so a delegated admin's stub anchored at 0; the next
# increment_roster_sequence emitted member_version=1, BELOW every other
# household's stored member_version (anchored high from the migration
# backfill), and the version-guarded CRDT merge DROPPED it — offline-of-owner
# moderation silently never converged. These guard the round-trip.


def test_stub_anchors_roster_sequence_from_host_meta():
    """A snapshot whose host roster_sequence is high seats a stub anchored
    to that same value (not reset to 0), and re-applying a config edit
    through the same path keeps it anchored."""
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    space = Space(
        id="sp-anchor",
        name="Fam",
        owner_instance_id="host-inst",
        owner_username="anna",
        identity_public_key="pk",
        config_sequence=4,
        roster_sequence=7,
        features=SpaceFeatures(),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )

    meta = space_metadata_for_federation(space)
    # The base meta must carry roster_sequence for the round-trip.
    assert meta["roster_sequence"] == 7

    stub = stub_space_from_metadata(
        space.id, host_instance_id=space.owner_instance_id, meta=meta
    )
    assert stub.roster_sequence == 7

    # A later config edit re-seats the stub through the SAME path (the
    # _on_space_config_changed flow); the stub must stay anchored at 7.
    refreshed = stub_space_from_metadata(
        space.id, host_instance_id=space.owner_instance_id, meta=meta
    )
    assert refreshed.roster_sequence == 7


def test_stub_roster_sequence_fails_soft_to_config_sequence():
    """An older sender / pre-fix snapshot omits roster_sequence; the stub
    falls soft to config_sequence so it stays monotonically anchored above
    every historical member_version (config_sequence was the pre-commit
    gossip source)."""
    from socialhome.services.space_service import stub_space_from_metadata

    meta = {
        "name": "Old",
        "owner_username": "anna",
        "identity_public_key": "pk",
        "config_sequence": 5,
        # NB: no "roster_sequence" key — pre-fix sender.
        "space_type": "private",
        "join_mode": "invite_only",
    }
    stub = stub_space_from_metadata("sp-old", host_instance_id="host-inst", meta=meta)
    assert stub.roster_sequence == 5


async def test_anchored_stub_gossip_version_beats_other_households(stack, tmp_dir):
    """The real fix: a delegated-admin stub anchored at the host's
    roster_sequence emits a gossip version that EXCEEDS another household's
    stored member_version, so the version-guarded CRDT merge APPLIES it.

    Without the round-trip the stub anchors at 0, its bump emits version 1,
    and apply_member_event drops it as stale (member_version < current).
    """
    from socialhome.services.space_service import (
        space_metadata_for_federation,
        stub_space_from_metadata,
    )

    # Host's roster has advanced to 7 (e.g. via the migration backfill from
    # config_sequence + a few roster ops).
    host_space = Space(
        id="sp-conv",
        name="Fam",
        owner_instance_id="host-inst",
        owner_username="anna",
        identity_public_key="pk",
        config_sequence=4,
        roster_sequence=7,
        features=SpaceFeatures(),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )
    meta = space_metadata_for_federation(host_space)

    # Delegated-admin household seats the stub from that snapshot, then
    # persists it so increment_roster_sequence has a row to bump.
    stub = stub_space_from_metadata(
        host_space.id, host_instance_id=host_space.owner_instance_id, meta=meta
    )
    await stack.space_repo.save(stub)
    emitted_version = await stack.space_repo.increment_roster_sequence(stub.id)
    assert emitted_version == 8  # 7 + 1, strictly above the host's anchor

    # A DIFFERENT household holds a member of this space at member_version=7
    # (the host's last-emitted version). The delegated admin's version-8 event
    # must APPLY (not drop), converging the offline-of-owner role change.
    other_db = AsyncDatabase(tmp_dir / "other.db", batch_timeout_ms=10)
    await other_db.startup()
    # The other household also seats the space stub locally (space_remote_members
    # FKs spaces.id), seeded from the same host snapshot.
    other_space_repo = SqliteSpaceRepo(other_db, key_manager=stack.km)
    await other_space_repo.save(
        stub_space_from_metadata(
            host_space.id, host_instance_id=host_space.owner_instance_id, meta=meta
        )
    )
    remote_repo = SqliteSpaceRemoteMemberRepo(other_db)
    seeded = await remote_repo.apply_member_event(
        space_id=stub.id,
        user_id="u-bob",
        instance_id="bob-inst",
        display_name="Bob",
        user_pk="bob-pk",
        role="member",
        member_version=7,
        tombstoned=False,
    )
    assert seeded is True

    applied = await remote_repo.apply_member_event(
        space_id=stub.id,
        user_id="u-bob",
        instance_id="bob-inst",
        display_name="Bob",
        user_pk="bob-pk",
        role="admin",  # the delegated admin's offline-of-owner role change
        member_version=emitted_version,
        tombstoned=False,
    )
    assert applied is True, (
        "delegated-admin gossip version must beat the other household's "
        "stored member_version so the CRDT merge converges"
    )
    await other_db.shutdown()


# ─── §CP.F1: age gate on EVERY seating path ──────────────────────────────
#
# Regression for the bypass found in the parent+children walkthrough: the
# gate was enforced on add_member/subscribe but NOT on the invite-acceptance
# and join-request-approval seating paths, so a protected minor could still
# land in an 18+ space via a link, an invite, or an approved request.


async def _attach_cp(stack):
    cp = ChildProtectionService(
        SqliteCpRepo(stack.db),
        SqliteUserRepo(stack.db),
        EventBus(),
    )
    stack.space_svc.attach_child_protection(cp)
    return cp


async def test_age_gate_blocks_minor_on_approve_join_request(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    kid = await stack.provision_user("kid")
    cp = await _attach_cp(stack)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Adults",
        join_mode=JoinMode.REQUEST,
        space_type=SpaceType.PUBLIC,
    )
    await cp.enable_protection(
        minor_username="kid",
        declared_age=8,
        actor_user_id=anna.user_id,
    )
    # Filed while the space had no age gate (a gated one is hidden from
    # the kid, so they could not file it now) — the approve re-checks.
    req_id = await stack.space_svc.request_join(space.id, user_id=kid.user_id)
    await cp.update_space_age_gate(
        space.id,
        min_age=18,
        actor_user_id=anna.user_id,
    )
    with pytest.raises(SpacePermissionError, match="18"):
        await stack.space_svc.approve_join_request(req_id, actor_username="anna")
    assert await stack.space_repo.get_member(space.id, kid.user_id) is None


async def test_age_gate_blocks_minor_on_accept_invite_token(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    kid = await stack.provision_user("kid")
    cp = await _attach_cp(stack)
    space = await stack.space_svc.create_space(owner_username="anna", name="Adults")
    await cp.enable_protection(
        minor_username="kid",
        declared_age=8,
        actor_user_id=anna.user_id,
    )
    await cp.update_space_age_gate(
        space.id,
        min_age=18,
        actor_user_id=anna.user_id,
    )
    tok = await stack.space_svc.create_invite_token(
        space.id,
        actor_username="anna",
        uses=1,
    )
    with pytest.raises(SpacePermissionError, match="18"):
        await stack.space_svc.accept_invite_token(tok, user_id=kid.user_id)
    assert await stack.space_repo.get_member(space.id, kid.user_id) is None


async def test_age_gate_blocks_minor_on_accept_local_invite(stack):
    """Protection enabled AFTER the invite was sent must still block at
    acceptance (the invite-creation gate can't see a not-yet-minor)."""
    anna = await stack.provision_user("anna", is_admin=True)
    kid = await stack.provision_user("kid")
    cp = await _attach_cp(stack)
    space = await stack.space_svc.create_space(owner_username="anna", name="Adults")
    await cp.update_space_age_gate(
        space.id,
        min_age=18,
        actor_user_id=anna.user_id,
    )
    # Invite while 'kid' is NOT yet protected, so invite_local_user's own
    # gate doesn't fire — the acceptance gate is what must catch it.
    invitation_id = await stack.space_svc.invite_local_user(
        space.id,
        actor_username="anna",
        user_id=kid.user_id,
    )
    await cp.enable_protection(
        minor_username="kid",
        declared_age=8,
        actor_user_id=anna.user_id,
    )
    with pytest.raises(SpacePermissionError, match="18"):
        await stack.space_svc.accept_local_invite(invitation_id, user_id=kid.user_id)
    assert await stack.space_repo.get_member(space.id, kid.user_id) is None


async def test_age_gate_allows_older_minor_through_seating_paths(stack):
    """A 16-year-old minor is allowed into a 13+ space via approve — the
    gate blocks only when declared_age < min_age, on every path."""
    anna = await stack.provision_user("anna", is_admin=True)
    teen = await stack.provision_user("teen")
    cp = await _attach_cp(stack)
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="Teens",
        join_mode=JoinMode.REQUEST,
        space_type=SpaceType.PUBLIC,
    )
    await cp.enable_protection(
        minor_username="teen",
        declared_age=16,
        actor_user_id=anna.user_id,
    )
    await cp.update_space_age_gate(
        space.id,
        min_age=13,
        actor_user_id=anna.user_id,
    )
    req_id = await stack.space_svc.request_join(space.id, user_id=teen.user_id)
    member = await stack.space_svc.approve_join_request(req_id, actor_username="anna")
    assert member is not None and member.user_id == teen.user_id


async def test_can_seat_remote_stub_owner_guard(stack):
    """§D1b anti-hijack helper: a new space is seatable; re-seating by the
    same owner is fine; a different owner is refused (compared against the
    authenticated issuer, never the meta-claimed owner)."""
    from socialhome.services.space_service import (
        can_seat_remote_stub,
        stub_space_from_metadata,
    )

    await stack.provision_user("anna", is_admin=True)
    # No local row → seatable by anyone.
    assert await can_seat_remote_stub(stack.space_repo, "ghost", "host-a") is True
    # Seed a stub owned by host-a.
    await stack.space_repo.save(
        stub_space_from_metadata(
            "shared",
            host_instance_id="host-a",
            meta={"name": "S", "owner_instance_id": "host-a"},
        ),
    )
    # Same owner re-seats; a different host is refused.
    assert await can_seat_remote_stub(stack.space_repo, "shared", "host-a") is True
    assert await can_seat_remote_stub(stack.space_repo, "shared", "host-b") is False


async def test_stub_space_uses_authenticated_sender_as_owner():
    """§D1b — stub_space_from_metadata stamps the AUTHENTICATED sender
    (host_instance_id) as owner, ignoring a spoofed meta['owner_instance_id']
    so a malicious issuer can't forge the owner on a brand-new stub (which
    can_seat_remote_stub would then trust on later events)."""
    from socialhome.services.space_service import stub_space_from_metadata

    stub = stub_space_from_metadata(
        "sp-x",
        host_instance_id="real-sender",
        meta={"name": "S", "owner_instance_id": "spoofed-host"},
    )
    assert stub.owner_instance_id == "real-sender"


# ─── space_version_compat (#319 ¶5) ───────────────────────────────────────


def _member(instance_id, proto_version, *, seen, name=None):
    """Craft a RemoteInstance-like member household row."""
    from socialhome.domain.federation import RemoteInstance

    return RemoteInstance(
        id=instance_id,
        display_name=name or instance_id,
        remote_identity_pk="ab" * 32,
        key_self_to_remote="x",
        key_remote_to_self="y",
        remote_inbox_url="https://peer/inbox",
        local_inbox_id="inbox",
        proto_version=proto_version,
        capabilities_seen_at="2026-06-04T00:00:00+00:00" if seen else None,
    )


class _FakeFedRepo:
    def __init__(self, members):
        self._members = members

    async def list_instances_in_space(self, space_id):
        return list(self._members)


async def test_space_version_compat_flags_behind_member(stack):
    """A known member at v13 surfaces in behind_members with its lacking
    space features; min + lagging reflect the weakest known member."""
    from socialhome.domain.federation_capabilities import OURS

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo(
        [_member("peer-13", 13, seen=True, name="Brother's house")]
    )

    c = await stack.space_svc.space_version_compat(space.id, actor_username="anna")
    assert c.ours == OURS
    assert c.min_member_proto_version == 13
    assert c.lagging_features == (
        "Faster photo and video transfer",
        "Admin actions from other households",
        "Changes that need several admins to agree",
        "Finding a safe path through other households",
        "Admins running a space without the owner",
        "Member lists shared between households",
        "Admins changing settings while the owner is away",
        "Noticing when a path through other households breaks",
        "Joining by link without being connected",
        "Followers from other households",
        "Checking who sent a passed-on message",
        "Up-to-date member lists for every household",
        "Shared gallery albums",
        "Albums tied to their creator",
        "Posts tied to their creator",
        "Space timetables",
        "Task priority and labels",
        "Space moderators",
        "Admin-only space features",
        "Reviewing posts from other households",
        "Locking out removed admins",
        "Space reports for moderators",
        "Catching up on missed security updates",
        "Role changes from member households",
        "Shared pages without lost edits",
        "Chat in spaces",
        "Names for a space's followers",
        "Offers reach sellers in other households",
        "Questions and answers on listings",
        "Games in a space",
        "Edit photos in a space",
        "Pictures in a space for members who joined by link",
        "Pictures in a space's pages",
        "Space pictures and files checked against their hash",
        "Admins and moderators fill in missing space pictures",
        "Older space pictures arrive when you open them",
        "Reactions on space posts reach every household",
        "Poll votes count the same in every household",
        "Follow spaces with one seat on every path",
        "Space content travels as one space item",
        "Files directly between unpaired space members",
    )
    assert len(c.behind_members) == 1
    bm = c.behind_members[0]
    assert bm.instance_id == "peer-13"
    assert bm.display_name == "Brother's house"
    assert bm.proto_version == 13
    assert bm.lacking_features == (
        "Faster photo and video transfer",
        "Admin actions from other households",
        "Changes that need several admins to agree",
        "Finding a safe path through other households",
        "Admins running a space without the owner",
        "Member lists shared between households",
        "Admins changing settings while the owner is away",
        "Noticing when a path through other households breaks",
        "Joining by link without being connected",
        "Followers from other households",
        "Checking who sent a passed-on message",
        "Up-to-date member lists for every household",
        "Shared gallery albums",
        "Albums tied to their creator",
        "Posts tied to their creator",
        "Space timetables",
        "Task priority and labels",
        "Space moderators",
        "Admin-only space features",
        "Reviewing posts from other households",
        "Locking out removed admins",
        "Space reports for moderators",
        "Catching up on missed security updates",
        "Role changes from member households",
        "Shared pages without lost edits",
        "Chat in spaces",
        "Names for a space's followers",
        "Offers reach sellers in other households",
        "Questions and answers on listings",
        "Games in a space",
        "Edit photos in a space",
        "Pictures in a space for members who joined by link",
        "Pictures in a space's pages",
        "Space pictures and files checked against their hash",
        "Admins and moderators fill in missing space pictures",
        "Older space pictures arrive when you open them",
        "Reactions on space posts reach every household",
        "Poll votes count the same in every household",
        "Follow spaces with one seat on every path",
        "Space content travels as one space item",
        "Files directly between unpaired space members",
    )


async def test_space_version_compat_carries_feature_keys(stack):
    """Each label list has a parallel list of stable slugs, same order."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo(
        [_member("peer-13", 13, seen=True, name="Brother's house")]
    )

    c = await stack.space_svc.space_version_compat(space.id, actor_username="anna")
    assert c.lagging_feature_keys == tuple(space_feature_keys_missing_below(13))
    assert c.lagging_feature_keys[0] == "fast_media_transfer"
    assert len(c.lagging_feature_keys) == len(c.lagging_features)
    bm = c.behind_members[0]
    assert bm.lacking_feature_keys == tuple(space_feature_keys_missing_below(13))
    assert len(bm.lacking_feature_keys) == len(bm.lacking_features)


async def test_space_version_compat_excludes_mid_handshake_member(stack):
    """A member that has never advertised capabilities (seen_at=None) is
    excluded entirely — not counted in min, not in behind_members."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo(
        [
            _member("peer-up", 18, seen=True),
            _member("peer-mystery", 1, seen=False),
        ]
    )

    c = await stack.space_svc.space_version_compat(space.id, actor_username="anna")
    # The seen v18 member is the only counted one — phantom-nag guard
    # (peer-mystery, never-advertised, is excluded entirely). The v18
    # member legitimately lags the v_21 authenticated-route-discovery
    # space feature, so it surfaces in behind_members.
    assert c.min_member_proto_version == 18
    assert c.lagging_features == (
        "Finding a safe path through other households",
        "Admins running a space without the owner",
        "Member lists shared between households",
        "Admins changing settings while the owner is away",
        "Noticing when a path through other households breaks",
        "Joining by link without being connected",
        "Followers from other households",
        "Checking who sent a passed-on message",
        "Up-to-date member lists for every household",
        "Shared gallery albums",
        "Albums tied to their creator",
        "Posts tied to their creator",
        "Space timetables",
        "Task priority and labels",
        "Space moderators",
        "Admin-only space features",
        "Reviewing posts from other households",
        "Locking out removed admins",
        "Space reports for moderators",
        "Catching up on missed security updates",
        "Role changes from member households",
        "Shared pages without lost edits",
        "Chat in spaces",
        "Names for a space's followers",
        "Offers reach sellers in other households",
        "Questions and answers on listings",
        "Games in a space",
        "Edit photos in a space",
        "Pictures in a space for members who joined by link",
        "Pictures in a space's pages",
        "Space pictures and files checked against their hash",
        "Admins and moderators fill in missing space pictures",
        "Older space pictures arrive when you open them",
        "Reactions on space posts reach every household",
        "Poll votes count the same in every household",
        "Follow spaces with one seat on every path",
        "Space content travels as one space item",
        "Files directly between unpaired space members",
    )
    assert len(c.behind_members) == 1
    assert c.behind_members[0].instance_id == "peer-up"


async def test_space_version_compat_all_current(stack):
    """A member at OURS leaves behind_members + lagging empty."""
    from socialhome.domain.federation_capabilities import OURS

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo(
        [_member("peer-ours", OURS, seen=True)]
    )

    c = await stack.space_svc.space_version_compat(space.id, actor_username="anna")
    assert c.min_member_proto_version == OURS
    assert c.lagging_features == ()
    assert c.behind_members == ()


async def test_space_version_compat_omits_nonspace_features(stack):
    """A member at v16 is < OURS; its missing features include non-space
    surfaces (app channels v17/v18, instance resync v19, space-sync-reject
    v20 — deliberately NOT space-scoped) plus the one space surface above
    it (authenticated route discovery v21). Only the SPACE-scoped gap
    appears in lagging_features — the non-space ones are never added even
    though the member lacks them."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo([_member("peer-16", 16, seen=True)])

    c = await stack.space_svc.space_version_compat(space.id, actor_username="anna")
    assert c.min_member_proto_version == 16
    # Only the space-scoped gaps surface; non-space gaps (v17/v18/v19/v20)
    # do not.
    assert c.lagging_features == (
        "Finding a safe path through other households",
        "Admins running a space without the owner",
        "Member lists shared between households",
        "Admins changing settings while the owner is away",
        "Noticing when a path through other households breaks",
        "Joining by link without being connected",
        "Followers from other households",
        "Checking who sent a passed-on message",
        "Up-to-date member lists for every household",
        "Shared gallery albums",
        "Albums tied to their creator",
        "Posts tied to their creator",
        "Space timetables",
        "Task priority and labels",
        "Space moderators",
        "Admin-only space features",
        "Reviewing posts from other households",
        "Locking out removed admins",
        "Space reports for moderators",
        "Catching up on missed security updates",
        "Role changes from member households",
        "Shared pages without lost edits",
        "Chat in spaces",
        "Names for a space's followers",
        "Offers reach sellers in other households",
        "Questions and answers on listings",
        "Games in a space",
        "Edit photos in a space",
        "Pictures in a space for members who joined by link",
        "Pictures in a space's pages",
        "Space pictures and files checked against their hash",
        "Admins and moderators fill in missing space pictures",
        "Older space pictures arrive when you open them",
        "Reactions on space posts reach every household",
        "Poll votes count the same in every household",
        "Follow spaces with one seat on every path",
        "Space content travels as one space item",
        "Files directly between unpaired space members",
    )
    assert "Apps that work across households" not in c.lagging_features
    assert "Apps that reach the right person" not in c.lagging_features
    assert "Asking a household to send updates again" not in c.lagging_features
    assert "Fixing spaces that got out of step" not in c.lagging_features
    assert len(c.behind_members) == 1
    assert c.behind_members[0].instance_id == "peer-16"


async def test_space_version_compat_no_federation_repo(stack):
    """No federation repo wired → empty compat at OURS."""
    from socialhome.domain.federation_capabilities import OURS

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = None

    c = await stack.space_svc.space_version_compat(space.id, actor_username="anna")
    assert c.ours == OURS
    assert c.min_member_proto_version is None
    assert c.lagging_features == ()
    assert c.behind_members == ()


async def test_space_version_compat_requires_admin(stack):
    """A non-admin member is refused."""
    await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    stack.space_svc._federation_repo = _FakeFedRepo([])

    with pytest.raises(SpacePermissionError):
        await stack.space_svc.space_version_compat(space.id, actor_username="bob")


async def test_unarchive_normally_archived_space_succeeds(stack):
    """An admin-archived space (``archived_reason=None``) unarchives fine."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.archive_space(space.id, actor_username="anna")
    assert (await stack.space_repo.get(space.id)).archived is True

    await stack.space_svc.unarchive_space(space.id, actor_username="anna")
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.archived is False
    assert refreshed.archived_reason is None


async def test_unarchive_remote_terminated_space_is_rejected(stack):
    """A space that ended on its host (``archived_reason='dissolved'``) must
    not be unarchivable — it can't be revived from the member's side."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_repo.set_archived(space.id, True, reason="dissolved")

    with pytest.raises(SpacePermissionError, match="ended on its host"):
        await stack.space_svc.unarchive_space(space.id, actor_username="anna")
    # Still archived — the guard refused before applying.
    assert (await stack.space_repo.get(space.id)).archived is True


# ── Space authority key (Ed25519 seed persistence, phase 0) ──────────────────


async def test_create_space_stores_seed_matching_public_key(stack):
    """create_space persists a private seed whose signature verifies against
    the published identity_public_key (the stored private matches the public)."""
    from socialhome.crypto import sign_ed25519, verify_ed25519

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")

    seed = await stack.space_repo.get_space_seed(space.id)
    assert seed is not None
    assert len(seed) == 32

    msg = b"space-authority-test"
    sig = sign_ed25519(seed, msg)
    pub = bytes.fromhex(space.identity_public_key)
    assert verify_ed25519(pub, msg, sig)


async def test_ensure_space_seed_returns_existing(stack):
    """ensure_space_seed returns the already-stored seed for an owned space
    without minting a new one (the pubkey is unchanged)."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    stored = await stack.space_repo.get_space_seed(space.id)

    got = await stack.space_svc.ensure_space_seed(space.id)
    assert got == stored
    # identity_public_key untouched.
    assert (await stack.space_repo.get(space.id)).identity_public_key == (
        space.identity_public_key
    )


async def test_ensure_space_seed_mints_for_owned_null_seed(stack):
    """A pre-upgrade owned space (seed column NULL) gets a fresh keypair minted;
    the new pubkey replaces identity_public_key and verifies against the seed."""
    from socialhome.crypto import sign_ed25519, verify_ed25519

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    old_pub = space.identity_public_key
    # Simulate a pre-upgrade row: the private key was discarded.
    await stack.db.enqueue(
        "UPDATE spaces SET identity_private_key=NULL WHERE id=?", (space.id,)
    )
    assert await stack.space_repo.get_space_seed(space.id) is None

    seed = await stack.space_svc.ensure_space_seed(space.id)
    assert seed is not None and len(seed) == 32

    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.identity_public_key != old_pub
    sig = sign_ed25519(seed, b"x")
    assert verify_ed25519(bytes.fromhex(refreshed.identity_public_key), b"x", sig)
    # And it's now durably stored.
    assert await stack.space_repo.get_space_seed(space.id) == seed


async def test_ensure_space_seed_on_a_rotated_space_goes_through_rotation(stack):
    """F6 (v_44): members of a space whose key was already rotated pin a
    CERTIFIED key. A lost seed is re-minted by a real rotation (cert +
    bundle to members), never by silently swapping the pubkey — and without
    a wired rotation nothing is minted."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    await stack.db.enqueue(
        "UPDATE spaces SET identity_private_key=NULL, authority_key_epoch=5 WHERE id=?",
        (space.id,),
    )
    old_pub = (await stack.space_repo.get(space.id)).identity_public_key
    assert await stack.space_svc.ensure_space_seed(space.id) is None
    assert (await stack.space_repo.get(space.id)).identity_public_key == old_pub

    calls: list[str] = []

    class _Rotation:
        async def rotate(self, space_id):
            calls.append(space_id)
            await stack.space_repo.rotate_authority_key(
                space_id,
                public_key_hex=kp.public_key.hex(),
                seed=kp.private_key,
                key_epoch=6,
            )
            return 6

    kp = generate_identity_keypair()
    stack.space_svc.attach_authority_rotation(_Rotation())
    seed = await stack.space_svc.ensure_space_seed(space.id)
    assert calls == [space.id]
    assert seed == kp.private_key
    got = await stack.space_repo.get(space.id)
    assert got.identity_public_key == kp.public_key.hex()
    assert got.authority_key_epoch == 6


async def test_ensure_space_seed_never_mints_for_non_owned_space(stack):
    """A space owned by another household with a NULL seed → never mint;
    returns None (or raises) and leaves identity_public_key untouched."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    old_pub = space.identity_public_key
    # Make it a remote-owned space with no stored seed.
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='other-household',"
        " identity_private_key=NULL WHERE id=?",
        (space.id,),
    )

    result = await stack.space_svc.ensure_space_seed(space.id)
    assert result is None
    # Untouched — no fresh identity minted for a space we don't own.
    assert (await stack.space_repo.get(space.id)).identity_public_key == old_pub
    assert await stack.space_repo.get_space_seed(space.id) is None


async def test_seed_never_appears_in_federation_snapshot(stack):
    """The private seed must never leak into the federation snapshot."""
    from socialhome.services.space_service import (
        build_space_snapshot_for_federation,
    )

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    seed = await stack.space_repo.get_space_seed(space.id)
    assert seed is not None

    snap = await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
    )
    blob = repr(snap)
    assert seed.hex() not in blob
    assert "identity_private_key" not in blob
    assert "private_key" not in blob


async def test_snapshot_carries_member_versions_and_roster_version(stack):
    """The §D1b snapshot ships a roster_version + a member_version per roster
    entry (v_23) so a freshly-invited joiner starts already-converged."""
    from socialhome.repositories.space_remote_member_repo import (
        SqliteSpaceRemoteMemberRepo,
    )
    from socialhome.services.space_service import (
        build_space_snapshot_for_federation,
    )

    anna = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    remote = SqliteSpaceRemoteMemberRepo(stack.db)
    # Seat a remote member with a known member_version via the merge path.
    await remote.apply_member_event(
        space_id=space.id,
        user_id="ru1",
        instance_id="peer-x",
        display_name="R",
        user_pk=None,
        role="member",
        member_version=5,
        tombstoned=False,
    )

    snap = await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=remote,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
    )

    assert "roster_version" in snap
    assert isinstance(snap["roster_version"], int)
    roster = {r["user_id"]: r for r in snap["roster"]}
    # Local owner entry carries a member_version (0 default for a row never
    # gossiped) and the remote entry carries its merged version.
    assert "member_version" in roster[anna.user_id]
    assert roster["ru1"]["member_version"] == 5


async def test_snapshot_never_ships_the_hosts_mirrored_people_as_ours(stack):
    """A delegated admin's invite snapshot lists its OWN people on its
    instance. ``space_members`` there also holds the host's people (the
    §25.6 ``members`` sync, no ``users`` row): shipping them under our
    instance would seat the host's owner on our household at the joiner."""
    from socialhome.services.space_service import (
        build_space_snapshot_for_federation,
    )

    anna = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    await stack.db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES(?, 'u-host-owner', 'admin')",
        (space.id,),
    )
    snap = await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
    )
    assert [r["user_id"] for r in snap["roster"]] == [anna.user_id]


async def test_snapshot_mints_content_key_when_space_was_never_keyed(stack):
    """A space shared only over a mesh route may never have minted its
    per-space AES content key (live mesh posts use the per-route
    SPACE_ROUTED seal, not the content key). The §D1b handoff snapshot
    MUST mint that key before exporting it, otherwise the new member gets
    no key — leaving them unable to decrypt space content and breaking the
    §25.6 catch-up sync (whose exporter encrypts each chunk under it)."""
    from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo
    from socialhome.services.space_crypto_service import (
        KEY_SUITE_AESGCM_256,
        SpaceContentEncryption,
    )
    from socialhome.services.space_service import (
        build_space_snapshot_for_federation,
    )

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")

    key_repo = SqliteSpaceKeyRepo(stack.db)
    crypto = SpaceContentEncryption(key_repo, stack.km, own_instance_id=stack.iid)
    # Precondition: the space has no content key at all.
    assert await crypto.export_current_key(space.id) is None

    snap = await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
        space_crypto_service=crypto,
    )

    # (a) The space now HAS a content key (initialise_for_space minted it).
    exported = await crypto.export_current_key(space.id)
    assert exported is not None
    epoch, raw = exported
    assert epoch == 0
    assert len(raw) == 32  # AES-256

    # (b) The snapshot carries that key with the full suite-tagged shape.
    assert "space_content_key" in snap
    sck = snap["space_content_key"]
    assert sck["epoch"] == 0
    assert sck["key_suite"] == KEY_SUITE_AESGCM_256
    import base64

    assert base64.b64decode(sck["key_base64"]) == raw


async def test_snapshot_does_not_rotate_an_already_keyed_space(stack):
    """An already-keyed space hands off the SAME epoch on every invite —
    initialise_for_space is a no-op when a key exists, so we don't churn
    the epoch (and invalidate existing members' decryptability) just
    because a new invite snapshot was built."""
    from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo
    from socialhome.services.space_crypto_service import SpaceContentEncryption
    from socialhome.services.space_service import (
        build_space_snapshot_for_federation,
    )

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")

    key_repo = SqliteSpaceKeyRepo(stack.db)
    crypto = SpaceContentEncryption(key_repo, stack.km, own_instance_id=stack.iid)
    # Mint epoch 0, then rotate to epoch 1 so "current" is a non-zero epoch
    # and an accidental re-mint would be visibly different.
    await crypto.initialise_for_space(space.id)
    n = await crypto.rotate_epoch(space.id)
    assert n == 1

    snap = await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
        space_crypto_service=crypto,
    )

    # No rotation: the same epoch N key is handed off, not a fresh one.
    assert snap["space_content_key"]["epoch"] == 1
    assert await crypto.get_current_epoch(space.id) == 1


# ─── Delegated-admin signing-seed share — outbound (v_22) ──────────────


def _seed_share_fed(*, supports=True):
    """An AsyncMock federation service whose peer_supports + send paths
    are wired for the SPACE_ADMIN_KEY_SHARE outbound assertions."""
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import DeliveryResult

    fed = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=supports)
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(instance_id="x", ok=True)
    )
    fed.broadcast_to_space_members = AsyncMock()
    return fed


async def _wire_remote_members(stack):
    """Attach a real SqliteSpaceRemoteMemberRepo so list_admin_instances
    + role writes hit the same DB the service reads."""
    from socialhome.repositories.space_remote_member_repo import (
        SqliteSpaceRemoteMemberRepo,
    )

    repo = SqliteSpaceRemoteMemberRepo(stack.db)
    stack.space_svc._remote_members = repo
    return repo


async def test_promote_remote_admin_shares_seed_when_delegation_on(stack):
    """Promoting a remote member to ADMIN in a delegation-ON owned space
    ships SPACE_ADMIN_KEY_SHARE to that admin's household with the space's
    32-byte signing seed (b64url) + the ed25519-seed suite tag."""
    import base64

    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    fed = _seed_share_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name=None,
    )

    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role=SpaceRole.ADMIN,
    )

    # The role-changed broadcast still fires.
    fed.broadcast_to_space_members.assert_awaited()
    # The seed share went via the encrypted peer-pair path, to peer-x only.
    fed.send_with_mesh_fallback.assert_awaited_once()
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["to_instance_id"] == "peer-x"
    assert kw["event_type"] is FederationEventType.SPACE_ADMIN_KEY_SHARE
    p = kw["payload"]
    assert p["space_id"] == space.id
    assert p["seed_suite"] == "ed25519-seed"
    decoded = base64.urlsafe_b64decode(p["space_seed"])
    assert len(decoded) == 32
    # It matches the locally-stored seed.
    assert decoded == await stack.space_repo.get_space_seed(space.id)


async def test_promote_remote_admin_no_share_when_delegation_off(stack):
    """Delegation OFF → promotion still federates the role, but NO seed
    share is sent."""
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=False),
    )
    fed = _seed_share_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name=None,
    )

    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role=SpaceRole.ADMIN,
    )

    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_promote_local_admin_sends_no_seed(stack):
    """A LOCAL admin's household already holds the seed — promoting a
    local member via set_role sends no SPACE_ADMIN_KEY_SHARE."""
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    fed = _seed_share_fed()
    stack.space_svc._federation = fed
    await _wire_remote_members(stack)

    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=bob.user_id, role=SpaceRole.ADMIN
    )

    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_promote_remote_admin_skips_share_for_old_peer(stack, caplog):
    """A sub-v_22 admin household → the role still federates, but the seed
    share is SKIPPED (no send), logged at WARNING — the admin just can't
    act offline yet."""
    import logging

    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    fed = _seed_share_fed(supports=False)
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-old",
        user_id="ru1",
        user_pk=None,
        display_name=None,
    )

    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-old",
            user_id="ru1",
            role=SpaceRole.ADMIN,
        )

    fed.send_with_mesh_fallback.assert_not_awaited()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


async def test_flag_flip_distributes_seed_to_all_remote_admins(stack):
    """Flipping delegated_admin_authority False→True on an owned space
    distributes the seed to EVERY current remote admin household (once
    each), but not to remote plain members."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=False),
    )
    fed = _seed_share_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    for inst, uid, role in [
        ("peer-a", "u1", SpaceRole.ADMIN),
        ("peer-a", "u2", SpaceRole.ADMIN),  # second admin, same household
        ("peer-b", "u3", SpaceRole.ADMIN),
        ("peer-c", "u4", SpaceRole.MEMBER),  # plain member — excluded
    ]:
        await remote.add(
            space_id=space.id,
            instance_id=inst,
            user_id=uid,
            user_pk=None,
            display_name=None,
        )
        await remote.set_role(space.id, inst, uid, role)

    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(delegated_admin_authority=True),
    )

    targets = {
        c.kwargs["to_instance_id"]
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs["event_type"] is FederationEventType.SPACE_ADMIN_KEY_SHARE
    }
    assert targets == {"peer-a", "peer-b"}


async def test_flag_flip_true_to_false_sends_nothing(stack):
    """Turning delegation OFF does NOT send (already-shared seeds persist;
    deeper revocation is a later phase)."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    fed = _seed_share_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-a",
        user_id="u1",
        user_pk=None,
        display_name=None,
    )
    await remote.set_role(space.id, "peer-a", "u1", SpaceRole.ADMIN)

    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(delegated_admin_authority=False),
    )

    shares = [
        c
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_ADMIN_KEY_SHARE
    ]
    assert shares == []


# ─── Space roster gossip — outbound (v_23) ─────────────────────────────


def _roster_gossip_fed():
    """AsyncMock federation service wired for the roster-gossip broadcast
    assertions (broadcast_to_space_members captures every gossip call)."""
    from unittest.mock import AsyncMock

    fed = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=True)
    fed.broadcast_to_space_members = AsyncMock()
    return fed


def _gossip_calls(fed, event_type):
    """Filter broadcast_to_space_members calls down to one event type."""
    return [
        c
        for c in fed.broadcast_to_space_members.await_args_list
        if c.args[1] is event_type
    ]


async def test_subscriber_roster_gossip_is_gated_on_v30(stack):
    """A ``subscriber`` role is not STORABLE below v_30: the receiver's
    ``space_remote_members.role`` CHECK rejects it and takes the whole
    roster mutation down with it — tombstone included, unhealable
    because the version guard drops the retry at the same
    ``member_version``. So a follower's roster event is gated on
    ``MIN_FOR_REMOTE_SUBSCRIBER_ROLE``, not on the roster-gossip floor:
    a sub-v_30 household keeps the pre-v_30 view instead of losing the
    event that carried one.
    """
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.federation_capabilities import FederationCapability

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    await stack.space_svc.follow_space(bob.user_id, space.id)
    # Subscribing does not gossip; removing the follower does — and that
    # LEFT is the event carrying role='subscriber' on the wire.
    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    left = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT)
    assert len(left) == 1
    assert left[0].args[2]["role"] == "subscriber"
    assert (
        left[0].kwargs.get("min_proto_version")
        == FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE
    )


async def test_add_member_broadcasts_signed_joined(stack):
    """Seating a local member broadcasts a SPACE_MEMBER_JOINED to member
    households, gated on the roster-gossip capability, with a payload that
    carries a monotonic member_version + a valid authority signature."""
    from socialhome.crypto import verify_ed25519
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.federation_capabilities import FederationCapability
    from socialhome.services.space_crypto_service import (
        authority_signing_bytes,
        strip_authority_sig_fields,
    )

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    joined = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)
    assert len(joined) == 1
    call = joined[0]
    assert call.args[0] == space.id
    # Gated on the roster-gossip capability.
    assert (
        call.kwargs.get("min_proto_version")
        == FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP
    )
    p = call.args[2]
    assert p["space_id"] == space.id
    assert p["user_id"] == bob.user_id
    assert p["instance_id"] == stack.iid
    assert p["role"] == "member"
    assert isinstance(p["member_version"], int) and p["member_version"] >= 1
    assert "roster_version" in p
    # Authority signature verifies against the space's public key, over the
    # payload with the two sig fields stripped.
    space_row = await stack.space_repo.get(space.id)
    pub = bytes.fromhex(space_row.identity_public_key)
    from socialhome.crypto import b64url_decode

    sig = b64url_decode(p["authority_sig"])
    bare = strip_authority_sig_fields(p)
    msg = authority_signing_bytes(
        event_type=FederationEventType.SPACE_MEMBER_JOINED.value,
        space_id=space.id,
        payload=bare,
    )
    assert verify_ed25519(pub, msg, sig) is True


async def test_remove_member_broadcasts_signed_left(stack):
    """Removing a local member broadcasts a SPACE_MEMBER_LEFT gossip."""
    from socialhome.domain.federation import FederationEventType

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    left = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT)
    assert len(left) == 1
    p = left[0].args[2]
    assert p["space_id"] == space.id
    assert p["user_id"] == bob.user_id
    assert p["authority_sig"]


async def test_member_version_is_monotonic_across_emits(stack):
    """Two roster mutations for the same user emit strictly increasing
    member_version values (the convergence-merge ordering source)."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=bob.user_id, role=SpaceRole.ADMIN
    )

    joined = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)
    assert len(joined) == 2  # add + role-change both emit JOINED
    v1 = joined[0].args[2]["member_version"]
    v2 = joined[1].args[2]["member_version"]
    assert v2 > v1
    # The role-change JOINED carries the new role (upsert semantics).
    assert joined[1].args[2]["role"] == SpaceRole.ADMIN


async def test_set_remote_member_role_broadcasts_joined(stack):
    """Changing a remote member's role broadcasts a SPACE_MEMBER_JOINED gossip
    carrying the new role (the join event doubles as the role upsert)."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role=SpaceRole.ADMIN,
    )

    joined = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)
    assert len(joined) == 1
    p = joined[0].args[2]
    assert p["user_id"] == "ru1"
    assert p["instance_id"] == "peer-x"
    assert p["role"] == SpaceRole.ADMIN


async def test_set_remote_member_role_does_not_bump_config_sequence(stack):
    """A remote role change is a ROSTER mutation — config_sequence must stay
    put (decoupled), while roster_sequence advances via the gossip."""
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    before = await stack.space_repo.get(space.id)
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role=SpaceRole.ADMIN,
    )

    after = await stack.space_repo.get(space.id)
    assert after.config_sequence == before.config_sequence
    assert after.roster_sequence == before.roster_sequence + 1


async def test_ban_does_not_bump_config_sequence(stack):
    """A ban is a ROSTER mutation — config_sequence stays put; the LEFT gossip
    advances roster_sequence."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    before = await stack.space_repo.get(space.id)

    await stack.space_svc.ban(space.id, actor_username="anna", user_id=b.user_id)

    after = await stack.space_repo.get(space.id)
    assert after.config_sequence == before.config_sequence
    assert after.roster_sequence == before.roster_sequence + 1


async def test_unban_does_not_bump_config_or_roster_sequence(stack):
    """Unban clears a host-local ban flag only — neither counter advances and
    no roster gossip fires (the ban list never lived on stubs)."""
    from socialhome.domain.federation import FederationEventType

    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.space_svc.ban(space.id, actor_username="anna", user_id=b.user_id)
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    before = await stack.space_repo.get(space.id)

    await stack.space_svc.unban(space.id, actor_username="anna", user_id=b.user_id)

    after = await stack.space_repo.get(space.id)
    assert after.config_sequence == before.config_sequence
    assert after.roster_sequence == before.roster_sequence
    assert _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED) == []
    assert _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT) == []


async def test_update_config_still_bumps_config_sequence(stack):
    """A real config edit MUST still advance config_sequence (unchanged
    behaviour) and must NOT advance roster_sequence."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    before = await stack.space_repo.get(space.id)

    await stack.space_svc.update_config(space.id, actor_username="anna", name="Renamed")

    after = await stack.space_repo.get(space.id)
    assert after.config_sequence == before.config_sequence + 1
    assert after.roster_sequence == before.roster_sequence


async def test_config_sequence_parity_across_role_change(stack):
    """The lag fix: a member stub mirrors the host's config_sequence; a role
    change no longer bumps it, so a subsequent config edit increments from the
    SHARED base (no collision)."""
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )
    # Member stub starts at parity with the host's config_sequence.
    host_before = (await stack.space_repo.get(space.id)).config_sequence
    member_stub_config_seq = host_before  # simulated stub mirror

    # Owner promotes the remote admin — pre-fix this bumped config_sequence,
    # leaving the member stub behind. Now it does not.
    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role=SpaceRole.ADMIN,
    )
    host_after_role = (await stack.space_repo.get(space.id)).config_sequence
    assert host_after_role == member_stub_config_seq  # still in parity

    # The (now-admin) member's offline config edit increments from the shared
    # base — the host's next edit lands at the same next value, no collision.
    member_edit_seq = member_stub_config_seq + 1
    host_edit_seq = host_after_role + 1
    assert member_edit_seq == host_edit_seq


async def test_remove_remote_member_broadcasts_left(stack):
    """Kicking a remote member broadcasts a SPACE_MEMBER_LEFT gossip."""
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import DeliveryResult, FederationEventType

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(instance_id="peer-x", ok=True)
    )
    stack.space_svc._federation = fed
    from unittest.mock import MagicMock

    # ``revoke_space_session_if_orphaned`` runs at the end of the kick and
    # reads this row; a manual (QR-paired) peer is left alone.
    stack.space_svc._federation_repo = MagicMock()
    stack.space_svc._federation_repo.get_instance = AsyncMock(return_value=None)
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    await stack.space_svc.remove_remote_member(
        space.id, actor_username="anna", instance_id="peer-x", user_id="ru1"
    )

    left = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT)
    assert len(left) == 1
    p = left[0].args[2]
    assert p["user_id"] == "ru1"
    assert p["instance_id"] == "peer-x"


async def test_a_follower_household_is_kicked_like_any_member(stack):
    """Revocation is why a Follower household gets a real
    ``space_remote_members`` row rather than a bare ``space_instances``
    entry: the kick is keyed on (space_id, instance_id, user_id) FROM that
    table. The seat is tombstoned, the household drops out of the
    broadcast set, and — it being a link-joined ``space_session`` peer with
    no other shared space — its seat is revoked on the way out.
    """
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.domain.federation import (
        DeliveryResult,
        FederationEventType,
    )

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(instance_id="peer-fan", ok=True)
    )
    fed.send_event = AsyncMock()
    stack.space_svc._federation = fed
    # A §D2b link-joined seat: the one the kick has to tear down.
    fed_repo = MagicMock()
    fed_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(source=InstanceSource.SPACE_SESSION)
    )
    stack.space_svc._federation_repo = fed_repo
    purger = SimpleNamespace(purge=AsyncMock())
    stack.space_svc.attach_instance_purger(purger)

    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-fan",
        user_id="ru-fan",
        user_pk=None,
        display_name="Fan",
    )
    await remote.set_role(space.id, "peer-fan", "ru-fan", "subscriber")
    await stack.space_repo.add_space_instance(space.id, "peer-fan")
    seated = await remote.get(space.id, "peer-fan", "ru-fan")
    assert seated is not None and seated.role == "subscriber"

    await stack.space_svc.remove_remote_member(
        space.id,
        actor_username="anna",
        instance_id="peer-fan",
        user_id="ru-fan",
    )

    assert await remote.get(space.id, "peer-fan", "ru-fan") is None
    assert "peer-fan" not in await stack.space_repo.list_member_instances(space.id)
    left = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT)
    assert len(left) == 1
    assert left[0].args[2]["role"] == "subscriber"
    # Last shared space gone → the space-scoped seat loses its reason to
    # exist and its session keys go with it.
    # Through the shared purge, so the seat's outbox + mesh hints go too.
    purger.purge.assert_awaited_once_with("peer-fan")


async def test_space_session_cleanup_without_a_purger_drops_nothing(stack):
    """Unwired, the seat is never dropped by a bare row delete that would
    leave its queued envelopes behind."""
    from unittest.mock import MagicMock

    fed_repo = MagicMock()
    fed_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(source=InstanceSource.SPACE_SESSION)
    )
    fed_repo.delete_instance = AsyncMock()
    stack.space_svc._federation_repo = fed_repo
    assert (
        await stack.space_svc.revoke_space_session_if_orphaned("peer-z", notify=False)
        is False
    )
    fed_repo.delete_instance.assert_not_awaited()


async def test_no_seed_skips_gossip_gracefully(stack):
    """A space we don't own (no signing seed) skips signing + gossip rather
    than crashing — falls back to today's host-only behaviour."""
    from socialhome.domain.federation import FederationEventType

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    # Simulate a non-owned space (seed NULL + owner elsewhere) so
    # ensure_space_seed returns None and the gossip emit must no-op.
    await stack.db.enqueue(
        "UPDATE spaces SET identity_private_key=NULL, owner_instance_id=? WHERE id=?",
        ("some-other-host", space.id),
    )
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    # add_member requires admin; anna is still owner_username locally so the
    # guard passes — the gossip emit is what must no-op.
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )

    assert _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED) == []


# ─── Membership ops offline-of-owner — delegated-admin gate (Phase 3) ──────


def _invite_fed():
    """AsyncMock federation service wired for invite + gossip assertions.

    ``send_with_mesh_fallback`` (used by ``_send_invite_envelope``) returns a
    successful DeliveryResult; ``broadcast_to_space_members`` captures the
    authority gossip; ``peer_supports`` is True so the gossip isn't gated out.
    """
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.domain.federation import DeliveryResult

    fed = AsyncMock()
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(instance_id="peer", ok=True)
    )
    fed.broadcast_to_space_members = AsyncMock()
    fed.peer_supports = AsyncMock(return_value=True)
    fed.space_member_supports = AsyncMock(return_value=True)
    # A plain attribute on the real service (bytes). Left to AsyncMock it is
    # an AsyncMock, so ``own_identity_pk.hex()`` put an un-awaited coroutine
    # into the invite payload instead of the host key.
    fed.own_identity_pk = b"\x11" * 32
    return fed, MagicMock()


async def _make_delegated_admin_space(stack, *, delegation: bool):
    """Seat a local ADMIN of a space whose owner household is REMOTE.

    Builds the offline-of-owner shape: create the space locally (mints a real
    Ed25519 seed + matching pubkey), then flip ``owner_instance_id`` to a
    remote host and ``delegated_admin_authority`` to ``delegation``. The local
    actor ``"admin"`` is seated as a non-owner ADMIN; the stored seed stays put
    so ``ensure_space_seed`` returns it (delegated key-share simulated).

    Returns the reloaded :class:`Space`.
    """
    from socialhome.domain.space import SpaceMember, SpaceRole

    admin = await stack.provision_user("deladmin")
    space = await stack.space_svc.create_space(owner_username="deladmin", name="S")
    # The owner is actually a remote household; we are a delegated admin.
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id=?, delegated_admin_authority=? WHERE id=?",
        ("remote-owner-host", int(delegation), space.id),
    )
    # Re-seat the local actor as a non-owner ADMIN (create_space made them OWNER).
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id,
            user_id=admin.user_id,
            role=SpaceRole.ADMIN,
            joined_at="2026-01-01T00:00:00+00:00",
        )
    )
    reloaded = await stack.space_repo.get(space.id)
    # Sanity: we hold the seed (Phase-1 share simulated) but are not the host.
    assert await stack.space_repo.get_space_seed(space.id) is not None
    assert reloaded.owner_instance_id != stack.iid
    return reloaded


async def test_offline_owner_delegated_admin_invite_works(stack):
    """A non-owner ADMIN who holds the seed in a delegation-ON space can invite
    a remote user (owner offline) — the invite envelope ships the content key,
    and the seat-time JOINED gossip is authority-signed (verifies against the
    space pubkey)."""
    from unittest.mock import AsyncMock

    from socialhome.crypto import b64url_decode
    from socialhome.domain.federation import FederationEventType
    from socialhome.services.space_crypto_service import verify_authority_event

    space = await _make_delegated_admin_space(stack, delegation=True)
    fed, fed_repo = _invite_fed()
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=(await _wire_remote_members(stack)),
    )
    # Attach a crypto service so the snapshot embeds the content key — the
    # delegated admin holds it (Phase-1) and hands it to the invitee.
    crypto = AsyncMock()
    crypto.export_current_key = AsyncMock(return_value=(7, bytes(range(32))))
    stack.space_svc.attach_space_crypto_service(crypto)

    token = await stack.space_svc.invite_remote_user(
        space.id,
        actor_username="deladmin",
        invitee_instance_id="peer",
        invitee_user_id="bob",
    )
    assert token
    # The invite envelope was sent and carries the content key in space_meta.
    fed.send_with_mesh_fallback.assert_awaited_once()
    payload = fed.send_with_mesh_fallback.await_args.kwargs["payload"]
    assert payload["invitee_user_id"] == "bob"
    assert payload["invite_token"] == token
    meta = payload["space_meta"]
    # build_space_snapshot_for_federation embeds the current content key.
    assert "space_content_key" in meta
    assert meta["space_content_key"]["epoch"] == 7

    # Now the host-side accept seats the member and gossips a SIGNED JOINED.
    await stack.space_svc.broadcast_remote_member_joined(
        space.id,
        instance_id="peer",
        user_id="bob",
        user_pk=None,
        display_name="Bob",
    )
    joined = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)
    assert len(joined) == 1
    p = joined[0].args[2]
    assert p["user_id"] == "bob"
    pub = bytes.fromhex((await stack.space_repo.get(space.id)).identity_public_key)
    assert (
        verify_authority_event(
            event_type=FederationEventType.SPACE_MEMBER_JOINED.value,
            space_id=space.id,
            payload={
                k: v
                for k, v in p.items()
                if k not in ("authority_sig", "authority_sig_suite")
            },
            authority_sig=p["authority_sig"],
            authority_sig_suite=p["authority_sig_suite"],
            space_public_key=pub,
        )
        is True
    )
    # Belt-and-suspenders: the b64url sig decodes to a 64-byte Ed25519 sig.
    assert len(b64url_decode(p["authority_sig"])) == 64


async def test_offline_owner_delegated_admin_invite_gated_when_off(stack):
    """The SAME non-owner ADMIN in a delegation-OFF space cannot mint locally —
    instead the invite is FORWARDED to the host as an owner-approval request
    (Phase 6). ``invite_remote_user`` returns "" and a SPACE_REMOTE_ADMIN_ACTION
    with action="invite" + the invitee params was sent to the host. No local
    SPACE_PRIVATE_INVITE envelope is minted here."""
    from socialhome.domain.federation import FederationEventType

    space = await _make_delegated_admin_space(stack, delegation=False)
    fed, fed_repo = _invite_fed()
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=(await _wire_remote_members(stack)),
    )

    token = await stack.space_svc.invite_remote_user(
        space.id,
        actor_username="deladmin",
        invitee_instance_id="peer",
        invitee_user_id="bob",
    )
    # No local token minted — the invite was forwarded for owner approval.
    assert token == ""
    fed.send_with_mesh_fallback.assert_awaited_once()
    call = fed.send_with_mesh_fallback.await_args
    assert call.kwargs["event_type"] is (FederationEventType.SPACE_REMOTE_ADMIN_ACTION)
    assert call.kwargs["to_instance_id"] == "remote-owner-host"
    payload = call.kwargs["payload"]
    assert payload["action"] == "invite"
    assert payload["params"] == {
        "invitee_instance_id": "peer",
        "invitee_user_id": "bob",
    }
    assert payload["space_id"] == space.id


async def test_owner_invite_unaffected_by_flag(stack):
    """The OWNING household can invite regardless of the flag (OFF and ON)."""

    async def _owner_can_invite(delegation: bool):
        await stack.provision_user("anna")
        space = await stack.space_svc.create_space(owner_username="anna", name="S")
        await stack.db.enqueue(
            "UPDATE spaces SET delegated_admin_authority=? WHERE id=?",
            (int(delegation), space.id),
        )
        fed, fed_repo = _invite_fed()
        stack.space_svc.attach_federation(
            federation_service=fed,
            federation_repo=fed_repo,
            remote_member_repo=(await _wire_remote_members(stack)),
        )
        token = await stack.space_svc.invite_remote_user(
            space.id,
            actor_username="anna",
            invitee_instance_id="peer",
            invitee_user_id="bob",
        )
        assert token
        fed.send_with_mesh_fallback.assert_awaited_once()

    await _owner_can_invite(delegation=False)
    await _owner_can_invite(delegation=True)


async def test_offline_seated_owner_converges_via_admin_gossip(stack):
    """An OWNER household that was offline at seat-time applies the delegated
    admin's authority-signed SPACE_MEMBER_JOINED on receipt and ends with the
    new member in its roster — even though it never processed the accept."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from socialhome.crypto import generate_space_keypair
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import (
        JoinMode,
        Space,
        SpaceFeatures,
        SpaceType,
    )
    from socialhome.federation.private_invite_handler import (
        PrivateSpaceInviteHandler,
    )
    from socialhome.repositories.space_remote_member_repo import (
        SqliteSpaceRemoteMemberRepo,
    )
    from socialhome.services.space_crypto_service import (
        sign_authority_event,
        strip_authority_sig_fields,
    )

    # The owner household holds the space with its public key (it IS the host).
    kp = generate_space_keypair()
    space_id = "sp-converge"
    await stack.space_repo.save(
        Space(
            id=space_id,
            name="S",
            owner_instance_id=stack.iid,  # owner = this household
            owner_username="anna",
            identity_public_key=kp.public_key.hex(),
            config_sequence=0,
            features=SpaceFeatures(delegated_admin_authority=True),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    remote = SqliteSpaceRemoteMemberRepo(stack.db)
    handler = PrivateSpaceInviteHandler(
        bus=AsyncMock(),
        space_repo=stack.space_repo,
        remote_member_repo=remote,
    )

    # The delegated admin (a DIFFERENT household) signs a JOINED with the seed.
    bare = {
        "space_id": space_id,
        "user_id": "bob",
        "instance_id": "invitee-host",
        "display_name": "Bob",
        "user_pk": None,
        "role": "member",
        "member_version": 7,
        "roster_version": 7,
    }
    signed = sign_authority_event(
        event_type=FederationEventType.SPACE_MEMBER_JOINED.value,
        space_id=space_id,
        payload=strip_authority_sig_fields(bare),
        space_seed=kp.private_key,
    )
    event = SimpleNamespace(
        event_type=FederationEventType.SPACE_MEMBER_JOINED,
        payload={**bare, **signed},
        from_instance="delegated-admin-host",  # NOT the owner — relayed
        space_id=space_id,
    )

    # Owner was offline at seat-time: it never saw the accept. It now receives
    # the admin's gossip and converges.
    assert await remote.get(space_id, "invitee-host", "bob") is None
    await handler._on_space_member_joined(event)
    seated = await remote.get(space_id, "invitee-host", "bob")
    assert seated is not None
    assert seated.member_version == 7
    assert seated.tombstoned is False


async def test_delegated_no_seed_gossip_warns(stack, caplog):
    """A delegation-ON space whose host isn't us but for which we hold no seed
    is an anomaly (Phase-1 share missing) — the gossip skip is logged at
    WARNING (still graceful, no crash, no broadcast)."""
    import logging

    from socialhome.domain.federation import FederationEventType

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    # Delegation ON, owner is REMOTE, and we hold NO seed — the anomaly.
    await stack.db.enqueue(
        "UPDATE spaces SET identity_private_key=NULL, owner_instance_id=?, "
        "delegated_admin_authority=1 WHERE id=?",
        ("remote-owner-host", space.id),
    )
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        await stack.space_svc.add_member(
            space.id, actor_username="anna", user_id=bob.user_id
        )

    # No gossip broadcast (graceful skip), but a diagnosable WARNING fired.
    assert _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED) == []
    assert any(
        r.levelno == logging.WARNING and space.id in r.getMessage()
        for r in caplog.records
    )


async def test_owned_no_seed_gossip_stays_silent(stack, caplog):
    """For an owner-local space with no seed the skip stays silent (today's
    behaviour) — the WARNING is reserved for the delegated anomaly."""
    import logging

    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    # Non-owned + delegation OFF → no warning expected (the silent fallback).
    await stack.db.enqueue(
        "UPDATE spaces SET identity_private_key=NULL, owner_instance_id=? WHERE id=?",
        ("remote-owner-host", space.id),
    )
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed

    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        await stack.space_svc.add_member(
            space.id, actor_username="anna", user_id=bob.user_id
        )

    assert not any(
        r.levelno == logging.WARNING and "no signing seed" in r.getMessage()
        for r in caplog.records
    )


# ─── Phase 6a — owner-approval gate for SPACE_REMOTE_ADMIN_ACTION ──────────


async def _host_space_with_remote_admin(stack, *, delegation, admin=True):
    """Host-owned space + a remote member seated on instance-A.

    ``delegation`` flips ``delegated_admin_authority``; ``admin`` decides
    whether the remote actor is seated as an admin (vs a plain member)."""
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("alicehost")
    space = await stack.space_svc.create_space(
        owner_username="alicehost",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=delegation),
    )
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="instance-A",
        user_id="u-admin",
        user_pk=None,
        display_name=None,
    )
    if admin:
        await remote.set_role(space.id, "instance-A", "u-admin", SpaceRole.ADMIN)
    return space


async def test_remote_admin_action_executes_when_delegation_on(stack):
    """Delegation ON + a valid remote admin → EXECUTED and the action ran."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="update_config",
        params={"name": "From Remote Admin"},
    )
    assert outcome is RemoteAdminOutcome.EXECUTED
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.name == "From Remote Admin"


async def test_a_forwarded_ban_never_names_the_owner_households_people(stack):
    """P7b Fable re-review I-A: on the host, a remote admin's forwarded
    ``ban`` / ``unban`` naming one of the owner household's people (not only
    the owner) is refused — only the owner decides about its own people."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    spouse = await stack.provision_user("ownerspouse")
    await stack.space_svc.add_member(
        space.id, actor_username="alicehost", user_id=spouse.user_id, role="member"
    )
    unseated = await stack.provision_user("ownerkid")
    for uid in (spouse.user_id, unseated.user_id):
        outcome = await stack.space_svc.apply_remote_admin_action(
            space.id,
            actor_instance_id="instance-A",
            actor_user_id="u-admin",
            action="ban",
            params={"user_id": uid},
        )
        assert outcome is RemoteAdminOutcome.DROPPED
        assert await stack.space_repo.is_banned(space.id, uid) is False
    assert await stack.space_repo.get_member(space.id, spouse.user_id) is not None
    # The owner bans one of them; the admin can't lift it either.
    await stack.space_svc.ban(
        space.id, actor_username="alicehost", user_id=unseated.user_id
    )
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="unban",
        params={"user_id": unseated.user_id},
    )
    assert outcome is RemoteAdminOutcome.DROPPED
    assert await stack.space_repo.is_banned(space.id, unseated.user_id) is True
    # Another household's person is still the admin's to ban.
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="ban",
        params={"user_id": "u-stranger"},
    )
    assert outcome is RemoteAdminOutcome.EXECUTED


async def test_a_forwarded_ban_of_an_unseated_person_or_household_lands(stack):
    """Owner fork B: a forwarded ban names someone with no seat here (a
    household that only asked to join, a person who already left) — it
    lands on the host; the owner household stays refused."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    for params in ({"user_id": "u-gone"}, {"instance_id": "h-asking"}):
        outcome = await stack.space_svc.apply_remote_admin_action(
            space.id,
            actor_instance_id="instance-A",
            actor_user_id="u-admin",
            action="ban",
            params=params,
        )
        assert outcome is RemoteAdminOutcome.EXECUTED, params
    assert await stack.space_repo.is_banned(space.id, "u-gone") is True
    assert await stack.space_repo.is_household_banned(space.id, "h-asking") is True
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="ban",
        params={"instance_id": space.owner_instance_id},
    )
    assert outcome is RemoteAdminOutcome.DROPPED
    assert (
        await stack.space_repo.is_household_banned(space.id, space.owner_instance_id)
        is False
    )


async def test_the_owners_re_ban_makes_the_ban_the_owners(stack):
    """P7b Fable re-review I-B: an admin banned X first; the owner bans X
    too — the ban is now the owner's, so the admin can no longer lift it."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="ban",
        params={"user_id": "u-x"},
    )
    assert await stack.space_repo.ban_banned_by(space.id, user_id="u-x") == "u-admin"
    await stack.space_svc.ban(space.id, actor_username="alicehost", user_id="u-x")
    owner = await stack.space_svc.owner_user_id(space)
    assert await stack.space_repo.ban_banned_by(space.id, user_id="u-x") == owner
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="unban",
        params={"user_id": "u-x"},
    )
    assert outcome is RemoteAdminOutcome.DROPPED
    assert await stack.space_repo.is_banned(space.id, "u-x") is True


async def test_remote_admin_action_needs_approval_when_delegation_off(stack):
    """Delegation OFF + a valid remote admin → NEEDS_OWNER_APPROVAL and the
    action did NOT run (config unchanged)."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=False)
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="update_config",
        params={"name": "Should Not Apply"},
    )
    assert outcome is RemoteAdminOutcome.NEEDS_OWNER_APPROVAL
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.name == "S"


async def test_remote_admin_action_dropped_for_non_admin(stack):
    """A non-admin remote actor → DROPPED with no execution, regardless of
    the delegation flag."""
    from socialhome.domain.space import RemoteAdminOutcome

    for delegation in (True, False):
        space = await _host_space_with_remote_admin(
            stack, delegation=delegation, admin=False
        )
        outcome = await stack.space_svc.apply_remote_admin_action(
            space.id,
            actor_instance_id="instance-A",
            actor_user_id="u-admin",
            action="update_config",
            params={"name": "Hacked"},
        )
        assert outcome is RemoteAdminOutcome.DROPPED
        refreshed = await stack.space_repo.get(space.id)
        assert refreshed.name == "S"


async def test_remote_admin_action_dropped_when_not_hosted_here(stack):
    """A space hosted on another household → DROPPED, even with a seated
    admin and delegation ON."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id=? WHERE id=?",
        ("some-other-household", space.id),
    )
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="archive",
        params={},
    )
    assert outcome is RemoteAdminOutcome.DROPPED
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.archived is False


async def test_apply_approved_admin_action_runs_as_owner(stack):
    """apply_approved_admin_action executes the held action as the owner on a
    hosted space (the owner-approval gate is assumed already passed)."""
    victim = await stack.provision_user("victimlocal")
    space = await _host_space_with_remote_admin(stack, delegation=False)
    await stack.space_svc.add_member(
        space.id, actor_username="alicehost", user_id=victim.user_id, role="member"
    )
    await stack.space_svc.apply_approved_admin_action(
        space.id,
        action="ban",
        params={"user_id": victim.user_id, "reason": "approved"},
    )
    assert await stack.space_repo.get_member(space.id, victim.user_id) is None
    assert await stack.space_repo.is_banned(space.id, victim.user_id) is True


async def test_apply_approved_admin_action_noop_when_not_hosted_here(stack):
    """apply_approved_admin_action is a no-op when the space is not hosted
    here — it never runs the action against a non-authoritative stub."""
    victim = await stack.provision_user("victimlocal")
    space = await _host_space_with_remote_admin(stack, delegation=False)
    await stack.space_svc.add_member(
        space.id, actor_username="alicehost", user_id=victim.user_id, role="member"
    )
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id=? WHERE id=?",
        ("some-other-household", space.id),
    )
    await stack.space_svc.apply_approved_admin_action(
        space.id,
        action="ban",
        params={"user_id": victim.user_id},
    )
    # Member still present, not banned — the no-op held.
    assert await stack.space_repo.get_member(space.id, victim.user_id) is not None
    assert await stack.space_repo.is_banned(space.id, victim.user_id) is False


async def test_remote_admin_update_config_cannot_flip_delegation_flag(stack):
    """H1: a forwarded update_config that flips delegated_admin_authority must
    NOT change the owner-only flag, even with delegation ON (self-authorized).
    A benign field in the same edit still applies, proving the edit ran."""
    from socialhome.domain.space import RemoteAdminOutcome, SpaceFeatures

    space = await _host_space_with_remote_admin(stack, delegation=True)
    assert space.features.delegated_admin_authority is True
    # The wire tries to REVOKE delegation (True -> False) while also changing
    # a benign feature (calendar_enabled) and the name.
    wire = SpaceFeatures(delegated_admin_authority=False, location=True).to_wire_dict()
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="update_config",
        params={"name": "Benign Rename", "features": wire},
    )
    assert outcome is RemoteAdminOutcome.EXECUTED
    refreshed = await stack.space_repo.get(space.id)
    # The owner-only flag is pinned to its current value, NOT the wire's.
    assert refreshed.features.delegated_admin_authority is True
    # …but the rest of the edit applied.
    assert refreshed.name == "Benign Rename"
    assert refreshed.features.location is True


async def test_approved_admin_update_config_cannot_flip_delegation_flag(stack):
    """H1 (OFF -> owner-approved path): an approved forwarded update_config
    carrying a flipped delegated_admin_authority leaves the flag unchanged."""
    from socialhome.domain.space import SpaceFeatures

    space = await _host_space_with_remote_admin(stack, delegation=False)
    assert space.features.delegated_admin_authority is False
    # The wire tries to GRANT delegation (False -> True).
    wire = SpaceFeatures(delegated_admin_authority=True, location=True).to_wire_dict()
    await stack.space_svc.apply_approved_admin_action(
        space.id,
        action="update_config",
        params={"name": "Approved Rename", "features": wire},
    )
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.features.delegated_admin_authority is False
    assert refreshed.name == "Approved Rename"
    assert refreshed.features.location is True


async def test_remote_admin_action_unknown_action_dropped(stack):
    """H2: a non-forwardable action (e.g. dissolve) is DROPPED at the door for
    both delegation states — never NEEDS_OWNER_APPROVAL or EXECUTED — and ON
    causes no mutation."""
    from socialhome.domain.space import RemoteAdminOutcome

    for delegation in (True, False):
        space = await _host_space_with_remote_admin(stack, delegation=delegation)
        outcome = await stack.space_svc.apply_remote_admin_action(
            space.id,
            actor_instance_id="instance-A",
            actor_user_id="u-admin",
            action="dissolve",
            params={},
        )
        assert outcome is RemoteAdminOutcome.DROPPED
        refreshed = await stack.space_repo.get(space.id)
        assert refreshed.name == "S"
        assert refreshed.archived is False


async def test_invite_is_a_forwardable_admin_action():
    """ "invite" must be in the forwardable allow-list so a forwarded invite is
    not DROPPED at the host's door."""
    from socialhome.services.space_service import SpaceService

    assert "invite" in SpaceService._FORWARDABLE_ADMIN_ACTIONS


async def test_remote_admin_invite_needs_approval_when_delegation_off(stack):
    """Host side: a forwarded invite from a remote admin in a delegation-OFF
    space → NEEDS_OWNER_APPROVAL and NO SPACE_PRIVATE_INVITE was minted."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=False)
    fed, fed_repo = _invite_fed()
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=(await _wire_remote_members(stack)),
    )
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="invite",
        params={"invitee_instance_id": "peer", "invitee_user_id": "bob"},
    )
    assert outcome is RemoteAdminOutcome.NEEDS_OWNER_APPROVAL
    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_remote_admin_invite_executes_when_delegation_on(stack):
    """Host side: a forwarded invite from a remote admin in a delegation-ON
    space → EXECUTED and a SPACE_PRIVATE_INVITE was sent to the invitee, run as
    owner (no re-entry into the OFF forward branch)."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    fed, fed_repo = _invite_fed()
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=(await _wire_remote_members(stack)),
    )
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="invite",
        params={"invitee_instance_id": "peer", "invitee_user_id": "bob"},
    )
    assert outcome is RemoteAdminOutcome.EXECUTED
    fed.send_with_mesh_fallback.assert_awaited_once()
    call = fed.send_with_mesh_fallback.await_args
    assert call.kwargs["event_type"] is FederationEventType.SPACE_PRIVATE_INVITE
    assert call.kwargs["to_instance_id"] == "peer"
    assert call.kwargs["payload"]["invitee_user_id"] == "bob"


async def test_apply_approved_invite_mints_as_owner(stack):
    """apply_approved_admin_action(action="invite") mints the invite as owner —
    a SPACE_PRIVATE_INVITE envelope is sent to the invitee household."""
    from socialhome.domain.federation import FederationEventType

    space = await _host_space_with_remote_admin(stack, delegation=False)
    fed, fed_repo = _invite_fed()
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=(await _wire_remote_members(stack)),
    )
    await stack.space_svc.apply_approved_admin_action(
        space.id,
        action="invite",
        params={"invitee_instance_id": "peer", "invitee_user_id": "bob"},
    )
    fed.send_with_mesh_fallback.assert_awaited_once()
    call = fed.send_with_mesh_fallback.await_args
    assert call.kwargs["event_type"] is FederationEventType.SPACE_PRIVATE_INVITE
    assert call.kwargs["to_instance_id"] == "peer"
    assert call.kwargs["payload"]["invitee_user_id"] == "bob"


async def test_remote_admin_invite_missing_params_noop(stack):
    """Host side: a forwarded invite missing invitee params is a no-op in
    _run_admin_action (delegation ON) — no envelope minted."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True)
    fed, fed_repo = _invite_fed()
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=(await _wire_remote_members(stack)),
    )
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="invite",
        params={"invitee_instance_id": "", "invitee_user_id": ""},
    )
    assert outcome is RemoteAdminOutcome.EXECUTED
    fed.send_with_mesh_fallback.assert_not_awaited()


# ---------------------------------------------------------------------------
# Discovery-category taxonomy (§23.50)
# ---------------------------------------------------------------------------


def test_space_categories_has_twenty_values():
    assert SPACE_CATEGORIES == frozenset(
        {
            "general",
            "local",
            "community",
            "non_profit",
            "family_parenting",
            "learning",
            "books_writing",
            "hobby_crafts",
            "music_arts",
            "food_drink",
            "sports_outdoors",
            "health_wellbeing",
            "nature_garden",
            "pets_animals",
            "travel",
            "gaming",
            "tech",
            "faith_spirituality",
            "politics_activism",
            "work_career",
        }
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "general"),
        ("", "general"),
        ("nonsense", "general"),
        ("all", "general"),
        ("gaming", "gaming"),
    ],
)
def test_normalize_category(value, expected):
    assert normalize_category(value) == expected


async def test_create_space_accepts_known_category(stack):
    """A public space stores a valid discovery category."""
    await stack.provision_user("a")
    space = await stack.space_svc.create_space(
        owner_username="a",
        name="Sporty",
        space_type="public",
        join_mode=JoinMode.OPEN,
        category="sports_outdoors",
    )
    assert space.category == "sports_outdoors"


async def test_create_space_rejects_unknown_category(stack):
    """An unknown category at create time is a ValueError."""
    await stack.provision_user("a")
    with pytest.raises(ValueError):
        await stack.space_svc.create_space(
            owner_username="a",
            name="Bad",
            space_type="public",
            join_mode=JoinMode.OPEN,
            category="banana",
        )


async def test_update_space_sets_category(stack):
    """``update_config(category=...)`` persists a valid discovery category."""
    await stack.provision_user("a")
    s = await stack.space_svc.create_space(
        owner_username="a", name="S", space_type="public"
    )
    await stack.space_svc.update_config(s.id, actor_username="a", category="tech")
    got = await stack.space_svc._require_space(s.id)
    assert got.category == "tech"


async def test_update_space_rejects_unknown_category(stack):
    """An unknown category on update is a ValueError."""
    await stack.provision_user("a")
    s = await stack.space_svc.create_space(
        owner_username="a", name="S", space_type="public"
    )
    with pytest.raises(ValueError):
        await stack.space_svc.update_config(s.id, actor_username="a", category="banana")


async def test_accept_remote_invite_kicks_mesh_catchup_sync(stack):
    """Accepting a cross-household invite seats the local membership AND
    kicks a §25.6 mesh catch-up sync at the host so a mesh-only joiner
    pulls the space's historical content (the SpaceSyncScheduler never
    fires for a non-confirmed host)."""
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.domain.space import JoinMode, Space, SpaceFeatures, SpaceType

    host_instance = "h" * 32
    space_id = "sp-mesh-catchup"
    user = await stack.provision_user("zoe")

    # Stub the remote space row (what PrivateSpaceInviteHandler creates).
    await stack.space_repo.save(
        Space(
            id=space_id,
            name="Remote Family",
            owner_instance_id=host_instance,
            owner_username="remote-owner",
            identity_public_key="ab" * 32,
            config_sequence=1,
            features=SpaceFeatures(),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    # Persist the inbound cross-household invitation.
    await stack.space_repo.save_remote_invitation(
        space_id,
        invited_by="remote-owner",
        remote_instance_id=host_instance,
        remote_user_id=user.user_id,
        invite_token="tok-mesh-catchup",
    )

    fed = MagicMock()
    fed._own_instance_id = stack.iid
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=MagicMock(ok=True, error=None),
    )
    fed.begin_mesh_catchup_sync = AsyncMock()
    fed.own_identity_pk = b"\x01" * 32
    stack.space_svc._federation = fed
    stack.space_svc._federation_repo = MagicMock()
    # Mesh-only host: we hold no ``remote_instances`` row for it.
    stack.space_svc._federation_repo.get_instance = AsyncMock(return_value=None)

    await stack.space_svc.accept_remote_invite(
        token="tok-mesh-catchup",
        user_id=user.user_id,
    )

    fed.begin_mesh_catchup_sync.assert_awaited_once_with(
        space_id=space_id,
        host_instance_id=host_instance,
        roster_digest=await stack.space_svc.roster_digest_for(space_id, host_instance),
    )


# ── Follow / unfollow of a space hosted elsewhere ─────────────────────────


_REMOTE_PIN = "aa" * 32


async def _seat_remote_follower(stack, user_id: str, space_id: str) -> None:
    """A follower of a GLOBAL space hosted elsewhere: the stub row plus a
    local ``subscriber`` seat, as the host's approval leaves them."""
    from socialhome.services.space_service import stub_space_from_metadata

    if await stack.space_repo.get(space_id) is None:
        await stack.space_repo.save(
            stub_space_from_metadata(
                space_id,
                host_instance_id="remote-host",
                meta={
                    "name": "Remote Global",
                    "identity_public_key": _REMOTE_PIN,
                    "space_type": "global",
                    "join_mode": "invite_only",
                    "features": {"allow_subscribers": True},
                    "owner_username": "",
                },
            )
        )
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space_id,
            user_id=user_id,
            role=SpaceRole.SUBSCRIBER,
            joined_at="2026-10-10T00:00:00+00:00",
        )
    )


async def test_follow_of_an_unknown_space_is_not_found(stack):
    """No row, no listing, no GFS listing → 404 (v_96: a follow is a join
    request to the host, nothing is mirrored)."""
    fan = await stack.provision_user("fan")
    with pytest.raises(KeyError):
        await stack.space_svc.follow_space(fan.user_id, "remote-sp")
    assert await stack.space_repo.get("remote-sp") is None


async def test_unfollow_ends_the_seat_and_keeps_the_stub(stack):
    """Unfollow is a self-leave of the read-only seat: the member row goes;
    the space row and its content key stay (they are a member stub like
    any other — nothing is purged and no GFS is told)."""
    from socialhome.domain.space_key import SpaceKey
    from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo

    fan = await stack.provision_user("fan")
    await _seat_remote_follower(stack, fan.user_id, "remote-sp")
    keys = SqliteSpaceKeyRepo(stack.db)
    await keys.save(SpaceKey(space_id="remote-sp", epoch=1, content_key_hex="ab" * 16))

    await stack.space_svc.unfollow_space(fan.user_id, "remote-sp")

    assert await stack.space_repo.get_member("remote-sp", fan.user_id) is None
    assert await stack.space_repo.get("remote-sp") is not None
    assert await keys.get_latest("remote-sp") is not None


async def test_unfollow_never_demotes_a_real_member(stack):
    fan = await stack.provision_user("fan")
    await _seat_remote_follower(stack, fan.user_id, "remote-sp")
    await stack.space_repo.set_role("remote-sp", fan.user_id, SpaceRole.MEMBER)

    await stack.space_svc.unfollow_space(fan.user_id, "remote-sp")

    member = await stack.space_repo.get_member("remote-sp", fan.user_id)
    assert member is not None and member.role == SpaceRole.MEMBER


async def test_unfollow_of_an_owned_space_keeps_the_space(stack):
    await stack.provision_user("owner_p")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="owner_p",
        name="P",
        space_type=SpaceType.GLOBAL,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)

    await stack.space_svc.unfollow_space(fan.user_id, space.id)

    assert await stack.space_repo.get_member(space.id, fan.user_id) is None
    assert await stack.space_repo.get(space.id) is not None


# ── Public-tier content key (epoch 0) at creation / tier change ────────


def _attach_real_crypto(stack):
    """Attach a REAL SpaceContentEncryption over the stack's SQLite db and
    return it, so the tests below assert on persisted key rows rather than
    on a mock's call log."""
    from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo
    from socialhome.services.space_crypto_service import SpaceContentEncryption

    crypto = SpaceContentEncryption(
        SqliteSpaceKeyRepo(stack.db), stack.km, own_instance_id=stack.iid
    )
    stack.space_svc.attach_space_crypto_service(crypto)
    return crypto


async def test_create_global_space_mints_epoch_zero(stack):
    """A GLOBAL space's audience may be GFS subscribers only — nobody is ever
    invited cross-household, so the §D1b invite builder never runs. Without a
    key minted at creation the public-relay producers can never relay."""
    crypto = _attach_real_crypto(stack)
    await stack.provision_user("anna")

    space = await stack.space_svc.create_space(
        owner_username="anna", name="World", space_type=SpaceType.GLOBAL
    )

    assert await crypto.get_current_epoch(space.id) == 0
    exported = await crypto.export_current_key(space.id)
    assert exported is not None
    assert len(exported[1]) == 32  # AES-256


async def test_create_public_space_mints_epoch_zero(stack):
    """PUBLIC is in PUBLIC_SPACE_TIERS too — the relay producers gate on the
    tier, not on the GLOBAL auto-publish boundary."""
    crypto = _attach_real_crypto(stack)
    await stack.provision_user("anna")

    space = await stack.space_svc.create_space(
        owner_username="anna", name="Town", space_type=SpaceType.PUBLIC
    )

    assert await crypto.get_current_epoch(space.id) == 0


@pytest.mark.parametrize("stype", [SpaceType.PRIVATE, SpaceType.HOUSEHOLD])
async def test_create_non_public_space_does_not_mint_key(stack, stype):
    """PRIVATE / HOUSEHOLD spaces never relay publicly; their key is minted
    lazily on the §D1b invite path when someone is actually invited."""
    crypto = _attach_real_crypto(stack)
    await stack.provision_user("anna")

    space = await stack.space_svc.create_space(
        owner_username="anna", name="Fam", space_type=stype
    )

    assert await crypto.get_current_epoch(space.id) is None


async def test_type_change_into_public_tier_mints_key(stack):
    """PRIVATE → GLOBAL must mint a key when none exists, otherwise a space
    that becomes public later can still never relay."""
    crypto = _attach_real_crypto(stack)
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Fam", space_type=SpaceType.PRIVATE
    )
    assert await crypto.get_current_epoch(space.id) is None

    await stack.space_svc.update_config(
        space.id, actor_username="anna", space_type=SpaceType.GLOBAL
    )

    assert await crypto.get_current_epoch(space.id) == 0


async def test_content_key_mint_is_idempotent_across_tier_change(stack):
    """initialise_for_space is a no-op when a key exists — a later tier change
    must NOT rotate away the epoch subscribers already hold."""
    crypto = _attach_real_crypto(stack)
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Town", space_type=SpaceType.PUBLIC
    )
    before = await crypto.export_current_key(space.id)
    assert before is not None

    await stack.space_svc.update_config(
        space.id, actor_username="anna", space_type=SpaceType.GLOBAL
    )

    after = await crypto.export_current_key(space.id)
    assert after == before  # same epoch, identical key bytes


async def test_public_space_gets_key_without_any_gfs_paired(stack):
    """The key must not depend on a GFS being wired — a space created before
    any GFS is paired still needs epoch 0 for the later relay/handoff."""
    crypto = _attach_real_crypto(stack)
    assert stack.space_svc._gfs is None
    await stack.provision_user("anna")

    space = await stack.space_svc.create_space(
        owner_username="anna", name="World", space_type=SpaceType.GLOBAL
    )

    assert await crypto.get_current_epoch(space.id) == 0


async def test_create_space_survives_crypto_failure(stack):
    """Key minting is fail-soft: an absent or broken crypto service must not
    abort space creation."""
    from unittest.mock import AsyncMock

    await stack.provision_user("anna")
    # (a) no crypto service attached at all.
    assert stack.space_svc._space_crypto is None
    a = await stack.space_svc.create_space(
        owner_username="anna", name="A", space_type=SpaceType.GLOBAL
    )
    assert await stack.space_repo.get(a.id) is not None

    # (b) crypto attached but raising.
    boom = AsyncMock()
    boom.initialise_for_space = AsyncMock(side_effect=RuntimeError("kek locked"))
    stack.space_svc.attach_space_crypto_service(boom)
    b = await stack.space_svc.create_space(
        owner_username="anna", name="B", space_type=SpaceType.GLOBAL
    )
    assert await stack.space_repo.get(b.id) is not None
    boom.initialise_for_space.assert_awaited_once_with(b.id)


# ─── Mesh fan-out: a lost role change must be diagnosable ─────────────


async def test_set_remote_member_role_warns_when_broadcast_fails(stack, caplog):
    """The mesh fan-out has no outbox, so a role change that can't reach a
    mesh-only member is permanently lost. The local write still succeeded
    (and the HTTP status stays 200), but the loss MUST be visible in the
    log rather than silent."""
    import logging as _logging
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import BroadcastResult, DeliveryResult
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    fed.broadcast_to_space_members = AsyncMock(
        return_value=BroadcastResult(
            attempted=1,
            succeeded=0,
            failed=1,
            results=(DeliveryResult(instance_id="peer-x", ok=False, error="no_route"),),
        ),
    )
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    with caplog.at_level(_logging.WARNING, logger="socialhome"):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-x",
            user_id="ru1",
            role=SpaceRole.ADMIN,
        )

    # Local write still applied — failing the request would be wrong.
    row = await remote.get(space.id, "peer-x", "ru1")
    assert row.role == SpaceRole.ADMIN
    assert "peer-x" in caplog.text
    assert "no_route" in caplog.text


async def test_set_remote_member_role_all_ok_logs_no_warning(stack, caplog):
    """No warning spam when the fan-out reaches everyone."""
    import logging as _logging
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import BroadcastResult, DeliveryResult
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    fed.broadcast_to_space_members = AsyncMock(
        return_value=BroadcastResult(
            attempted=1,
            succeeded=1,
            failed=0,
            results=(DeliveryResult(instance_id="peer-x", ok=True),),
        ),
    )
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    with caplog.at_level(_logging.WARNING, logger="socialhome"):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-x",
            user_id="ru1",
            role=SpaceRole.ADMIN,
        )

    assert caplog.text == ""


async def test_set_remote_member_role_queued_failure_logs_no_warning(stack, caplog):
    """A direct-peer failure comes back ``error=DELIVERY_ERROR_QUEUED`` only
    AFTER ``send_event`` enqueued it to the durable outbox — the role change
    will land on redelivery. That is not a loss, so no "did not reach"
    WARNING; ``failed`` on the BroadcastResult still counts it."""
    import logging as _logging
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import (
        DELIVERY_ERROR_QUEUED,
        BroadcastResult,
        DeliveryResult,
    )
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    fed.broadcast_to_space_members = AsyncMock(
        return_value=BroadcastResult(
            attempted=1,
            succeeded=0,
            failed=1,
            results=(
                DeliveryResult(
                    instance_id="peer-x", ok=False, error=DELIVERY_ERROR_QUEUED
                ),
            ),
        ),
    )
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    with caplog.at_level(_logging.WARNING, logger="socialhome"):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-x",
            user_id="ru1",
            role=SpaceRole.ADMIN,
        )

    row = await remote.get(space.id, "peer-x", "ru1")
    assert row.role == SpaceRole.ADMIN
    assert "set_remote_member_role" not in caplog.text
    assert "did not reach" not in caplog.text


async def test_set_remote_member_role_mixed_names_only_terminal_peer(stack, caplog):
    """Queued direct peer + mesh ``no_route`` peer: the WARNING names only
    the mesh peer and counts 1/2 — the queued one self-heals via the outbox."""
    import logging as _logging
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import (
        DELIVERY_ERROR_QUEUED,
        BroadcastResult,
        DeliveryResult,
    )
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed = _roster_gossip_fed()
    fed.broadcast_to_space_members = AsyncMock(
        return_value=BroadcastResult(
            attempted=2,
            succeeded=0,
            failed=2,
            results=(
                DeliveryResult(
                    instance_id="peer-queued", ok=False, error=DELIVERY_ERROR_QUEUED
                ),
                DeliveryResult(instance_id="peer-x", ok=False, error="no_route"),
            ),
        ),
    )
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )

    with caplog.at_level(_logging.WARNING, logger="socialhome"):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-x",
            user_id="ru1",
            role=SpaceRole.ADMIN,
        )

    assert "peer-x=no_route" in caplog.text
    assert "peer-queued" not in caplog.text
    assert "did not reach 1/2" in caplog.text


async def test_remote_admin_update_config_cannot_flip_allow_subscribers(stack):
    """F1: ``allow_subscribers`` is OWNER-only, so a forwarded update_config
    must not turn public readability on — even with delegation ON, where the
    host re-executes the action AS THE OWNER and the owner gate in
    ``update_config`` therefore passes trivially. A benign field in the same
    edit still applies, proving the edit ran."""
    from socialhome.domain.space import RemoteAdminOutcome, SpaceFeatures

    space = await _host_space_with_remote_admin(stack, delegation=True)
    assert space.features.allow_subscribers is False
    # The wire tries to EXPOSE the space publicly (False -> True) while also
    # changing a benign feature and the name.
    wire = SpaceFeatures(
        delegated_admin_authority=True,
        allow_subscribers=True,
        location=True,
    ).to_wire_dict()
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="update_config",
        params={"name": "Benign Rename", "features": wire},
    )
    assert outcome is RemoteAdminOutcome.EXECUTED
    refreshed = await stack.space_repo.get(space.id)
    # The owner-only readability flag is pinned to its current value.
    assert refreshed.features.allow_subscribers is False
    # …but the rest of the edit applied.
    assert refreshed.name == "Benign Rename"
    assert refreshed.features.location is True


async def test_approved_admin_update_config_cannot_flip_allow_subscribers(stack):
    """F1 (owner-approved path): ``apply_approved_admin_action`` funnels through
    the same ``_run_admin_action`` helper, so the pin holds there too."""
    from socialhome.domain.space import SpaceFeatures

    space = await _host_space_with_remote_admin(stack, delegation=False)
    assert space.features.allow_subscribers is False
    wire = SpaceFeatures(allow_subscribers=True, location=True).to_wire_dict()
    await stack.space_svc.apply_approved_admin_action(
        space.id,
        action="update_config",
        params={"name": "Approved Rename", "features": wire},
    )
    refreshed = await stack.space_repo.get(space.id)
    assert refreshed.features.allow_subscribers is False
    assert refreshed.name == "Approved Rename"
    assert refreshed.features.location is True


# ── Invite links: roles, listing, revoke (migration 0053) ─────────────


class _FakeGfs:
    """Stand-in for :class:`GfsConnectionService`'s invite surface.

    Records what was published / revoked so the tests can assert the
    stored triple travels back out on revoke.
    """

    def __init__(self, *, publish_error: Exception | None = None):
        self.connections = [
            SimpleNamespace(id="gfs-1", inbox_url="https://relay.example.org"),
        ]
        self.published: list[tuple] = []
        self.revoked: list[tuple] = []
        self.publish_error = publish_error
        self.revoke_error: Exception | None = None

    async def list_connections(self):
        return self.connections

    async def publish_invite(self, space_id, gfs_id, blob, expires_at):
        if self.publish_error is not None:
            raise self.publish_error
        self.published.append((space_id, gfs_id, blob, expires_at))
        return ("gt-1", "https://relay.example.org/join/gt-1")

    async def revoke_invite(self, space_id, gfs_id, gfs_token):
        if self.revoke_error is not None:
            raise self.revoke_error
        self.revoked.append((space_id, gfs_id, gfs_token))


async def _space_with_owner_and_admin(stack):
    """A space owned by anna with bob seated as an admin."""
    await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="Links")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    await stack.space_svc.set_role(
        space.id,
        actor_username="anna",
        user_id=bob.user_id,
        role=SpaceRole.ADMIN.value,
    )
    return space, bob


async def test_admin_may_mint_a_member_link(stack):
    space, _bob = await _space_with_owner_and_admin(stack)
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="bob",
        role=SpaceRole.MEMBER.value,
    )
    assert link["role"] == SpaceRole.MEMBER.value


async def test_admin_may_mint_a_subscriber_link(stack):
    space, _bob = await _space_with_owner_and_admin(stack)
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="bob",
        role=SpaceRole.SUBSCRIBER.value,
    )
    assert link["role"] == SpaceRole.SUBSCRIBER.value


async def test_admin_may_not_mint_an_admin_link(stack):
    """An admin minting an admin link would be self-service promotion by
    proxy — only the owner delegates admin."""
    space, _bob = await _space_with_owner_and_admin(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_invite_link(
            space.id,
            actor_username="bob",
            role=SpaceRole.ADMIN.value,
        )
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


async def test_owner_may_mint_an_admin_link(stack):
    space, _bob = await _space_with_owner_and_admin(stack)
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        role=SpaceRole.ADMIN.value,
    )
    assert link["role"] == SpaceRole.ADMIN.value


async def test_nobody_may_mint_an_owner_link(stack):
    """Ownership moves through transfer_ownership, never a link."""
    space, _bob = await _space_with_owner_and_admin(stack)
    with pytest.raises(ValueError):
        await stack.space_svc.create_invite_link(
            space.id,
            actor_username="anna",
            role=SpaceRole.OWNER.value,
        )


async def test_an_unknown_role_is_refused(stack):
    space, _bob = await _space_with_owner_and_admin(stack)
    with pytest.raises(ValueError):
        await stack.space_svc.create_invite_link(
            space.id,
            actor_username="anna",
            role="superuser",
        )


async def test_a_plain_member_may_not_mint_anything(stack):
    await stack.provision_user("anna", is_admin=True)
    carol = await stack.provision_user("carol")
    space = await stack.space_svc.create_space(owner_username="anna", name="Closed")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=carol.user_id
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_invite_link(space.id, actor_username="carol")


async def test_redeeming_an_admin_link_seats_a_member_pending_approval(stack):
    """An admin/mod link seats a MEMBER and files a pending elevation the
    owner approves (owner decision, 2026-09-19) — it does not grant admin
    straight through, so a leaked link is at worst a member."""
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    space = await stack.space_svc.create_space(owner_username="anna", name="Seats")
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        role=SpaceRole.ADMIN.value,
    )
    member = await stack.space_svc.accept_invite_token(
        link["token"], user_id=dave.user_id
    )
    assert member.role == SpaceRole.MEMBER
    stored = await stack.space_repo.get_member(space.id, dave.user_id)
    assert stored.role == SpaceRole.MEMBER
    (elev,) = await stack.space_repo.list_pending_join_requests(space.id)
    assert elev["requested_role"] == SpaceRole.ADMIN.value
    assert elev["user_id"] == dave.user_id


async def test_redeeming_a_subscriber_link_seats_a_subscriber(stack):
    """No readability / "strangers may subscribe" flag is consulted: that
    flag governs people who walked up on their own, and an explicit
    invite is the owner deciding otherwise."""
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    space = await stack.space_svc.create_space(owner_username="anna", name="Read")
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        role=SpaceRole.SUBSCRIBER.value,
    )
    member = await stack.space_svc.accept_invite_token(
        link["token"], user_id=dave.user_id
    )
    assert member.role == SpaceRole.SUBSCRIBER
    stored = await stack.space_repo.get_member(space.id, dave.user_id)
    assert stored.role == SpaceRole.SUBSCRIBER


async def test_a_plain_link_still_seats_a_member(stack):
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    space = await stack.space_svc.create_space(owner_username="anna", name="Plain")
    link = await stack.space_svc.create_invite_link(space.id, actor_username="anna")
    member = await stack.space_svc.accept_invite_token(
        link["token"], user_id=dave.user_id
    )
    assert member.role == SpaceRole.MEMBER


async def test_the_minted_code_decodes_to_the_documented_fields(stack):
    import base64
    import json

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Coded", space_type=SpaceType.PUBLIC
    )
    link = await stack.space_svc.create_invite_link(space.id, actor_username="anna")
    assert link["via"] == "gfs"
    code = link["code"]
    assert code.startswith("socialhome://invite#")
    blob = code.split("#", 1)[1]
    decoded = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)))
    assert decoded["token"] == link["token"]
    assert decoded["space_id"] == space.id
    assert decoded["space_display_hint"] == "Coded"
    assert decoded["issuer_instance_id"] == stack.iid
    assert decoded["expires_at"] == link["expires_at"]
    assert set(decoded) == {
        "token",
        "space_id",
        "space_display_hint",
        "issuer_instance_id",
        "issuer_identity_pk",
        "issuer_keywrap_pk",
        "issuer_keywrap_sig",
        "issuer_proto_version",
        "expires_at",
    }


async def test_listing_excludes_spent_links_and_other_spaces(stack):
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    mine = await stack.space_svc.create_space(owner_username="anna", name="Mine")
    theirs = await stack.space_svc.create_space(owner_username="anna", name="Theirs")
    live = await stack.space_svc.create_invite_link(mine.id, actor_username="anna")
    spent = await stack.space_svc.create_invite_link(
        mine.id, actor_username="anna", uses=1
    )
    await stack.space_svc.accept_invite_token(spent["token"], user_id=dave.user_id)
    await stack.space_svc.create_invite_link(theirs.id, actor_username="anna")
    listed = await stack.space_svc.list_invite_links(mine.id, actor_username="anna")
    assert [row["token"] for row in listed] == [live["token"]]


async def test_listing_requires_admin_or_owner(stack):
    await stack.provision_user("anna", is_admin=True)
    carol = await stack.provision_user("carol")
    space = await stack.space_svc.create_space(owner_username="anna", name="Private")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=carol.user_id
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.list_invite_links(space.id, actor_username="carol")


async def test_revoke_kills_the_link_and_is_idempotent(stack):
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    space = await stack.space_svc.create_space(owner_username="anna", name="Revoked")
    link = await stack.space_svc.create_invite_link(space.id, actor_username="anna")
    await stack.space_svc.revoke_invite_link(
        space.id, link["token"], actor_username="anna"
    )
    # A second revoke is a no-op, not an error.
    await stack.space_svc.revoke_invite_link(
        space.id, link["token"], actor_username="anna"
    )
    assert (
        await stack.space_svc.list_invite_links(space.id, actor_username="anna") == []
    )
    with pytest.raises(KeyError):
        await stack.space_svc.accept_invite_token(link["token"], user_id=dave.user_id)


async def test_revoke_never_unseats_someone_who_already_joined(stack):
    """Revoking a link takes the door away; it does not evict the people
    who already walked through it. That is member removal."""
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    space = await stack.space_svc.create_space(owner_username="anna", name="Seated")
    link = await stack.space_svc.create_invite_link(
        space.id, actor_username="anna", uses=5
    )
    await stack.space_svc.accept_invite_token(link["token"], user_id=dave.user_id)
    await stack.space_svc.revoke_invite_link(
        space.id, link["token"], actor_username="anna"
    )
    assert await stack.space_repo.get_member(space.id, dave.user_id) is not None


async def test_an_admin_may_revoke_a_link_another_admin_minted(stack):
    """A link belongs to the space, not to its minter."""
    space, _bob = await _space_with_owner_and_admin(stack)
    link = await stack.space_svc.create_invite_link(space.id, actor_username="anna")
    await stack.space_svc.revoke_invite_link(
        space.id, link["token"], actor_username="bob"
    )
    assert (
        await stack.space_svc.list_invite_links(space.id, actor_username="anna") == []
    )


async def test_publishing_a_link_records_the_server_and_returns_its_url(stack):
    gfs = _FakeGfs()
    stack.space_svc.attach_gfs_connection_service(gfs)
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Public", space_type=SpaceType.GLOBAL
    )
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        publish_to_gfs="gfs-1",
    )
    assert link["gfs"] == {
        "gfs_id": "gfs-1",
        "gfs_token": "gt-1",
        "url": "https://relay.example.org/join/gt-1",
        # The server's BASE url, handed over rather than left to be
        # parsed back out of the /join link.
        "gfs_url": "https://relay.example.org",
    }
    # The blob parked on the server is the SAME builder as the code, and
    # it names the relay that serves it.
    import base64
    import json

    (_sid, _gid, blob, _exp) = gfs.published[0]
    decoded = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)))
    assert decoded["token"] == link["token"]
    assert decoded["via_gfs"] == {
        "gfs_url": "https://relay.example.org",
        "gfs_space_id": space.id,
    }


async def test_revoking_a_published_link_takes_the_blob_down(stack):
    gfs = _FakeGfs()
    stack.space_svc.attach_gfs_connection_service(gfs)
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Public2", space_type=SpaceType.GLOBAL
    )
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        publish_to_gfs="gfs-1",
    )
    await stack.space_svc.revoke_invite_link(
        space.id, link["token"], actor_username="anna"
    )
    assert gfs.revoked == [(space.id, "gfs-1", "gt-1")]


async def test_a_gfs_outage_still_revokes_locally_with_one_warning(stack, caplog):
    """The local row is what decides a redeem, so the revoke succeeds;
    the operator gets one WARNING naming the server to retry."""
    gfs = _FakeGfs()
    stack.space_svc.attach_gfs_connection_service(gfs)
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Public3", space_type=SpaceType.GLOBAL
    )
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        publish_to_gfs="gfs-1",
    )
    gfs.revoke_error = RuntimeError("Could not reach GFS")
    with caplog.at_level(logging.WARNING):
        await stack.space_svc.revoke_invite_link(
            space.id, link["token"], actor_username="anna"
        )
    assert (
        await stack.space_svc.list_invite_links(space.id, actor_username="anna") == []
    )
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "gfs-1" in warnings[0].getMessage()


async def test_a_server_without_invite_links_creates_no_local_row(stack):
    """Mint is publish-first, so a refusal from the connection server
    leaves nothing behind for the owner to see or share."""
    from socialhome.services.gfs_connection_service import GfsConnectionError

    gfs = _FakeGfs(
        publish_error=GfsConnectionError("this GFS can't host invite links yet")
    )
    stack.space_svc.attach_gfs_connection_service(gfs)
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Old", space_type=SpaceType.GLOBAL
    )
    with pytest.raises(GfsConnectionError):
        await stack.space_svc.create_invite_link(
            space.id,
            actor_username="anna",
            publish_to_gfs="gfs-1",
        )
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


@pytest.mark.parametrize(
    ("tier", "error", "code"),
    [
        (SpaceType.PUBLIC, TierChangeRequiredError, "TIER_CHANGE_REQUIRED"),
        (SpaceType.PRIVATE, SpaceNotPublishableError, "SPACE_NOT_PUBLIC"),
    ],
)
async def test_only_a_global_spaces_link_is_published(stack, tier, error, code):
    """Regression (federation-demo ``local-community``): a public local
    community's link was "published" — the GFS refused it (it never holds a
    public or private space: "not the owner of this space") and the owner
    was told to re-publish the space, which could never help. Refused here,
    before anything reaches the GFS or the token table."""
    gfs = _FakeGfs()
    stack.space_svc.attach_gfs_connection_service(gfs)
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(
        owner_username="anna", name=f"Not global {tier.value}", space_type=tier
    )
    with pytest.raises(error) as exc:
        await stack.space_svc.create_invite_link(
            space.id, actor_username="anna", publish_to_gfs="gfs-1"
        )
    assert exc.value.code == code
    assert gfs.published == []
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []
    # The same link, not published, is fine — its code is handed over.
    link = await stack.space_svc.create_invite_link(space.id, actor_username="anna")
    assert link["gfs"] is None and link["code"]


async def test_a_stub_refuses_to_forward_a_publish_for_a_non_global_space(stack):
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    await stack.db.enqueue(
        "UPDATE spaces SET space_type='public' WHERE id=?", (space.id,)
    )
    stack.space_svc.attach_gfs_connection_service(_FakeGfs())
    fed = await _as_stub(stack, space)
    with pytest.raises(TierChangeRequiredError):
        await stack.space_svc.create_invite_link(
            space.id, actor_username="anna", publish_to_gfs="gfs-1"
        )
    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_the_host_refuses_a_forwarded_publish_for_a_non_global_space(stack):
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    await stack.db.enqueue(
        "UPDATE spaces SET space_type='public' WHERE id=?", (space.id,)
    )
    gfs = _FakeGfs()
    stack.space_svc.attach_gfs_connection_service(gfs)
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={"publish_gfs_url": "https://relay.example.org"},
    )
    assert answer == {"error": "not_publishable"}
    assert gfs.published == []
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


async def test_an_unpaired_server_is_refused_before_anything_is_written(stack):
    gfs = _FakeGfs()
    stack.space_svc.attach_gfs_connection_service(gfs)
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="Nope")
    with pytest.raises(ValueError):
        await stack.space_svc.create_invite_link(
            space.id,
            actor_username="anna",
            publish_to_gfs="gfs-unknown",
        )
    assert gfs.published == []
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


# ── Invite-link TTL semantics (reconciled with #681) ──────────────────


async def test_an_invite_link_takes_the_default_ttl(stack):
    """Omitting ``ttl_seconds`` anchors the expiry on OUR clock at
    :data:`DEFAULT_INVITE_TOKEN_TTL_SECONDS`, not on the caller's."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="TtlDef")
    link = await stack.space_svc.create_invite_link(space.id, actor_username="anna")
    delta = datetime.fromisoformat(link["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=6) < delta <= timedelta(days=7)


async def test_an_explicit_none_ttl_never_expires(stack):
    """``None`` — and only ``None`` — is the service's spelling of
    "never". The HTTP layer maps the SPA's ``0`` onto it; the service
    itself treats ``0`` as a (clamped) positive lifetime, so nothing but
    an explicit ``None`` can mint an immortal link by accident."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="TtlNone")
    never = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        ttl_seconds=None,
    )
    assert never["expires_at"] is None
    bounded = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        ttl_seconds=0,
    )
    assert bounded["expires_at"] is not None


# ─── Published invite blobs: the household cap must clear the server's ───


def test_the_published_ttl_cap_clears_the_connection_server_boundary():
    """The two caps used to be the SAME number, which put every
    never-expiring published link exactly ON the server's reject
    boundary: the household computes ``now + 30d`` from ITS clock and
    the server checks ``expires_at - its_now > 30d``, so a connection
    server running one second behind 422'd a link the household
    considered perfectly legal — and an owner picking "Never" was told
    "30 days" was too long. A margin, not a coincidence, keeps them apart.
    """
    from socialhome.global_server.invites import (
        INVITE_MAX_TTL_SECONDS,
        validate_expires_at,
    )
    from socialhome.services.space_service import (
        PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS,
        PUBLISHED_INVITE_MAX_TTL_SECONDS,
        _invite_expiry_epoch,
    )

    assert PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS == 300
    assert (
        PUBLISHED_INVITE_MAX_TTL_SECONDS
        == INVITE_MAX_TTL_SECONDS - PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS
    )

    # "Never expires" locally → the capped published expiry.
    epoch = _invite_expiry_epoch(None)

    # A connection server whose clock trails ours by the whole margin
    # still accepts it — and so does one that is perfectly in sync.
    for behind in (0, PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS):
        server_now = int(time.time()) - behind
        assert validate_expires_at(epoch, now=server_now) == epoch


async def test_a_banned_local_redeemer_burns_no_uses(stack):
    """The local redeem consumed first and checked the ban after, with no
    refund — so a banned household member could exhaust a twenty-use
    link in twenty clicks, and the differential answer told them their
    own ban status one attempt at a time. The cross-household path
    already folds §13.7 into the atomic UPDATE; this is the same fold on
    the local one, and the SPA still gets ``banned=True`` rather than a
    generic "invalid token"."""
    await stack.provision_user("anna", is_admin=True)
    dave = await stack.provision_user("dave")
    space = await stack.space_svc.create_space(owner_username="anna", name="Banned")
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="anna",
        uses=5,
    )
    await stack.space_repo.ban_member(space.id, dave.user_id, "anna")

    for _ in range(3):
        with pytest.raises(SpacePermissionError) as exc:
            await stack.space_svc.accept_invite_token(
                link["token"], user_id=dave.user_id
            )
        assert exc.value.banned is True

    live = await stack.space_repo.get_live_invite_token(link["token"])
    assert live is not None and live["uses_remaining"] == 5


# ─── attach_redeem_coordinator wires the roster-gossip seam both ways ──


async def test_attaching_the_redeem_coordinator_hands_it_the_gossip_seam():
    """A redeem seats a household on the HOST; every other member
    household learns about it only through the v_23 roster gossip, which
    the SpaceService (the seed-holder) signs. Without the back-reference
    the peers hold no row for the new household — and the §24.11
    space-writer gate is deliberately lenient about a household it has no
    row for, so a Follower's writes would sail past every peer-side
    gate."""

    class _Coordinator:
        def __init__(self) -> None:
            self.attached: list[object] = []

        def attach_space_service(self, svc) -> None:
            self.attached.append(svc)

    svc = SpaceService.__new__(SpaceService)
    coordinator = _Coordinator()
    SpaceService.attach_redeem_coordinator(svc, coordinator)
    assert coordinator.attached == [svc]
    assert svc._redeem_coordinator is coordinator


async def test_attaching_a_coordinator_without_the_seam_still_works():
    """Legacy fixtures / older coordinators keep working — the back-wire
    is best-effort, the forward one is what ``redeem_invite_token``
    needs."""

    class _Old:
        pass

    svc = SpaceService.__new__(SpaceService)
    old = _Old()
    SpaceService.attach_redeem_coordinator(svc, old)
    assert svc._redeem_coordinator is old


async def test_admin_invite_link_seats_a_member_and_files_a_pending_elevation(stack):
    """An admin/mod link must not grant admin straight through (owner
    decision, 2026-09-19). Redeeming seats the person as a MEMBER now and
    files a pending elevation the owner approves with a click; a leaked
    admin link is therefore at worst a member.
    """
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    tok = await stack.space_repo.create_invite_token(
        space.id, "uid-anna", uses=1, role="admin"
    )
    m = await stack.space_svc.accept_invite_token(tok, user_id=b.user_id)
    # Seated as a member, not an admin.
    assert m.role == "member"
    seated = await stack.space_repo.get_member(space.id, b.user_id)
    assert seated.role == "member"
    # A pending admin elevation is on file for the owner to approve.
    pending = await stack.space_repo.list_pending_join_requests(space.id)
    elevations = [r for r in pending if r["requested_role"] == "admin"]
    assert len(elevations) == 1
    assert elevations[0]["user_id"] == b.user_id


async def test_member_invite_link_still_seats_straight_through(stack):
    """A plain member link is unchanged — no elevation request, seated now."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    tok = await stack.space_repo.create_invite_token(space.id, "uid-anna", uses=1)
    m = await stack.space_svc.accept_invite_token(tok, user_id=b.user_id)
    assert m.role == "member"
    assert await stack.space_repo.list_pending_join_requests(space.id) == []


async def test_approving_an_elevation_promotes_the_member_to_admin(stack):
    """The owner's click runs the existing owner-only promote."""
    _a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    tok = await stack.space_repo.create_invite_token(
        space.id, "uid-anna", uses=1, role="admin"
    )
    await stack.space_svc.accept_invite_token(tok, user_id=b.user_id)
    (elev,) = await stack.space_repo.list_pending_join_requests(space.id)
    await stack.space_svc.approve_join_request(elev["id"], actor_username="anna")
    promoted = await stack.space_repo.get_member(space.id, b.user_id)
    assert promoted.role == "admin"
    # Request no longer pending.
    assert await stack.space_repo.list_pending_join_requests(space.id) == []


async def test_a_non_owner_admin_cannot_consume_an_admin_elevation(stack):
    """M6a — only the owner makes an admin, so a plain admin's approve is
    refused BEFORE the request is touched: it stays pending for the owner,
    and the applicant keeps their seat."""
    _a = await stack.provision_user("anna")
    olga = await stack.provision_user("olga")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=olga.user_id
    )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=olga.user_id, role="admin"
    )
    tok = await stack.space_repo.create_invite_token(
        space.id, "uid-anna", uses=1, role="admin"
    )
    await stack.space_svc.accept_invite_token(tok, user_id=b.user_id)
    (elev,) = await stack.space_repo.list_pending_join_requests(space.id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.approve_join_request(elev["id"], actor_username="olga")
    still = await stack.space_repo.list_pending_join_requests(space.id)
    assert [r["id"] for r in still] == [elev["id"]]
    assert (await stack.space_repo.get_member(space.id, b.user_id)).role == "member"
    # The owner can still approve it.
    await stack.space_svc.approve_join_request(elev["id"], actor_username="anna")
    assert (await stack.space_repo.get_member(space.id, b.user_id)).role == "admin"


async def _relay_admin_space(stack, *, supports=None, result=None, role="admin"):
    """An owned, delegation-ON space with one remote member ``ru1`` on the
    household ``relay-peer`` — seated from an invite link / the GFS
    directory (``InstanceSource.SPACE_SESSION``). ``supports`` decides
    ``peer_supports(min_version)``; ``result`` is the send's outcome."""
    from socialhome.domain.federation import DeliveryResult, InstanceSource
    from socialhome.domain.space import SpaceFeatures

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    fed = _seed_share_fed()
    if supports is not None:
        fed.peer_supports = AsyncMock(
            side_effect=lambda _iid, *, min_version: supports(min_version)
        )
    if result is not None:
        fed.send_with_mesh_fallback = AsyncMock(
            return_value=DeliveryResult(instance_id="relay-peer", **result)
        )
    stack.space_svc._federation = fed
    fed_repo = MagicMock()
    fed_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(source=InstanceSource.SPACE_SESSION)
    )
    stack.space_svc._federation_repo = fed_repo
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="relay-peer",
        user_id="ru1",
        user_pk=None,
        display_name=None,
        role=role,
    )
    return space, fed


def _seed_shares(fed) -> list[dict]:
    from socialhome.domain.federation import FederationEventType

    return [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_ADMIN_KEY_SHARE
    ]


async def test_promote_relay_only_admin_shares_the_signing_seed(stack):
    """Every space admin is equal, whichever way its household is reached
    (owner decision 2026-11-15): an admin household seated from an invite
    link / the GFS directory (``InstanceSource.SPACE_SESSION``) gets the
    signing seed when the owner promotes it in a delegation-ON space —
    the same share, suite and path as a paired admin. Revocation is the
    v_44 rotation, which reaches such households and re-pins every GFS."""
    from socialhome.domain.space import SpaceRole

    space, fed = await _relay_admin_space(stack, role="member")
    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="relay-peer",
        user_id="ru1",
        role=SpaceRole.ADMIN,
    )
    fed.broadcast_to_space_members.assert_awaited()
    shares = _seed_shares(fed)
    assert len(shares) == 1
    assert shares[0]["to_instance_id"] == "relay-peer"
    p = shares[0]["payload"]
    assert p["seed_suite"] == "ed25519-seed"
    assert base64.urlsafe_b64decode(
        p["space_seed"]
    ) == await stack.space_repo.get_space_seed(space.id)
    assert await stack.space_repo.get_seed_shared_epoch(space.id) is not None


async def test_relay_admin_below_v94_is_skipped_with_a_warning(stack, caplog):
    """A link-seated admin household below
    ``MIN_FOR_RELAY_ADMIN_KEY_SHARE`` (a released v_80 build) refuses the
    type at its peer-class gate: no share is sent, nothing is marked, and
    the owner says so at WARNING (the admin acts through the host)."""
    from socialhome.domain.space import SpaceRole

    space, fed = await _relay_admin_space(
        stack,
        supports=lambda v: v < FederationCapability.MIN_FOR_RELAY_ADMIN_KEY_SHARE,
        role="member",
    )
    with caplog.at_level(logging.WARNING):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="relay-peer",
            user_id="ru1",
            role=SpaceRole.ADMIN,
        )
    assert _seed_shares(fed) == []
    assert await stack.space_repo.get_seed_shared_epoch(space.id) is None
    assert "relay-peer" in caplog.text and "v_94" in caplog.text


@pytest.mark.parametrize(
    "error", ["not_confirmed", "no_route", "route_cooldown", "host_hop_unavailable"]
)
async def test_a_seed_share_that_cannot_go_out_leaves_no_shared_mark(stack, error):
    """A definitive non-delivery (no seat, no route, no host hop) put no seed
    anywhere, so it does not count as shared."""
    space, _fed = await _relay_admin_space(stack, result={"ok": False, "error": error})
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert await stack.space_repo.get_seed_shared_epoch(space.id) is None


async def test_a_queued_seed_share_counts_as_shared(stack):
    """A share the outbox (or a host hop) queued may still land — the mark
    means "a seed may be out", which is what makes a later revocation
    rotate even with delegation off by then."""
    space, _fed = await _relay_admin_space(
        stack, result={"ok": False, "error": "delivery_failed"}
    )
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert await stack.space_repo.get_seed_shared_epoch(space.id) is not None


async def test_no_seed_share_while_a_listing_gfs_cannot_rotate_the_key(stack, caplog):
    """D1 (owner decision 2026-11-15): while a GFS that holds state tied to
    the space's current authority key cannot be brought onto a new key
    (e.g. it never proved ``authority_rotation``), no admin household —
    paired or GFS-only — gets the seed: its revocation could not be
    enforced there."""
    space, fed = await _relay_admin_space(stack)
    gfs = MagicMock()
    gfs.authority_key_revocable = AsyncMock(return_value=False)
    stack.space_svc._gfs = gfs
    with caplog.at_level(logging.WARNING):
        await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert _seed_shares(fed) == []
    assert await stack.space_repo.get_seed_shared_epoch(space.id) is None
    gfs.authority_key_revocable.assert_awaited_once_with(space.id)
    assert "revocation" in caplog.text


async def test_seed_share_goes_out_when_every_gfs_can_rotate_the_key(stack):
    space, fed = await _relay_admin_space(stack)
    gfs = MagicMock()
    gfs.authority_key_revocable = AsyncMock(return_value=True)
    stack.space_svc._gfs = gfs
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert len(_seed_shares(fed)) == 1


async def test_seed_share_rechecks_the_admin_seat_right_before_sending(stack):
    """A share that waited (a GFS probe, an echo-triggered re-share) while
    the owner revoked that household must not hand it the seed: the seat
    and the delegation are checked again right before the send."""
    space, fed = await _relay_admin_space(stack)
    gfs = MagicMock()

    async def kicked_while_probing(_space_id):
        await stack.space_svc._remote_members.set_role(
            space.id, "relay-peer", "ru1", "member"
        )
        return True

    gfs.authority_key_revocable = kicked_while_probing
    stack.space_svc._gfs = gfs
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert _seed_shares(fed) == []


async def test_seed_share_never_goes_out_with_delegation_turned_off_meanwhile(stack):
    space, fed = await _relay_admin_space(stack)
    gfs = MagicMock()

    async def delegation_off_while_probing(_space_id):
        current = await stack.space_repo.get(space.id)
        await stack.space_repo.save(
            replace(
                current,
                features=replace(current.features, delegated_admin_authority=False),
            )
        )
        return True

    gfs.authority_key_revocable = delegation_off_while_probing
    stack.space_svc._gfs = gfs
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert _seed_shares(fed) == []


async def test_seed_share_with_no_gfs_wired_skips_the_gfs_gate(stack):
    space, fed = await _relay_admin_space(stack)
    stack.space_svc._gfs = None
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert len(_seed_shares(fed)) == 1


async def test_a_seed_share_that_raises_counts_as_out(stack):
    """Whether a raising send left is unknown: counted as shared."""
    space, fed = await _relay_admin_space(stack)
    fed.send_with_mesh_fallback = AsyncMock(side_effect=RuntimeError("boom"))
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert await stack.space_repo.get_seed_shared_epoch(space.id) is not None


async def test_seed_share_never_pairs_a_seed_with_another_key(stack):
    """A rotation that swaps the key between the share's reads must not
    ship the new seed under the old key / cert: the share is skipped (the
    rotation re-shares to the remaining admins itself)."""
    space, fed = await _relay_admin_space(stack)
    other = generate_identity_keypair()
    repo = stack.space_svc._spaces
    real_get_seed = repo.get_space_seed

    async def seed_then_rotate(space_id):
        seed = await real_get_seed(space_id)
        await repo.rotate_authority_key(
            space_id,
            public_key_hex=other.public_key.hex(),
            seed=other.private_key,
            key_epoch=space.authority_key_epoch + 1,
        )
        repo.get_space_seed = real_get_seed
        return seed

    repo.get_space_seed = seed_then_rotate
    await stack.space_svc.share_admin_signing_seed(space, instance_id="relay-peer")
    assert _seed_shares(fed) == []


async def test_list_pending_join_requests_resolves_applicant_display_names(stack):
    """The pending-request list carries a resolved ``display_name`` so the
    SPA queue shows a person, not a raw 32-char user id — for a remote
    applicant (an admin/mod elevation, whose seat holds the name) and a
    local applicant alike. #698.
    """
    from socialhome.domain.space import SpaceRole

    anna = await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")

    # A local admin elevation: bob redeems an admin link.
    tok = await stack.space_repo.create_invite_token(
        space.id, anna.user_id, uses=1, role=SpaceRole.ADMIN.value
    )
    await stack.space_svc.accept_invite_token(tok, user_id=bob.user_id)

    # A remote applicant seated as a remote member with a display name.
    await stack.space_repo.add_space_instance(space.id, "peer-remote")
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-remote",
        user_id="ruid-carol",
        user_pk=None,
        display_name="Carol Remote",
        role=SpaceRole.MEMBER.value,
    )
    await stack.space_repo.save_join_request(
        space.id,
        "ruid-carol",
        requested_role=SpaceRole.ADMIN.value,
        remote_applicant_instance_id="peer-remote",
    )

    rows = await stack.space_svc.list_pending_join_requests(
        space.id, actor_username="anna"
    )
    by_user = {r["user_id"]: r for r in rows}
    assert by_user[bob.user_id]["display_name"] == "bob"
    assert by_user["ruid-carol"]["display_name"] == "Carol Remote"


# ─── Roster snapshot (v_32) ────────────────────────────────────────────


def _snapshots(fed, to=None):
    """``(to_instance_id, entries)`` of every SPACE_ROSTER_SNAPSHOT sent."""
    from socialhome.domain.federation import FederationEventType

    out = []
    for c in fed.send_with_mesh_fallback.await_args_list:
        kw = c.kwargs
        if kw.get("event_type") is not FederationEventType.SPACE_ROSTER_SNAPSHOT:
            continue
        if to is None or kw["to_instance_id"] == to:
            out.append((kw["to_instance_id"], kw["payload"]["entries"]))
    return out


async def _hosted_space_with_seats(stack):
    owner = await stack.provision_user("hosty")
    space = await stack.space_svc.create_space(owner_username="hosty", name="S")
    fed, fed_repo = _invite_fed()
    fed_repo.get_instance = AsyncMock(return_value=None)
    remote = await _wire_remote_members(stack)
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=remote,
    )
    return owner, space, fed, remote


async def _seat(remote, space_id, instance_id, user_id, role="member"):
    await remote.add(
        space_id=space_id,
        instance_id=instance_id,
        user_id=user_id,
        user_pk=None,
        display_name=user_id,
        role=role,
    )


async def test_an_admin_elevation_is_one_request_per_household_and_person(stack):
    """A pending admin elevation is keyed on (household, user id), never
    on the user id alone — the other household chooses that. Somebody
    holding a leaked admin link who redeems first under a victim's user id
    must not swallow the victim's own request: both are filed, each with
    its household, a repeat from the same household still files nothing
    new, and approving one leaves the other pending and its seat a member.
    """
    _owner, space, _fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-attacker", "u-victim")
    await _seat(remote, space.id, "peer-victim", "u-victim")
    for household in ("peer-attacker", "peer-victim", "peer-attacker"):
        await stack.space_svc.file_admin_elevation_request(
            space.id, "u-victim", remote_instance_id=household
        )

    rows = await stack.space_svc.list_pending_join_requests(
        space.id, actor_username="hosty"
    )
    assert sorted(r["remote_applicant_instance_id"] for r in rows) == [
        "peer-attacker",
        "peer-victim",
    ]
    assert {r["requested_role"] for r in rows} == {SpaceRole.ADMIN.value}

    mine = next(r for r in rows if r["remote_applicant_instance_id"] == "peer-victim")
    await stack.space_svc.approve_join_request(mine["id"], actor_username="hosty")

    assert (await remote.get(space.id, "peer-victim", "u-victim")).role == "admin"
    assert (await remote.get(space.id, "peer-attacker", "u-victim")).role == "member"
    left = await stack.space_svc.list_pending_join_requests(
        space.id, actor_username="hosty"
    )
    assert [r["remote_applicant_instance_id"] for r in left] == ["peer-attacker"]


async def test_two_concurrent_admin_redeems_from_one_household_file_one_request(
    stack,
):
    """Two redeems of an admin link by one household at the same moment
    both pass the "already on file?" read; the unique index (migration
    0148) lets one insert through, and the admins are told once. A local
    member's two concurrent redeems likewise."""
    _owner, space, _fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-far", "u-far")
    bob = await stack.provision_user("bob")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id,
            user_id=bob.user_id,
            role=SpaceRole.MEMBER,
            joined_at="2026-01-01T00:00:00",
        )
    )
    filed: list[SpaceJoinRequested] = []

    async def _grab(event: SpaceJoinRequested) -> None:
        filed.append(event)

    stack.bus.subscribe(SpaceJoinRequested, _grab)

    await asyncio.gather(
        *(
            stack.space_svc.file_admin_elevation_request(
                space.id, "u-far", remote_instance_id="peer-far"
            )
            for _ in range(4)
        ),
        *(
            stack.space_svc.file_admin_elevation_request(space.id, bob.user_id)
            for _ in range(4)
        ),
    )

    rows = await stack.space_repo.list_pending_join_requests(space.id)
    assert sorted(
        (r["remote_applicant_instance_id"] or "", r["user_id"]) for r in rows
    ) == [
        ("", bob.user_id),
        ("peer-far", "u-far"),
    ]
    assert sorted(e.request_id for e in filed) == sorted(r["id"] for r in rows)


async def test_a_local_admin_elevation_does_not_hide_a_remote_one(stack):
    """A local member's pending elevation and another household's under
    the same user id are two requests, whichever is filed first."""
    owner, space, _fed, remote = await _hosted_space_with_seats(stack)
    bob = await stack.provision_user("bob")
    tok = await stack.space_repo.create_invite_token(
        space.id, owner.user_id, uses=1, role=SpaceRole.ADMIN.value
    )
    await stack.space_svc.accept_invite_token(tok, user_id=bob.user_id)
    await _seat(remote, space.id, "peer-far", bob.user_id)
    await stack.space_svc.file_admin_elevation_request(
        space.id, bob.user_id, remote_instance_id="peer-far"
    )
    await stack.space_svc.file_admin_elevation_request(space.id, bob.user_id)

    rows = await stack.space_repo.list_pending_join_requests(space.id)
    assert sorted(r["remote_applicant_instance_id"] or "" for r in rows) == [
        "",
        "peer-far",
    ]


async def test_a_new_member_household_is_sent_one_signed_roster_snapshot(stack):
    """After seating, the host sends the joiner its whole roster in ONE
    event — every seat but the joiner's own household's, local owner
    included — each entry authority-signed like live gossip, at the seat's
    own version; the roster counter moves only for the joiner's own seat."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.services.space_crypto_service import verify_authority_event

    owner, space, fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-early", "u-early")
    await _seat(remote, space.id, "peer-new", "u-new")
    seq_before = (await stack.space_repo.get(space.id)).roster_sequence
    await stack.space_svc.broadcast_remote_member_joined(
        space.id,
        instance_id="peer-new",
        user_id="u-new",
        user_pk=None,
        display_name="New",
    )
    snaps = _snapshots(fed)
    assert [to for to, _ in snaps] == ["peer-new"]
    entries = snaps[0][1]
    by_user = {e["payload"]["user_id"]: e for e in entries}
    assert set(by_user) == {"u-early", owner.user_id}
    assert by_user["u-early"]["payload"]["instance_id"] == "peer-early"
    assert by_user[owner.user_id]["payload"]["instance_id"] == stack.iid
    # The owner's seat ships as ``owner`` so the member household can record
    # it (migration 0070); every other seat keeps its mirrorable role.
    assert by_user[owner.user_id]["payload"]["role"] == "owner"
    assert by_user["u-early"]["payload"]["role"] == "member"
    pub = bytes.fromhex((await stack.space_repo.get(space.id)).identity_public_key)
    for e in entries:
        p = e["payload"]
        assert e["event_type"] == FederationEventType.SPACE_MEMBER_JOINED.value
        assert verify_authority_event(
            event_type=e["event_type"],
            space_id=space.id,
            payload={
                k: v
                for k, v in p.items()
                if k not in ("authority_sig", "authority_sig_suite")
            },
            authority_sig=p["authority_sig"],
            authority_sig_suite=p["authority_sig_suite"],
            space_public_key=pub,
        )
    assert (await stack.space_repo.get(space.id)).roster_sequence == seq_before + 1


async def test_roster_snapshot_entries_are_signed_off_the_event_loop(
    stack, monkeypatch
):
    """Signing seats x households every tick is CPU work; it runs in a
    worker thread, not on the event loop."""
    import threading

    from socialhome.services import space_service as space_service_mod

    real_sign = space_service_mod.sign_authority_event
    threads: list[int] = []

    def _spy(**kwargs):
        threads.append(threading.get_ident())
        return real_sign(**kwargs)

    monkeypatch.setattr(space_service_mod, "sign_authority_event", _spy)
    _owner, space, _fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-early", "u-early")
    await _seat(remote, space.id, "peer-new", "u-new")
    threads.clear()
    assert await stack.space_svc.send_roster_snapshot(
        space.id, to_instance_id="peer-new"
    )
    assert len(threads) == 2
    assert threading.get_ident() not in threads


async def test_a_roster_of_a_thousand_seats_goes_in_parts_a_gfs_member_can_take(stack):
    """One event with every seat of a large space passed what a household
    behind a GFS takes. The snapshot goes in parts — each an ordinary
    ``SPACE_ROSTER_SNAPSHOT`` (entries are signed and merged one by one, so
    the receiver is unchanged), each small enough for a JSON envelope on the
    relay — and the member ends with every seat. Only the last part says
    what the roster is complete up to."""
    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    for n in range(1000):
        await _seat(remote, space.id, f"peer-{n % 400}", f"u-{n:04d}")
    await _seat(remote, space.id, "peer-gfs", "u-gfs")
    fed.send_with_mesh_fallback.reset_mock()
    assert await stack.space_svc.send_roster_snapshot(
        space.id, to_instance_id="peer-gfs"
    )
    payloads = [
        c.kwargs["payload"]
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs["event_type"] is _RosterFET.SPACE_ROSTER_SNAPSHOT
    ]
    assert len(payloads) > 3
    seats = [e["payload"]["user_id"] for p in payloads for e in p["entries"]]
    assert len(seats) == len(set(seats))
    assert {f"u-{n:04d}" for n in range(1000)} <= set(seats)
    for payload in payloads:
        assert payload["space_id"] == space.id
        entries = payload["entries"]
        # The entries plus the list's brackets and commas.
        assert (
            len(nbjson.dumps(entries)) <= ROSTER_SNAPSHOT_PART_BYTES + len(entries) + 1
        )
        # Encrypted and base64'ed inside the envelope, next to its fields.
        assert len(nbjson.dumps(payload)) * 4 // 3 + 4096 < RELAY_MAX_ENVELOPE_BYTES
    # Every part names its send, its place and the version: the receiver
    # notes the roster complete only once it applied them all.
    assert {p["roster_version"] for p in payloads} == {payloads[0]["roster_version"]}
    assert len({p["snapshot_id"] for p in payloads}) == 1
    assert [p["part"] for p in payloads] == list(range(len(payloads)))
    assert {p["parts"] for p in payloads} == {len(payloads)}


async def test_a_small_roster_is_still_one_snapshot_event(stack):
    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    for n in range(20):
        await _seat(remote, space.id, f"peer-{n}", f"u-{n}")
    await _seat(remote, space.id, "peer-new", "u-new")
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-new")
    [(_to, entries)] = _snapshots(fed, to="peer-new")
    assert len(entries) >= 21
    payload = fed.send_with_mesh_fallback.await_args_list[-1].kwargs["payload"]
    assert "roster_version" in payload
    assert not {"snapshot_id", "part", "parts"} & set(payload)


async def test_an_invite_link_redeem_sends_no_snapshot(stack):
    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-new", "u-new")
    await stack.space_svc.broadcast_remote_member_joined(
        space.id,
        instance_id="peer-new",
        user_id="u-new",
        user_pk=None,
        display_name="New",
        send_snapshot=False,
    )
    assert _snapshots(fed) == []


async def test_no_roster_snapshot_to_a_household_below_v32(stack):
    _owner, space, fed, _remote = await _hosted_space_with_seats(stack)

    async def _supports(instance_id, *, min_version):
        return min_version < 32

    fed.peer_supports = _supports
    fed.space_member_supports = _supports
    await stack.space_svc.broadcast_remote_member_joined(
        space.id, instance_id="peer-old", user_id="u", user_pk=None, display_name="U"
    )
    assert _snapshots(fed) == []


async def test_the_hosts_mirror_tracks_the_gossip_version(stack):
    """The host's own mirror must hold the version it announced, or a
    snapshot built from it ships an older version receivers drop."""
    from socialhome.domain.federation import FederationEventType

    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-x", "u-x")
    await stack.space_svc.broadcast_remote_member_joined(
        space.id, instance_id="peer-x", user_id="u-x", user_pk=None, display_name="X"
    )
    gossip = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)[-1]
    announced = gossip.args[2]["member_version"]
    row = await remote.get(space.id, "peer-x", "u-x")
    assert row is not None and row.member_version == announced


async def test_a_demotion_before_the_accept_reaches_the_joiner(stack):
    """u-x is an admin when the joiner's invitation is built, then demoted
    before the joiner accepts (it missed that gossip — it was not a member
    yet). The snapshot carries the demotion at a version above the
    invitation's, so the joiner's merge applies it."""
    from socialhome.domain.federation import FederationEventType

    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-x", "u-x", role="admin")
    await stack.space_svc.broadcast_remote_member_joined(
        space.id,
        instance_id="peer-x",
        user_id="u-x",
        user_pk=None,
        display_name="X",
        role="admin",
    )
    invite_version = (await remote.get(space.id, "peer-x", "u-x")).member_version
    await remote.set_role(space.id, "peer-x", "u-x", "member")
    space_row = await stack.space_repo.get(space.id)
    await stack.space_svc._emit_member_roster_gossip(
        space_row,
        user_id="u-x",
        instance_id="peer-x",
        display_name="X",
        user_pk=None,
        role="member",
        tombstoned=False,
    )
    await _seat(remote, space.id, "peer-new", "u-new")
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-new")
    entry = next(
        e
        for e in _snapshots(fed, to="peer-new")[-1][1]
        if e["payload"]["user_id"] == "u-x"
    )
    assert entry["event_type"] == FederationEventType.SPACE_MEMBER_JOINED.value
    assert entry["payload"]["role"] == "member"
    assert entry["payload"]["member_version"] > invite_version


async def test_a_kick_before_the_accept_reaches_the_joiner_as_a_removal(stack):
    from socialhome.domain.federation import FederationEventType

    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-x", "u-x")
    invite_version = (await remote.get(space.id, "peer-x", "u-x")).member_version
    await remote.remove(space.id, "peer-x", "u-x")
    space_row = await stack.space_repo.get(space.id)
    await stack.space_svc._emit_member_roster_gossip(
        space_row,
        user_id="u-x",
        instance_id="peer-x",
        display_name="X",
        user_pk=None,
        role="member",
        tombstoned=True,
    )
    await _seat(remote, space.id, "peer-new", "u-new")
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-new")
    entry = next(
        e
        for e in _snapshots(fed, to="peer-new")[-1][1]
        if e["payload"]["user_id"] == "u-x"
    )
    assert entry["event_type"] == FederationEventType.SPACE_MEMBER_LEFT.value
    assert entry["payload"]["member_version"] > invite_version


async def test_an_upgrade_to_v32_triggers_a_snapshot(stack):
    from socialhome.domain.events import PeerProtoVersionRaised

    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    await _seat(remote, space.id, "peer-up", "u-up")
    await _seat(remote, space.id, "peer-other", "u-o")
    await stack.space_repo.add_space_instance(space.id, "peer-up")
    await stack.space_svc.on_peer_proto_version_raised(
        PeerProtoVersionRaised(instance_id="peer-up", old_version=31, new_version=32)
    )
    assert [to for to, _ in _snapshots(fed)] == ["peer-up"]
    # Already past the line — nothing new to send.
    await stack.space_svc.on_peer_proto_version_raised(
        PeerProtoVersionRaised(instance_id="peer-up", old_version=32, new_version=33)
    )
    assert len(_snapshots(fed)) == 1


def _begin(space_id: str, sender: str, **fields):
    """A member household's SPACE_SYNC_BEGIN with *fields*."""
    return FederationEvent(
        msg_id="m-begin",
        event_type=FederationEventType.SPACE_SYNC_BEGIN,
        from_instance=sender,
        to_instance="self",
        timestamp="2026-10-22T00:00:00+00:00",
        payload={"sync_id": "s", "space_id": space_id, **fields},
        space_id=space_id,
    )


def _begin_with_echo(space_id: str, sender: str, echo: object):
    return _begin(space_id, sender, roster_echo=echo)


async def _digest_begin(stack, space, sender, *, digest=None, cert_epoch=None):
    """A BEGIN carrying *sender*'s roster digest — by default the one the
    host computes for it (its mirror is right)."""
    row = await stack.space_repo.get(space.id)
    if digest is None:
        digest = await stack.space_svc.roster_digest_of(row, sender)
    return _begin(
        space.id, sender, roster_digest=roster_digest_wire(digest, cert_epoch)
    )


async def _members_with_households(stack, n: int, *, source=None):
    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    stack.space_svc._federation_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(source=source)
    )
    insts = [f"peer-{i}" for i in range(n)]
    for i, inst in enumerate(insts):
        await _seat(remote, space.id, inst, f"u-{i}")
        await stack.space_repo.add_space_instance(space.id, inst)
    return space, fed, remote, insts


def test_the_host_runs_no_roster_timer():
    """Blocker 1: no snapshot on the host's own timer — a household that
    never sends a BEGIN (a follower-only household of a global space) gets
    nothing periodic, only seat / upgrade snapshots and live gossip."""
    assert not hasattr(SpaceService, "send_hosted_roster_snapshots")


async def test_the_digest_is_what_a_snapshot_leaves_on_the_member(stack):
    """The host's digest for a household is exactly the digest of the live
    seats a snapshot to it carries, as the member mirrors them (the
    owner's ``owner`` mirrored as ``member``)."""
    space, fed, remote, _insts = await _members_with_households(stack, 3)
    await _seat(remote, space.id, "peer-1", "u-admin", role="admin")
    await _seat(remote, space.id, "peer-2", "u-gone")
    await remote.remove(space.id, "peer-2", "u-gone")
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-0")
    (_to, entries) = _snapshots(fed, to="peer-0")[-1]
    mirrored = [
        (
            e["payload"]["instance_id"],
            e["payload"]["user_id"],
            mirrorable_remote_role(e["payload"]["role"]),
        )
        for e in entries
        if e["event_type"] == FederationEventType.SPACE_MEMBER_JOINED.value
    ]
    row = await stack.space_repo.get(space.id)
    assert roster_digest(mirrored) == await stack.space_svc.roster_digest_of(
        row, "peer-0"
    )


@pytest.mark.parametrize("source", [None, "space_session"])
async def test_a_member_whose_mirror_is_right_is_sent_nothing(stack, source):
    """No change → 0 envelopes, whatever the path the household is reached
    by (paired, or seated from an invite link over the GFS relay)."""

    space, fed, _remote, insts = await _members_with_households(
        stack, 3, source=InstanceSource(source) if source else None
    )
    for _ in range(48):
        for inst in insts:
            await stack.space_svc.on_sync_begin_roster(
                await _digest_begin(stack, space, inst)
            )
    assert _snapshots(fed) == []


class _Clock:
    """The roster repair's monotonic clock, moved by hand."""

    def __init__(self, monkeypatch) -> None:

        self.now = 1000.0
        monkeypatch.setattr(ss_mod, "_monotonic", lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _answer(stack, event) -> None:
    """Hand *event* to the repair (an admitted BEGIN) and let the repair
    snapshot it schedules go out."""
    await stack.space_svc.on_sync_begin_roster(event)
    await stack.space_svc.wait_roster_repairs()


def _certs(epoch: int | None):
    certs = MagicMock()
    certs.cert_epoch_for_peer = AsyncMock(return_value=epoch)
    certs.cert_for_peer = AsyncMock(
        return_value=None if epoch is None else {"epoch": epoch}
    )
    certs.writer_key_for_peer = AsyncMock(return_value=None)
    certs.channel_grant_for_peer = AsyncMock(return_value=None)
    certs.issue_for_instance = AsyncMock(side_effect=AssertionError("signed"))
    return certs


async def test_a_missed_gossip_gets_exactly_one_snapshot(stack, monkeypatch):
    """A household whose digest differs gets ONE snapshot in reply to its
    BEGIN; the other household, whose mirror is right, nothing."""
    _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 2)
    for _ in range(3):
        await _answer(
            stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64)
        )
    await _answer(stack, await _digest_begin(stack, space, "peer-1"))
    assert [to for to, _ in _snapshots(fed)] == ["peer-0"]


async def _gossip_a_change(stack, space, remote, user: str) -> None:
    """A roster change on the host (a seat joins, gossip goes out): its
    ``roster_sequence`` moves."""
    await _seat(remote, space.id, "peer-x", user)
    await stack.space_svc._emit_member_roster_gossip(
        await stack.space_repo.get(space.id),
        user_id=user,
        instance_id="peer-x",
        display_name=user,
        user_pk=None,
        role="member",
        tombstoned=False,
    )


async def test_fifty_random_digests_in_half_an_hour_buy_one_snapshot(
    stack, monkeypatch
):
    """Review C1(b): a member varying its digest on every BEGIN gets ONE
    repair per cooldown, whatever it claims."""
    clock = _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    for _ in range(50):
        await _answer(
            stack,
            await _digest_begin(stack, space, "peer-0", digest=os.urandom(32).hex()),
        )
        clock.advance(30)
    assert len(_snapshots(fed)) == 1


async def test_a_begin_without_a_digest_from_a_current_member_asks_nothing(
    stack, monkeypatch
):
    """S1: from a household at or above the digest line
    (``MIN_FOR_ROSTER_DIGEST``) a BEGIN without a digest means "no repair
    asked" — never "send everything"."""
    _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    for _ in range(3):
        await _answer(stack, _begin(space.id, "peer-0"))
    assert _snapshots(fed) == []
    asked = [c.kwargs["min_version"] for c in fed.space_member_supports.await_args_list]
    assert FederationCapability.MIN_FOR_ROSTER_DIGEST in asked


async def test_consecutive_mismatches_in_an_active_space_double_the_cooldown(
    stack, monkeypatch, caplog
):
    """Round 5 (was the round-4 port of finding 1): snapshots are lost while
    gossip keeps reaching the member, so its digest moves on every BEGIN.
    Every CONSECUTIVE mismatch answered with a sent snapshot doubles the
    cooldown (30 min, 1 h, 2 h … a day), whether or not the digest moved —
    an unhealable mismatch in an active space cannot cost a snapshot every
    30 min forever. No WARNING."""
    clock = _Clock(monkeypatch)
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    sent_at: list[float] = []
    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        for step in range(48 * 3):  # 3 days, a change and a BEGIN every 30 min
            await _gossip_a_change(stack, space, remote, f"u-c{step}")
            before = len(_snapshots(fed))
            await _answer(
                stack,
                await _digest_begin(stack, space, "peer-0", digest=f"{step:064x}"),
            )
            if len(_snapshots(fed)) > before:
                sent_at.append(clock.now)
            clock.advance(30 * 60)
    gaps = [round((b - a) / 3600, 1) for a, b in itertools.pairwise(sent_at)]
    assert gaps == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 24.0]
    assert not caplog.records


async def test_rev_v80_active_space_is_answered_every_cooldown_without_a_warning(
    stack, monkeypatch, caplog
):
    """Round-4 finding 2 (reviewer repro): a released v_80 household in an
    active space applies every snapshot (its echo reaches the version sent)
    and is answered again after each roster change — never called drift,
    never backed off."""
    clock = _Clock(monkeypatch)
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    fed.space_member_supports = AsyncMock(
        side_effect=lambda iid, *, min_version: min_version < 81
    )
    await _gossip_a_change(stack, space, remote, "u-a")
    await _answer(stack, _begin(space.id, "peer-0"))  # no echo yet: everything
    assert len(_snapshots(fed)) == 1
    applied = int((await stack.space_repo.get(space.id)).roster_sequence)
    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        for step in range(8):  # 4 h, one roster change per 30 min
            clock.advance(15 * 60)
            await _gossip_a_change(stack, space, remote, f"u-b{step}")
            clock.advance(15 * 60)
            echo = {"roster_version": applied, "cert_epoch": None}
            await _answer(stack, _begin_with_echo(space.id, "peer-0", echo))
            applied = int((await stack.space_repo.get(space.id)).roster_sequence)
    assert len(_snapshots(fed)) == 1 + 8
    assert not caplog.records


async def test_rev_busy_space_member_without_gossip_is_repaired_at_once(
    stack, monkeypatch
):
    """Round-4 finding 3 (reviewer repro): in a space whose roster moves
    every 5 min, a member whose gossip never arrives is repaired on its
    first BEGIN (there is no grace keyed on the host's latest change); while
    it keeps answering the SAME wrong digest the cooldown doubles to a day."""
    clock = _Clock(monkeypatch)
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    sent_at: list[float] = []
    for step in range(48 * 3):  # 3 days of 30 min, a change every 5 min
        await _gossip_a_change(stack, space, remote, f"u-d{step}")
        clock.advance(5 * 60)
        if step % 6 == 5:
            before = len(_snapshots(fed))
            await _answer(
                stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64)
            )
            if len(_snapshots(fed)) > before:
                sent_at.append(clock.now)
    assert sent_at and sent_at[0] == 1000.0 + 30 * 60
    gaps = [b - a for a, b in itertools.pairwise(sent_at)]
    assert gaps == sorted(gaps) and max(gaps) <= 24 * 60 * 60 + 30 * 60
    assert len(sent_at) <= 8


async def test_the_cooldown_doubles_and_starts_over_on_a_match(stack, monkeypatch):
    """B: 30 min, then — on every consecutive mismatch answered with a sent
    snapshot — 1 h, 2 h … capped at a day; a matching digest puts it back
    at 30 min."""
    clock = _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)

    async def wrong(digest="0" * 64):
        await _answer(stack, await _digest_begin(stack, space, "peer-0", digest=digest))

    await wrong()
    assert len(_snapshots(fed)) == 1
    clock.advance(30 * 60)
    await wrong("1" * 64)  # another wrong digest: resent, the cooldown now 1 h
    assert len(_snapshots(fed)) == 2
    clock.advance(59 * 60)
    await wrong()
    assert len(_snapshots(fed)) == 2
    clock.advance(60)
    await wrong()  # cooldown now 2 h
    assert len(_snapshots(fed)) == 3
    for _ in range(10):
        clock.advance(24 * 60 * 60)
        await wrong()
    assert len(_snapshots(fed)) == 13  # capped at one a day
    await _answer(stack, await _digest_begin(stack, space, "peer-0"))  # it matches
    clock.advance(24 * 60 * 60)
    await wrong()
    clock.advance(30 * 60)
    await wrong()  # back at 30 min
    assert len(_snapshots(fed)) == 15


async def test_a_snapshot_that_did_not_go_out_waits_a_retry_without_doubling(
    stack, monkeypatch
):
    """Finding 5 / round 5: a snapshot built but not sent waits
    ``ROSTER_REPAIR_RETRY_S`` (no build on every BEGIN, no doubling); one
    that fails before it is built (a household below the snapshot line)
    records nothing and costs no budget."""
    clock = _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    real = fed.send_with_mesh_fallback
    fed.send_with_mesh_fallback = AsyncMock(side_effect=RuntimeError("down"))
    await _answer(stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64))
    fed.send_with_mesh_fallback = real
    clock.advance(ss_mod.ROSTER_REPAIR_RETRY_S - 60)
    await _answer(stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64))
    assert _snapshots(fed) == []
    clock.advance(120)
    await _answer(stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64))
    assert len(_snapshots(fed)) == 1
    assert stack.space_svc._roster_repairs[space.id]["peer-0"].cooldown == (
        ss_mod.ROSTER_REPAIR_COOLDOWN_S
    )
    supports = fed.space_member_supports
    fed.space_member_supports = AsyncMock(return_value=False)
    budget = stack.space_svc._roster_budget
    used = dict(budget._windows)
    await _answer(stack, await _digest_begin(stack, space, "peer-1", digest="0" * 64))
    assert "peer-1" not in stack.space_svc._roster_repairs[space.id]
    assert budget._windows == used
    fed.space_member_supports = supports


async def _another_hosted_space(stack, fed, remote, name: str, households: list[str]):
    space = await stack.space_svc.create_space(owner_username="hosty", name=name)
    for i, inst in enumerate(households):
        await _seat(remote, space.id, inst, f"u-{name}-{i}")
        await stack.space_repo.add_space_instance(space.id, inst)
    return space


async def test_one_space_cannot_starve_the_others_repairs(stack, monkeypatch):
    """C / round 5: at most ``ROSTER_REPAIR_PER_SPACE_PER_MINUTE`` repair
    snapshots a minute for one space and ``ROSTER_REPAIR_PER_MINUTE``
    across all — twenty mismatched households in one space (sybil
    followers of a public space, a restart) leave room for every other
    space. A household held back asks again on its next BEGIN."""
    clock = _Clock(monkeypatch)
    big, fed, remote, insts = await _members_with_households(stack, 20)
    others = [
        await _another_hosted_space(stack, fed, remote, f"o{n}", [f"q-{n}"])
        for n in range(5)
    ]
    for inst in insts:
        await _answer(stack, await _digest_begin(stack, big, inst, digest="0" * 64))
    assert len(_snapshots(fed)) == ss_mod.ROSTER_REPAIR_PER_SPACE_PER_MINUTE
    for n, other in enumerate(others):
        await _answer(
            stack, await _digest_begin(stack, other, f"q-{n}", digest="0" * 64)
        )
    sent = [to for to, _ in _snapshots(fed)]
    assert len(sent) == ss_mod.ROSTER_REPAIR_PER_MINUTE  # the global cap
    assert sum(to.startswith("q-") for to in sent) == (
        ss_mod.ROSTER_REPAIR_PER_MINUTE - ss_mod.ROSTER_REPAIR_PER_SPACE_PER_MINUTE
    )
    clock.advance(61)
    for inst in insts:
        await _answer(stack, await _digest_begin(stack, big, inst, digest="0" * 64))
    assert len(_snapshots(fed)) == (
        ss_mod.ROSTER_REPAIR_PER_MINUTE + ss_mod.ROSTER_REPAIR_PER_SPACE_PER_MINUTE
    )


async def test_a_writer_cert_behind_or_ahead_is_a_mismatch_like_any_other(
    stack, monkeypatch
):
    """N6, folded into the one rule: the digest right but the writer-cert
    epoch not the one we would send is a mismatch — one snapshot carrying
    only the credentials (the roster matched), read without signing a cert
    to decide."""
    clock = _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    certs = _certs(7)
    stack.space_svc._writer_certs = certs
    await _answer(stack, await _digest_begin(stack, space, "peer-0", cert_epoch=7))
    assert _snapshots(fed) == []
    await _answer(stack, await _digest_begin(stack, space, "peer-0", cert_epoch=6))
    (_to, entries) = _snapshots(fed, to="peer-0")[-1]
    assert entries == []
    payload = fed.send_with_mesh_fallback.await_args.kwargs["payload"]
    assert payload["writer_cert"] == {"epoch": 7}
    clock.advance(30 * 60)
    await _answer(stack, await _digest_begin(stack, space, "peer-0", cert_epoch=8))
    assert len(_snapshots(fed)) == 2
    certs.issue_for_instance.assert_not_awaited()


async def test_a_snapshot_carries_the_tombstones_of_the_last_30_days(stack):
    """Round 5: the host's own removals ride a repair snapshot with their
    version and signature — those at most ``ROSTER_TOMBSTONE_WINDOW_S``
    old (``removed_at``); older ones stay on the host only."""
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    for user, age_days in (("u-recent", 1), ("u-old", 31)):
        await _seat(remote, space.id, "peer-x", user)
        await remote.remove(space.id, "peer-x", user)
        await stack.db.enqueue(
            "UPDATE space_remote_members SET removed_at=datetime('now', ?) "
            "WHERE space_id=? AND user_id=?",
            (f"-{age_days} days", space.id, user),
        )
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-0")
    left = {
        e["payload"]["user_id"]
        for e in _snapshots(fed, to="peer-0")[-1][1]
        if e["event_type"] == FederationEventType.SPACE_MEMBER_LEFT.value
    }
    assert left == {"u-recent"}


def _left_users(fed, to="peer-0"):
    return {
        e["payload"]["user_id"]
        for e in _snapshots(fed, to=to)[-1][1]
        if e["event_type"] == FederationEventType.SPACE_MEMBER_LEFT.value
    }


async def test_a_member_offline_31_days_is_healed_on_the_second_repair(
    stack, monkeypatch
):
    """SF1 (round 5 review): a kick older than the tombstone window — the
    member was offline 31 days, its LEFT gossip left the outbox after 7 —
    rides the next, consecutive repair: a repair that follows one which
    did not heal carries EVERY tombstone, so a kicked household never stays
    live (and fed space content) forever."""
    clock = _Clock(monkeypatch)
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    await _seat(remote, space.id, "peer-k", "u-kicked")
    await remote.remove(space.id, "peer-k", "u-kicked")
    await stack.db.enqueue(
        "UPDATE space_remote_members SET removed_at=datetime('now', '-31 days') "
        "WHERE space_id=? AND user_id='u-kicked'",
        (space.id,),
    )
    await _answer(stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64))
    assert "u-kicked" not in _left_users(fed)
    clock.advance(30 * 60)
    await _answer(stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64))
    assert "u-kicked" in _left_users(fed)


async def test_a_match_shortens_a_long_cooldown_back_to_30_minutes(stack, monkeypatch):
    """SF2: at the day cap a matching digest starts the cooldown over — a
    new miss 30 min after the last snapshot is answered, not 23 h later."""
    clock = _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)

    async def wrong():
        await _answer(
            stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64)
        )

    for _ in range(8):  # up to the day cap
        await wrong()
        clock.advance(24 * 60 * 60)
    sent = len(_snapshots(fed))
    await wrong()  # a snapshot with a day's cooldown
    assert len(_snapshots(fed)) == sent + 1
    clock.advance(10 * 60)
    await _answer(stack, await _digest_begin(stack, space, "peer-0"))  # it matches
    clock.advance(21 * 60)
    await wrong()  # 31 min after the last snapshot
    assert len(_snapshots(fed)) == sent + 2


@pytest.mark.parametrize(
    "where", ["roster_snapshot_entries", "channel_grant_for_peer", "parts"]
)
async def test_a_failed_build_waits_the_retry(stack, monkeypatch, caplog, where):
    """NOTE 5: an exception while the snapshot is built (after the budget
    was charged) is a WARNING and a built-not-sent snapshot: it waits
    ``ROSTER_REPAIR_RETRY_S``, it does not ask again on every BEGIN."""
    clock = _Clock(monkeypatch)
    space, _fed, _remote, _insts = await _members_with_households(stack, 1)

    def _boom(*a, **kw):
        raise RuntimeError("boom")

    if where == "roster_snapshot_entries":
        monkeypatch.setattr(
            SpaceService, "roster_snapshot_entries", lambda *a, **kw: _boom()
        )
    elif where == "parts":
        monkeypatch.setattr(ss_mod, "roster_snapshot_parts", _boom)
    else:
        certs = _certs(None)
        certs.channel_grant_for_peer = AsyncMock(side_effect=RuntimeError("boom"))
        stack.space_svc._writer_certs = certs
    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        await _answer(
            stack, await _digest_begin(stack, space, "peer-0", digest="0" * 64)
        )
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    rec = stack.space_svc._roster_repairs[space.id]["peer-0"]
    assert rec.until == clock.now + ss_mod.ROSTER_REPAIR_RETRY_S


async def test_sent_version_is_the_version_the_snapshot_carried(stack, monkeypatch):
    """NOTE 7: a roster change between the BEGIN and the build — the record
    holds the ``roster_version`` the snapshot carried."""
    _Clock(monkeypatch)
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    stale = await stack.space_repo.get(space.id)
    await _gossip_a_change(stack, space, remote, "u-late")
    await stack.space_svc._repair_roster(
        stale, "peer-0", right=False, took=False, known_version=None
    )
    await stack.space_svc.wait_roster_repairs()
    carried = fed.send_with_mesh_fallback.await_args_list[-1].kwargs["payload"][
        "roster_version"
    ]
    assert carried > int(stale.roster_sequence)
    assert stack.space_svc._roster_repairs[space.id]["peer-0"].sent_version == carried


async def test_a_re_issued_left_is_carried_with_a_fresh_removed_at(stack):
    """NOTE 7: a seat removed long ago, re-tombstoned at a newer version (a
    re-seat and a new kick through gossip) carries a fresh ``removed_at`` —
    the re-issued LEFT rides the next snapshot."""
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    await _seat(remote, space.id, "peer-x", "u-x")
    await remote.remove(space.id, "peer-x", "u-x")
    await stack.db.enqueue(
        "UPDATE space_remote_members SET removed_at=datetime('now', '-40 days') "
        "WHERE space_id=? AND user_id='u-x'",
        (space.id,),
    )
    old = await remote.get_including_tombstones(space.id, "peer-x", "u-x")
    assert await remote.apply_member_event(
        space_id=space.id,
        user_id="u-x",
        instance_id="peer-x",
        display_name="X",
        user_pk=None,
        role="member",
        member_version=old.member_version + 5,
        tombstoned=True,
    )
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-0")
    assert "u-x" in _left_users(fed)


async def test_a_new_snapshot_drops_every_queued_part_of_an_older_one(stack):
    """M2: a newer snapshot with fewer parts would leave the older send's
    higher parts queued — every queued part to that household for that
    space is dropped before the new one goes."""
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    order: list[str] = []
    fed.drop_queued_with_key_prefix = AsyncMock(
        side_effect=lambda *a, **kw: order.append("drop") or 0
    )
    real_send = fed.send_with_mesh_fallback

    async def _send(**kw):
        order.append("send")
        return await real_send(**kw)

    fed.send_with_mesh_fallback = _send
    await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-0")
    fed.drop_queued_with_key_prefix.assert_awaited_once_with(
        "peer-0", roster_snapshot_key_prefix(space.id)
    )
    assert order[0] == "drop" and "send" in order


async def test_the_repair_memory_holds_thousands_of_pairs(stack, monkeypatch):
    """I4 / N8: bounded by live seats, indexed by space — 5000 member
    households answered once are each held back."""
    _Clock(monkeypatch)
    monkeypatch.setattr(ss_mod, "ROSTER_REPAIR_PER_MINUTE", 10**6)
    monkeypatch.setattr(ss_mod, "ROSTER_REPAIR_PER_SPACE_PER_MINUTE", 10**6)
    svc = stack.space_svc
    sent: list[str] = []

    async def _send(
        space_id, *, to_instance_id, known_version=None, charge=None, **_kw
    ):
        assert charge is not None and charge(7)
        sent.append(to_instance_id)
        return True

    monkeypatch.setattr(
        SpaceService, "send_roster_snapshot", lambda self, *a, **kw: _send(*a, **kw)
    )
    space = SimpleNamespace(id="sp", roster_sequence=7)
    for _round in range(2):
        for i in range(5000):
            await svc._repair_roster(
                space,  # type: ignore[arg-type]
                f"peer-{i}",
                right=False,
                took=False,
                known_version=None,
            )
        await svc.wait_roster_repairs()
    assert len(sent) == 5000
    assert len(svc._roster_repairs["sp"]) == 5000


async def test_the_repair_memory_forgets_leavers_and_dissolved_spaces(
    stack, monkeypatch
):
    """N8: pruned per space — a household that left on the space's next
    BEGIN, a dissolved space at once (its cached seats too)."""
    _Clock(monkeypatch)
    space, _fed, _remote, insts = await _members_with_households(stack, 2)
    await _answer(stack, await _digest_begin(stack, space, insts[0], digest="0" * 64))
    assert insts[0] in stack.space_svc._roster_repairs[space.id]
    await stack.space_repo.remove_space_instance(space.id, insts[0])
    await _answer(stack, await _digest_begin(stack, space, insts[1]))
    assert insts[0] not in stack.space_svc._roster_repairs.get(space.id, {})
    await _answer(stack, await _digest_begin(stack, space, insts[1], digest="0" * 64))
    assert stack.space_svc._roster_repairs[space.id]
    assert space.id in stack.space_svc._roster_seats_cache
    await stack.space_svc.dissolve_space(space.id, actor_username="hosty")
    assert space.id not in stack.space_svc._roster_repairs
    assert space.id not in stack.space_svc._roster_seats_cache


@pytest.mark.parametrize(
    "raw",
    [
        {"suite": [], "digest": "a" * 64},
        {"suite": "rd9-" + "x" * 5000, "digest": "a"},
        {"suite": "rd1-sha256", "digest": "x"},
        {"suite": "rd1-sha256", "digest": "a" * 64, "cert_epoch": 2**64},
    ],
)
async def test_a_refused_digest_is_logged_once_an_hour_and_repairs_nothing(
    stack, caplog, monkeypatch, raw
):
    """N5 / round 4: an unknown suite, a suite that is not a string (it used
    to raise TypeError — an ERROR per BEGIN) or a malformed digest repairs
    nothing, falls back to nothing, and is logged at WARNING at most once
    per (space, household) an hour, with the sender's text cut short."""
    clock = _Clock(monkeypatch)
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    with caplog.at_level("WARNING"):
        for _ in range(5):
            await _answer(stack, _begin(space.id, "peer-0", roster_digest=raw))
        clock.advance(61 * 60)
        await _answer(stack, _begin(space.id, "peer-0", roster_digest=raw))
    refused = [r for r in caplog.records if "refused" in r.getMessage()]
    assert len(refused) == 2
    assert all(r.levelno == logging.WARNING for r in caplog.records)
    assert all(len(r.getMessage()) < 300 for r in refused)
    assert _snapshots(fed) == []


async def test_an_older_household_keeps_the_echo_rule(stack, monkeypatch):
    """v_80 (released, below the digest line) sends only ``roster_echo``:
    nothing while it echoes the current roster; a stale echo gets every
    live seat without the removals at or below it; no echo at all the whole
    roster — each at most once per cooldown."""
    clock = _Clock(monkeypatch)
    space, fed, remote, _insts = await _members_with_households(stack, 1)
    fed.space_member_supports = AsyncMock(
        side_effect=lambda iid, *, min_version: min_version < 81  # a v_80 member
    )
    space_row = await stack.space_repo.get(space.id)
    for user in ("u-gone-1", "u-gone-2"):
        await _seat(remote, space.id, "peer-x", user)
        await remote.remove(space.id, "peer-x", user)
        await stack.space_svc._emit_member_roster_gossip(
            space_row,
            user_id=user,
            instance_id="peer-x",
            display_name=user,
            user_pk=None,
            role="member",
            tombstoned=True,
        )
    echoed = (await stack.space_repo.get(space.id)).roster_sequence
    echo = {"roster_version": echoed, "cert_epoch": None}
    await _answer(stack, _begin_with_echo(space.id, "peer-0", echo))
    assert _snapshots(fed) == []
    await _seat(remote, space.id, "peer-x", "u-gone-3")
    await remote.remove(space.id, "peer-x", "u-gone-3")
    await stack.space_svc._emit_member_roster_gossip(
        await stack.space_repo.get(space.id),
        user_id="u-gone-3",
        instance_id="peer-x",
        display_name="g3",
        user_pk=None,
        role="member",
        tombstoned=True,
    )
    await _answer(stack, _begin_with_echo(space.id, "peer-0", echo))
    entries = _snapshots(fed, to="peer-0")[-1][1]
    left = [
        e["payload"]["user_id"]
        for e in entries
        if e["event_type"] == FederationEventType.SPACE_MEMBER_LEFT.value
    ]
    assert left == ["u-gone-3"]
    assert "u-0" not in {e["payload"]["user_id"] for e in entries}  # its own
    assert any(e["payload"]["role"] == "owner" for e in entries)
    # No echo at all: the whole roster — after the cooldown.
    await _answer(stack, _begin(space.id, "peer-0"))
    assert len(_snapshots(fed, to="peer-0")) == 1
    clock.advance(30 * 60)
    await _answer(stack, _begin(space.id, "peer-0"))
    left_all = sorted(
        e["payload"]["user_id"]
        for e in _snapshots(fed, to="peer-0")[-1][1]
        if e["event_type"] == FederationEventType.SPACE_MEMBER_LEFT.value
    )
    assert left_all == ["u-gone-1", "u-gone-2", "u-gone-3"]
    assert len(_snapshots(fed, to="peer-0")) == 2


async def test_a_begin_from_a_non_member_or_for_a_space_we_do_not_host_is_ignored(
    stack,
):
    space, fed, _remote, _insts = await _members_with_households(stack, 1)
    for event in (
        _begin(space.id, "stranger"),
        _begin("unknown-space", "peer-0"),
        _begin_with_echo(space.id, "peer-0", {"roster_version": "x"}),
        _begin_with_echo(space.id, "peer-0", {"roster_version": 1, "cert_epoch": "x"}),
    ):
        await stack.space_svc.on_sync_begin_roster(event)
    assert _snapshots(fed) == []


async def test_the_members_digest_is_of_the_mirror_it_holds(stack):
    """Member side: the digest of every live seat it mirrors outside its
    own household, only toward the space's host."""
    sid, _uid = await _seat_remote_space_with_posts_access(
        stack, actor="mia", posts_access=SpaceFeatureAccess.OPEN
    )
    remote = await _wire_remote_members(stack)
    stack.space_svc._remote_members = remote
    await _seat(remote, sid, "inst-remote-owner", "u-owner")
    await _seat(remote, sid, "peer-z", "u-z", role="admin")
    await _seat(remote, sid, stack.iid, "u-self")
    await _seat(remote, sid, "peer-z", "u-gone")
    await remote.remove(sid, "peer-z", "u-gone")
    got = await stack.space_svc.roster_digest_for(sid, "inst-remote-owner")
    assert got == {
        "suite": ROSTER_DIGEST_SUITE_SHA256,
        "digest": roster_digest(
            [("inst-remote-owner", "u-owner", "member"), ("peer-z", "u-z", "admin")]
        ),
        "cert_epoch": None,
    }
    assert await stack.space_svc.roster_digest_for(sid, "peer-z") is None
    assert await stack.space_svc.roster_digest_for("no-space", "x") is None


async def test_the_members_echo_is_what_it_applied_from_the_host(stack):
    """The member side: the version of the last snapshot applied from the
    host, and the writer-cert epoch held — only toward that host."""
    stack.space_svc.note_roster_snapshot_applied("sp", "host-h", 12)
    certs = MagicMock()
    certs.current_own_cert_wire = AsyncMock(return_value={"epoch": 3})
    stack.space_svc._writer_certs = certs
    assert await stack.space_svc.roster_echo_for("sp", "host-h") == {
        "roster_version": 12,
        "cert_epoch": 3,
    }
    assert await stack.space_svc.roster_echo_for("sp", "someone-else") is None
    assert await stack.space_svc.roster_echo_for("other-space", "host-h") is None


async def test_only_the_host_sends_a_roster_snapshot(stack):
    _owner, space, _fed, _remote = await _hosted_space_with_seats(stack)
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='someone-else' WHERE id=?", (space.id,)
    )
    assert not await stack.space_svc.send_roster_snapshot(
        space.id, to_instance_id="peer-x"
    )


# ─── Snapshot image bounds ─────────────────────────────────────────────


def _noise_webp(width: int, height: int) -> bytes:
    img = Image.frombytes(
        "RGB",
        (width, height),
        random.Random(width).randbytes(width * height * 3),
    )
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=75)
    return buf.getvalue()


class _RecordingImageRepo:
    """The cover / icon repo, recording what is stored."""

    def __init__(self, webp: bytes | None = None) -> None:
        self.webp = webp
        self.hash = "h"
        self.sets: list[bytes] = []

    async def get(self, space_id: str):
        return None if self.webp is None else (self.webp, self.hash)

    async def set(self, space_id, *, bytes_webp, hash, width, height):
        self.webp, self.hash = bytes_webp, hash
        self.sets.append(bytes_webp)

    async def replace_bytes_if_hash(self, space_id, *, bytes_webp, hash):
        if self.webp is None or self.hash != hash:
            return False
        self.webp = bytes_webp
        self.sets.append(bytes_webp)
        return True

    async def clear(self, space_id):
        self.webp = None


def _noise_png(width: int, height: int) -> bytes:
    img = Image.frombytes(
        "RGB", (width, height), random.Random(width).randbytes(width * height * 3)
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize(
    ("setter", "attr", "cap"),
    [
        ("set_cover", "_covers", SPACE_COVER_MAX_BYTES),
        ("set_icon", "_icons", SPACE_ICON_MAX_BYTES),
    ],
)
async def test_an_uploaded_cover_or_icon_is_stored_within_the_one_cap(
    stack, setter, attr, cap
):
    """Owner decision 2026-11-15: ONE cap per image kind, enforced where
    it is set — a large photo is re-encoded to a WebP within it, so every
    member, however reached, gets the same image. Never an error for an
    ordinary photo."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    repo = _RecordingImageRepo()
    setattr(stack.space_svc, attr, repo)
    raw = _noise_png(2400, 1600)
    assert len(raw) > cap
    await getattr(stack.space_svc, setter)(
        space.id, actor_username="anna", raw_bytes=raw
    )
    (stored,) = repo.sets
    assert len(stored) <= cap
    assert Image.open(io.BytesIO(stored)).format == "WEBP"


async def test_an_upload_nothing_fits_is_a_cap_error_not_unreadable(stack, monkeypatch):
    """Minor: when not even the smallest rendition fits the cap, the owner
    is told the image is too large (422 IMAGE_TOO_LARGE) — honest, not
    IMAGE_UNREADABLE. Decodable images practically always fit."""

    async def _never(self, data, max_bytes, **kw):
        return None

    monkeypatch.setattr(ip_mod.ImageProcessor, "fit_within", _never)
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    stack.space_svc._covers = _RecordingImageRepo()
    with pytest.raises(ImageTooLargeError) as err:
        await stack.space_svc.set_cover(
            space.id, actor_username="anna", raw_bytes=_noise_png(120, 80)
        )
    # N10: the real cap, in kB — not "under 1 MB".
    assert err.value.params == {"max_kb": SPACE_COVER_MAX_BYTES // 1000}


async def test_an_upload_over_the_source_pixel_cap_is_refused_before_decoding(
    stack, monkeypatch
):
    """Minor: the set-time thumbnail is bounded by
    ``SPACE_IMAGE_MAX_SOURCE_PIXELS`` (checked on the header, before any
    pixel is decoded), like a profile picture."""
    monkeypatch.setattr(ss_mod, "SPACE_IMAGE_MAX_SOURCE_PIXELS", 100)
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    stack.space_svc._covers = _RecordingImageRepo()
    with pytest.raises(ImageUnreadableError):
        await stack.space_svc.set_cover(
            space.id, actor_username="anna", raw_bytes=_noise_png(120, 80)
        )


async def test_a_pre_cap_cover_that_cannot_fit_is_not_retried_every_send(
    stack, monkeypatch
):
    """Minor: a cover stored before the cap that cannot be made to fit is
    left out (nothing stored) and remembered per (space, version), so the
    next send does not re-encode it again."""
    calls: list[int] = []

    async def _never(self, data, max_bytes, **kw):
        calls.append(len(data))

    monkeypatch.setattr(ip_mod.ImageProcessor, "fit_within", _never)
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    space = dataclasses.replace(space, cover_hash="c-unfit", icon_hash=None)
    covers = _RecordingImageRepo(_noise_webp(1200, 800))
    covers.hash = "c-unfit"
    # N12: the memory is the sender's own (instance state), not a module
    # global — a fresh one starts empty.
    memory = UnfittableImages()
    for _ in range(3):
        snap = await build_space_snapshot_for_federation(
            space,
            space_repo=stack.space_repo,
            remote_member_repo=None,
            user_repo=stack.space_svc._users,
            own_instance_id=stack.iid,
            cover_repo=covers,
            unfittable=memory,
        )
        assert "cover_webp_base64" not in snap
    assert len(calls) == 1
    assert covers.sets == []
    assert (space.id, "cover", "c-unfit") in memory
    assert not hasattr(ss_mod, "_UNFITTABLE")
    assert isinstance(stack.space_svc._unfittable, UnfittableImages)


async def _snapshot_with_images(stack, cover: bytes, icon: bytes, **kw):
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    space = dataclasses.replace(space, cover_hash="c", icon_hash="i")
    return await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
        cover_repo=_RecordingImageRepo(cover),
        icon_repo=_RecordingImageRepo(icon),
        **kw,
    )


async def test_snapshot_ships_small_images_byte_for_byte(stack):
    cover, icon = _noise_webp(120, 80), _noise_webp(32, 32)
    snap = await _snapshot_with_images(stack, cover, icon)
    assert base64.b64decode(snap["cover_webp_base64"]) == cover
    assert base64.b64decode(snap["icon_webp_base64"]) == icon


async def test_snapshot_bounds_a_big_cover_and_icon(stack, caplog):
    """A cover / icon over the snapshot bound ships as a smaller rendition —
    it used to ship verbatim and overflow the envelope carrying it."""
    # 400 px: a stored icon is 256 px, but the bound must hold regardless.
    cover, icon = _noise_webp(1200, 800), _noise_webp(400, 400)
    assert len(cover) > SPACE_COVER_MAX_BYTES
    assert len(icon) > SPACE_ICON_MAX_BYTES
    with caplog.at_level(logging.INFO, logger="socialhome.services.space_service"):
        snap = await _snapshot_with_images(stack, cover, icon)
    shipped_cover = base64.b64decode(snap["cover_webp_base64"])
    shipped_icon = base64.b64decode(snap["icon_webp_base64"])
    assert len(shipped_cover) <= SPACE_COVER_MAX_BYTES
    assert len(shipped_icon) <= SPACE_ICON_MAX_BYTES
    assert Image.open(io.BytesIO(shipped_cover)).format == "WEBP"
    assert "shipping a" in caplog.text


async def test_a_cover_stored_over_the_cap_is_replaced_by_the_rendition_sent(
    stack,
):
    """Item 5: a cover saved before the one cap is over it. The first send
    that carries it (a cover change, a join, an invite) ships a rendition
    within the cap — what every member, GFS-reached included, gets — and
    keeps that rendition (same version tag), so it is re-encoded once."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    space = dataclasses.replace(space, cover_hash="c", icon_hash="i")
    big = _noise_webp(1200, 800)
    assert len(big) > SPACE_COVER_MAX_BYTES
    covers = _RecordingImageRepo(big)
    covers.hash = "c"
    icons = _RecordingImageRepo(_noise_webp(32, 32))
    snap = await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
        cover_repo=covers,
        icon_repo=icons,
    )
    shipped = base64.b64decode(snap["cover_webp_base64"])
    assert len(shipped) <= SPACE_COVER_MAX_BYTES
    assert covers.sets == [shipped] and covers.hash == "c"
    assert icons.sets == []  # within the cap: untouched


@pytest.mark.parametrize("change", ["replace", "clear"])
async def test_a_cover_change_during_the_re_encode_is_not_undone(
    stack, monkeypatch, change
):
    """I2: the re-encode of a pre-cap cover runs in a thread; a set_cover or
    clear_cover meanwhile must not be overwritten by the old version's
    rendition (compare-and-set on the version tag)."""
    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="Fam")
    space = dataclasses.replace(space, cover_hash="c", icon_hash=None)
    covers = _RecordingImageRepo(_noise_webp(1200, 800))
    covers.hash = "c"
    real_fit = ip_mod.ImageProcessor.fit_within

    async def _fit_with_a_change(self, data, max_bytes, **kw):
        out = await real_fit(self, data, max_bytes, **kw)
        if change == "replace":
            covers.webp, covers.hash = b"RIFFnew-cover", "c2"
        else:
            covers.webp = None
        return out

    monkeypatch.setattr(ip_mod.ImageProcessor, "fit_within", _fit_with_a_change)
    await build_space_snapshot_for_federation(
        space,
        space_repo=stack.space_repo,
        remote_member_repo=None,
        user_repo=stack.space_svc._users,
        own_instance_id=stack.iid,
        cover_repo=covers,
    )
    if change == "replace":
        assert (covers.webp, covers.hash) == (b"RIFFnew-cover", "c2")
    else:
        assert covers.webp is None
    assert covers.sets == []


async def test_snapshot_omits_an_image_it_cannot_fit(stack, caplog, monkeypatch):
    """Undecodable bytes over the cap, or a cap nothing fits under, leave
    the image out (WARNING) — the rest of the snapshot still ships."""
    monkeypatch.setattr(ss_mod, "SPACE_COVER_MAX_BYTES", 16)
    monkeypatch.setattr(ss_mod, "SPACE_ICON_MAX_BYTES", 16)
    with caplog.at_level(logging.WARNING, logger="socialhome.services.space_service"):
        snap = await _snapshot_with_images(
            stack,
            b"not a webp" * 10,
            _noise_webp(128, 128),
        )
    assert "cover_webp_base64" not in snap
    assert "icon_webp_base64" not in snap
    assert snap["name"] == "Fam"
    assert "does not decode" in caplog.text
    assert "cannot be shrunk" in caplog.text


async def test_update_config_toggles_allow_here_mention(stack):
    """``allow_here_mention`` is an owner/admin config edit: it persists,
    rides the SpaceConfigChanged payload (→ SPACE_CONFIG_CHANGED), and a
    plain member may not flip it."""
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    assert space.allow_here_mention is False
    seen: list[SpaceConfigChanged] = []
    stack.bus.subscribe(SpaceConfigChanged, seen.append)
    updated = await stack.space_svc.update_config(
        space.id, actor_username="anna", allow_here_mention=True
    )
    assert updated.allow_here_mention is True
    assert (await stack.space_repo.get(space.id)).allow_here_mention is True
    assert seen[-1].payload == {"allow_here_mention": True}
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.update_config(
            space.id, actor_username="bob", allow_here_mention=False
        )
    assert (await stack.space_repo.get(space.id)).allow_here_mention is True
    assert "allow_here_mention" in SpaceService._REMOTE_CONFIG_FIELDS


class _StubPreviews:
    """Stands in for LinkPreviewService: records what it was asked."""

    def __init__(self) -> None:
        self.asked: list[dict] = []

    async def preview_for_post(self, **kw):
        from socialhome.domain.link_preview import LinkPreview

        self.asked.append(kw)
        if kw["no_link_preview"]:
            return None
        return LinkPreview(url="https://example.com/", title="Card")


async def test_space_post_link_preview_built_by_author_and_survives_moderation(stack):
    """The author's service builds the card; a moderated post keeps it (and
    the opt-out) through the queue round-trip."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    previews = _StubPreviews()
    stack.space_svc.attach_link_previews(previews)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    direct = await stack.space_svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.TEXT,
        content="see https://example.com/",
    )
    assert direct is not None and direct.link_preview is not None
    assert direct.link_preview.title == "Card"
    assert previews.asked[0]["user_id"] == a.user_id
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    await _queue_post(
        stack,
        space.id,
        author_user_id=b.user_id,
        type=PostType.TEXT,
        content="queued https://example.com/",
    )
    pending = await _list_pending(stack, space.id, actor_username="anna")
    approved = await _approve(stack, space.id, pending[0].id, actor_username="anna")
    assert approved.link_preview is not None and approved.link_preview.title == "Card"
    opted_out = await stack.space_svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.TEXT,
        content="no card https://example.com/",
        no_link_preview=True,
    )
    assert opted_out is not None
    assert opted_out.link_preview is None and opted_out.no_link_preview is True


async def test_space_post_edit_drops_the_card_when_the_link_changes(stack):
    a = await stack.provision_user("anna")
    stack.space_svc.attach_link_previews(_StubPreviews())
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.TEXT,
        content="see https://example.com/",
    )
    kept = await stack.space_svc.edit_post(
        p.id, editor_user_id=a.user_id, new_content="yes, https://example.com/"
    )
    assert kept.link_preview is not None
    gone = await stack.space_svc.edit_post(
        p.id, editor_user_id=a.user_id, new_content="never mind"
    )
    assert gone.link_preview is None


# ─── v_41 moderator seat: content authority without settings authority ──


async def _space_with_roles(stack):
    """anna (owner), olga (admin), mo (moderator), bob (member)."""
    users = {}
    for name in ("anna", "olga", "mo", "bob"):
        users[name] = await stack.provision_user(name)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    for name in ("olga", "mo", "bob"):
        await stack.space_svc.add_member(
            space.id, actor_username="anna", user_id=users[name].user_id
        )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=users["olga"].user_id, role="admin"
    )
    await stack.space_svc.set_role(
        space.id,
        actor_username="anna",
        user_id=users["mo"].user_id,
        role="moderator",
    )
    return space, users


async def _moderated(stack, space):
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )


async def test_moderator_works_the_moderation_queue(stack):
    from socialhome.domain.space import ModerationStatus

    space, u = await _space_with_roles(stack)
    await _moderated(stack, space)
    for content in ("one", "two"):
        await _queue_post(
            stack,
            space.id,
            author_user_id=u["bob"].user_id,
            type=PostType.TEXT,
            content=content,
        )
    pending = await _list_pending(stack, space.id, actor_username="mo")
    assert len(pending) == 2
    approved = await _approve(stack, space.id, pending[0].id, actor_username="mo")
    assert approved.author == u["bob"].user_id
    await _reject(stack, space.id, pending[1].id, actor_username="mo", reason="no")
    item = await stack.space_repo.get_moderation_item(pending[0].id)
    assert item.status is ModerationStatus.APPROVED
    assert item.reviewed_by == u["mo"].user_id


async def test_a_member_still_cannot_work_the_queue(stack):
    space, _u = await _space_with_roles(stack)
    with pytest.raises(SpacePermissionError):
        await _list_pending(stack, space.id, actor_username="bob")


async def test_moderator_bypasses_moderated_but_not_admin_only(stack):
    space, u = await _space_with_roles(stack)
    await _moderated(stack, space)
    post = await stack.space_svc.create_post(
        space.id,
        author_user_id=u["mo"].user_id,
        type=PostType.TEXT,
        content="straight through",
    )
    assert post is not None
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.ADMIN_ONLY),
    )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_post(
            space.id,
            author_user_id=u["mo"].user_id,
            type=PostType.TEXT,
            content="admin only",
        )


async def test_moderator_edits_and_deletes_others_posts_and_comments(stack):
    space, u = await _space_with_roles(stack)
    post = await stack.space_svc.create_post(
        space.id,
        author_user_id=u["bob"].user_id,
        type=PostType.TEXT,
        content="original",
    )
    edited = await stack.space_svc.edit_post(
        post.id, editor_user_id=u["mo"].user_id, new_content="tidied"
    )
    assert edited.content == "tidied"
    comment = await stack.space_svc.add_comment(
        post.id, author_user_id=u["bob"].user_id, content="hi"
    )
    await stack.space_svc.edit_comment(
        comment.id, editor_user_id=u["mo"].user_id, new_content="hello"
    )
    await stack.space_svc.delete_comment(comment.id, actor_user_id=u["mo"].user_id)
    await stack.space_svc.delete_post(post.id, actor_user_id=u["mo"].user_id)
    got = await stack.space_post_repo.get(post.id)
    assert got[1].deleted
    assert got[1].moderated


async def test_a_member_cannot_edit_or_delete_others_posts(stack):
    space, u = await _space_with_roles(stack)
    post = await stack.space_svc.create_post(
        space.id,
        author_user_id=u["mo"].user_id,
        type=PostType.TEXT,
        content="mine",
    )
    with pytest.raises(PermissionError):
        await stack.space_svc.edit_post(
            post.id, editor_user_id=u["bob"].user_id, new_content="x"
        )
    with pytest.raises(PermissionError):
        await stack.space_svc.delete_post(post.id, actor_user_id=u["bob"].user_id)


async def test_moderator_holds_no_settings_power(stack):
    """Config, members, roles, invites, bans, kicks — every settings guard
    refuses a moderator."""
    space, u = await _space_with_roles(stack)
    bob = u["bob"].user_id
    attempts = [
        stack.space_svc.update_config(space.id, actor_username="mo", name="Mine"),
        stack.space_svc.set_role(
            space.id, actor_username="mo", user_id=bob, role="moderator"
        ),
        stack.space_svc.create_invite_token(space.id, actor_username="mo"),
        stack.space_svc.ban(space.id, actor_username="mo", user_id=bob),
        stack.space_svc.remove_member(space.id, actor_username="mo", user_id=bob),
        stack.space_svc.archive_space(space.id, actor_username="mo"),
    ]
    for attempt in attempts:
        with pytest.raises(SpacePermissionError):
            await attempt
    assert (await stack.space_repo.get(space.id)).name == "S"
    assert (await stack.space_repo.get_member(space.id, bob)).role == "member"


async def test_admin_moves_a_member_between_member_and_moderator(stack):
    space, u = await _space_with_roles(stack)
    bob = u["bob"].user_id
    await stack.space_svc.set_role(
        space.id, actor_username="olga", user_id=bob, role="moderator"
    )
    assert (await stack.space_repo.get_member(space.id, bob)).role == "moderator"
    await stack.space_svc.set_role(
        space.id, actor_username="olga", user_id=bob, role="member"
    )
    assert (await stack.space_repo.get_member(space.id, bob)).role == "member"


@pytest.mark.parametrize(
    ("target", "role"),
    [
        ("bob", "admin"),  # an admin cannot make an admin
        ("mo", "admin"),
        ("olga", "member"),  # nor touch another admin
        ("olga", "moderator"),
        ("anna", "member"),  # nor the owner
    ],
)
async def test_admin_role_changes_outside_the_matrix_are_refused(stack, target, role):
    space, u = await _space_with_roles(stack)
    before = (await stack.space_repo.get_member(space.id, u[target].user_id)).role
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_role(
            space.id, actor_username="olga", user_id=u[target].user_id, role=role
        )
    assert (
        await stack.space_repo.get_member(space.id, u[target].user_id)
    ).role == before


async def test_owner_sets_every_assignable_role(stack):
    space, u = await _space_with_roles(stack)
    bob = u["bob"].user_id
    for role in ("moderator", "admin", "member"):
        await stack.space_svc.set_role(
            space.id, actor_username="anna", user_id=bob, role=role
        )
        assert (await stack.space_repo.get_member(space.id, bob)).role == role


async def test_role_change_publishes_the_role_on_the_config_event(stack):
    space, u = await _space_with_roles(stack)
    seen: list[SpaceConfigChanged] = []

    async def _grab(evt):
        seen.append(evt)

    stack.bus.subscribe(SpaceConfigChanged, _grab)
    await stack.space_svc.set_role(
        space.id, actor_username="olga", user_id=u["bob"].user_id, role="moderator"
    )
    assert [(e.event_type, e.payload["role"]) for e in seen] == [
        ("role_changed", "moderator")
    ]


async def test_role_change_event_types_name_what_happened(stack):
    """M6c — admin granted / admin revoked only when the admin seat moves;
    member ↔ moderator is ``role_changed`` (local bus only, never wire)."""
    space, u = await _space_with_roles(stack)
    seen: list[SpaceConfigChanged] = []

    async def _grab(evt):
        seen.append(evt)

    stack.bus.subscribe(SpaceConfigChanged, _grab)
    bob = u["bob"].user_id
    for role in ("moderator", "admin", "moderator", "member"):
        await stack.space_svc.set_role(
            space.id, actor_username="anna", user_id=bob, role=role
        )
    assert [e.event_type for e in seen] == [
        "role_changed",
        "admin_granted",
        "admin_revoked",
        "role_changed",
    ]


async def _as_stub(stack, space, *, host_version_ok=True):
    """Re-home ``space`` onto another household (we now hold a stub) and
    attach a federation mock whose host is (or isn't) at v_47."""
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id=? WHERE id=?",
        ("some-other-household", space.id),
    )
    fed = _roster_gossip_fed()

    async def _supports(iid, *, min_version):
        if min_version >= FederationCapability.MIN_FOR_FORWARDED_ROLE_CHANGE:
            return host_version_ok
        return True

    fed.peer_supports = AsyncMock(side_effect=_supports)
    fed.send_with_mesh_fallback = AsyncMock()
    stack.space_svc._federation = fed
    return fed


async def test_a_stub_forwards_a_role_change_to_the_host(stack):
    """v_47: on a stub the change is not written locally — it ships to the
    host as ``set_member_role`` and the host's roster gossip brings it back."""
    space, u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space)
    forwarded = await stack.space_svc.set_role(
        space.id,
        actor_username="olga",
        user_id=u["bob"].user_id,
        role="moderator",
    )
    assert forwarded is True
    call = fed.send_with_mesh_fallback.await_args
    assert call.kwargs["event_type"] is FederationEventType.SPACE_REMOTE_ADMIN_ACTION
    assert call.kwargs["to_instance_id"] == "some-other-household"
    payload = call.kwargs["payload"]
    assert payload["action"] == "set_member_role"
    assert payload["params"] == {
        "instance_id": stack.space_svc._own_instance_id,
        "user_id": u["bob"].user_id,
        "from_role": "member",
        "role": "moderator",
    }
    bob = await stack.space_svc._spaces.get_member(space.id, u["bob"].user_id)
    assert bob.role == "member"  # the stub is a mirror — untouched


async def test_a_stub_refuses_a_forward_to_a_host_below_v47(stack):
    """A pre-v_47 host drops the unknown action silently, so the stub says
    HOST_TOO_OLD instead of pretending it was sent."""
    space, u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space, host_version_ok=False)
    with pytest.raises(HostTooOldError) as exc:
        await stack.space_svc.set_role(
            space.id,
            actor_username="olga",
            user_id=u["bob"].user_id,
            role="moderator",
        )
    assert exc.value.feature == "role_change"
    fed.send_with_mesh_fallback.assert_not_awaited()


@pytest.mark.parametrize(
    ("actor", "target", "role"),
    [
        ("mo", "bob", "moderator"),  # a moderator holds no settings authority
        ("bob", "mo", "member"),  # a member neither
        ("olga", "bob", "admin"),  # an admin never makes an admin
        ("olga", "anna", "member"),  # nobody demotes the owner
    ],
)
async def test_a_stub_refuses_what_the_matrix_forbids_before_forwarding(
    stack, actor, target, role
):
    space, u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_role(
            space.id,
            actor_username=actor,
            user_id=u[target].user_id,
            role=role,
        )
    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_a_stub_refuses_a_role_change_on_the_owner(stack):
    """The host's roster named the owner's seat (migration 0070): the stub
    refuses a change on it instead of forwarding one the host drops."""
    space, _u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space)
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="some-other-household",
        user_id="u-host-owner",
        user_pk=None,
        display_name="Hannah",
    )
    await stack.space_svc._spaces.set_owner_user_id(space.id, "u-host-owner")
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="olga",
            instance_id="some-other-household",
            user_id="u-host-owner",
            role="moderator",
        )
    fed.send_with_mesh_fallback.assert_not_awaited()
    stub = await stack.space_svc._spaces.get(space.id)
    assert await stack.space_svc.owner_user_id(stub) == "u-host-owner"


async def test_the_hosts_owner_user_id_comes_from_users(stack):
    space, u = await _space_with_roles(stack)
    assert await stack.space_svc.owner_user_id(space) == u["anna"].user_id


@pytest.mark.parametrize(
    ("error", "raises"),
    [
        ("no_route", True),
        ("not_confirmed", True),
        (DELIVERY_ERROR_QUEUED, False),  # parked in the durable outbox
        (DELIVERY_ERROR_RELAY_THROTTLED, False),  # still parked
    ],
)
async def test_a_forward_that_went_nowhere_is_not_reported_sent(stack, error, raises):
    space, u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space)
    fed.send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(
            instance_id="some-other-household", ok=False, error=error
        )
    )
    call = stack.space_svc.set_role(
        space.id, actor_username="olga", user_id=u["bob"].user_id, role="moderator"
    )
    if raises:
        with pytest.raises(HostUnreachableError) as exc:
            await call
        assert exc.value.reason == "unreachable"
    else:
        assert await call is True


async def test_a_stub_with_no_recorded_host_says_so(stack):
    """A blank owner_instance_id is an unknown host, not a too-old one."""
    space, u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space)
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='' WHERE id=?", (space.id,)
    )
    with pytest.raises(HostUnreachableError) as exc:
        await stack.space_svc.set_role(
            space.id, actor_username="olga", user_id=u["bob"].user_id, role="moderator"
        )
    assert exc.value.reason == "unknown_host"
    fed.send_with_mesh_fallback.assert_not_awaited()


@pytest.mark.parametrize("actor", ["anna", "olga"])
async def test_an_owner_or_admin_may_mint_a_moderator_link(stack, actor):
    """Whoever may promote someone to moderator (the owner, an admin —
    ``role_change_allowed``) may hand out a link that seats one."""
    space, _u = await _space_with_roles(stack)
    link = await stack.space_svc.create_invite_link(
        space.id, actor_username=actor, role=SpaceRole.MODERATOR.value
    )
    assert link["role"] == SpaceRole.MODERATOR.value
    (row,) = await stack.space_repo.list_live_invite_tokens(space.id)
    assert row["role"] == SpaceRole.MODERATOR.value


@pytest.mark.parametrize("actor", ["mo", "bob"])
async def test_a_moderator_or_member_may_not_mint_a_moderator_link(stack, actor):
    """A moderator holds no settings authority and may not promote, so it
    may not mint the seat by proxy either; a member neither."""
    space, _u = await _space_with_roles(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_invite_link(
            space.id, actor_username=actor, role=SpaceRole.MODERATOR.value
        )
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


async def test_an_unknown_invite_role_names_the_mintable_seats(stack):
    space, _u = await _space_with_roles(stack)
    with pytest.raises(ValueError, match="moderator"):
        await stack.space_svc.create_invite_link(
            space.id, actor_username="anna", role="overlord"
        )


async def test_redeeming_a_moderator_link_seats_a_moderator_and_gossips_it(stack):
    """A moderator link seats straight through — no pending elevation (a
    moderator holds no settings authority) — and the seat federates like a
    promoted moderator: an authority-signed JOINED with ``role:
    "moderator"`` on the v_30 floor."""
    from socialhome.domain.federation import FederationEventType

    space, _u = await _space_with_roles(stack)
    dave = await stack.provision_user("dave")
    link = await stack.space_svc.create_invite_link(
        space.id, actor_username="olga", role=SpaceRole.MODERATOR.value
    )
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    result = await stack.space_svc.redeem_invite_token(
        link["token"], user_id=dave.user_id
    )
    assert result == {"space_id": space.id, "role": SpaceRole.MODERATOR}
    seated = await stack.space_repo.get_member(space.id, dave.user_id)
    assert seated.role == SpaceRole.MODERATOR
    assert await stack.space_repo.list_pending_join_requests(space.id) == []
    joined = [
        c
        for c in _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)
        if c.args[2]["user_id"] == dave.user_id
    ]
    assert len(joined) == 1
    assert joined[0].args[2]["role"] == SpaceRole.MODERATOR.value
    assert (
        joined[0].kwargs["min_proto_version"]
        == FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE
    )


class _FakeInviteForwarder:
    """Records the forwarded mint and answers with ``answer``."""

    def __init__(self, answer: dict | None = None):
        self.calls: list[dict] = []
        self.answer = (
            answer
            if answer is not None
            else {"link": {"token": "tok-host", "role": "moderator", "code": "c"}}
        )

    async def request(self, action, **kwargs):
        self.calls.append({"action": action, **kwargs})
        return self.answer


async def _stub_with_forwarder(stack, *, answer=None, host_version_ok=True):
    space, u = await _space_with_roles(stack)
    fed = await _as_stub(stack, space)

    async def _supports(iid, *, min_version):
        if min_version >= FederationCapability.MIN_FOR_FORWARDED_INVITE_LINK:
            return host_version_ok
        return True

    fed.peer_supports = AsyncMock(side_effect=_supports)
    fwd = _FakeInviteForwarder(answer)
    stack.space_svc.attach_invite_forwarder(fwd)
    return space, u, fwd


async def test_a_member_household_admin_mint_is_forwarded_to_the_host(stack):
    """On a stub the mint is the HOST's: the request carries the seat, the
    limits and the link type (the host resolves ``via``) and the host's
    link comes back as-is. Nothing is written into our own table."""
    space, u, fwd = await _stub_with_forwarder(stack)
    link = await stack.space_svc.create_invite_link(
        space.id,
        actor_username="olga",
        role=SpaceRole.MODERATOR.value,
        uses=3,
        ttl_seconds=60,
        via="internal",
    )
    assert link["token"] == "tok-host"
    (call,) = fwd.calls
    assert call["action"] == "create_invite_link"
    assert call["space_id"] == space.id
    assert call["host_instance_id"] == "some-other-household"
    assert call["actor_user_id"] == u["olga"].user_id
    assert call["params"] == {
        "role": "moderator",
        "uses": 3,
        "ttl_seconds": 60,
        "via": "internal",
        "publish_gfs_url": None,
    }
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


@pytest.mark.parametrize(
    ("actor", "role"),
    [("mo", "member"), ("bob", "member"), ("olga", "admin")],
)
async def test_a_forward_the_local_checks_refuse_never_leaves(stack, actor, role):
    """A moderator or member may mint nothing, and an admin link stays the
    owner's (who is never on a member household) — refused before any
    forward."""
    space, _u, fwd = await _stub_with_forwarder(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_invite_link(
            space.id, actor_username=actor, role=role
        )
    assert fwd.calls == []


async def test_a_forward_to_a_host_below_v52_is_host_too_old(stack):
    space, _u, fwd = await _stub_with_forwarder(stack, host_version_ok=False)
    calls = (
        stack.space_svc.create_invite_link(space.id, actor_username="olga"),
        stack.space_svc.list_invite_links(space.id, actor_username="olga"),
        stack.space_svc.revoke_invite_link(space.id, "tok", actor_username="olga"),
    )
    for call in calls:
        with pytest.raises(HostTooOldError) as exc:
            await call
        assert exc.value.feature == "invite_link"
    assert fwd.calls == []


async def test_a_member_household_lists_the_hosts_links(stack):
    """The links live on the host: a stub's admin sees the host's list
    (the same rows the host shows its own admins), never its own table."""
    host_links = [{"token": "t1", "role": "moderator", "via": "gfs"}]
    space, _u, fwd = await _stub_with_forwarder(stack, answer={"links": host_links})
    await stack.space_repo.create_invite_token(space.id, "uid-x", token="stub-row")
    links = await stack.space_svc.list_invite_links(space.id, actor_username="olga")
    assert links == host_links
    (call,) = fwd.calls
    assert call["action"] == "list_invite_links"
    assert call["params"] == {}


async def test_a_member_household_revokes_on_the_host(stack):
    space, _u, fwd = await _stub_with_forwarder(stack, answer={"revoked": True})
    await stack.space_svc.revoke_invite_link(space.id, "t1", actor_username="olga")
    (call,) = fwd.calls
    assert call["action"] == "revoke_invite_link"
    assert call["params"] == {"token": "t1"}


@pytest.mark.parametrize("actor", ["mo", "bob"])
async def test_a_stub_refuses_list_and_revoke_to_non_admins_locally(stack, actor):
    space, _u, fwd = await _stub_with_forwarder(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.list_invite_links(space.id, actor_username=actor)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.revoke_invite_link(space.id, "t1", actor_username=actor)
    assert fwd.calls == []


@pytest.mark.parametrize("action", ["list_invite_links", "revoke_invite_link"])
async def test_a_host_refusal_of_list_or_revoke_is_forbidden(stack, action):
    space, _u, _fwd = await _stub_with_forwarder(stack, answer={"error": "forbidden"})
    with pytest.raises(SpacePermissionError):
        if action == "list_invite_links":
            await stack.space_svc.list_invite_links(space.id, actor_username="olga")
        else:
            await stack.space_svc.revoke_invite_link(
                space.id, "t1", actor_username="olga"
            )


@pytest.mark.parametrize(
    ("answer", "raises"),
    [
        ({"error": "forbidden"}, SpacePermissionError),
        ({"error": "private_gfs_off"}, PrivateGfsOffError),
        ({"error": "gfs_publish_failed", "gfs_status": 429}, GfsConnectionError),
        ({"error": "gfs_not_paired"}, ValueError),
        ({"error": "invalid"}, ValueError),
        ({}, ValueError),
    ],
)
async def test_the_hosts_refusal_maps_to_the_local_error(stack, answer, raises):
    space, _u, _fwd = await _stub_with_forwarder(stack, answer=answer)
    with pytest.raises(raises) as exc:
        await stack.space_svc.create_invite_link(space.id, actor_username="olga")
    if raises is GfsConnectionError:
        assert exc.value.status == 429


async def test_an_offline_host_is_host_unreachable(stack):
    space, _u, fwd = await _stub_with_forwarder(stack)

    async def _offline(*args, **kwargs):
        raise HostUnreachableError("some-other-household")

    fwd.request = _offline
    with pytest.raises(HostUnreachableError):
        await stack.space_svc.create_invite_link(space.id, actor_username="olga")
    with pytest.raises(HostUnreachableError):
        await stack.space_svc.list_invite_links(space.id, actor_username="olga")
    with pytest.raises(HostUnreachableError):
        await stack.space_svc.revoke_invite_link(space.id, "tok", actor_username="olga")


async def test_the_host_still_mints_invite_links(stack):
    space, _u = await _space_with_roles(stack)
    assert stack.space_svc._own_instance_id == space.owner_instance_id
    fwd = _FakeInviteForwarder()
    stack.space_svc.attach_invite_forwarder(fwd)
    link = await stack.space_svc.create_invite_link(
        space.id, actor_username="olga", role=SpaceRole.MODERATOR.value
    )
    assert link["role"] == SpaceRole.MODERATOR.value
    assert fwd.calls == []


# ── host side of a forwarded mint ──


async def _hosted_with_remote_seat(stack, role):
    space, u = await _space_with_roles(stack)
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-h",
        user_id="ru-1",
        user_pk=None,
        display_name="Remote",
        role=role,
    )
    # The connection server is ON, so ``via`` defaults to ``gfs`` (the
    # private-space rule has a test of its own).
    await stack.db.enqueue("UPDATE spaces SET private_gfs=1 WHERE id=?", (space.id,))
    return space, u, remote


async def test_the_host_mints_a_forwarded_link_that_redeems(stack):
    """A live remote admin's forward lands in OUR table, so the link is an
    ordinary link of ours: a redeem consumes it here and seats the role."""
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={"role": "moderator", "uses": 2, "ttl_seconds": 0, "via": None},
    )
    link = answer["link"]
    assert link["role"] == "moderator"
    (row,) = await stack.space_repo.list_live_invite_tokens(space.id)
    assert row["token"] == link["token"]
    assert row["created_by"] == "ru-1"
    assert row["expires_at"] is None  # 0 = never, like the route
    dave = await stack.provision_user("dave")
    seated = await stack.space_svc.accept_invite_token(
        link["token"], user_id=dave.user_id
    )
    assert seated.role == SpaceRole.MODERATOR


@pytest.mark.parametrize(
    ("seat_role", "actor_instance", "actor_user", "link_role"),
    [
        ("member", "peer-h", "ru-1", "member"),  # a member mints nothing
        ("moderator", "peer-h", "ru-1", "member"),  # nor a moderator
        ("admin", "peer-x", "ru-1", "member"),  # forged: not seated from there
        ("admin", "peer-h", "ru-ghost", "member"),  # forged: no such seat
        ("admin", "peer-h", "ru-1", "admin"),  # admin links stay owner-only
        ("admin", "peer-h", "ru-1", "owner"),  # never mintable
    ],
)
async def test_the_host_refuses_a_forward_the_seat_does_not_allow(
    stack, seat_role, actor_instance, actor_user, link_role
):
    space, _u, _remote = await _hosted_with_remote_seat(stack, seat_role)
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id=actor_instance,
        actor_user_id=actor_user,
        params={"role": link_role},
    )
    assert "link" not in answer
    assert answer["error"] in ("forbidden", "invalid")
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


async def test_a_removed_admin_cannot_mint_through_a_forward(stack):
    space, _u, remote = await _hosted_with_remote_seat(stack, "admin")
    await remote.remove(space.id, "peer-h", "ru-1")
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={},
    )
    assert answer == {"error": "forbidden"}


async def test_a_forward_to_a_household_that_is_not_the_host_is_refused(stack):
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    await _as_stub(stack, space)
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={},
    )
    assert answer == {"error": "forbidden"}


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"via": "carrier-pigeon"}, "invalid"),
        ({"uses": "lots"}, "invalid"),
        ({"ttl_seconds": -5}, "invalid"),
        ({"via": "internal", "publish_gfs_url": "https://gfs.example"}, "invalid"),
        # We hold no connection to that server: we never publish elsewhere.
        ({"publish_gfs_url": "https://gfs.example"}, "gfs_not_paired"),
    ],
)
async def test_the_host_validates_a_forwarded_mint(stack, params, error):
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params=params,
    )
    assert answer["error"] == error
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


async def test_the_hosts_private_space_rules_apply_to_a_forward(stack):
    """``via`` is resolved on the HOST: a ``gfs`` link on a private space
    whose owner keeps the connection server off is refused there."""
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    await stack.db.enqueue(
        "UPDATE spaces SET space_type='private', private_gfs=0 WHERE id=?",
        (space.id,),
    )
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={"via": "gfs"},
    )
    assert answer == {"error": "private_gfs_off"}
    ok = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="create_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={},
    )
    assert ok["link"]["via"] == "internal"


async def test_the_host_lists_its_links_for_a_forwarding_admin(stack):
    """A live remote admin sees exactly what an admin sees on the host:
    every live link of the space, same shape (``via`` included)."""
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    mine = await stack.space_svc.create_invite_link(
        space.id, actor_username="olga", role="moderator", via="internal"
    )
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="list_invite_links",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={},
    )
    local = await stack.space_svc.list_invite_links(space.id, actor_username="olga")
    assert answer == {"links": local}
    assert [link["token"] for link in answer["links"]] == [mine["token"]]
    assert answer["links"][0]["via"] == "internal"


async def test_the_host_revokes_for_a_forwarding_admin_and_takes_the_blob_down(
    stack,
):
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    gfs = MagicMock()
    gfs.revoke_invite = AsyncMock()
    stack.space_svc._gfs = gfs
    token = await stack.space_repo.create_invite_token(
        space.id, "uid-olga", gfs_id="g1", gfs_token="gt1", gfs_url="https://g/j"
    )
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="revoke_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={"token": token},
    )
    assert answer == {"revoked": True}
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []
    gfs.revoke_invite.assert_awaited_once_with(space.id, "g1", "gt1")


@pytest.mark.parametrize(
    ("seat_role", "actor_instance", "actor_user"),
    [
        ("member", "peer-h", "ru-1"),
        ("moderator", "peer-h", "ru-1"),
        ("admin", "peer-x", "ru-1"),  # forged household
        ("admin", "peer-h", "ru-ghost"),  # forged user
    ],
)
async def test_the_host_refuses_list_and_revoke_without_an_admin_seat(
    stack, seat_role, actor_instance, actor_user
):
    space, _u, _remote = await _hosted_with_remote_seat(stack, seat_role)
    token = await stack.space_repo.create_invite_token(space.id, "uid-olga")
    for action, params in (
        ("list_invite_links", {}),
        ("revoke_invite_link", {"token": token}),
    ):
        answer = await stack.space_svc.handle_forwarded_invite_action(
            space.id,
            action=action,
            actor_instance_id=actor_instance,
            actor_user_id=actor_user,
            params=params,
        )
        assert answer == {"error": "forbidden"}
    assert len(await stack.space_repo.list_live_invite_tokens(space.id)) == 1


@pytest.mark.parametrize(
    ("action", "params"),
    [("revoke_invite_link", {}), ("revoke_invite_link", {"token": 5}), ("nope", {})],
)
async def test_the_host_answers_a_malformed_forward_invalid(stack, action, params):
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    answer = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action=action,
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params=params,
    )
    assert answer == {"error": "invalid"}


async def _space_with_an_admin_link(stack):
    space, u = await _space_with_roles(stack)
    admin_link = await stack.space_svc.create_invite_link(
        space.id, actor_username="anna", role="admin"
    )
    member_link = await stack.space_svc.create_invite_link(
        space.id, actor_username="olga", role="member"
    )
    return space, u, admin_link, member_link


async def test_only_the_owner_sees_admin_links(stack):
    """Admin links are the owner's to mint, so they are the owner's to see:
    a plain admin's list leaves out their tokens and codes."""
    space, _u, admin_link, member_link = await _space_with_an_admin_link(stack)
    owner_view = await stack.space_svc.list_invite_links(
        space.id, actor_username="anna"
    )
    admin_view = await stack.space_svc.list_invite_links(
        space.id, actor_username="olga"
    )
    assert {x["token"] for x in owner_view} == {
        admin_link["token"],
        member_link["token"],
    }
    assert [x["token"] for x in admin_view] == [member_link["token"]]


async def test_only_the_owner_revokes_admin_links(stack):
    space, _u, admin_link, member_link = await _space_with_an_admin_link(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.revoke_invite_link(
            space.id, admin_link["token"], actor_username="olga"
        )
    await stack.space_svc.revoke_invite_link(
        space.id, member_link["token"], actor_username="olga"
    )
    live = {
        r["token"] for r in await stack.space_repo.list_live_invite_tokens(space.id)
    }
    assert live == {admin_link["token"]}
    await stack.space_svc.revoke_invite_link(
        space.id, admin_link["token"], actor_username="anna"
    )
    assert await stack.space_repo.list_live_invite_tokens(space.id) == []


async def test_a_forwarding_admin_neither_sees_nor_revokes_admin_links(stack):
    """A remote seat is never the owner, so the forwarded list leaves admin
    links out and a forwarded revoke of one is refused."""
    space, _u, _remote = await _hosted_with_remote_seat(stack, "admin")
    admin_link = await stack.space_svc.create_invite_link(
        space.id, actor_username="anna", role="admin"
    )
    member_link = await stack.space_svc.create_invite_link(
        space.id, actor_username="anna", role="member"
    )
    listed = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="list_invite_links",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={},
    )
    assert [x["token"] for x in listed["links"]] == [member_link["token"]]
    refused = await stack.space_svc.handle_forwarded_invite_action(
        space.id,
        action="revoke_invite_link",
        actor_instance_id="peer-h",
        actor_user_id="ru-1",
        params={"token": admin_link["token"]},
    )
    assert refused == {"error": "forbidden"}
    live = {
        r["token"] for r in await stack.space_repo.list_live_invite_tokens(space.id)
    }
    assert admin_link["token"] in live


async def test_moderator_roster_gossip_is_gated_on_v30(stack):
    """A ``moderator`` role is coerced down to ``member`` by every v_30+
    receiver (``mirrorable_remote_role``) but would raise out of a sub-v_30
    receiver's role CHECK and lose the roster event — so it rides the same
    floor as a ``subscriber``."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.federation_capabilities import FederationCapability

    space, u = await _space_with_roles(stack)
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=u["bob"].user_id, role="moderator"
    )
    [joined] = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_JOINED)
    assert joined.args[2]["role"] == "moderator"
    assert (
        joined.kwargs["min_proto_version"]
        == FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE
    )


# ── remote seats ──


async def _remote_seat_space(stack, *, supports=True):
    """anna (owner) + olga (local admin), remote ru1@peer-x (member)."""
    from socialhome.domain.federation_capabilities import FederationCapability

    await stack.provision_user("anna")
    olga = await stack.provision_user("olga")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=olga.user_id
    )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=olga.user_id, role="admin"
    )
    fed = _roster_gossip_fed()

    async def _supports(iid, *, min_version):
        if min_version >= FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE:
            return supports
        return True

    fed.peer_supports = AsyncMock(side_effect=_supports)
    fed.space_member_supports = AsyncMock(side_effect=_supports)
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name="R",
    )
    return space, fed, remote


async def test_admin_promotes_a_remote_member_to_moderator(stack):
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.federation_capabilities import FederationCapability

    space, fed, remote = await _remote_seat_space(stack)
    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="olga",
        instance_id="peer-x",
        user_id="ru1",
        role="moderator",
    )
    assert (await remote.get(space.id, "peer-x", "ru1")).role == "moderator"
    [changed] = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_ROLE_CHANGED)
    assert changed.args[2]["role"] == "moderator"
    # A v_40 household drops an unknown role, so it gets ``member`` instead —
    # never left believing a demoted admin is still an admin.
    assert changed.kwargs["legacy_payload"]["role"] == "member"
    assert {
        k: v for k, v in changed.kwargs["legacy_payload"].items() if k != "role"
    } == {k: v for k, v in changed.args[2].items() if k != "role"}
    assert (
        changed.kwargs["legacy_below"]
        == FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE
    )
    # A moderator is never sent the delegated signing seed.
    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_an_admin_role_change_carries_no_legacy_payload(stack):
    from socialhome.domain.federation import FederationEventType

    space, fed, _remote = await _remote_seat_space(stack)
    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role="admin",
    )
    [changed] = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_ROLE_CHANGED)
    assert changed.kwargs.get("legacy_payload") is None


async def test_a_mesh_only_members_household_can_become_a_moderator(stack):
    """A member household the host is not paired with (reached over the
    mesh or a directory seat) is judged by the version it claimed as a
    space member, not by a pairing row it does not have — every member is
    equal whichever way their household is reached."""
    space, fed, remote = await _remote_seat_space(stack)
    fed.peer_supports = AsyncMock(return_value=False)  # no paired row
    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ru1",
        role="moderator",
    )
    assert (await remote.get(space.id, "peer-x", "ru1")).role == "moderator"


async def test_promoting_a_user_whose_household_is_behind_is_refused(stack):
    space, fed, remote = await _remote_seat_space(stack, supports=False)
    with pytest.raises(HouseholdUpgradeRequiredError, match="upgrade"):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-x",
            user_id="ru1",
            role="moderator",
        )
    assert (await remote.get(space.id, "peer-x", "ru1")).role == "member"
    fed.broadcast_to_space_members.assert_not_awaited()


async def test_admin_cannot_make_a_remote_admin(stack):
    space, _fed, remote = await _remote_seat_space(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="olga",
            instance_id="peer-x",
            user_id="ru1",
            role="admin",
        )
    assert (await remote.get(space.id, "peer-x", "ru1")).role == "member"


async def test_a_remote_role_outside_the_vocabulary_is_rejected(stack):
    space, _fed, _remote = await _remote_seat_space(stack)
    with pytest.raises(ValueError):
        await stack.space_svc.set_remote_member_role(
            space.id,
            actor_username="anna",
            instance_id="peer-x",
            user_id="ru1",
            role="owner",
        )


async def test_remote_moderator_cannot_drive_a_remote_admin_action(stack):
    """``apply_remote_admin_action`` stays role-EXACT on ``admin``."""
    from socialhome.domain.space import RemoteAdminOutcome

    space = await _host_space_with_remote_admin(stack, delegation=True, admin=False)
    await stack.space_svc._remote_members.set_role(
        space.id, "instance-A", "u-admin", SpaceRole.MODERATOR
    )
    outcome = await stack.space_svc.apply_remote_admin_action(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        action="update_config",
        params={"name": "Hacked"},
    )
    assert outcome is RemoteAdminOutcome.DROPPED
    assert (await stack.space_repo.get(space.id)).name == "S"


async def test_remote_moderator_cannot_kick(stack):
    space = await _host_space_with_remote_admin(stack, delegation=True, admin=False)
    await stack.space_svc._remote_members.set_role(
        space.id, "instance-A", "u-admin", SpaceRole.MODERATOR
    )
    victim = await stack.provision_user("victim")
    await stack.space_svc.add_member(
        space.id, actor_username="alicehost", user_id=victim.user_id
    )
    await stack.space_svc.apply_remote_admin_kick(
        space.id,
        actor_instance_id="instance-A",
        actor_user_id="u-admin",
        target_user_id=victim.user_id,
    )
    assert await stack.space_repo.get_member(space.id, victim.user_id) is not None


async def test_a_moderator_kick_reaches_a_v25_peer(stack):
    """A removal must reach every roster-gossip peer (v_23+): a LEFT for a
    moderator is signed as ``member`` (storable everywhere) and is NOT
    floored at v_30 the way a moderator JOINED is."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.federation_capabilities import FederationCapability

    space, u = await _space_with_roles(stack)
    fed = _roster_gossip_fed()
    stack.space_svc._federation = fed
    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=u["mo"].user_id
    )
    [left] = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT)
    assert left.args[2]["role"] == "member"
    floor = left.kwargs["min_proto_version"]
    assert floor == FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP
    assert floor <= 25


async def test_a_remote_moderator_kick_reaches_a_v25_peer(stack):
    from socialhome.domain.federation import FederationEventType
    from socialhome.domain.federation_capabilities import FederationCapability

    space, fed, remote = await _remote_seat_space(stack)
    await remote.set_role(space.id, "peer-x", "ru1", "moderator")
    stack.space_svc._federation_repo = AsyncMock()
    await stack.space_svc.remove_remote_member(
        space.id, actor_username="anna", instance_id="peer-x", user_id="ru1"
    )
    lefts = _gossip_calls(fed, FederationEventType.SPACE_MEMBER_LEFT)
    assert lefts, "no LEFT gossip"
    for left in lefts:
        assert left.args[2]["role"] == "member"
        assert (
            left.kwargs["min_proto_version"]
            == FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP
        )


# ─── ADMIN_ONLY posts: edits and deletes (§4.3) ───────────────────────────


async def _admin_only_posts(stack, space):
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.ADMIN_ONLY),
    )


async def test_admin_only_refuses_a_member_editing_their_own_post(stack):
    from socialhome.domain.space import AccessAdminOnlyError

    space, u = await _space_with_roles(stack)
    post = await stack.space_svc.create_post(
        space.id, author_user_id=u["bob"].user_id, type=PostType.TEXT, content="v1"
    )
    await _admin_only_posts(stack, space)
    with pytest.raises(AccessAdminOnlyError):
        await stack.space_svc.edit_post(
            post.id, editor_user_id=u["bob"].user_id, new_content="v2"
        )
    with pytest.raises(AccessAdminOnlyError):
        await stack.space_svc.delete_post(post.id, actor_user_id=u["bob"].user_id)
    _sid, row = await stack.space_post_repo.get(post.id)
    assert row.content == "v1"
    assert not row.deleted


async def test_admin_only_refuses_a_moderator_on_others_posts(stack):
    from socialhome.domain.space import AccessAdminOnlyError

    space, u = await _space_with_roles(stack)
    post = await stack.space_svc.create_post(
        space.id, author_user_id=u["bob"].user_id, type=PostType.TEXT, content="v1"
    )
    await _admin_only_posts(stack, space)
    with pytest.raises(AccessAdminOnlyError):
        await stack.space_svc.edit_post(
            post.id, editor_user_id=u["mo"].user_id, new_content="tidied"
        )
    with pytest.raises(AccessAdminOnlyError):
        await stack.space_svc.delete_post(post.id, actor_user_id=u["mo"].user_id)
    _sid, row = await stack.space_post_repo.get(post.id)
    assert row.content == "v1"
    assert not row.deleted


async def test_admin_only_lets_admins_and_the_owner_work_posts(stack):
    space, u = await _space_with_roles(stack)
    await _admin_only_posts(stack, space)
    for name in ("anna", "olga"):
        post = await stack.space_svc.create_post(
            space.id, author_user_id=u[name].user_id, type=PostType.TEXT, content="a"
        )
        assert post is not None
        edited = await stack.space_svc.edit_post(
            post.id, editor_user_id=u[name].user_id, new_content="b"
        )
        assert edited.content == "b"
        await stack.space_svc.delete_post(post.id, actor_user_id=u[name].user_id)
        _sid, row = await stack.space_post_repo.get(post.id)
        assert row.deleted


async def test_admin_only_still_allows_comments_and_reactions(stack):
    """Comments and reactions are never gated by the posts level."""
    space, u = await _space_with_roles(stack)
    post = await stack.space_svc.create_post(
        space.id, author_user_id=u["anna"].user_id, type=PostType.TEXT, content="hi"
    )
    await _admin_only_posts(stack, space)
    comment = await stack.space_svc.add_comment(
        post.id, author_user_id=u["bob"].user_id, content="nice"
    )
    assert comment.content == "nice"
    await stack.space_svc.add_reaction(
        post.id, space_id=space.id, user_id=u["bob"].user_id, emoji="👍"
    )


async def test_require_content_access_exposes_the_gate(stack):
    """Sibling services (bazaar) gate through the space service."""
    from socialhome.domain.space import AccessAdminOnlyError, ContentAction

    space, u = await _space_with_roles(stack)
    await _admin_only_posts(stack, space)
    with pytest.raises(AccessAdminOnlyError):
        await stack.space_svc.require_content_access(
            space.id, u["bob"].user_id, "posts", ContentAction.EDIT, owns_target=True
        )
    await stack.space_svc.require_content_access(
        space.id, u["olga"].user_id, "posts", ContentAction.EDIT, owns_target=True
    )


async def test_post_edit_and_delete_events_name_the_actor(stack):
    from socialhome.domain.events import PostDeleted, PostEdited

    space, u = await _space_with_roles(stack)
    seen: list = []
    stack.space_svc._bus.subscribe(PostEdited, seen.append)
    stack.space_svc._bus.subscribe(PostDeleted, seen.append)
    post = await stack.space_svc.create_post(
        space.id, author_user_id=u["bob"].user_id, type=PostType.TEXT, content="a"
    )
    await stack.space_svc.edit_post(
        post.id, editor_user_id=u["mo"].user_id, new_content="b"
    )
    await stack.space_svc.delete_post(post.id, actor_user_id=u["olga"].user_id)
    assert [e.actor_user_id for e in seen] == [u["mo"].user_id, u["olga"].user_id]


# ─── PEERS_TOO_OLD: raising a level a member household can't enforce ─────


async def _space_with_old_peer(stack):
    from socialhome.domain.federation_capabilities import FederationCapability

    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo(
        [
            _member(
                "peer-old",
                FederationCapability.MIN_FOR_CONTENT_ACCESS_ENFORCEMENT - 1,
                seen=True,
                name="Granny's house",
            ),
            _member(
                "peer-new",
                FederationCapability.MIN_FOR_CONTENT_ACCESS_ENFORCEMENT,
                seen=True,
            ),
            _member("peer-mystery", 1, seen=False),  # mid-handshake: not counted
        ]
    )
    return space


async def test_raising_a_level_with_an_old_member_household_is_refused(stack):
    from socialhome.domain.space import PeersTooOldError

    space = await _space_with_old_peer(stack)
    with pytest.raises(PeersTooOldError) as info:
        await stack.space_svc.update_config(
            space.id,
            actor_username="anna",
            features=SpaceFeatures(tasks_access=SpaceFeatureAccess.ADMIN_ONLY),
        )
    assert info.value.households == [
        {
            "instance_id": "peer-old",
            "display_name": "Granny's house",
            "proto_version": 41,
        }
    ]
    got = await stack.space_repo.get(space.id)
    assert got.features.tasks_access is SpaceFeatureAccess.OPEN


async def test_force_applies_the_level_anyway(stack):
    space = await _space_with_old_peer(stack)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(pages_access=SpaceFeatureAccess.ADMIN_ONLY),
        force=True,
    )
    got = await stack.space_repo.get(space.id)
    assert got.features.pages_access is SpaceFeatureAccess.ADMIN_ONLY


async def test_relaxing_or_keeping_levels_never_asks(stack):
    """Back to OPEN, or an edit that leaves the levels alone, has nothing an
    older household could fail to enforce."""
    space = await _space_with_old_peer(stack)
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(pages_access=SpaceFeatureAccess.ADMIN_ONLY),
        force=True,
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(
            pages_access=SpaceFeatureAccess.ADMIN_ONLY, bazaar=False
        ),
    )
    await stack.space_svc.update_config(
        space.id, actor_username="anna", features=SpaceFeatures()
    )
    await stack.space_svc.update_config(space.id, actor_username="anna", name="New")


async def test_up_to_date_households_never_block(stack):
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo(
        [_member("peer-new", 43, seen=True)]
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )


@pytest.mark.parametrize("feature", ["posts", "pages", "tasks", "stickies", "calendar"])
async def test_reviewed_needs_every_household_on_v43(stack, feature):
    """v_43: a feature newly set to MODERATED needs every member household
    to hold and review items for the others — a v_42 household is named
    (PEERS_TOO_OLD) until forced; ADMIN_ONLY still only needs v_42."""
    await stack.provision_user("anna", is_admin=True)
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    stack.space_svc._federation_repo = _FakeFedRepo([_member("peer-42", 42, seen=True)])
    reviewed = SpaceFeatures(**{f"{feature}_access": SpaceFeatureAccess.MODERATED})
    with pytest.raises(PeersTooOldError) as exc:
        await stack.space_svc.update_config(
            space.id, actor_username="anna", features=reviewed
        )
    assert [h["instance_id"] for h in exc.value.households] == ["peer-42"]
    got = await stack.space_svc.update_config(
        space.id, actor_username="anna", features=reviewed, force=True
    )
    assert got.features.access_level(feature) is SpaceFeatureAccess.MODERATED
    other = await stack.space_svc.create_space(owner_username="anna", name="T")
    await stack.space_svc.update_config(
        other.id,
        actor_username="anna",
        features=SpaceFeatures(**{f"{feature}_access": SpaceFeatureAccess.ADMIN_ONLY}),
    )


async def test_a_moderator_cannot_approve_into_an_admin_only_feed(stack):
    """A post queued while MODERATED cannot slip in once the space keeps
    posts to its admins: approving it is creating it. An admin still may,
    and the approved post federates with the approver as its actor."""
    from socialhome.domain.space import AccessAdminOnlyError

    space, u = await _space_with_roles(stack)
    await _moderated(stack, space)
    await _queue_post(
        stack,
        space.id,
        author_user_id=u["bob"].user_id,
        type=PostType.TEXT,
        content="q",
    )
    (item,) = await _list_pending(stack, space.id, actor_username="anna")
    await _admin_only_posts(stack, space)
    with pytest.raises(AccessAdminOnlyError):
        await _approve(stack, space.id, item.id, actor_username="mo")
    created: list = []
    stack.space_svc._bus.subscribe(SpacePostCreated, created.append)
    post = await _approve(stack, space.id, item.id, actor_username="olga")
    assert post.author == u["bob"].user_id
    assert [e.approved_by for e in created] == [u["olga"].user_id]


async def test_the_host_rechecks_a_forwarded_access_raise(stack, caplog):
    """A remote admin's household may not be paired with every member
    household: the host re-runs PEERS_TOO_OLD with its own view, and only
    a forwarded "apply anyway" (``force``) overrides it."""
    import logging

    space = await _space_with_old_peer(stack)
    params = {
        "features": {"tasks_access": "admin_only", "bazaar": False},
        "name": "Renamed",
    }
    with caplog.at_level(logging.WARNING):
        await stack.space_svc.apply_approved_admin_action(
            space.id, action="update_config", params=params
        )
    got = await stack.space_repo.get(space.id)
    assert got.features.tasks_access is SpaceFeatureAccess.OPEN
    # The rest of the edit is not lost with it.
    assert got.name == "Renamed"
    assert got.features.bazaar is False
    assert any("too old to enforce" in r.getMessage() for r in caplog.records)
    await stack.space_svc.apply_approved_admin_action(
        space.id, action="update_config", params={**params, "force": True}
    )
    got = await stack.space_repo.get(space.id)
    assert got.features.tasks_access is SpaceFeatureAccess.ADMIN_ONLY


async def test_a_forwarded_apply_anyway_carries_force(stack):
    """The remote admin's "apply anyway" rides the forwarded edit (the host
    re-checks PEERS_TOO_OLD without it)."""
    from unittest.mock import AsyncMock, patch

    from socialhome.domain.space import SpaceMember, SpaceRole

    sid, uid = await _seat_remote_space_with_posts_access(
        stack, actor="ada", posts_access=SpaceFeatureAccess.OPEN
    )
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=sid, user_id=uid, role=SpaceRole.ADMIN, joined_at="2025-01-01"
        )
    )
    current = (await stack.space_repo.get(sid)).features
    raised = SpaceFeatures.from_wire_dict(
        {"pages_access": "admin_only"}, defaults=current
    )
    fwd = AsyncMock(return_value=True)
    with patch.object(type(stack.space_svc), "_forward_admin_action_if_remote", fwd):
        await stack.space_svc.update_config(
            sid, actor_username="ada", features=raised, force=True
        )
        forced = fwd.call_args.args[-1]
        await stack.space_svc.update_config(sid, actor_username="ada", features=raised)
        plain = fwd.call_args.args[-1]
    assert forced == {"features": {"pages_access": "admin_only"}, "force": True}
    assert plain == {"features": {"pages_access": "admin_only"}}


async def test_config_edits_forward_answers_for_a_remote_hosted_space(stack):
    sid, _uid = await _seat_remote_space_with_posts_access(
        stack, actor="ada", posts_access=SpaceFeatureAccess.OPEN
    )
    assert await stack.space_svc.config_edits_forward(sid) is True
    await stack.provision_user("anna", is_admin=True)
    own = await stack.space_svc.create_space(owner_username="anna", name="Mine")
    assert await stack.space_svc.config_edits_forward(own.id) is False


# ─── v_44: space authority key rotation hooks ─────────────────────────────


async def _rotation_fed(stack, *, version: int = 44):
    """A federation double carrying the stack's REAL household identity (so
    certs bind to the owner id) whose peers advertise ``version``."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from socialhome.domain.federation import DeliveryResult

    row = await stack.db.fetchone(
        "SELECT identity_private_key, identity_public_key FROM instance_identity"
    )
    kp = SimpleNamespace(
        private_key=bytes.fromhex(row["identity_private_key"]),
        public_key=bytes.fromhex(row["identity_public_key"]),
    )

    async def _supports(_iid, *, min_version):
        return version >= min_version

    return SimpleNamespace(
        own_instance_id=stack.iid,
        own_identity_seed=kp.private_key,
        own_identity_pk=kp.public_key,
        peer_supports=_supports,
        space_member_supports=_supports,
        send_with_mesh_fallback=AsyncMock(
            return_value=DeliveryResult(instance_id="x", ok=True)
        ),
        broadcast_to_space_members=AsyncMock(),
    ), kp


async def _rotated_space(stack, *, delegation: bool = True):
    from socialhome.domain.space import SpaceFeatures

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=delegation),
    )
    k2 = generate_identity_keypair()
    await stack.space_repo.rotate_authority_key(
        space.id, public_key_hex=k2.public_key.hex(), seed=k2.private_key, key_epoch=1
    )
    return space, k2


async def test_rekey_after_rotation_reaches_old_peers_unsigned(stack):
    from socialhome.domain.federation_capabilities import FederationCapability
    from socialhome.infrastructure.key_manager import KeyManager
    from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo
    from socialhome.services.space_crypto_service import SpaceContentEncryption

    space, _k2 = await _rotated_space(stack)
    fed, _kp = await _rotation_fed(stack)
    stack.space_svc._federation = fed
    stack.space_svc._space_crypto = SpaceContentEncryption(
        SqliteSpaceKeyRepo(stack.db),
        KeyManager(b"\x0a" * 32),
        own_instance_id=stack.iid,
    )
    await stack.space_svc._rotate_and_distribute_space_key(space.id)
    call = fed.broadcast_to_space_members.await_args
    assert "authority_sig" in call.args[2]["space_content_key"]
    legacy = call.kwargs["legacy_payload"]["space_content_key"]
    assert "authority_sig" not in legacy
    assert legacy["key_base64"] == call.args[2]["space_content_key"]["key_base64"]
    assert (
        call.kwargs["legacy_below"]
        == FederationCapability.MIN_FOR_SPACE_AUTHORITY_ROTATION
    )


async def test_roster_snapshot_carries_the_owner_cert_after_rotation(stack):
    from socialhome.authority_cert import verify_authority_cert
    from socialhome.domain.federation import FederationEventType

    space, k2 = await _rotated_space(stack)
    fed, _kp = await _rotation_fed(stack)
    stack.space_svc._federation = fed
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru1",
        user_pk=None,
        display_name=None,
    )
    assert await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-y")
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["event_type"] is FederationEventType.SPACE_ROSTER_SNAPSHOT
    got = verify_authority_cert(
        kw["payload"]["authority_cert"], space_id=space.id, owner_instance_id=stack.iid
    )
    assert got.authority_pk_hex == k2.public_key.hex()


async def test_seed_share_after_rotation_skips_a_pre_v44_admin(stack):
    space, _k2 = await _rotated_space(stack)
    fed, _kp = await _rotation_fed(stack, version=43)
    stack.space_svc._federation = fed
    await stack.space_svc.share_admin_signing_seed(space, instance_id="peer-old")
    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_seed_share_carries_epoch_and_cert_for_a_v44_admin(stack):
    import base64

    from socialhome.authority_cert import verify_authority_cert

    space, k2 = await _rotated_space(stack)
    fed, _kp = await _rotation_fed(stack)
    stack.space_svc._federation = fed
    await stack.space_svc.share_admin_signing_seed(space, instance_id="peer-new")
    payload = fed.send_with_mesh_fallback.await_args.kwargs["payload"]
    assert payload["key_epoch"] == 1
    assert base64.urlsafe_b64decode(payload["space_seed"]) == k2.private_key
    verify_authority_cert(
        payload["authority_cert"], space_id=space.id, owner_instance_id=stack.iid
    )


class _NoPeers:
    """A federation repo with no ``remote_instances`` rows."""

    async def get_instance(self, _iid):
        return None


async def test_revocation_events_fire_on_admin_demotion_removal_and_delegation_off(
    stack,
):
    from socialhome.domain.events import SpaceAdminAuthorityRevoked
    from socialhome.domain.space import SpaceFeatures, SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        features=SpaceFeatures(delegated_admin_authority=True),
    )
    fed, _kp = await _rotation_fed(stack)
    stack.space_svc._federation = fed
    stack.space_svc._federation_repo = _NoPeers()
    remote = await _wire_remote_members(stack)
    for user in ("ra", "rb"):
        await remote.add(
            space_id=space.id,
            instance_id="peer-x",
            user_id=user,
            user_pk=None,
            display_name=None,
            role=SpaceRole.ADMIN.value,
        )
    seen: list[SpaceAdminAuthorityRevoked] = []

    async def _rec(e):
        seen.append(e)

    stack.bus.subscribe(SpaceAdminAuthorityRevoked, _rec)
    await stack.space_svc.set_remote_member_role(
        space.id,
        actor_username="anna",
        instance_id="peer-x",
        user_id="ra",
        role=SpaceRole.MEMBER.value,
    )
    await stack.space_svc.remove_remote_member(
        space.id, actor_username="anna", instance_id="peer-x", user_id="rb"
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(delegated_admin_authority=False),
    )
    assert [e.instance_id for e in seen] == ["peer-x", "peer-x", None]


async def test_banning_a_remote_user_tombstones_their_seat(stack):
    from socialhome.domain.space import SpaceRole

    await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    fed, _kp = await _rotation_fed(stack)
    stack.space_svc._federation = fed
    stack.space_svc._federation_repo = _NoPeers()
    remote = await _wire_remote_members(stack)
    await remote.add(
        space_id=space.id,
        instance_id="peer-x",
        user_id="ru",
        user_pk=None,
        display_name=None,
        role=SpaceRole.MEMBER.value,
    )
    await stack.space_svc.ban(space.id, actor_username="anna", user_id="ru")
    assert await remote.get(space.id, "peer-x", "ru") is None
    assert await stack.space_repo.is_banned(space.id, "ru")


# ─── v_49: space writer certificates ──────────────────────────────────────


async def _cert_space(stack, *, version: int = 49):
    """A hosted space with a content epoch, a v_``version`` federation double
    and a REAL :class:`SpaceWriterCertService` over the stack's repos.
    Returns ``(space, fed, remote, peer_pk)``."""
    _owner, space, fed, remote = await _hosted_space_with_seats(stack)
    keys = SqliteSpaceKeyRepo(stack.db)
    await keys.save(SpaceKey(space_id=space.id, epoch=0, content_key_hex="k"))
    peer_pks = {
        "peer-a": ed25519_public_key(os.urandom(32)),
        "peer-b": ed25519_public_key(os.urandom(32)),
    }

    async def _supports(_iid, *, min_version):
        return version >= min_version

    async def _pk(iid):
        return peer_pks.get(iid)

    async def _no_mesh_pk(_iid):
        return None

    fed.peer_supports = _supports
    fed.space_member_supports = _supports
    fed.peer_identity_public_key = _pk
    fed.mesh_member_identity_pk = _no_mesh_pk
    certs = SpaceWriterCertService(
        space_repo=stack.space_repo,
        remote_member_repo=remote,
        space_key_repo=keys,
        own_instance_id=stack.iid,
        own_identity_pk=os.urandom(32),
    )
    certs.attach_federation(fed)
    stack.space_svc.attach_writer_certs(certs)
    return space, fed, remote, peer_pks


def _cert_of(payload):
    return WriterCert.from_wire(payload["writer_cert"])


async def test_roster_snapshot_carries_only_the_recipients_writer_cert(stack):
    space, fed, remote, pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    await _seat(remote, space.id, "peer-b", "u-b")
    assert await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-a")
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["event_type"] is FederationEventType.SPACE_ROSTER_SNAPSHOT
    cert = _cert_of(kw["payload"])
    assert cert.instance_pk == b64url_encode(pks["peer-a"])
    assert cert.scope == "write" and cert.epoch == 0
    # Exactly one cert, and it names the recipient — never peer-b.
    assert b64url_encode(pks["peer-b"]) not in str(kw["payload"])


async def test_roster_snapshot_has_no_cert_below_v49(stack):
    space, fed, remote, _pks = await _cert_space(stack, version=48)
    await _seat(remote, space.id, "peer-a", "u-a")
    assert await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-a")
    assert "writer_cert" not in fed.send_with_mesh_fallback.await_args.kwargs["payload"]


async def test_mesh_only_member_gets_its_snapshot_and_cert_by_its_mesh_claim(stack):
    """A member household reached only over the mesh holds no
    ``remote_instances`` row (``peer_supports`` knows nothing). Judged by its
    recorded mesh claim it gets the roster snapshot and, in it, its OWN cert
    under the identity key it claimed; the snapshot travels through
    ``send_with_mesh_fallback``, i.e. sealed end to end over SPACE_ROUTED."""
    from socialhome.domain.federation_capabilities import FederationCapability

    space, fed, remote, _pks = await _cert_space(stack, version=0)
    mesh_pk = ed25519_public_key(os.urandom(32))

    async def _mesh_supports(iid, *, min_version):
        return iid == "mesh-d" and min_version <= (
            FederationCapability.MIN_FOR_PRIVATE_CHANNELS
        )

    async def _mesh_pk(iid):
        return mesh_pk if iid == "mesh-d" else None

    fed.space_member_supports = _mesh_supports
    fed.mesh_member_identity_pk = _mesh_pk
    await _seat(remote, space.id, "mesh-d", "u-d")
    assert await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="mesh-d")
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["to_instance_id"] == "mesh-d"
    cert = _cert_of(kw["payload"])
    assert cert.instance_pk == b64url_encode(mesh_pk)


async def test_mesh_only_member_of_unknown_version_gets_no_snapshot(stack):
    space, fed, remote, _pks = await _cert_space(stack, version=0)
    await _seat(remote, space.id, "mesh-d", "u-d")
    assert not await stack.space_svc.send_roster_snapshot(
        space.id, to_instance_id="mesh-d"
    )
    fed.send_with_mesh_fallback.assert_not_awaited()


async def test_seating_a_household_delivers_its_cert_with_the_snapshot(stack):
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    await stack.space_svc.broadcast_remote_member_joined(
        space.id, instance_id="peer-a", user_id="u-a", user_pk=None, display_name="A"
    )
    snaps = [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("to_instance_id") == "peer-a"
    ]
    assert snaps and "writer_cert" in snaps[-1]["payload"]


async def test_rekey_fan_out_decorates_each_member_with_its_own_cert(stack):
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    stack.space_svc._space_crypto = SpaceContentEncryption(
        SqliteSpaceKeyRepo(stack.db),
        KeyManager(b"\x0a" * 32),
        own_instance_id=stack.iid,
    )
    await stack.space_svc._rotate_and_distribute_space_key(space.id)
    call = fed.broadcast_to_space_members.await_args
    hook = call.kwargs["per_peer"]
    epoch = call.args[2]["space_content_key"]["epoch"]
    assert epoch == 1
    decorated = await hook("peer-a", call.args[2])
    cert = _cert_of(decorated)
    assert cert.epoch == 1
    assert "writer_cert" not in call.args[2]
    # A household with no seat gets nothing.
    assert "writer_cert" not in await hook("peer-b", call.args[2])


async def test_role_change_that_alters_rights_redelivers_the_cert(stack):
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a", role=SpaceRole.SUBSCRIBER.value)
    target = await remote.get(space.id, "peer-a", "u-a")
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc._apply_remote_role(
        await stack.space_repo.get(space.id), target=target, role="member"
    )
    sent = [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("to_instance_id") == "peer-a"
        and "writer_cert" in c.kwargs["payload"]
    ]
    assert len(sent) == 1
    assert _cert_of(sent[0]["payload"]).scope == "write"


async def test_role_change_keeping_rights_sends_no_extra_snapshot(stack):
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a", role="member")
    target = await remote.get(space.id, "peer-a", "u-a")
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc._apply_remote_role(
        await stack.space_repo.get(space.id), target=target, role="moderator"
    )
    assert _snapshots(fed, to="peer-a") == []


async def test_an_upgrade_to_v49_delivers_the_cert(stack):
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    await stack.space_svc.on_peer_proto_version_raised(
        PeerProtoVersionRaised(instance_id="peer-a", old_version=48, new_version=49)
    )
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["to_instance_id"] == "peer-a"
    assert "writer_cert" in kw["payload"]


async def _rekeys(stack, monkeypatch):
    """Record every forward-secrecy rotation the service starts."""
    calls: list[str] = []

    async def _spy(_self, space_id):
        calls.append(space_id)

    monkeypatch.setattr(type(stack.space_svc), "_rotate_and_distribute_space_key", _spy)
    return calls


async def test_a_scope_reducing_remote_role_change_rotates(stack, monkeypatch):
    """write → comment: the household's old write cert must die with the
    epoch, so the content key rotates."""
    space, _fed, remote, _pks = await _cert_space(stack)
    await stack.db.enqueue(
        "UPDATE spaces SET allow_subscriber_comment=1 WHERE id=?", (space.id,)
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="member")
    rekeys = await _rekeys(stack, monkeypatch)
    target = await remote.get(space.id, "peer-a", "u-a")
    await stack.space_svc._apply_remote_role(
        await stack.space_repo.get(space.id),
        target=target,
        role=SpaceRole.SUBSCRIBER.value,
    )
    assert rekeys == [space.id]


async def test_a_promotion_does_not_rotate(stack, monkeypatch):
    space, _fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    rekeys = await _rekeys(stack, monkeypatch)
    target = await remote.get(space.id, "peer-a", "u-a")
    await stack.space_svc._apply_remote_role(
        await stack.space_repo.get(space.id), target=target, role="member"
    )
    assert rekeys == []


async def test_a_scope_reducing_local_role_change_rotates(stack, monkeypatch):
    """The local role path checks our own household's scope before and after
    the write (today's local roles all write — the guard is for any future
    one that does not)."""
    space, _fed, _remote, _pks = await _cert_space(stack)
    member = await stack.provision_user("loc")
    await stack.space_svc.add_member(
        space.id, actor_username="hosty", user_id=member.user_id
    )
    scopes = iter(["write", "comment"])

    class _Certs:
        async def entitlement_for_instance(self, _space, _iid):
            return WriterEntitlement(next(scopes), frozenset({member.user_id}))

    stack.space_svc.attach_writer_certs(_Certs())  # type: ignore[arg-type]
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc._apply_local_role(
        await stack.space_repo.get(space.id),
        user_id=member.user_id,
        old_role="member",
        role="moderator",
    )
    assert rekeys == [space.id]


async def test_rotate_if_scope_weakened_needs_a_weaker_scope(stack, monkeypatch):
    space, _fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    rekeys = await _rekeys(stack, monkeypatch)
    svc = stack.space_svc
    assert not await svc.rotate_if_writer_scope_weakened(space.id, "peer-a", "write")
    await remote.remove(space.id, "peer-a", "u-a")
    assert await svc.rotate_if_writer_scope_weakened(space.id, "peer-a", "write")
    assert not await svc.rotate_if_writer_scope_weakened("nope", "peer-a", "write")
    assert rekeys == [space.id]


async def test_comment_rights_off_with_followers_rotates(stack, monkeypatch):
    space, _fed, remote, _pks = await _cert_space(stack)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=False),
    )
    assert rekeys == [space.id]


async def test_comment_rights_off_without_followers_does_not_rotate(stack, monkeypatch):
    space, _fed, _remote, _pks = await _cert_space(stack)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=False),
    )
    assert rekeys == []


async def test_comment_rights_on_delivers_comment_certs_at_once(stack):
    space, fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    await _seat(remote, space.id, "peer-b", "u-b", role="member")
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    sent = [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if "writer_cert" in c.kwargs.get("payload", {})
    ]
    assert [k["to_instance_id"] for k in sent] == ["peer-a"]
    cert = _cert_of(sent[0]["payload"])
    assert cert.scope == "comment" and cert.reader is True


async def test_comment_rights_on_gives_a_follower_below_v96_no_cert(stack):
    """v_96 (D10): a follower household that cannot verify a reader cert
    gets no cert at all — never the old plain comment cert."""
    space, fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS - 1
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    sent = [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if "writer_cert" in c.kwargs.get("payload", {})
    ]
    assert sent == []


async def test_comment_rights_on_sends_followers_their_credentials_alone(stack):
    """Owner decision 2026-11-17 — followers are members with a read-only
    role: turning "followers may comment" on gives each follower household
    a ``comment`` cert (since v_96 marked ``reader``), in a snapshot
    with NO roster entry (it used to be the whole roster to every follower
    household — ~5.5 MB each at 11 000 seats). It never drops a roster
    snapshot still queued for that household."""
    space, fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    await _seat(remote, space.id, "peer-b", "u-b", role="member")
    fed.send_with_mesh_fallback.reset_mock()
    fed.drop_queued_with_key_prefix = AsyncMock(return_value=0)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    sent = [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_ROSTER_SNAPSHOT
    ]
    assert [k["to_instance_id"] for k in sent] == ["peer-a"]
    assert sent[0]["payload"]["entries"] == []
    assert _cert_of(sent[0]["payload"]).scope == "comment"
    fed.drop_queued_with_key_prefix.assert_not_awaited()


async def test_a_gain_and_a_loss_in_one_change_rotate_once(stack, monkeypatch):
    """One rule for every role: a change that takes a right from one
    household and gives one to another rotates ONCE — the rekey carries
    every household its new cert — and sends no separate credentials."""
    space, fed, remote, _pks = await _cert_space(stack, version=94)
    # The access-level change consults the space's peer versions.
    stack.space_svc._federation_repo.list_instances_in_space = AsyncMock(
        return_value=[]
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    await _seat(remote, space.id, "peer-b", "u-b", role="member")
    rekeys = await _rekeys(stack, monkeypatch)
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(
            allow_subscriber_comment=True,
            posts_access=SpaceFeatureAccess.ADMIN_ONLY,
        ),
    )
    assert rekeys == [space.id]
    assert [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_ROSTER_SNAPSHOT
    ] == []


def _snapshot_kwargs(fed):
    return [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_ROSTER_SNAPSHOT
    ]


async def test_the_react_switch_on_sends_a_follower_its_reader_cert(stack, monkeypatch):
    """I2 (v_96): "followers may react" alone puts a follower seat in the
    comment set — turning it on hands the follower household its reader
    cert at once (credentials only, no rekey)."""
    space, fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    rekeys = await _rekeys(stack, monkeypatch)
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_react=True),
    )
    assert rekeys == []
    sent = _snapshot_kwargs(fed)
    assert [k["to_instance_id"] for k in sent] == ["peer-a"]
    cert = _cert_of(sent[0]["payload"])
    assert cert.scope == "comment" and cert.reader is True


async def test_the_react_switch_off_rotates_for_a_follower_household(
    stack, monkeypatch
):
    """I2 (owner design, spaces.md "Followers (v_96)"): a follower switch
    turning OFF rotates the content key at once, the react switch too."""
    space, _fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_react=True),
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_react=False),
    )
    assert rekeys == [space.id]


async def test_comment_off_with_react_on_still_rotates(stack, monkeypatch):
    """I1: comment OFF while react stays ON leaves a follower's entitlement
    unchanged (still in the comment set, still reader) — but a plain comment
    cert issued before v_96 (or by a v_95 delegated admin) would keep
    commenting. Any follower switch turning off rotates."""
    space, _fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(
            allow_subscriber_comment=True, allow_subscriber_react=True
        ),
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(
            allow_subscriber_comment=False, allow_subscriber_react=True
        ),
    )
    assert rekeys == [space.id]


async def test_a_switch_off_rotates_for_a_follower_in_a_writer_household(
    stack, monkeypatch
):
    """A household that holds a member's seat and a follower's: its cert is
    a write cert (never reader), yet a plain comment cert that bound the
    follower earlier in the epoch (while the household only followed, at
    v_95) would survive the switch — so any follower seat counts."""
    space, _fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    await _seat(remote, space.id, "peer-a", "u-m", role="member")
    await _seat(remote, space.id, "peer-a", "u-f", role="subscriber")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=False),
    )
    assert rekeys == [space.id]


async def test_a_switch_off_without_followers_rotates_nothing(stack, monkeypatch):
    space, _fed, remote, _pks = await _cert_space(
        stack, version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
    )
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=True),
    )
    await _seat(remote, space.id, "peer-a", "u-m", role="member")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_comment=False),
    )
    assert rekeys == []


async def test_the_react_switch_on_sends_nothing_to_a_follower_below_v96(stack):
    """A follower household that cannot verify a reader cert is issued
    none, so switching a follower right on sends it no credentials."""
    space, fed, remote, _pks = await _cert_space(stack, version=94)
    await _seat(remote, space.id, "peer-a", "u-a", role="subscriber")
    fed.send_with_mesh_fallback.reset_mock()
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(allow_subscriber_react=True),
    )
    assert _snapshot_kwargs(fed) == []


# ─── v_49: a member household's leave reaches the host ────────────────────


async def _stub_space_with_member(stack, *, host_version: int = 49):
    """A space hosted on ``host-h``, with a local plain member ``leaver``."""
    owner = await stack.provision_user("stubowner")
    space = await stack.space_svc.create_space(owner_username="stubowner", name="S")
    leaver = await stack.provision_user("leaver")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id, user_id=leaver.user_id, role="member", joined_at="t"
        )
    )
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='host-h' WHERE id=?", (space.id,)
    )
    await stack.db.enqueue(
        "UPDATE spaces SET identity_private_key=NULL WHERE id=?", (space.id,)
    )
    fed, fed_repo = _invite_fed()

    async def _supports(_iid, *, min_version):
        return host_version >= min_version

    fed.peer_supports = _supports
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=await _wire_remote_members(stack),
    )
    return space, leaver, fed, owner


def _leaves(fed):
    return [
        c.kwargs
        for c in fed.send_with_mesh_fallback.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_INSTANCE_LEFT
    ]


async def test_self_leave_on_a_stub_tells_the_host(stack):
    space, leaver, fed, _owner = await _stub_space_with_member(stack)
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    sent = _leaves(fed)
    assert len(sent) == 1
    assert sent[0]["to_instance_id"] == "host-h"
    assert sent[0]["payload"] == {"space_id": space.id, "user_id": leaver.user_id}
    assert sent[0]["space_id"] == space.id


async def test_self_leave_does_not_notify_a_host_below_v49(stack):
    space, leaver, fed, _owner = await _stub_space_with_member(stack, host_version=48)
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    assert _leaves(fed) == []


async def test_host_applies_a_leave_tombstone_drop_instance_then_rotate(
    stack, monkeypatch
):
    """The household's last seat goes: tombstone, ``space_instances`` row
    removed BEFORE the rotation (so the new key never reaches the leaver),
    one rotation, and no cert for the leaver any more."""
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    seen_at_rotation: list[list[str]] = []

    async def _spy(_self, space_id):
        seen_at_rotation.append(await stack.space_repo.list_member_instances(space_id))

    monkeypatch.setattr(type(stack.space_svc), "_rotate_and_distribute_space_key", _spy)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert await remote.get(space.id, "peer-a", "u-a") is None
    assert "peer-a" not in await stack.space_repo.list_member_instances(space.id)
    assert len(seen_at_rotation) == 1
    assert "peer-a" not in seen_at_rotation[0]
    certs = stack.space_svc._writer_certs
    assert await certs.issue_for_instance(space.id, "peer-a") is None
    # The LEFT gossip went out for the seat.
    assert any(
        c.args[1] is FederationEventType.SPACE_MEMBER_LEFT
        for c in fed.broadcast_to_space_members.await_args_list
    )


async def test_a_forged_leave_for_another_households_seat_changes_nothing(
    stack, monkeypatch
):
    space, _fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    rekeys = await _rekeys(stack, monkeypatch)
    # peer-b (the authenticated sender) names peer-a's user.
    # Handled (we host) — but nothing of peer-a's moves.
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-b", "u-a")
    assert await remote.get(space.id, "peer-a", "u-a") is not None
    assert "peer-a" in await stack.space_repo.list_member_instances(space.id)
    assert rekeys == []


async def test_a_leave_with_another_seat_left_keeps_the_household(stack, monkeypatch):
    """The household keeps its seat, but its cert's user binding shrank
    (u-a left) — rotate, so u-a can no longer post under the old cert."""
    space, _fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    await _seat(remote, space.id, "peer-a", "u-a2")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    rekeys = await _rekeys(stack, monkeypatch)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert "peer-a" in await stack.space_repo.list_member_instances(space.id)
    assert rekeys == [space.id]


async def test_a_leave_ending_the_last_admin_seat_rotates_once(stack, monkeypatch):
    """Delegation on: the v_44 authority rotation rotates the content key, so
    the scope-drop rotation is skipped (one epoch, not two)."""
    space, _fed, remote, _pks = await _cert_space(stack)
    await stack.db.enqueue(
        "UPDATE spaces SET delegated_admin_authority=1 WHERE id=?", (space.id,)
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="admin")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    revoked: list = []
    stack.bus.subscribe(SpaceAdminAuthorityRevoked, revoked.append)
    rekeys = await _rekeys(stack, monkeypatch)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert [e.instance_id for e in revoked] == ["peer-a"]
    assert rekeys == []


async def test_a_leave_for_a_space_we_do_not_host_is_not_ours(stack):
    space, _leaver, _fed, _owner = await _stub_space_with_member(stack)
    assert not await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u")


# ─── Our last person leaves: the space's household rows go ────────────────


async def _joined_stub(
    stack, *, people=("leaver",), households=("host-h", "peer-c"), role="member"
):
    """A space hosted on ``host-h`` in which only *people* of ours sit, with
    a ``space_instances`` row (and a sync watermark) for each of
    *households* — what a member household holds while it is in the space.
    Every household is a §D2b space-session seat here."""
    owner = await stack.provision_user("stubowner")
    space = await stack.space_svc.create_space(owner_username="stubowner", name="S")
    await stack.space_repo.delete_member(space.id, owner.user_id)
    seated = []
    for name in people:
        user = await stack.provision_user(name)
        await stack.space_repo.save_member(
            SpaceMember(
                space_id=space.id, user_id=user.user_id, role=role, joined_at="t"
            )
        )
        seated.append(user)
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='host-h', identity_private_key=NULL"
        " WHERE id=?",
        (space.id,),
    )
    await stack.space_repo.remove_space_instance(space.id, stack.iid)
    for household in households:
        await stack.space_repo.add_space_instance(space.id, household)
        await stack.db.enqueue(
            "UPDATE space_instances SET applied_seq=7, proto_version=98"
            " WHERE space_id=? AND instance_id=?",
            (space.id, household),
        )
    fed, _ = _invite_fed()
    fed.send_event = AsyncMock()
    fed_repo = MagicMock()
    fed_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(source=InstanceSource.SPACE_SESSION)
    )
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=await _wire_remote_members(stack),
    )
    purger = SimpleNamespace(purge=AsyncMock())
    stack.space_svc.attach_instance_purger(purger)
    return space, seated, fed, purger


async def test_our_last_person_leaving_drops_the_spaces_household_rows(stack):
    """The household is no member household of the space any more: its rows
    for the space's households go — the sync sweep stops asking them, no
    fan-out reaches them, and a rejoin starts from fresh rows (no stale
    watermark, no stale version). The host is still told first."""
    space, (leaver,), fed, purger = await _joined_stub(stack)
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    assert await stack.space_repo.list_member_instances(space.id) == []
    assert [c["to_instance_id"] for c in _leaves(fed)] == ["host-h"]
    # A co-member's seat has nothing left to justify it; the host's ends
    # with the host's own cleanup once our leave reached it (the LEFT may
    # still be queued on that seat).
    purger.purge.assert_awaited_once_with("peer-c")
    # A rejoin's row starts fresh: no old watermark makes the join's own
    # sync look done (``_on_invite_answered`` skips on ``applied_seq``).
    await stack.space_repo.add_space_instance(space.id, "host-h")
    rows = await stack.db.fetchall(
        "SELECT applied_seq, proto_version FROM space_instances"
        " WHERE space_id=? AND instance_id='host-h'",
        (space.id,),
    )
    assert [(r["applied_seq"], r["proto_version"]) for r in rows] == [(None, None)]
    # The space and its content stay as they were (nothing user-visible
    # is deleted by a leave).
    assert await stack.space_repo.get(space.id) is not None


async def test_a_member_households_own_leave_mints_no_key(stack, monkeypatch):
    """A plain member household holds no seed: the host rotates on our
    ``SPACE_INSTANCE_LEFT``. Rotating our own copy minted an epoch the host
    never had — newer-looking than the host's, so on a rejoin the host's
    real key for it was refused and the join's sync could not be read."""
    space, (leaver,), _fed, _purger = await _joined_stub(stack)
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    assert rekeys == []


async def test_our_last_follower_unfollowing_drops_the_spaces_household_rows(stack):
    """An unfollow is the same self-leave (a follower is a member with the
    read-only role): the last one takes the household out of the space."""
    space, (leaver,), fed, _purger = await _joined_stub(stack, role="subscriber")
    await stack.space_svc.unfollow_space(leaver.user_id, space.id)
    assert await stack.space_repo.list_member_instances(space.id) == []
    assert [c["to_instance_id"] for c in _leaves(fed)] == ["host-h"]


async def test_the_hosts_seat_kept_on_a_leave_ends_once_the_space_ended(stack):
    """The owner's seat outlives our leave only while our LEFT may still be
    on it; when the space then ends here (the owner's removal), it goes —
    though the rows went with the leave already."""
    space, (leaver,), _fed, purger = await _joined_stub(stack)
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    purger.purge.assert_awaited_once_with("peer-c")
    await stack.space_repo.mark_dissolved(space.id)
    assert await stack.space_svc.release_unjoined_space(space.id) is False
    assert [c.args[0] for c in purger.purge.await_args_list] == ["peer-c", "host-h"]


async def test_a_host_below_v49_keeps_no_seat_on_a_leave(stack):
    """No LEFT goes to an owner below v_49, so nothing is queued on its seat
    and nothing will end it: it goes with the leave."""
    space, (leaver,), fed, purger = await _joined_stub(stack)
    fed.peer_supports = AsyncMock(return_value=False)
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    assert sorted(c.args[0] for c in purger.purge.await_args_list) == [
        "host-h",
        "peer-c",
    ]


async def test_a_leave_with_another_person_of_ours_still_in_keeps_the_rows(stack):
    space, (leaver, _stayer), _fed, purger = await _joined_stub(
        stack, people=("leaver", "stayer")
    )
    await stack.space_svc.remove_member(
        space.id, actor_username="leaver", user_id=leaver.user_id
    )
    assert sorted(await stack.space_repo.list_member_instances(space.id)) == [
        "host-h",
        "peer-c",
    ]
    purger.purge.assert_not_awaited()


async def test_a_space_that_ended_on_its_host_drops_its_rows_seats_and_all(stack):
    """Dissolved on its host or ended for us (an archive with a reason):
    our people keep the read-only copy, but no household is a member
    household of it any more — the host's seat goes too (nothing of ours
    is still on its way to it)."""
    space, _people, _fed, purger = await _joined_stub(stack)
    await stack.space_repo.set_archived(space.id, True, reason="dissolved")
    assert await stack.space_svc.release_unjoined_space(space.id) is True
    assert await stack.space_repo.list_member_instances(space.id) == []
    assert sorted(c.args[0] for c in purger.purge.await_args_list) == [
        "host-h",
        "peer-c",
    ]
    assert await stack.space_repo.list_local_member_user_ids(space.id)


async def test_a_space_we_host_or_still_sit_in_is_never_released(stack):
    space, _people, _fed, _purger = await _joined_stub(stack)
    assert await stack.space_svc.release_unjoined_space(space.id) is False
    assert len(await stack.space_repo.list_member_instances(space.id)) == 2
    await stack.provision_user("hosty")
    ours = await stack.space_svc.create_space(owner_username="hosty", name="O")
    await stack.space_repo.add_space_instance(ours.id, "peer-c")
    await stack.db.enqueue(
        "DELETE FROM space_members WHERE space_id=?",
        (ours.id,),
    )
    assert await stack.space_svc.release_unjoined_space(ours.id) is False
    assert "peer-c" in await stack.space_repo.list_member_instances(ours.id)
    assert await stack.space_svc.release_unjoined_space("no-such-space") is False


# ─── A guardian ends a minor's seat: the same leave (§CP) ──────────────────


async def test_a_guardians_removal_is_the_minors_leave_on_every_household(stack):
    """The seat ends through the one leave path: the host hears
    ``SPACE_INSTANCE_LEFT`` and the household is released when the minor
    was its last person there. The guardian is the audited actor."""
    space, (minor,), fed, purger = await _joined_stub(stack, people=("minor",))
    guardian = await stack.provision_user("mom")
    assert await stack.space_svc.leave_for(
        space.id, user_id=minor.user_id, actor_user_id=guardian.user_id
    )
    assert await stack.space_repo.get_member(space.id, minor.user_id) is None
    assert [c["to_instance_id"] for c in _leaves(fed)] == ["host-h"]
    assert await stack.space_repo.list_member_instances(space.id) == []
    purger.purge.assert_awaited_once_with("peer-c")
    assert not await stack.space_svc.leave_for(
        space.id, user_id=minor.user_id, actor_user_id=guardian.user_id
    )


async def test_a_guardians_removal_in_a_space_we_host_rotates_and_keeps_rows(
    stack, monkeypatch
):
    """Hosted here: the leave rotates the content key (we mint it) and the
    other households' rows stay — we host the space."""
    await stack.provision_user("hosty")
    space = await stack.space_svc.create_space(owner_username="hosty", name="O")
    minor = await stack.provision_user("kid")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id, user_id=minor.user_id, role="member", joined_at="t"
        )
    )
    await stack.space_repo.add_space_instance(space.id, "peer-c")
    rekeys = await _rekeys(stack, monkeypatch)
    left: list = []
    stack.bus.subscribe(SpaceMemberLeft, left.append)
    assert await stack.space_svc.leave_for(
        space.id, user_id=minor.user_id, actor_user_id="mom-id"
    )
    assert rekeys == [space.id]
    assert [e.user_id for e in left] == [minor.user_id]
    assert "peer-c" in await stack.space_repo.list_member_instances(space.id)


async def test_a_guardians_removal_of_a_following_minor_does_not_rotate(
    stack, monkeypatch
):
    await stack.provision_user("hosty")
    space = await stack.space_svc.create_space(owner_username="hosty", name="O")
    minor = await stack.provision_user("kid")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id, user_id=minor.user_id, role="subscriber", joined_at="t"
        )
    )
    rekeys = await _rekeys(stack, monkeypatch)
    assert await stack.space_svc.leave_for(
        space.id, user_id=minor.user_id, actor_user_id="mom-id"
    )
    assert rekeys == []


async def test_a_guardians_removal_never_ends_an_owners_seat(stack):
    owner = await stack.provision_user("kidowner")
    space = await stack.space_svc.create_space(owner_username="kidowner", name="K")
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.leave_for(
            space.id, user_id=owner.user_id, actor_user_id="mom-id"
        )


# ─── Startup: spaces left before the release existed (#1449) ──────────────


def _seat_list(stack, fed, purger, seats):
    """Our confirmed §D2b seats are *seats*; the federation repo hands them
    to the sweep and answers ``get_instance`` for them. ``fed.has_queued_for``
    says nothing is queued unless a test says otherwise."""
    by_id = {
        iid: SimpleNamespace(id=iid, source=InstanceSource.SPACE_SESSION)
        for iid in seats
    }
    fed_repo = stack.space_svc._federation_repo
    fed_repo.list_instances = AsyncMock(side_effect=lambda **_: list(by_id.values()))
    fed_repo.get_instance = AsyncMock(side_effect=by_id.get)
    fed.has_queued_for = AsyncMock(return_value=False)
    purger.purge.side_effect = lambda iid: by_id.pop(iid, None)


async def test_the_startup_sweep_releases_a_space_left_before_the_release(stack):
    """A space whose last person of ours left before #1449 kept every
    household row: the sweep drops them through the one release path, and
    ends every seat no shared space needs any more — the host's too, whose
    ``SPACE_SESSION_CLEANUP`` we refused back then (our stale rows said we
    still shared the space)."""
    space, (leaver,), fed, purger = await _joined_stub(stack)
    await stack.space_repo.delete_member(space.id, leaver.user_id)
    _seat_list(stack, fed, purger, ["host-h", "peer-c"])
    assert await stack.space_svc.sweep_unjoined_spaces() == 1
    assert await stack.space_repo.list_member_instances(space.id) == []
    assert sorted(c.args[0] for c in purger.purge.await_args_list) == [
        "host-h",
        "peer-c",
    ]
    fed.send_event.assert_not_awaited()


async def test_the_startup_sweep_keeps_a_seat_with_something_queued_on_it(stack):
    """A leave still queued on the host's seat (a restart right after it)
    is never dropped with the seat: the seat waits for the next boot or the
    host's own cleanup."""
    space, (leaver,), fed, purger = await _joined_stub(stack)
    await stack.space_repo.delete_member(space.id, leaver.user_id)
    _seat_list(stack, fed, purger, ["host-h", "peer-c"])
    fed.has_queued_for = AsyncMock(side_effect=lambda iid: iid == "host-h")
    await stack.space_svc.sweep_unjoined_spaces()
    assert [c.args[0] for c in purger.purge.await_args_list] == ["peer-c"]


async def test_the_startup_sweep_keeps_spaces_we_host_or_still_sit_in(stack):
    """Our own space (even with nobody of ours in it) and a space where one
    of our people — a follower counts — still sits keep every row and seat."""
    space, _people, fed, purger = await _joined_stub(stack, role="subscriber")
    await stack.provision_user("hosty")
    ours = await stack.space_svc.create_space(owner_username="hosty", name="O")
    await stack.space_repo.add_space_instance(ours.id, "peer-d")
    await stack.db.enqueue("DELETE FROM space_members WHERE space_id=?", (ours.id,))
    _seat_list(stack, fed, purger, ["host-h", "peer-c", "peer-d"])
    assert await stack.space_svc.sweep_unjoined_spaces() == 0
    assert len(await stack.space_repo.list_member_instances(space.id)) == 2
    assert "peer-d" in await stack.space_repo.list_member_instances(ours.id)
    purger.purge.assert_not_awaited()


async def test_the_startup_sweep_keeps_a_seat_our_hosted_roster_holds(stack):
    """A household seated in a space we host whose ``space_instances`` row a
    crash cut (the redeem's ACK left first) keeps its seat — the roster
    still justifies it, and the next sync heals the row."""
    _space, _people, fed, purger = await _joined_stub(stack)
    await stack.provision_user("hosty")
    ours = await stack.space_svc.create_space(owner_username="hosty", name="O")
    await _seat(stack.space_svc._remote_members, ours.id, "peer-x", "u-x")
    _seat_list(stack, fed, purger, ["peer-x"])
    await stack.space_svc.sweep_unjoined_spaces()
    purger.purge.assert_not_awaited()


async def test_the_startup_sweep_keeps_a_seat_a_delegated_admins_roster_holds(stack):
    """ "Host" is ``serves_as_host``: a delegated admin household that seated
    a joiner whose row a crash cut keeps that joiner's seat too."""
    _space, _people, fed, purger = await _joined_stub(stack)
    space = await _make_delegated_admin_space(stack, delegation=True)
    await _seat(stack.space_svc._remote_members, space.id, "peer-x", "u-x")
    _seat_list(stack, fed, purger, ["peer-x"])
    await stack.space_svc.sweep_unjoined_spaces()
    purger.purge.assert_not_awaited()


async def test_the_startup_sweep_keeps_seats_whose_rows_a_restore_lacks(stack):
    """After a Recovery Kit + backup restore the seats and rosters are back
    but ``space_instances`` is not (the backup skips it): a space our
    people still sit in keeps its host's and its households' seats — the
    seats are judged by membership, never by the rows alone."""
    space, _people, fed, purger = await _joined_stub(stack)
    for household in ("host-h", "peer-c"):
        await stack.space_repo.remove_space_instance(space.id, household)
    await _seat(stack.space_svc._remote_members, space.id, "peer-c", "u-c")
    _seat_list(stack, fed, purger, ["host-h", "peer-c"])
    await stack.space_svc.sweep_unjoined_spaces()
    purger.purge.assert_not_awaited()


async def test_the_startup_sweep_ends_no_seat_before_any_person_is_back(stack):
    """The boot between a Recovery Kit restore (seats back) and the data
    backup's import (spaces and people back) judges no seat."""
    _space, _people, fed, purger = await _joined_stub(stack)
    stack.space_svc._users = SimpleNamespace(list_active=AsyncMock(return_value=[]))
    _seat_list(stack, fed, purger, ["gone-e"])
    await stack.space_svc.sweep_unjoined_spaces()
    purger.purge.assert_not_awaited()


async def test_the_startup_sweep_after_a_recovery_kit_alone_keeps_its_seats(stack):
    """A Recovery Kit alone brings back the seats and the ``spaces`` rows,
    never the people, rosters or ``space_instances`` that justify them. The
    other side keeps its seat (the sweep sends no notice), so ending ours
    would cut it off: its next redeem of an invite of ours goes over its
    seat and dies at our pipeline, and a redeem of ours re-seats us with
    the roles reversed. So nothing judges the seats after a Kit alone."""
    space, people, fed, purger = await _joined_stub(stack)
    for person in people:
        await stack.space_repo.delete_member(space.id, person.user_id)
    for household in ("host-h", "peer-c"):
        await stack.space_repo.remove_space_instance(space.id, household)
    await stack.provision_user("hosty")
    _seat_list(stack, fed, purger, ["host-h", "peer-c", "peer-x"])
    assert await stack.space_svc.sweep_unjoined_spaces(judge_seats=False) == 0
    purger.purge.assert_not_awaited()
    # Judged, the same seats would all end.
    await stack.space_svc.sweep_unjoined_spaces()
    assert sorted(c.args[0] for c in purger.purge.await_args_list) == [
        "host-h",
        "peer-c",
        "peer-x",
    ]


async def test_the_startup_sweep_keeps_a_plainly_archived_space(stack):
    """A plain (reversible) archive has not ended: our people still sit in
    it, so its rows and seats stay."""
    space, _people, fed, purger = await _joined_stub(stack)
    await stack.space_repo.set_archived(space.id, True)
    _seat_list(stack, fed, purger, ["host-h", "peer-c"])
    assert await stack.space_svc.sweep_unjoined_spaces() == 0
    assert len(await stack.space_repo.list_member_instances(space.id)) == 2
    purger.purge.assert_not_awaited()


async def test_one_failing_seat_does_not_stop_the_sweep(stack):
    _space, _people, fed, purger = await _joined_stub(stack)
    _seat_list(stack, fed, purger, ["gone-1", "gone-2"])
    fed.has_queued_for = AsyncMock(
        side_effect=lambda iid: (
            (_ for _ in ()).throw(RuntimeError("db")) if iid == "gone-1" else False
        )
    )
    await stack.space_svc.sweep_unjoined_spaces()
    assert [c.args[0] for c in purger.purge.await_args_list] == ["gone-2"]


async def test_the_startup_sweep_ends_seats_of_spaces_gone_before_0160(stack):
    """A dissolved space's rows went with migration 0160, but the seats they
    justified stayed: the sweep ends them too."""
    _space, _people, fed, purger = await _joined_stub(stack)
    _seat_list(stack, fed, purger, ["host-h", "peer-c", "gone-e"])
    await stack.space_svc.sweep_unjoined_spaces()
    assert [c.args[0] for c in purger.purge.await_args_list] == ["gone-e"]
    kwargs = stack.space_svc._federation_repo.list_instances.await_args.kwargs
    assert kwargs == {"status": "confirmed"}


async def test_dissolving_our_space_drops_its_household_rows_and_seats(stack):
    """The owner's dissolve purges the space; its ``space_instances`` rows
    (no foreign key) used to stay behind, so a link-joined household's seat
    never looked orphaned and was never revoked."""
    await stack.provision_user("hosty")
    space = await stack.space_svc.create_space(owner_username="hosty", name="O")
    await stack.space_repo.add_space_instance(space.id, "peer-c")
    fed, _ = _invite_fed()
    fed.send_event = AsyncMock()
    fed_repo = MagicMock()
    fed_repo.get_instance = AsyncMock(
        side_effect=lambda iid: (
            SimpleNamespace(source=InstanceSource.SPACE_SESSION)
            if iid == "peer-c"
            else None
        )
    )
    stack.space_svc.attach_federation(
        federation_service=fed,
        federation_repo=fed_repo,
        remote_member_repo=await _wire_remote_members(stack),
    )
    purger = SimpleNamespace(purge=AsyncMock())
    stack.space_svc.attach_instance_purger(purger)
    await stack.space_svc.dissolve_space(space.id, actor_username="hosty")
    assert await stack.space_repo.list_member_instances(space.id) == []
    assert not await stack.space_repo.instance_in_any_space("peer-c")
    purger.purge.assert_awaited_once_with("peer-c")


async def test_admin_demotion_with_v44_rotation_skips_the_scope_rotation(
    stack, monkeypatch
):
    """Minor: when an admin seat ends together with a scope drop and the v_44
    rotation will rotate anyway, the scope rotation is skipped."""
    space, _fed, remote, _pks = await _cert_space(stack)
    await stack.db.enqueue(
        "UPDATE spaces SET delegated_admin_authority=1, allow_subscriber_comment=1"
        " WHERE id=?",
        (space.id,),
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="admin")
    rekeys = await _rekeys(stack, monkeypatch)
    target = await remote.get(space.id, "peer-a", "u-a")
    await stack.space_svc._apply_remote_role(
        await stack.space_repo.get(space.id), target=target, role="subscriber"
    )
    assert rekeys == []


# ─── Round 4: the deferred rotation never fails open ──────────────────────


async def _crypto_space(stack, *, delegation: bool, shared_seed: bool = False):
    """A cert space with a real content key, an admin seat on peer-a."""
    space, _fed, remote, _pks = await _cert_space(stack)
    stack.space_svc._space_crypto = SpaceContentEncryption(
        SqliteSpaceKeyRepo(stack.db),
        KeyManager(b"\x0a" * 32),
        own_instance_id=stack.iid,
    )
    await stack.db.enqueue(
        "UPDATE spaces SET delegated_admin_authority=?,"
        " authority_seed_shared_epoch=? WHERE id=?",
        (int(delegation), 0 if shared_seed else None, space.id),
    )
    await _seat(remote, space.id, "peer-a", "u-a", role="admin")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    return space


async def _epoch(stack, space_id):
    return await stack.space_svc._space_crypto.get_current_epoch(space_id)


async def test_a_failing_authority_rotation_still_rotates_the_content_key(stack):
    """The bus swallows handler errors: when the v_44 rotation the leave
    deferred to fails, the content epoch must still advance."""
    space = await _crypto_space(stack, delegation=True)
    before = await _epoch(stack, space.id)

    async def _boom(_event):
        raise RuntimeError("authority rotation failed")

    stack.bus.subscribe(SpaceAdminAuthorityRevoked, _boom)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert await _epoch(stack, space.id) == before + 1


async def test_a_working_authority_rotation_is_the_only_rotation(stack):
    space = await _crypto_space(stack, delegation=True)
    before = await _epoch(stack, space.id)
    crypto = stack.space_svc._space_crypto

    async def _v44(event):
        await crypto.rotate_epoch(event.space_id)

    stack.bus.subscribe(SpaceAdminAuthorityRevoked, _v44)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert await _epoch(stack, space.id) == before + 1


async def test_delegation_off_but_seed_shared_is_one_epoch(stack):
    """Delegation off, yet a seed was shared at the current key epoch: the
    v_44 rotation still runs, so the scope rotation is deferred to it."""
    space = await _crypto_space(stack, delegation=False, shared_seed=True)
    before = await _epoch(stack, space.id)
    crypto = stack.space_svc._space_crypto

    async def _v44(event):
        await crypto.rotate_epoch(event.space_id)

    stack.bus.subscribe(SpaceAdminAuthorityRevoked, _v44)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert await _epoch(stack, space.id) == before + 1


async def test_delegation_off_no_seed_rotates_itself(stack):
    space = await _crypto_space(stack, delegation=False)
    before = await _epoch(stack, space.id)
    assert await stack.space_svc.on_remote_member_left(space.id, "peer-a", "u-a")
    assert await _epoch(stack, space.id) == before + 1


async def test_failing_authority_rotation_on_demotion_still_rotates(stack):
    space = await _crypto_space(stack, delegation=True)
    await stack.db.enqueue(
        "UPDATE spaces SET allow_subscriber_comment=1 WHERE id=?", (space.id,)
    )
    before = await _epoch(stack, space.id)

    async def _boom(_event):
        raise RuntimeError("authority rotation failed")

    stack.bus.subscribe(SpaceAdminAuthorityRevoked, _boom)
    target = await stack.space_svc._remote_members.get(space.id, "peer-a", "u-a")
    await stack.space_svc._apply_remote_role(
        await stack.space_repo.get(space.id), target=target, role="subscriber"
    )
    assert await _epoch(stack, space.id) == before + 1


# ─── v_49: every rotation announces the new epoch to the GFS first ──────


async def _removal_with_member_gfs(stack, member_gfs):
    _anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    order: list[str] = []
    space_crypto = AsyncMock()
    space_crypto.rotate_epoch = AsyncMock(return_value=7)
    space_crypto.export_current_key = AsyncMock(return_value=(7, bytes(range(32))))
    federation = AsyncMock()

    async def _broadcast(_space_id, event_type, *a, **kw):
        if event_type == FederationEventType.SPACE_KEY_EXCHANGE_REKEY:
            order.append("rekey")

    federation.broadcast_to_space_members = AsyncMock(side_effect=_broadcast)

    async def _announce(space_id):
        order.append("notice")
        if isinstance(member_gfs, Exception):
            raise member_gfs
        return 1

    async def _seat(space_id):
        order.append("own seat")

    gfs = AsyncMock()
    gfs.announce_epoch = AsyncMock(side_effect=_announce)
    gfs.channel_rekey_sent = AsyncMock(side_effect=_seat)
    stack.space_svc.attach_space_crypto_service(space_crypto)
    stack.space_svc.attach_member_gfs(gfs)
    stack.space_svc._federation = federation
    await stack.space_svc.remove_member(
        space.id, actor_username="anna", user_id=bob.user_id
    )
    return space, bob, order, gfs


async def test_a_rotation_sends_the_gfs_epoch_notice_before_the_rekey(stack):
    space, _bob, order, gfs = await _removal_with_member_gfs(stack, None)
    gfs.announce_epoch.assert_awaited_once_with(space.id)
    # A rotating admin's own channel seat is renewed once its rekey went
    # out — when the members renew theirs — never right after the notice.
    gfs.channel_rekey_sent.assert_awaited_once_with(space.id)
    assert order == ["notice", "rekey", "own seat"]


async def test_a_failing_own_seat_renewal_never_breaks_the_rotation(stack):
    space, _bob, order, gfs = await _removal_with_member_gfs(stack, None)
    gfs.channel_rekey_sent = AsyncMock(side_effect=RuntimeError("boom"))
    order.clear()
    await stack.space_svc._rotate_and_distribute_space_key(space.id)
    gfs.channel_rekey_sent.assert_awaited_once_with(space.id)
    assert order == ["notice", "rekey"]


async def test_a_failing_epoch_notice_never_breaks_the_rotation(stack):
    space, bob, order, _gfs = await _removal_with_member_gfs(
        stack, RuntimeError("gfs down")
    )
    assert order == ["notice", "rekey", "own seat"]
    assert await stack.space_repo.get_member(space.id, bob.user_id) is None


# ─── v_49 v2: the posts access level decides who a writer cert lets post ─


async def _posts_cert_space(stack):
    out = await _cert_space(stack)
    # The access-level change consults the space's peer versions.
    stack.space_svc._federation_repo.list_instances_in_space = AsyncMock(
        return_value=[]
    )
    return out


async def test_narrowing_posts_access_rotates(stack, monkeypatch):
    """OPEN → ADMIN_ONLY: a plain member household's ``write`` cert must die
    with the epoch, or it keeps posting over the GFS (P1)."""
    space, _fed, remote, _pks = await _posts_cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.ADMIN_ONLY),
    )
    assert rekeys == [space.id]


async def test_moderating_posts_rotates_for_plain_members(stack, monkeypatch):
    space, _fed, remote, _pks = await _posts_cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    rekeys = await _rekeys(stack, monkeypatch)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    assert rekeys == [space.id]


async def test_opening_posts_does_not_rotate_but_re_issues(stack, monkeypatch):
    space, _fed, remote, _pks = await _posts_cert_space(stack)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.ADMIN_ONLY),
    )
    await _seat(remote, space.id, "peer-a", "u-a")
    rekeys = await _rekeys(stack, monkeypatch)
    snapshots: list[str] = []

    async def _snapshot(self, space_id, *, to_instance_id, credentials_only=False):
        snapshots.append(to_instance_id)

    monkeypatch.setattr(type(stack.space_svc), "send_roster_snapshot", _snapshot)
    await stack.space_svc.update_config(
        space.id,
        actor_username="hosty",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.OPEN),
    )
    assert rekeys == []
    assert snapshots == ["peer-a"]


async def test_a_new_seat_in_a_seated_household_re_issues_its_cert(stack, monkeypatch):
    """v2: the household's cert binding does not name a newly seated user
    yet — the host sends it a roster snapshot (with the re-issued cert)."""
    space, _fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    snapshots: list[str] = []

    async def _snapshot(self, space_id, *, to_instance_id):
        snapshots.append(to_instance_id)

    monkeypatch.setattr(type(stack.space_svc), "send_roster_snapshot", _snapshot)
    await stack.bus.publish(
        SpaceRemoteSeatLive(space_id=space.id, instance_id="peer-a", user_id="u-a")
    )
    assert snapshots == []  # its first seat: the cert came with the seat
    await _seat(remote, space.id, "peer-a", "u-b")
    await stack.bus.publish(
        SpaceRemoteSeatLive(space_id=space.id, instance_id="peer-a", user_id="u-b")
    )
    assert snapshots == ["peer-a"]


async def test_a_new_seat_in_a_space_we_do_not_host_re_issues_nothing(
    stack, monkeypatch
):
    space, _leaver, _fed, _owner = await _stub_space_with_member(stack)
    await _cert_space(stack)
    snapshots: list[str] = []

    async def _snapshot(self, space_id, *, to_instance_id):
        snapshots.append(to_instance_id)

    monkeypatch.setattr(type(stack.space_svc), "send_roster_snapshot", _snapshot)
    await stack.bus.publish(
        SpaceRemoteSeatLive(space_id=space.id, instance_id="peer-a", user_id="u")
    )
    assert snapshots == []


# ─── v_49 PR 3: events the member-publish bridge reads ─────────────────


async def test_space_reactions_publish_who_reacted_with_what(stack):
    from socialhome.domain.events import PostReactionChanged

    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    seen: list = []
    stack.space_svc._bus.subscribe(PostReactionChanged, seen.append)
    await stack.space_svc.add_reaction(
        p.id, space_id=s.id, user_id=anna.user_id, emoji=" 👍 "
    )
    await stack.space_svc.remove_reaction(
        p.id, space_id=s.id, user_id=anna.user_id, emoji="👍"
    )
    assert [(e.space_id, e.reactor_user_id, e.emoji, e.added) for e in seen] == [
        (s.id, anna.user_id, "👍", True),
        (s.id, anna.user_id, "👍", False),
    ]
    assert seen[0].origin_instance_id is None


async def test_comment_and_post_events_name_the_actor_and_the_author(stack):
    from socialhome.domain.events import CommentDeleted, CommentUpdated, PostDeleted

    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_svc.add_member(s.id, actor_username="anna", user_id=bob.user_id)
    p = await stack.space_svc.create_post(
        s.id, author_user_id=bob.user_id, type=PostType.TEXT, content="x"
    )
    c = await stack.space_svc.add_comment(
        p.id, author_user_id=bob.user_id, content="nice"
    )
    seen: list = []
    for cls in (CommentUpdated, CommentDeleted, PostDeleted):
        stack.space_svc._bus.subscribe(cls, seen.append)
    await stack.space_svc.edit_comment(
        c.id, editor_user_id=bob.user_id, new_content="nicer"
    )
    await stack.space_svc.delete_comment(c.id, actor_user_id=anna.user_id)
    await stack.space_svc.delete_post(p.id, actor_user_id=bob.user_id)
    assert seen[0].actor_user_id == bob.user_id
    assert (seen[1].actor_user_id, seen[1].author_user_id) == (
        anna.user_id,
        bob.user_id,
    )
    assert (seen[2].actor_user_id, seen[2].author_user_id) == (
        bob.user_id,
        bob.user_id,
    )


# ─── No space writer group key since v_96 (P7) ───────────────────────────

_V90 = FederationCapability.MIN_FOR_ANON_MEMBER_PUBLISH_ONLY


async def _readable(stack, space_id: str) -> None:
    """A publicly readable space — every one has a writer key (v_90)."""
    await stack.db.enqueue(
        "UPDATE spaces SET space_type='global', allow_subscribers=1 WHERE id=?",
        (space_id,),
    )


async def test_space_features_have_no_publish_mode():
    assert not hasattr(SpaceFeatures(), "gfs_publish_mode")


async def test_rotation_tells_the_gfs_before_the_members(stack):
    """mint (derived) → GFS notice with the pin → member rekey: the pin is at
    the GFS before any member can sign at the new epoch."""
    space, fed, _remote, _pks = await _cert_space(stack, version=_V90)
    await _readable(stack, space.id)
    order: list[str] = []

    async def _announce(space_id):
        order.append("gfs")
        return 1

    async def _broadcast(*a, **kw):
        order.append("members")

    stack.space_svc.attach_member_gfs(SimpleNamespace(announce_epoch=_announce))
    fed.broadcast_to_space_members = _broadcast
    stack.space_svc._space_crypto = SpaceContentEncryption(
        SqliteSpaceKeyRepo(stack.db),
        KeyManager(b"\x0a" * 32),
        own_instance_id=stack.iid,
    )
    await stack.space_svc._rotate_and_distribute_space_key(space.id)
    assert order[:2] == ["gfs", "members"]


async def test_a_forwarded_config_edit_naming_a_mode_changes_nothing_else(
    stack, monkeypatch
):
    """A pre-v_90 admin's forwarded ``update_config`` may still name
    ``gfs_publish_mode``: it is ignored, the rest applies, nothing rotates."""
    space, _fed, _remote, _pks = await _cert_space(stack, version=_V90)
    rekeys = await _rekeys(stack, monkeypatch)
    feats = {"gfs_publish_mode": "strict", "bazaar": False}
    await stack.space_svc.apply_approved_admin_action(
        space.id, action="update_config", params={"features": feats}
    )
    got = (await stack.space_repo.get(space.id)).features
    assert got.bazaar is False
    assert rekeys == []


async def test_an_upgrade_re_sends_the_credentials_without_a_writer_key(stack):
    """Re-sent at the upgrade (the writer cert, the channel grant) — and,
    since v_96 (P7), never a space writer group key."""
    space, fed, remote, _pks = await _cert_space(stack, version=_V90)
    await _readable(stack, space.id)
    await _seat(remote, space.id, "peer-a", "u-a")
    await stack.space_repo.add_space_instance(space.id, "peer-a")
    await stack.space_svc.on_peer_proto_version_raised(
        PeerProtoVersionRaised(
            instance_id="peer-a", old_version=_V90 - 1, new_version=_V90
        )
    )
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["to_instance_id"] == "peer-a"
    assert "writer_cert" in kw["payload"]
    assert "writer_key" not in kw["payload"]


async def test_a_readable_space_roster_snapshot_carries_no_writer_key(stack):
    space, fed, remote, _pks = await _cert_space(stack, version=_V90)
    await _readable(stack, space.id)
    await _seat(remote, space.id, "peer-a", "u-a")
    assert await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-a")
    payload = fed.send_with_mesh_fallback.await_args.kwargs["payload"]
    assert "writer_cert" in payload and "writer_key" not in payload


# ── v_51: the roster snapshot carries the private-space channel grant ────


class _SnapshotChannels:
    async def grant_for_peer(self, space_id, instance_id, *, epoch=None):
        return {"grant_for": instance_id}


async def test_roster_snapshot_carries_the_recipients_channel_grant(stack):
    space, fed, remote, _pks = await _cert_space(stack)
    await _seat(remote, space.id, "peer-a", "u-a")
    stack.space_svc._writer_certs.attach_channels(_SnapshotChannels())
    assert await stack.space_svc.send_roster_snapshot(space.id, to_instance_id="peer-a")
    payload = fed.send_with_mesh_fallback.await_args.kwargs["payload"]
    assert payload["gfs_channel"] == {"grant_for": "peer-a"}


# ── Local media only (docs/principles.md "No third-party fetches") ───────


@pytest.mark.parametrize(
    "kwargs",
    [
        {"type": PostType.IMAGE, "image_urls": ["https://cdn.example/x.jpg"]},
        {"type": PostType.VIDEO, "media_url": "https://cdn.example/x.webm"},
    ],
)
async def test_space_post_with_non_local_media_is_refused(stack, kwargs):
    """Receivers drop a remote media URL and every member's browser would
    fetch it — so the author's household refuses it up front."""
    a = await stack.provision_user("anna")
    space = await stack.space_svc.create_space(owner_username="anna", name="S")
    with pytest.raises(InvalidMediaRefError):
        await stack.space_svc.create_post(space.id, author_user_id=a.user_id, **kwargs)


async def test_space_comment_with_non_local_media_is_refused(stack):
    a = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=a.user_id, type=PostType.TEXT, content="x"
    )
    with pytest.raises(InvalidMediaRefError):
        await stack.space_svc.add_comment(
            p.id,
            author_user_id=a.user_id,
            comment_type="image",
            media_url="https://cdn.example/x.jpg",
        )
    c = await stack.space_svc.add_comment(
        p.id,
        author_user_id=a.user_id,
        comment_type="image",
        media_url="api/media/ok.webp",
    )
    assert c.media_url == "api/media/ok.webp"


# ── Read gate (require_reader / read_space) ─────────────────────────────


async def test_require_reader_admits_a_follower_and_refuses_an_outsider(stack):
    """Any seat reads — a read-only follower included; no seat is the
    403 ``SpacePermissionError``, the same for an unknown space id."""
    anna = await stack.provision_user("anna")
    fern = await stack.provision_user("fern")
    guest = await stack.provision_user("guest")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=s.id,
            user_id=fern.user_id,
            role=SpaceRole.SUBSCRIBER,
            joined_at="2026-10-18T00:00:00+00:00",
        )
    )
    assert (await stack.space_svc.require_reader(s.id, anna.user_id)).role == "owner"
    assert (await stack.space_svc.require_reader(s.id, fern.user_id)).role == (
        SpaceRole.SUBSCRIBER
    )
    for sid in (s.id, "sp-nope"):
        with pytest.raises(SpacePermissionError, match="Not a space member"):
            await stack.space_svc.require_reader(sid, guest.user_id)
        with pytest.raises(SpacePermissionError):
            await stack.space_svc.list_feed(sid, viewer_user_id=guest.user_id)


@pytest.mark.parametrize(
    ("tier", "remote", "landing"),
    [
        (SpaceType.PRIVATE, False, False),
        (SpaceType.PRIVATE, True, False),
        # Household scope: every local user may find (and ask to join) a
        # household space WE host — not another household's we mirror.
        (SpaceType.HOUSEHOLD, False, True),
        (SpaceType.HOUSEHOLD, True, False),
        (SpaceType.PUBLIC, False, True),
        (SpaceType.GLOBAL, False, True),
    ],
)
async def test_read_space_gives_an_outsider_only_a_discoverable_space(
    stack, tier, remote, landing
):
    await stack.provision_user("anna")
    guest = await stack.provision_user("guest")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    # A household space we host is always open (migration 0101's guard).
    await stack.space_repo.save(
        dataclasses.replace(
            s,
            space_type=tier,
            join_mode=JoinMode.OPEN if tier is SpaceType.HOUSEHOLD else s.join_mode,
        )
    )
    if remote:
        await _hosted_elsewhere(stack, s.id)
    if landing:
        space, seat = await stack.space_svc.read_space(s.id, guest.user_id)
        assert (space.id, seat) == (s.id, None)
    else:
        with pytest.raises(SpacePermissionError, match="Not a space member"):
            await stack.space_svc.read_space(s.id, guest.user_id)


async def _hosted_elsewhere(stack, space_id: str) -> None:
    """Make ``space_id`` a stub another household hosts."""
    await stack.db.enqueue(
        "UPDATE spaces SET owner_instance_id='another-household' WHERE id=?",
        (space_id,),
    )


async def test_read_space_returns_a_members_seat(stack):
    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    space, seat = await stack.space_svc.read_space(s.id, anna.user_id)
    assert space.id == s.id
    assert seat is not None and seat.role == "owner"


async def test_read_space_refuses_an_outsider_a_dissolved_public_space(stack):
    await stack.provision_user("anna")
    guest = await stack.provision_user("guest")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    await stack.space_repo.save(dataclasses.replace(s, space_type=SpaceType.PUBLIC))
    await stack.space_repo.mark_dissolved(s.id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.read_space(s.id, guest.user_id)


async def test_request_join_seats_at_once_in_an_open_space_we_host(stack):
    """``open`` needs nobody's approval: the Join button seats the caller
    (no pending request), and they can read the feed straight away."""
    await stack.provision_user("anna")
    guest = await stack.provision_user("guest")
    s = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        join_mode=JoinMode.OPEN,
        space_type=SpaceType.PUBLIC,
    )
    seen: list = []
    stack.bus.subscribe(SpaceMemberJoined, seen.append)
    assert await stack.space_svc.request_join(s.id, user_id=guest.user_id) is None
    seat = await stack.space_repo.get_member(s.id, guest.user_id)
    assert seat is not None and seat.role == SpaceRole.MEMBER
    assert [(e.space_id, e.user_id) for e in seen] == [(s.id, guest.user_id)]
    assert await stack.space_svc.list_feed(s.id, viewer_user_id=guest.user_id) == []
    with pytest.raises(AlreadyMemberError):
        await stack.space_svc.request_join(s.id, user_id=guest.user_id)


async def test_request_join_files_a_request_for_an_open_space_hosted_elsewhere(stack):
    """We can't seat anyone in another household's space — the host does."""
    await stack.provision_user("anna")
    guest = await stack.provision_user("guest")
    s = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        join_mode=JoinMode.OPEN,
        space_type=SpaceType.PUBLIC,
    )
    await _hosted_elsewhere(stack, s.id)
    assert await stack.space_svc.request_join(s.id, user_id=guest.user_id)
    assert await stack.space_repo.get_member(s.id, guest.user_id) is None


async def test_open_join_keeps_the_age_gate(stack):
    """An age-gated space is hidden from a protected minor below its gate
    (§CP.F1), so their Join is the outsider's 403 — nothing seated."""
    anna = await stack.provision_user("anna", is_admin=True)
    kid = await stack.provision_user("kid")
    cp = await _attach_cp(stack)
    s = await stack.space_svc.create_space(
        owner_username="anna",
        name="S",
        join_mode=JoinMode.OPEN,
        space_type=SpaceType.PUBLIC,
    )
    await cp.enable_protection(
        minor_username="kid", declared_age=10, actor_user_id=anna.user_id
    )
    await cp.update_space_age_gate(s.id, min_age=13, actor_user_id=anna.user_id)
    with pytest.raises(SpacePermissionError, match="Not a space member"):
        await stack.space_svc.request_join(s.id, user_id=kid.user_id)
    assert await stack.space_repo.get_member(s.id, kid.user_id) is None


async def test_list_pending_local_invites_carries_space_landing_fields(stack):
    """The invitee's pending invite names the space (not just its id),
    the inviter and the member count — the landing fields a non-member
    may see."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Board games", emoji="🎲"
    )
    invitation_id = await stack.space_svc.invite_local_user(
        space.id, actor_username="anna", user_id=b.user_id
    )
    (inv,) = await stack.space_svc.list_pending_local_invites(b.user_id)
    assert inv["invitation_id"] == invitation_id
    assert inv["space_name"] == "Board games"
    assert inv["space_emoji"] == "🎲"
    assert inv["space_icon_url"] is None
    assert inv["member_count"] == 1
    assert inv["invited_by_display_name"] is not None
    # Another user has nothing pending.
    assert await stack.space_svc.list_pending_local_invites("uid-nobody") == []


async def test_list_pending_local_invites_space_gone(stack):
    """``space_invitations`` has no FK to ``spaces``: an invite whose
    space row is gone still lists (so it can be declined), with the
    space fields ``None`` — the banner falls back to "a space"."""
    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space = await stack.space_svc.create_space(owner_username="anna", name="Gone")
    await stack.space_svc.invite_local_user(
        space.id, actor_username="anna", user_id=b.user_id
    )
    await stack.db.enqueue("PRAGMA foreign_keys=OFF")
    await stack.db.enqueue("DELETE FROM spaces WHERE id=?", (space.id,))
    await stack.db.enqueue("PRAGMA foreign_keys=ON")
    (inv,) = await stack.space_svc.list_pending_local_invites(b.user_id)
    assert inv["space_id"] == space.id
    assert inv["space_name"] is None
    assert inv["member_count"] is None
    assert inv["space_icon_url"] is None


# ─── Games allowed here (v_77, owner decision D9) ─────────────────────────


async def _games_space(stack, space_type=None):
    await stack.provision_user("anna")
    mo = await stack.provision_user("mo")
    bob = await stack.provision_user("bob")
    kw = {} if space_type is None else {"space_type": space_type}
    space = await stack.space_svc.create_space(owner_username="anna", name="S", **kw)
    for user in (mo, bob):
        await stack.space_svc.add_member(
            space.id, actor_username="anna", user_id=user.user_id
        )
    await stack.space_svc.set_role(
        space.id, actor_username="anna", user_id=mo.user_id, role="moderator"
    )
    return space


async def test_owner_and_moderator_choose_the_games_list(stack):
    space = await _games_space(stack)
    assert space.features.allowed_apps == ()
    got = await stack.space_svc.set_allowed_apps(
        space.id, actor_username="mo", app_ids=["quiz", "chess", "quiz"]
    )
    assert got.features.allowed_apps == ("chess", "quiz")
    stored = await stack.space_repo.get(space.id)
    assert stored.features.allowed_apps == ("chess", "quiz")
    # The rest of the features stay as they were.
    assert replace(stored.features, allowed_apps=()) == space.features
    await stack.space_svc.set_allowed_apps(space.id, actor_username="anna", app_ids=[])
    assert (await stack.space_repo.get(space.id)).features.allowed_apps == ()


async def test_a_member_cant_choose_the_games(stack):
    space = await _games_space(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_allowed_apps(
            space.id, actor_username="bob", app_ids=["quiz"]
        )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_allowed_apps(
            space.id, actor_username="bob", app_ids=[]
        )


async def test_a_moderator_changes_only_the_games_list(stack):
    """D9 makes the list a moderator's — nothing else of the config."""
    space = await _games_space(stack)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.update_config(
            space.id,
            actor_username="mo",
            features=replace(space.features, allowed_apps=("quiz",), bazaar=True),
        )
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.update_config(
            space.id,
            actor_username="mo",
            name="Renamed",
            features=replace(space.features, allowed_apps=("quiz",)),
        )
    await stack.space_svc.update_config(
        space.id,
        actor_username="mo",
        features=replace(space.features, allowed_apps=("quiz",)),
    )
    assert (await stack.space_repo.get(space.id)).features.allowed_apps == ("quiz",)


async def test_a_bad_games_list_or_a_global_space_is_refused(stack):
    space = await _games_space(stack)
    with pytest.raises(ValueError):
        await stack.space_svc.set_allowed_apps(
            space.id, actor_username="anna", app_ids=["bad id"]
        )
    with pytest.raises(ValueError):
        await stack.space_svc.set_allowed_apps(
            space.id, actor_username="anna", app_ids=[f"a{i}" for i in range(21)]
        )
    await stack.space_repo.save(replace(space, space_type=SpaceType.GLOBAL))
    with pytest.raises(SpaceAppNotAllowedError):
        await stack.space_svc.set_allowed_apps(
            space.id, actor_username="anna", app_ids=["quiz"]
        )


def test_an_older_households_snapshot_leaves_the_games_list_alone():
    """``keep_local_space_state``: a config snapshot without
    ``allowed_apps`` (an older sender) keeps the stored list; one with the
    key takes it."""
    existing = Space(
        id="sp",
        name="S",
        owner_instance_id="host",
        owner_username="anna",
        identity_public_key="aa" * 32,
        config_sequence=1,
        features=SpaceFeatures(allowed_apps=("quiz",)),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )
    older = replace(existing, features=SpaceFeatures(bazaar=False))
    kept = keep_local_space_state(
        older, existing=existing, meta={"features": {"bazaar": False}}, we_host=False
    )
    assert kept.features.allowed_apps == ("quiz",)
    assert kept.features.bazaar is False
    newer = keep_local_space_state(
        older,
        existing=existing,
        meta={"features": {"bazaar": False, "allowed_apps": []}},
        we_host=False,
    )
    assert newer.features.allowed_apps == ()


async def test_a_space_reaction_event_carries_the_stamp_that_was_stored(stack):
    """v_93: the stamp other households order the reaction by is the one
    written with it here — and a free-text "emoji" is refused."""
    from socialhome.domain.events import PostReactionChanged
    from socialhome.domain.space_item import stamp_to_db

    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    seen: list[PostReactionChanged] = []

    async def _on(event: PostReactionChanged) -> None:
        seen.append(event)

    stack.bus.subscribe(PostReactionChanged, _on)
    for change in (stack.space_svc.add_reaction, stack.space_svc.remove_reaction):
        await change(p.id, space_id=s.id, user_id=anna.user_id, emoji="👍")
        stamps = await stack.space_post_repo.list_reaction_stamps([p.id])
        assert (
            stamp_to_db(seen[-1].occurred_at)
            == (stamps[p.id][f"{anna.user_id}\x00👍"][0])
        )
    assert seen[0].occurred_at < seen[1].occurred_at
    with pytest.raises(ValueError, match="emoji"):
        await stack.space_svc.add_reaction(
            p.id, space_id=s.id, user_id=anna.user_id, emoji="nice"
        )


@pytest.mark.parametrize("emoji", ["x" * 33, "", "   "])
async def test_removing_a_reaction_no_household_would_take_is_refused(stack, emoji):
    """v_93: a removal is held to the length rule every receiver applies —
    nothing is stamped and nothing is sent for one they would all refuse.
    An old free-text reaction (≤ 32 characters) can still be removed."""
    from socialhome.domain.events import PostReactionChanged

    anna = await stack.provision_user("anna")
    s = await stack.space_svc.create_space(owner_username="anna", name="S")
    p = await stack.space_svc.create_post(
        s.id, author_user_id=anna.user_id, type=PostType.TEXT, content="x"
    )
    seen: list[PostReactionChanged] = []

    async def _on(event: PostReactionChanged) -> None:
        seen.append(event)

    stack.bus.subscribe(PostReactionChanged, _on)
    with pytest.raises(ValueError, match="32"):
        await stack.space_svc.remove_reaction(
            p.id, space_id=s.id, user_id=anna.user_id, emoji=emoji
        )
    assert seen == []
    assert await stack.space_post_repo.list_reaction_stamps([p.id]) == {}
    await stack.space_svc.remove_reaction(
        p.id, space_id=s.id, user_id=anna.user_id, emoji="nice"
    )
    assert len(seen) == 1


# ── The receiver rule for a space's config ───────────────────────────────


def _cfg(**over) -> Space:
    return replace(
        Space(
            id="sp-cfg",
            name="Club",
            owner_instance_id="h" * 32,
            owner_username="anna",
            identity_public_key="ab" * 32,
            config_sequence=1,
            features=SpaceFeatures(),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        ),
        **over,
    )


def test_config_within_limit_takes_a_config_that_fits():
    space = _cfg(description="d" * 1000)
    assert _within(space, held=None, source="t") is space


def test_config_within_limit_with_nothing_held_drops_the_text(caplog):
    caplog.set_level(logging.WARNING)
    space = _cfg(description="d" * _CFG_MAX, about_markdown="a")
    kept = _within(space, held=None, source="SPACE_CREATED from x")
    assert (kept.description, kept.about_markdown, kept.name) == (None, None, "Club")
    assert "its settings apply" in caplog.text


def test_config_within_limit_keeps_the_held_text_and_takes_the_settings():
    held = _cfg(description="h", about_markdown="about")
    space = replace(
        held,
        name="Renamed",
        description="d" * _CFG_MAX,
        join_mode=JoinMode.OPEN,
    )
    kept = _within(space, held=held, source="t")
    assert (kept.name, kept.description, kept.about_markdown, kept.join_mode) == (
        "Renamed",
        "h",
        "about",
        JoinMode.OPEN,
    )


def test_a_config_without_its_texts_always_fits():
    """Everything but the description and the about text is bounded where
    it is read, far below the limit — so keeping the held texts always
    brings a config within it (no "settings alone too large" case)."""
    meta = {
        "name": "\x01" * 10_000,
        "emoji": "🏡" * 10_000,
        "owner_username": "o" * 10_000,
        "identity_public_key": "k" * 10_000,
        "tz": "x" * 10_000,
        "cover_hash": "c" * 10_000,
        "icon_hash": "i" * 10_000,
        "category": "c" * 10_000,
        "features": {
            "allowed_post_types": [f"t{n}" * 30 for n in range(10_000)],
            "allowed_apps": [f"a{n}" for n in range(10_000)],
        },
        "retention_exempt_types": ["x" * 100] * 10_000,
    }
    space = stub_space_from_metadata("s" * 32, host_instance_id="h" * 32, meta=meta)
    assert config_item_bytes(space) < 16 * 1024


def test_a_config_stamp_never_grows_a_stored_config():
    """A delegated admin's signed ``config_hlc`` of 300,000 digits (or a
    sequence past 64 bits) is bounded where the config is parsed — the
    stored config never carries it, and a later joiner's snapshot of it
    always fits."""
    meta = {
        "name": "S",
        "identity_public_key": "k" * 64,
        "config_sequence": 2,
        "config_hlc": "9" * 300_000,
        "roster_sequence": 10**30,
        "owner_username": "o" * 10_000,
        "tz": "Not/AZone" * 1000,
        "cover_hash": "c" * 10_000,
    }
    space = stub_space_from_metadata("sp", host_instance_id="own", meta=meta)
    assert space.config_hlc == "0-0"
    assert space.roster_sequence == 0
    assert len(space.owner_username) <= 128 and len(space.cover_hash or "") <= 128
    assert space.tz == "UTC"
    nbjson.dumps(space_metadata_fields(space))  # a 64-bit-safe int
    for big in (1e23, 2**64, -1, True, "7"):
        bounded = stub_space_from_metadata(
            "sp", host_instance_id="own", meta={**meta, "config_sequence": big}
        )
        assert 0 <= bounded.config_sequence < 2**63
        nbjson.dumps(space_metadata_fields(bounded))


def test_a_config_measures_the_same_whatever_its_counters():
    """The local save, the receivers and the host measure one number for
    the same config: the counters are measured at their widest."""
    small = _cfg(description="d")
    grown = replace(small, config_sequence=2**62, roster_sequence=2**62)
    grown = replace(grown, config_hlc=f"{2**62}-{2**62}")
    assert config_item_bytes(small) == config_item_bytes(grown)


def test_no_larger_holds_only_for_a_config_stored_over_the_limit():
    """Within the limit the rule is strict; the "no larger" exception is
    only for a config that was stored over the limit before it existed."""
    held = _cfg(description="d" * (_CFG_MAX - 2000))
    over = replace(held, description="d" * (_CFG_MAX + 10))
    assert _within(over, held=held, source="t").description == held.description
    legacy = _cfg(description="o" * (_CFG_MAX + 5000))
    same = replace(legacy, name="Clux", config_sequence=99)
    assert _within(same, held=legacy, source="t") is same


async def test_a_share_under_the_rotation_lock_never_mints_a_lost_seed(stack):
    """``mint=False`` (the rotation's and the echo re-share's callers hold
    the per-space rotation lock): a seed that went missing is NOT re-minted
    — re-minting a rotated key runs a rotation, which would wait on that
    same lock forever."""
    space, fed = await _relay_admin_space(stack)
    await stack.space_repo.clear_space_seed(space.id)
    await stack.space_svc.share_admin_signing_seed(
        space, instance_id="relay-peer", mint=False
    )
    assert _seed_shares(fed) == []
    assert await stack.space_repo.get_space_seed(space.id) is None


async def test_deleting_a_file_post_removes_its_attachment(stack, tmp_dir):
    """A post's attached file (``file_meta.url``) is one of its files (the
    registry's ``posts`` fields): deleting the post unlinks it when no
    other row names it."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    (media_dir / "doc.pdf").write_bytes(b"%PDF")
    p = await svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.FILE,
        file_meta=FileMeta(
            url="api/media/doc.pdf",
            mime_type="application/pdf",
            original_name="doc.pdf",
            size_bytes=4,
        ),
    )
    assert (media_dir / "doc.pdf").exists()
    await svc.delete_post(p.id, actor_user_id=a.user_id)
    assert not (media_dir / "doc.pdf").exists()


async def test_deleting_a_post_never_unlinks_a_reserved_attachment(stack, tmp_dir):
    """A legacy synced post whose attachment names a DM's (``dm-``) file
    — never validated — must not take that file with it on delete."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    dm = "dm-0123456789abcdef0123456789abcdef01234567.pdf"
    (media_dir / dm).write_bytes(b"%PDF")
    p = await svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="x"
    )
    meta = nbjson.dumps(
        {
            "url": f"api/media/{dm}",
            "mime_type": "application/pdf",
            "original_name": "d.pdf",
            "size_bytes": 4,
        }
    ).decode()
    await stack.db.enqueue(
        "UPDATE space_posts SET type='file', file_meta_json=? WHERE id=?",
        (meta, p.id),
    )
    await svc.delete_post(p.id, actor_user_id=a.user_id)
    assert (media_dir / dm).exists()


async def test_deleting_a_post_removes_its_gfs_reader_copies(stack, tmp_dir):
    """A post a GFS reader household holds names its pictures by their
    ``sg-`` reader copies: deleting it frees the copies this space's
    ``space_media_refs`` map — never one mapped to another space."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    other = await svc.create_space(owner_username="anna", name="O")
    own = "sg-" + "a1" * 20 + ".webp"
    foreign = "sg-" + "b2" * 20 + ".webp"
    for name in (own, foreign):
        (media_dir / name).write_bytes(b"x")
    p = await svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="x"
    )
    await stack.db.enqueue(
        "UPDATE space_posts SET type='image', image_urls_json=? WHERE id=?",
        (nbjson.dumps([f"api/media/{own}", f"api/media/{foreign}"]).decode(), p.id),
    )
    await stack.db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id, suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?, 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
        (own, space.id, "c" * 64, p.id),
    )
    await stack.db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id, suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?, 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
        (foreign, other.id, "d" * 64, "p9"),
    )
    await svc.delete_post(p.id, actor_user_id=a.user_id)
    assert not (media_dir / own).exists()
    assert (media_dir / foreign).exists()


async def test_a_freed_gfs_reader_copy_takes_its_descriptor_row_with_it(stack, tmp_dir):
    """The ``space_media_refs`` row of an ``sg-`` copy a post delete freed
    goes too (nothing names the file any more); a copy another item still
    shows keeps both its file and its row."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    freed = "sg-" + "c3" * 20 + ".webp"
    shared = "sg-" + "d4" * 20 + ".webp"
    for name in (freed, shared):
        (media_dir / name).write_bytes(b"x")
    p1 = await svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="x"
    )
    p2 = await svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="y"
    )
    await stack.db.enqueue(
        "UPDATE space_posts SET type='image', image_urls_json=? WHERE id=?",
        (nbjson.dumps([f"api/media/{freed}", f"api/media/{shared}"]).decode(), p1.id),
    )
    await stack.db.enqueue(
        "UPDATE space_posts SET type='image', image_urls_json=? WHERE id=?",
        (nbjson.dumps([f"api/media/{shared}"]).decode(), p2.id),
    )
    for name, blob in ((freed, "e" * 64), (shared, "f" * 64)):
        await stack.db.enqueue(
            "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
            " suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?,"
            " 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
            (name, space.id, blob, p1.id),
        )
    await svc.delete_post(p1.id, actor_user_id=a.user_id)
    rows = await stack.db.fetchall("SELECT local_name FROM space_media_refs")
    assert {r["local_name"] for r in rows} == {shared}
    assert not (media_dir / freed).exists() and (media_dir / shared).exists()


async def test_a_blocked_delegation_is_told_to_the_owner_once_a_day(stack):
    """SF3: when D1 refuses the seed, the owner is told (a notice event) —
    once per space per day, however many admins' echoes retry it."""
    space, fed = await _relay_admin_space(stack)
    gfs = MagicMock()
    gfs.authority_key_revocable = AsyncMock(return_value=False)
    stack.space_svc._gfs = gfs
    told: list = []
    stack.bus.subscribe(SpaceDelegationBlocked, told.append)
    for _ in range(3):
        assert not await stack.space_svc.share_admin_signing_seed(
            space, instance_id="relay-peer"
        )
    assert [e.space_id for e in told] == [space.id]
    assert _seed_shares(fed) == []


async def test_a_share_built_earlier_is_not_due_after_a_rotation_or_demotion(stack):
    """The re-check a caller runs right before sending a share it built
    under the rotation lock (SF4)."""
    space, _fed = await _relay_admin_space(stack)
    prepared = await stack.space_svc.prepare_admin_seed_share(
        space, instance_id="relay-peer"
    )
    assert prepared is not None
    assert await stack.space_svc.admin_seed_share_still_due(
        prepared, instance_id="relay-peer"
    )
    await stack.space_svc._remote_members.set_role(
        space.id, "relay-peer", "ru1", "member"
    )
    assert not await stack.space_svc.admin_seed_share_still_due(
        prepared, instance_id="relay-peer"
    )
    await stack.space_svc._remote_members.set_role(
        space.id, "relay-peer", "ru1", "admin"
    )
    other = generate_identity_keypair()
    await stack.space_svc._spaces.rotate_authority_key(
        space.id,
        public_key_hex=other.public_key.hex(),
        seed=other.private_key,
        key_epoch=space.authority_key_epoch + 1,
    )
    assert not await stack.space_svc.admin_seed_share_still_due(
        prepared, instance_id="relay-peer"
    )


# ── P9 step up (owner 2026-11-26): a follower may become a member ──────


async def _follower(stack, join_mode: JoinMode):
    await stack.provision_user("anna")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="anna",
        name="P",
        space_type=SpaceType.PUBLIC,
        join_mode=join_mode,
        features=SpaceFeatures(allow_subscribers=True),
    )
    await stack.space_svc.follow_space(fan.user_id, space.id)
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == (
        SpaceRole.SUBSCRIBER
    )
    return fan, space


async def test_a_follower_joins_an_open_space_we_host_as_a_member(stack):
    """Following then Join: the follower seat becomes a member seat at
    once, like anyone's Join of an open space (it raised AlreadyMember)."""
    fan, space = await _follower(stack, JoinMode.OPEN)
    assert await stack.space_svc.request_join(space.id, user_id=fan.user_id) is None
    seat = await stack.space_repo.get_member(space.id, fan.user_id)
    assert seat is not None and seat.role == SpaceRole.MEMBER


async def test_a_followers_request_to_join_is_approved_as_a_member(stack):
    """Request mode: the follower's ask is filed for the admins; approving
    it makes the follower seat a member seat."""
    fan, space = await _follower(stack, JoinMode.REQUEST)
    request_id = await stack.space_svc.request_join(space.id, user_id=fan.user_id)
    assert request_id
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == (
        SpaceRole.SUBSCRIBER
    )
    await stack.space_svc.approve_join_request(request_id, actor_username="anna")
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == (
        SpaceRole.MEMBER
    )


async def test_a_followers_join_of_a_space_hosted_elsewhere_goes_to_its_host(
    stack, monkeypatch
):
    """A follower of another household's space asks that host (paired, or
    through the GFS that lists it) — never a request filed here, where
    nobody may answer it."""
    fan, space = await _follower(stack, JoinMode.REQUEST)
    await _hosted_elsewhere(stack, space.id)
    asked: list = []

    async def _remote(self, space_id, **kw):
        asked.append((space_id, kw))
        return "rq-remote"

    monkeypatch.setattr(type(stack.space_svc), "request_join_remote", _remote)
    assert (
        await stack.space_svc.request_join(space.id, user_id=fan.user_id, message="hi")
        == "rq-remote"
    )
    assert asked == [
        (
            space.id,
            {
                "applicant_user_id": fan.user_id,
                "host_instance_id": "another-household",
                "message": "hi",
                "share_location": False,
            },
        )
    ]


async def test_a_member_still_cannot_ask_to_join_again(stack):
    """Only a follower steps up; a member's Join stays AlreadyMember."""
    fan, space = await _follower(stack, JoinMode.OPEN)
    await stack.space_svc.request_join(space.id, user_id=fan.user_id)
    with pytest.raises(AlreadyMemberError):
        await stack.space_svc.request_join(space.id, user_id=fan.user_id)


@pytest.mark.parametrize("join_mode", [JoinMode.OPEN, JoinMode.REQUEST])
async def test_a_follower_of_a_private_space_cannot_ask_its_way_in(stack, join_mode):
    """Step-up review I-1: a private space's follower was seated by name
    with the read-only role; its join mode is no way in for it."""
    await stack.provision_user("anna")
    fan = await stack.provision_user("fan")
    space = await stack.space_svc.create_space(
        owner_username="anna", name="Priv", join_mode=join_mode
    )
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id,
            user_id=fan.user_id,
            role=SpaceRole.SUBSCRIBER,
            joined_at="2026-01-01T00:00:00+00:00",
        )
    )
    with pytest.raises(AlreadyMemberError):
        await stack.space_svc.request_join(space.id, user_id=fan.user_id)
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == (
        SpaceRole.SUBSCRIBER
    )


async def test_approving_a_stale_request_never_overwrites_a_newer_seat(stack):
    """Step-up review I-2: a follower with a request out is seated another
    way meanwhile (here: an admin seat written directly — no role change
    moves a follower seat since final-review M2); the later approval
    changes nothing (no member written over an admin, by any admin)."""
    fan, space = await _follower(stack, JoinMode.REQUEST)
    request_id = await stack.space_svc.request_join(space.id, user_id=fan.user_id)
    held = await stack.space_repo.get_member(space.id, fan.user_id)
    await stack.space_repo.save_member(dataclasses.replace(held, role="admin"))
    await stack.space_svc.approve_join_request(request_id, actor_username="anna")
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == "admin"


async def test_a_step_up_keeps_the_seats_own_name(stack):
    """Step-up review M-1: the follower seat's per-space name survives."""
    fan, space = await _follower(stack, JoinMode.OPEN)
    await stack.space_repo.set_member_profile(
        space.id, fan.user_id, space_display_name="Fanny"
    )
    await stack.space_svc.request_join(space.id, user_id=fan.user_id)
    seat = await stack.space_repo.get_member(space.id, fan.user_id)
    assert seat.role == SpaceRole.MEMBER and seat.space_display_name == "Fanny"


async def test_a_followers_ask_elsewhere_checks_what_we_know_and_asks_once(
    stack, monkeypatch
):
    """Step-up review I-3: before asking another household's host, an
    invite-only space is refused here, and a request already out answers
    the ask again (no second request)."""
    fan, space = await _follower(stack, JoinMode.REQUEST)
    await _hosted_elsewhere(stack, space.id)
    asked: list = []

    async def _remote(self, space_id, **kw):
        asked.append(kw)
        return await self._spaces.save_join_request(
            space_id,
            kw["applicant_user_id"],
            remote_applicant_instance_id=kw["host_instance_id"],
        )

    monkeypatch.setattr(type(stack.space_svc), "request_join_remote", _remote)
    first = await stack.space_svc.request_join(
        space.id, user_id=fan.user_id, share_location=True
    )
    again = await stack.space_svc.request_join(space.id, user_id=fan.user_id)
    assert first == again and len(asked) == 1
    assert asked[0]["share_location"] is True
    await stack.db.enqueue(
        "UPDATE spaces SET join_mode='invite_only' WHERE id=?", (space.id,)
    )
    with pytest.raises(InviteOnlyError):
        await stack.space_svc.request_join(space.id, user_id=fan.user_id)


async def test_no_role_change_promotes_a_follower(stack):
    """Final review M2: a follower seat moves only through that person's
    own approved join / redeem — the owner cannot promote it."""
    fan, space = await _follower(stack, JoinMode.REQUEST)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.set_role(
            space.id, actor_username="anna", user_id=fan.user_id, role="member"
        )
    assert (await stack.space_repo.get_member(space.id, fan.user_id)).role == (
        SpaceRole.SUBSCRIBER
    )


class _FileCopyGuard:
    """Fable M7 — lets every file be named and gives ``shared.pdf`` a copy
    of its own for the space; records each refusal label it is asked for."""

    def __init__(self) -> None:
        self.fields: list[str] = []

    async def require_openable(self, refs, *, user_id, field="media_url"):
        self.fields.append(field)

    async def space_copies(self, refs, *, space_id):
        def rename(value):
            if value and "shared.pdf" in value:
                return value.replace("shared.pdf", "own-shared.pdf")
            return value

        return rename


async def test_m7_a_file_posts_file_gets_a_copy_of_its_own(stack):
    """Review H3e / Fable M7 — a FILE post's file named elsewhere too gets
    a copy local to the space: the stored ``file_meta.url`` names the copy,
    and each reference is checked under its own field label."""
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
    )
    guard = _FileCopyGuard()
    svc.attach_media_guard(guard)  # type: ignore[arg-type]
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    p = await svc.create_post(
        space.id,
        author_user_id=a.user_id,
        type=PostType.FILE,
        content="the plan",
        file_meta=FileMeta(
            url="api/media/shared.pdf",
            mime_type="application/pdf",
            original_name="plan.pdf",
            size_bytes=10,
        ),
    )
    assert p.file_meta is not None
    assert p.file_meta.url == "api/media/own-shared.pdf"
    assert set(guard.fields) >= {"file_meta"}


async def test_a_comment_delete_frees_its_picture_and_descriptor_row(stack, tmp_dir):
    """A comment delete frees what the comment showed — its GFS reader
    copy and that copy's ``space_media_refs`` row — right away, like a
    post delete, not at the next orphan sweep."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceService(
        stack.space_repo,
        stack.space_post_repo,
        SqliteUserRepo(stack.db),
        EventBus(),
        own_instance_id=stack.iid,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    a = await stack.provision_user("anna")
    space = await svc.create_space(owner_username="anna", name="S")
    p = await svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="x"
    )
    copy = "sg-" + "e5" * 20 + ".webp"
    (media_dir / copy).write_bytes(b"x")
    assert await stack.space_post_repo.add_comment(
        Comment(
            id="c-pic",
            post_id=p.id,
            author=a.user_id,
            type=CommentType.IMAGE,
            created_at=datetime.now(UTC),
            media_url=f"api/media/{copy}",
        ),
        space_id=space.id,
    )
    await stack.db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
        " suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?,"
        " 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
        (copy, space.id, "a" * 64, "c-pic"),
    )
    await svc.delete_comment("c-pic", actor_user_id=a.user_id)
    assert await stack.db.fetchall("SELECT local_name FROM space_media_refs") == []
    assert not (media_dir / copy).exists()
