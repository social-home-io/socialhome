"""Permission-matrix smoke test for SpaceService.

Asserts that every gated mutating service method refuses a non-member
actor (and the owner-only paths refuse non-owner members). Per-method
behavioural tests live in ``test_space_service.py``; this file only
checks "does *some* guard fire?", so a future contributor who ships a
new mutation without a guard fails loudly here.

Two checks run:

1. **Static enumeration.** :data:`GATED_METHODS` lists the public async
   methods that must reject non-members; :data:`UNGATED_METHODS` lists
   the ones that intentionally bypass the gate (reads, self-service,
   federation inbound). The two sets must together equal the public
   async surface of :class:`SpaceService` — if the surface drifts, the
   test fails and forces an explicit decision.

2. **Behavioural smoke.** A representative subset of the gated paths
   is invoked as a non-member actor; each call must raise either
   :class:`SpacePermissionError` or :class:`PermissionError`. We do not
   re-test every method here — the static check above is what guards
   against drift.
"""

from __future__ import annotations

import inspect

import pytest

from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.db.database import AsyncDatabase
from socialhome.domain.post import PostType
from socialhome.domain.space import (
    SpaceFeatures,
    SpaceMember,
    SpacePermissionError,
    SpaceRole,
    SpaceType,
)
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.space_service import SpaceService
from socialhome.services.user_service import UserService

# ─── Method classification ────────────────────────────────────────────────

#: Public async methods that MUST refuse non-members (or non-owners).
#: Add new mutating methods here when they ship.
GATED_METHODS: frozenset[str] = frozenset(
    {
        "set_cover",
        "clear_cover",
        "set_icon",
        "clear_icon",
        "dissolve_space",
        "archive_space",
        "unarchive_space",
        "update_config",
        # The games list (v_77) — owner / admin / moderator.
        "set_allowed_apps",
        "set_local_area",
        "set_place_pin",
        "add_member",
        "invite_local_user",
        "remove_member",
        "set_role",
        "set_remote_member_role",
        "update_member_profile",
        "set_member_picture",
        "clear_member_picture",
        "transfer_ownership",
        # Household admins only (and only once the owner has left).
        "reassign_orphaned_ownership",
        "ownership_candidates",
        "ban",
        "unban",
        # P7b — household bans: owner / admin, like a person's ban.
        "ban_household",
        "unban_household",
        "create_invite_token",
        "create_invite_link",
        "list_invite_links",
        "revoke_invite_link",
        "invite_remote_user",
        "remove_remote_member",
        "approve_join_request",
        "deny_join_request",
        "decline_gfs_join_requests",
        "list_pending_join_requests",
        "create_post",
        "edit_post",
        "delete_post",
        "add_reaction",
        "remove_reaction",
        "add_comment",
        "edit_comment",
        "delete_comment",
        "upsert_link",
        "delete_link",
        "space_version_compat",  # admin/owner read — _require_admin_or_owner
        # The read gate: a seat (any role, followers included) or 403.
        "require_reader",
        "mark_feed_read",
        "list_feed",
        "read_post",
        "list_comments",
        # A non-member reads only a public/global space's landing fields.
        "read_space",
        # A seat to flip it; a member's seat to turn it on.
        "set_my_location_sharing",
    }
)

#: Public async methods that intentionally skip the member/admin gate.
#: Each entry needs a justification — listed inline.
UNGATED_METHODS: frozenset[str] = frozenset(
    {
        # The §4.3 access gate itself — a decision sibling services (the
        # Bazaar's listing edits) ask; it guards, it mutates nothing.
        "require_content_access",
        # The local-community seat gate — called by the seat paths after
        # their own authority checks; it refuses or passes, it mutates
        # nothing.
        "require_local_seat",
        # Browse › Your household: the caller's own view of the spaces this
        # household hosts — filtered for THEM (tier, seat, ban, age gate)
        # inside; there is no space to gate on. Read-only.
        "household_directory",
        # Called by the service itself on create / tier change and by the
        # UserProvisioned subscriber — never from a route; it only seats
        # this household's own active users in its own household spaces.
        "seat_household_members",
        # Read-only: whether a config edit here would be forwarded to the
        # host (the PATCH route's ``forwarded`` hint). Mutates nothing.
        "config_edits_forward",
        # Read-only: whether this household stands in for the host (the
        # space detail's ``stands_in_for_host``). Mutates nothing.
        "stands_in_for_host",
        # Read-only: the owner's user_id (the members route's ``is_owner``
        # flag). Mutates nothing.
        "owner_user_id",
        # Read-only: the ban list route's hints (whether a ban is the
        # owner's, a banned person's household); the route gates on
        # ``_require_admin_or_owner`` first. Mutate nothing.
        "ban_made_by_owner",
        "banned_household_of",
        # Pure reads.
        # Deliberately ungated and reachable with NO session: the invite
        # token IS the credential, so whoever holds it can already redeem
        # the link and learns nothing further from the code it belongs
        # to. Answers ``None`` — a flat 404 at the route — for anything
        # that is not a live link of ours, so it is not an existence
        # oracle either. See ``routes.spaces.InviteLinkCodeView``.
        "invite_code_for_token",
        "get_space",  # plain row read; callers (routes / sibling services) gate
        "mention_tokens",  # read-only; members route applies the gate
        "list_links",
        "get_space_post",  # plain row read scoped to the path space
        # Called only by the moderation queue (SpaceModerationService.approve)
        # after ITS content-authority check; the posts level is re-checked
        # for the approver inside.
        "publish_approved_post",
        "list_subscriptions",
        "list_pending_join_request_space_ids",  # caller's own pending requests
        "list_joining_space_ids",  # caller's own approved-and-joining GFS requests
        "list_busy_join_request_space_ids",  # caller's own GFS requests answered "busy"
        "expire_due_join_requests",  # system sweep, no actor
        # The owed-rotation sweep (system, no actor) and its reads.
        "list_spaces_owing_rotation",
        "pay_owed_rotation",
        "rotation_owed",
        # Federation inbound (owner side): an authority-verified admin rekey.
        "relay_admin_rekey_to_followers",
        # Self-service joins / leaves — gate is on the *invite* / *request*,
        # not the join action itself.
        "create_space",  # creator becomes owner
        "accept_invite_token",  # token validates the actor
        "redeem_invite_token",  # token validates the actor; cross-instance route
        "accept_remote_invite",  # cross-instance — own user
        "decline_remote_invite",  # cross-instance — own user
        "accept_local_invite",  # same-household — own user (the invitee)
        "decline_local_invite",  # same-household — own user (the invitee)
        "list_pending_local_invites",  # own user — the invitee's inbox
        "request_join",  # any user may request; gate is on approval
        "request_join_remote",  # cross-instance request
        "follow_space",  # public-space follow-only
        # Owner 2026-11-28 — "Ask an admin": local only, tells this household's
        # admins; any member may ask (the gate is the admin's connect).
        "ask_admins_to_connect",
        # v_97 — whether a join needs a GFS connection first: read only, for
        # the caller's own household (the preflight and the join guard).
        "gfs_join_readiness",
        "unfollow_space",  # own subscription only
        # Federation inbound hooks — validated by the §24.11 inbound pipeline.
        "on_remote_join_request_approved",
        # v_96 host side of SPACE_JOIN_REQUEST for the subscriber role: no
        # actor — it re-checks the space (hosted here, public, followers
        # on), the ban and the seat itself, failing closed.
        "approve_remote_follow",
        # Waits for the approval redeems that hook starts; mutates nothing.
        "wait_join_approvals",
        # §D2b space-session teardown. No actor to gate: both are driven by
        # the *absence* of any shared space (a state the caller cannot
        # assert, only observe), and the inbound half re-derives that answer
        # from our own ``space_instances`` rows rather than trusting the
        # sender, so a peer cannot use it to tear down a live seat.
        "revoke_space_session_if_orphaned",
        "apply_space_session_cleanup",
        "end_space_session_if_unused",
        # The household leaving a space it no longer sits in: no actor —
        # it re-derives "none of our people is in it, or it ended" from our
        # own rows, so a caller can only release a space we already left.
        "release_unjoined_space",
        # Startup sweep (#1449): the same release for spaces left before it
        # existed, then the seats no shared space justifies. Run by
        # ``app.py`` at startup; no actor, no route.
        "sweep_unjoined_spaces",
        # A local person's own leave decided for them: the caller authorises
        # (``ChildProtectionService.kick_from_space`` checks the guardian of
        # THIS minor first); no space role to gate.
        "leave_for",
        # Federation inbound hook — the actor's role is validated inside
        # the method itself by looking up ``space_remote_members.role``;
        # there is no actor-username to thread through ``_require_admin``.
        "apply_remote_admin_kick",
        # Federation inbound hook — like apply_remote_admin_kick, the
        # actor's role is validated inside the method via
        # ``space_remote_members.role`` before running the real (already
        # gated) host method; no actor-username to thread through.
        "apply_remote_admin_action",
        # Federation inbound hook (v_52) — a forwarded invite-link mint /
        # list / revoke. The
        # actor's live admin seat is checked inside via
        # ``space_remote_members`` on the signed sender household.
        "handle_forwarded_invite_action",
        # Owner-approval execution hook (Phase 6a) — called by the approval
        # service AFTER the owner approves a held SPACE_REMOTE_ADMIN_ACTION.
        # Self-gates on the space still being hosted here; the actor-role and
        # owner-approval checks happened upstream. No actor-username to thread.
        "apply_approved_admin_action",
        # Personal sidebar state — keyed on the calling user_id, no
        # space-permission shape.
        "pin",
        "unpin",
        "set_alias",
        # At-rest key accessor — self-gates on ownership: returns the stored
        # seed, or only mints/persists one for a space THIS household owns
        # (``owner_instance_id == own_instance_id``); a non-owned space with a
        # NULL seed yields None. No actor-membership shape applies.
        "ensure_space_seed",
        # Federation inbound hook (v_23) — called by the §24.11-validated
        # private-invite accept handler after it seats the accepting peer, to
        # emit the authority-signed roster JOINED gossip. Self-gates on holding
        # the space signing seed (only the owner/seed-holder signs); no
        # actor-username to thread through ``_require_admin``.
        "broadcast_remote_member_joined",
        # v_32 roster self-heal — driven by the seat hook above, a peer's
        # protocol upgrade (bus) and the periodic sync tick. Self-gates on
        # hosting the space (``owner_instance_id == own_instance_id``) and on
        # holding its signing seed; it only re-sends authority-signed roster
        # state the members already may see. No actor to authorize.
        "send_roster_snapshot",
        # The signed seat list behind it, also used by the v_44 rotation
        # bundle (signed with the NEW key). Builds signatures over state
        # every member already may see; no actor, no route.
        "roster_snapshot_entries",
        # v_51 — a read of whether a private space uses an opaque
        # connection-server channel, for the space detail the route already
        # authorized (``_require_space`` + the caller's membership read).
        # Returns a boolean about a space the caller may already see.
        "uses_gfs_private_channel",
        # The owner-model tier hook: called by ``create_space`` /
        # ``update_config`` AFTER they authorized the actor. Self-gates on
        # owning the space; lists it only on the GFSs the caller already
        # validated, or withdraws it from the ones that list it.
        "on_tier_change",
        # Validates a GFS choice against this household's own active
        # connections — a read, no space state, no actor.
        "check_gfs_selection",
        # v_97 — refuses a global → public / household move while
        # households reach the space only through a GFS: a read, called by
        # the approval service after it authorized the proposer.
        "check_tier_change",
        # Redeem-coordinator hook (owner decision 2026-10-04): a grandfathered
        # pre-0079 invite link just seated a household over the relay, which
        # opts the private space into ``private_gfs``. Self-gates on hosting
        # the space and on it being private and still OFF; it then runs the
        # owner's own ``update_config`` as the owner. No actor to authorize —
        # the token (minted by an admin before 0079) is the authorization.
        "enable_private_gfs_for_legacy_link",
        # Startup sweep (migration 0093): drops stubs an older build pre-seated
        # for invitations nobody here accepted. Run once by ``app.py`` at
        # startup; no actor, no route.
        "sweep_unjoined_invitation_stubs",
        # Owner-side seed share (v_22, public since v_44 so the rotation
        # service re-shares after a rotation). Self-gates on owning the
        # space, the delegation flag's caller and the peer's version; no
        # actor to authorize, no route reaches it.
        "share_admin_signing_seed",
        # …and its two halves (built under the rotation lock, sent outside
        # it) plus the re-check between them — same callers, same gates.
        "prepare_admin_seed_share",
        "send_admin_seed_share",
        "admin_seed_share_still_due",
        # v_49 writer certs — a read of the roster-derived scope, and the
        # forward-secrecy rotation the private-invite handler runs on the
        # host when a household leaves. Both act on state the host already
        # holds; no actor to authorize, no route reaches them.
        "writer_scope",
        "writer_entitlement",
        "rotate_if_writer_scope_weakened",
        # v_49 — a member household's SPACE_INSTANCE_LEFT on the host. The
        # authorization is the §24.11-authenticated sender: only ITS seats
        # end. No actor, no route.
        "on_remote_member_left",
        "on_peer_proto_version_raised",
        # The roster repair: the host answers a §24.11-authenticated member
        # household's SPACE_SYNC_BEGIN whose roster digest (or older echo)
        # shows its mirror is wrong (only for a space we host and a
        # household seated in it — it can only cost that household its own
        # snapshot); the member builds its digest / echo for the BEGIN it
        # sends. No actor, no route.
        "on_sync_begin_roster",
        "roster_digest_of",
        "wait_roster_repairs",
        "roster_digest_for",
        "roster_echo_for",
        # Internal seam the invite-redeem coordinator calls after it has
        # already consumed the token and seated the household as a member;
        # it only records a pending admin/mod elevation (a join_requests
        # row) for the owner to approve later. The authorization is the
        # owner-only approve path (``approve_join_request`` → ``set_role`` /
        # ``set_remote_member_role``), not this filing. No route reaches it.
        "file_admin_elevation_request",
        # §CP hooks (ProtectionGateMixin) — called only by
        # ChildProtectionService after an admin-gated protection change or a
        # guardian-gated block, an admin's hide, an unpair or the startup
        # reconcile. ``on_account_protected`` takes the account's own public
        # spaces private (acting as their owner); no route reaches any of
        # them, no actor to authorize.
        "on_account_protected",
        "on_guardian_block",
        "on_guardian_block_lifted",
        "on_households_refused",
    }
)


# ─── Drift guard ──────────────────────────────────────────────────────────


def _public_async_methods() -> set[str]:
    """Public async methods on :class:`SpaceService`."""
    return {
        name
        for name, member in inspect.getmembers(SpaceService)
        if inspect.iscoroutinefunction(member) and not name.startswith("_")
    }


def test_method_classification_covers_full_public_surface():
    """Every public async method on SpaceService must be classified.

    Catches the drift case where a contributor ships a new mutation
    without thinking about the permission gate. If this fails, add the
    new method to :data:`GATED_METHODS` (with a corresponding gate in
    the service) or to :data:`UNGATED_METHODS` (with an inline reason).
    """
    surface = _public_async_methods()
    classified = GATED_METHODS | UNGATED_METHODS
    missing = surface - classified
    overlap = GATED_METHODS & UNGATED_METHODS
    assert not missing, (
        "new SpaceService method(s) not classified in test_space_permission_matrix.py: "
        f"{sorted(missing)}"
    )
    assert not overlap, f"method(s) listed as both gated and ungated: {sorted(overlap)}"


# ─── Behavioural smoke ────────────────────────────────────────────────────


@pytest.fixture
async def stack(tmp_dir):
    """Minimal SpaceService stack with anna (owner) + bob (non-member)."""
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        """INSERT INTO instance_identity(instance_id, identity_private_key,
           identity_public_key, routing_secret) VALUES(?,?,?,?)""",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    bus = EventBus()
    from socialhome.infrastructure.key_manager import KeyManager

    user_repo = SqliteUserRepo(db)
    space_repo = SqliteSpaceRepo(db, key_manager=KeyManager(b"\x0c" * 32))
    space_post_repo = SqliteSpacePostRepo(db)
    user_svc = UserService(user_repo, bus, own_instance_public_key=kp.public_key)
    space_svc = SpaceService(
        space_repo, space_post_repo, user_repo, bus, own_instance_id=iid
    )

    anna = await user_svc.provision(username="anna", display_name="Anna", is_admin=True)
    bob = await user_svc.provision(username="bob", display_name="Bob")
    space = await space_svc.create_space(owner_username="anna", name="S")
    public_space = await space_svc.create_space(
        owner_username="anna",
        name="P",
        space_type=SpaceType.PUBLIC,
        # Readability is an explicit opt-in that defaults OFF; the subscriber
        # rows this matrix exercises can only exist once it is ON.
        features=SpaceFeatures(allow_subscribers=True),
    )

    class Stack:
        pass

    s = Stack()
    s.db = db
    s.space_svc = space_svc
    s.space_repo = space_repo
    s.anna = anna
    s.bob = bob
    s.space = space
    s.public_space = public_space
    yield s
    await db.shutdown()


# Each row: a label and an async invoker that calls a mutating method
# as ``bob`` (a non-member). The smoke check asserts every call raises
# :class:`SpacePermissionError` or :class:`PermissionError`.
@pytest.mark.parametrize(
    "label,invoke",
    [
        (
            "update_config",
            lambda s: s.space_svc.update_config(
                s.space.id, actor_username="bob", name="hijacked"
            ),
        ),
        (
            "set_allowed_apps",
            lambda s: s.space_svc.set_allowed_apps(
                s.space.id, actor_username="bob", app_ids=["quiz"]
            ),
        ),
        (
            "set_local_area",
            lambda s: s.space_svc.set_local_area(
                s.public_space.id, actor_username="bob", lat=1.0, lon=2.0, radius_km=5
            ),
        ),
        (
            "set_place_pin",
            lambda s: s.space_svc.set_place_pin(
                s.public_space.id, actor_username="bob", place={"lat": 1.0, "lon": 2.0}
            ),
        ),
        (
            "add_member",
            lambda s: s.space_svc.add_member(
                s.space.id, actor_username="bob", user_id="uid-x"
            ),
        ),
        (
            "set_role",
            lambda s: s.space_svc.set_role(
                s.space.id,
                actor_username="bob",
                user_id=s.anna.user_id,
                role=SpaceRole.ADMIN,
            ),
        ),
        (
            "transfer_ownership",
            lambda s: s.space_svc.transfer_ownership(
                s.space.id, actor_username="bob", to_user_id=s.bob.user_id
            ),
        ),
        (
            "reassign_orphaned_ownership",
            lambda s: s.space_svc.reassign_orphaned_ownership(
                s.space.id, actor_username="bob", to_user_id=s.bob.user_id
            ),
        ),
        (
            "ownership_candidates",
            lambda s: s.space_svc.ownership_candidates(
                s.space.id, actor_username="bob"
            ),
        ),
        (
            "ban",
            lambda s: s.space_svc.ban(
                s.space.id, actor_username="bob", user_id=s.anna.user_id
            ),
        ),
        (
            "create_post (non-member)",
            lambda s: s.space_svc.create_post(
                s.space.id,
                author_user_id=s.bob.user_id,
                type=PostType.TEXT,
                content="hi",
            ),
        ),
        (
            "upsert_link",
            lambda s: s.space_svc.upsert_link(
                space_id=s.space.id,
                actor_username="bob",
                link_id=None,
                label="x",
                url="https://example.com",
                position=0,
            ),
        ),
        (
            "require_reader",
            lambda s: s.space_svc.require_reader(s.space.id, s.bob.user_id),
        ),
        (
            "mark_feed_read",
            lambda s: s.space_svc.mark_feed_read(s.space.id, s.bob.user_id),
        ),
        (
            "set_my_location_sharing",
            lambda s: s.space_svc.set_my_location_sharing(
                s.space.id, s.bob.user_id, True
            ),
        ),
        (
            "list_feed",
            lambda s: s.space_svc.list_feed(s.space.id, viewer_user_id=s.bob.user_id),
        ),
        (
            "read_post",
            lambda s: s.space_svc.read_post(
                s.space.id, "post-x", viewer_user_id=s.bob.user_id
            ),
        ),
        (
            "list_comments",
            lambda s: s.space_svc.list_comments(
                s.space.id, "post-x", viewer_user_id=s.bob.user_id
            ),
        ),
        (
            "add_reaction (non-member)",
            lambda s: s.space_svc.add_reaction(
                "post-x", space_id=s.space.id, user_id=s.bob.user_id, emoji="👍"
            ),
        ),
        (
            "remove_reaction (non-member)",
            lambda s: s.space_svc.remove_reaction(
                "post-x", space_id=s.space.id, user_id=s.bob.user_id, emoji="👍"
            ),
        ),
        (
            "read_space (private)",
            lambda s: s.space_svc.read_space(s.space.id, s.bob.user_id),
        ),
        (
            "create_invite_token",
            lambda s: s.space_svc.create_invite_token(s.space.id, actor_username="bob"),
        ),
        (
            "create_invite_link",
            lambda s: s.space_svc.create_invite_link(s.space.id, actor_username="bob"),
        ),
        (
            "list_invite_links",
            lambda s: s.space_svc.list_invite_links(s.space.id, actor_username="bob"),
        ),
        (
            "revoke_invite_link",
            lambda s: s.space_svc.revoke_invite_link(
                s.space.id, "tok-x", actor_username="bob"
            ),
        ),
    ],
)
async def test_non_member_is_rejected(stack, label, invoke):
    """Each gated mutation refuses a non-member actor."""
    with pytest.raises((SpacePermissionError, PermissionError)):
        await invoke(stack)


async def test_assert_writable_member_blocks_subscriber():
    """Direct unit test for the new sync helper."""
    sub = SpaceMember(
        space_id="sp-x",
        user_id="uid-x",
        role=SpaceRole.SUBSCRIBER,
        joined_at="2026-04-28T00:00:00+00:00",
    )
    with pytest.raises(SpacePermissionError):
        SpaceService._assert_writable_member(sub, action="post")


@pytest.mark.parametrize("role", [SpaceRole.OWNER, SpaceRole.ADMIN, SpaceRole.MEMBER])
def test_assert_writable_member_allows_non_subscriber(role):
    """Owner / admin / member all pass the writable-member gate."""
    member = SpaceMember(
        space_id="sp-x",
        user_id="uid-x",
        role=role,
        joined_at="2026-04-28T00:00:00+00:00",
    )
    SpaceService._assert_writable_member(member, action="post")  # no raise


async def test_subscriber_cannot_post(stack):
    """Subscribing then attempting to post raises via _assert_writable_member."""
    await stack.space_svc.follow_space(stack.bob.user_id, stack.public_space.id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.create_post(
            stack.public_space.id,
            author_user_id=stack.bob.user_id,
            type=PostType.TEXT,
            content="should fail",
        )


async def test_subscriber_cannot_comment(stack):
    """Subscribing then attempting to comment raises via _assert_writable_member."""
    post = await stack.space_svc.create_post(
        stack.public_space.id,
        author_user_id=stack.anna.user_id,
        type=PostType.TEXT,
        content="anchor",
    )
    assert post is not None
    await stack.space_svc.follow_space(stack.bob.user_id, stack.public_space.id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.add_comment(
            post.id,
            author_user_id=stack.bob.user_id,
            content="should fail",
        )


async def test_list_comments_returns_chronological_order(stack):
    """``list_comments`` round-trips after add_comment for a seated
    reader, so the GET-route path that calls it has confidence at the
    service layer too."""
    post = await stack.space_svc.create_post(
        stack.public_space.id,
        author_user_id=stack.anna.user_id,
        type=PostType.TEXT,
        content="anchor",
    )
    assert post is not None
    # No comments yet.
    assert (
        await stack.space_svc.list_comments(
            stack.public_space.id, post.id, viewer_user_id=stack.anna.user_id
        )
        == []
    )
    # Add two and confirm both surface.
    await stack.space_svc.add_comment(
        post.id,
        author_user_id=stack.anna.user_id,
        content="first",
    )
    await stack.space_svc.add_comment(
        post.id,
        author_user_id=stack.anna.user_id,
        content="second",
    )
    comments = await stack.space_svc.list_comments(
        stack.public_space.id, post.id, viewer_user_id=stack.anna.user_id
    )
    assert [c.content for c in comments] == ["first", "second"]


async def test_subscriber_cannot_react(stack):
    """Subscribing then attempting to react raises via _reject_subscriber."""
    post = await stack.space_svc.create_post(
        stack.public_space.id,
        author_user_id=stack.anna.user_id,
        type=PostType.TEXT,
        content="anchor",
    )
    assert post is not None
    await stack.space_svc.follow_space(stack.bob.user_id, stack.public_space.id)
    with pytest.raises(SpacePermissionError):
        await stack.space_svc.add_reaction(
            post.id,
            space_id=stack.public_space.id,
            user_id=stack.bob.user_id,
            emoji="👍",
        )
