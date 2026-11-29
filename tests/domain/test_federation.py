"""Tests for socialhome.domain.federation."""

from __future__ import annotations

from dataclasses import replace

from socialhome.domain.federation import (
    ARCHIVED_ALLOWED_REMOVAL_TYPES,
    DELIVERY_ERROR_MESH_DEFERRED,
    DELIVERY_ERROR_QUEUED,
    MULTI_EVENT_TYPES,
    MULTI_SEND_EXCLUDED_EVENT_TYPES,
    PAIRING_EVENTS,
    SPACE_READER_EVENT_TYPES,
    SPACE_SESSION_ALLOWED_EVENT_TYPES,
    SPACE_WRITE_EVENT_TYPES,
    STRUCTURAL_EVENTS,
    BroadcastResult,
    DecryptedPayload,
    DeliveryResult,
    FederationEnvelope,
    FederationEvent,
    FederationEventType,
    GfsRelayNotAllowedError,
    GfsRelayPeerNotFoundError,
    InstanceSource,
    PairingAlreadyConfirmedError,
    PairingStatus,
    PendingPairingNotFoundError,
    RemoteInstance,
    gfs_relay_available,
    is_relay_only,
    pending_kind,
)


def test_broadcast_result_all_ok():
    """BroadcastResult.all_ok is True iff all deliveries succeeded."""
    r1 = BroadcastResult(attempted=2, succeeded=2, failed=0)
    assert r1.all_ok
    r2 = BroadcastResult(attempted=2, succeeded=1, failed=1)
    assert not r2.all_ok
    r3 = BroadcastResult(attempted=0, succeeded=0, failed=0)
    assert not r3.all_ok


def test_delivery_error_queued_keeps_wire_value():
    """The constant names the outbox-queued reason; the log/wire literal
    stays ``"delivery_failed"`` so existing consumers keep matching."""
    assert DELIVERY_ERROR_QUEUED == "delivery_failed"


def test_broadcast_result_terminal_failures_excludes_queued():
    """``terminal_failures`` is the mesh-path subset of ``ok=False``: an
    outbox-queued direct-peer failure self-heals and is NOT a loss, while
    ``failed`` still counts every ``ok=False`` result."""
    queued = DeliveryResult(instance_id="direct", ok=False, error=DELIVERY_ERROR_QUEUED)
    lost = DeliveryResult(instance_id="mesh", ok=False, error="no_route")
    fine = DeliveryResult(instance_id="ok", ok=True)
    r = BroadcastResult(
        attempted=3, succeeded=1, failed=2, results=(queued, lost, fine)
    )
    assert r.failed == 2
    assert r.terminal_failures == (lost,)
    assert not r.all_ok

    only_queued = BroadcastResult(attempted=1, succeeded=0, failed=1, results=(queued,))
    assert only_queued.failed == 1
    assert only_queued.terminal_failures == ()


def test_broadcast_result_terminal_failures_excludes_a_deferred_mesh_send():
    """A mesh member in its route cooldown has one re-send armed — late, not
    lost — so it is not a terminal failure (the re-send warns on its own)."""
    deferred = DeliveryResult(
        instance_id="mesh", ok=False, error=DELIVERY_ERROR_MESH_DEFERRED
    )
    r = BroadcastResult(attempted=1, succeeded=0, failed=1, results=(deferred,))
    assert r.failed == 1
    assert r.terminal_failures == ()


def test_delivery_result():
    """DeliveryResult carries instance_id and ok flag."""
    d = DeliveryResult(instance_id="p1", ok=True, status_code=200)
    assert d.ok


def test_federation_event():
    """FederationEvent carries the validated payload and space_id."""
    e = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_POST_CREATED,
        from_instance="a",
        to_instance="b",
        timestamp="now",
        payload={"key": "val"},
        space_id="s1",
    )
    assert e.space_id == "s1"


def test_decrypted_payload():
    """DecryptedPayload wraps event_type and a payload dict."""
    dp = DecryptedPayload(
        event_type=FederationEventType.DM_MESSAGE,
        payload={"x": 1},
    )
    assert dp.payload["x"] == 1


def test_federation_envelope():
    """FederationEnvelope exposes routing fields and proto_version=1."""
    env = FederationEnvelope(
        msg_id="m1",
        event_type=FederationEventType.PAIRING_ACCEPT,
        from_instance="a",
        to_instance="b",
        timestamp="now",
        encrypted_payload="enc",
        signature="sig",
    )
    assert env.proto_version == 1


def test_pairing_events_subset():
    """PAIRING_EVENTS contains pairing types but not structural ones."""
    assert FederationEventType.PAIRING_INTRO in PAIRING_EVENTS
    assert FederationEventType.SPACE_POST_CREATED not in PAIRING_EVENTS


def test_structural_events_subset():
    """STRUCTURAL_EVENTS contains SPACE_CREATED."""
    assert FederationEventType.SPACE_CREATED in STRUCTURAL_EVENTS


def test_app_session_event_type_round_trip():
    """APP_SESSION wire value round-trips through the str enum."""
    assert FederationEventType("app_session") == FederationEventType.APP_SESSION
    assert FederationEventType.APP_SESSION == "app_session"


def test_app_message_event_type_round_trip():
    """APP_MESSAGE wire value round-trips through the str enum."""
    assert FederationEventType("app_message") == FederationEventType.APP_MESSAGE
    assert FederationEventType.APP_MESSAGE == "app_message"


def test_space_sync_rejected_event_type_round_trip():
    """SPACE_SYNC_REJECTED wire value round-trips through the str enum."""
    assert (
        FederationEventType("space_sync_rejected")
        == FederationEventType.SPACE_SYNC_REJECTED
    )
    assert FederationEventType.SPACE_SYNC_REJECTED == "space_sync_rejected"


def test_space_route_stale_event_type_round_trip():
    """SPACE_ROUTE_STALE wire value round-trips through the str enum.

    Membership in the enum is what makes the §24.11 validator accept
    the type — see ``tests/federation/test_inbound_validator.py``.
    """
    assert (
        FederationEventType("space_route_stale")
        == FederationEventType.SPACE_ROUTE_STALE
    )
    assert FederationEventType.SPACE_ROUTE_STALE == "space_route_stale"


# ─── Space write / read partition (the read-only Follower gate) ──────────


def test_every_space_event_type_is_classified_write_or_read():
    """Default-deny over the whole enum, same idiom as the peer-class list.

    A ``SPACE_*`` / ``BAZAAR_*`` type added tomorrow has to be put in
    :data:`SPACE_WRITE_EVENT_TYPES` (a space-content mutation — refused
    from a household holding only Follower seats) or deliberately into
    :data:`SPACE_READER_EVENT_TYPES` (a reader may legitimately send it).
    Forgetting the classification fails here rather than silently
    handing a Follower a new write surface.
    """
    scoped = {
        e
        for e in FederationEventType
        if e.name.startswith("SPACE_") or e.name.startswith("BAZAAR_")
    }
    unclassified = scoped - SPACE_WRITE_EVENT_TYPES - SPACE_READER_EVENT_TYPES
    assert not unclassified, (
        "classify these as a space write or an explicit reader event: "
        f"{sorted(e.name for e in unclassified)}"
    )


def test_the_write_and_reader_sets_are_disjoint():
    assert not (SPACE_WRITE_EVENT_TYPES & SPACE_READER_EVENT_TYPES)


def test_the_classification_covers_only_space_scoped_types():
    """Neither set reaches outside the ``SPACE_``/``BAZAAR_`` families —
    the gate is about space content, not about DMs or presence."""
    for event_type in SPACE_WRITE_EVENT_TYPES | SPACE_READER_EVENT_TYPES:
        assert event_type.name.startswith(("SPACE_", "BAZAAR_"))


def test_the_content_mutations_are_writes():
    """Spot-check the families the §24.11 gate exists for — a follower
    household must not be able to post, task, sticky, vote, RSVP, bid,
    pin a zone, ship media bytes, or edit/delete anyone's row."""
    for event_type in (
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.SPACE_POST_UPDATED,
        FederationEventType.SPACE_POST_DELETED,
        FederationEventType.SPACE_MEDIA_BLOB,
        FederationEventType.SPACE_COMMENT_CREATED,
        FederationEventType.SPACE_TASK_CREATED,
        FederationEventType.SPACE_STICKY_UPDATED,
        FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
        FederationEventType.SPACE_POLL_VOTE_CAST,
        FederationEventType.SPACE_RSVP_UPDATED,
        FederationEventType.SPACE_SCHEDULE_FINALIZED,
        FederationEventType.SPACE_GALLERY_ITEM_CREATED,
        FederationEventType.SPACE_LOCATION_UPDATED,
        FederationEventType.SPACE_ZONE_UPSERTED,
        FederationEventType.BAZAAR_LISTING_CREATED,
        FederationEventType.BAZAAR_BID_PLACED,
        FederationEventType.BAZAAR_OFFER_ACCEPTED,
    ):
        assert event_type in SPACE_WRITE_EVENT_TYPES


def test_a_reader_may_still_speak_the_non_content_vocabulary():
    """A Follower household is a real participant on the transport: it
    reports, syncs, rekeys and leaves like anybody else."""
    for event_type in (
        FederationEventType.SPACE_REPORT,
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_ACK,
        FederationEventType.SPACE_SYNC_BEGIN,
        FederationEventType.SPACE_SYNC_CHUNK,
        FederationEventType.SPACE_INSTANCE_LEFT,
        FederationEventType.SPACE_MEMBER_PROFILE_UPDATED,
        FederationEventType.SPACE_ROUTED,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
    ):
        assert event_type in SPACE_READER_EVENT_TYPES


# ─── is_relay_only: accepted by the connection server vs delivered ──────


def test_relay_only_when_never_delivered_but_relay_accepted():
    """A household we have only ever handed to the relay has never been
    proven reachable — that is exactly the relay-only state."""
    assert is_relay_only("2026-09-20 10:00:00", None) is True


def test_relay_only_when_relay_acceptance_is_newer_than_delivery():
    assert is_relay_only("2026-09-20 10:00:05", "2026-09-20 10:00:00") is True


def test_not_relay_only_when_delivery_is_as_recent_as_relay():
    """A proven delivery at or after the latest relay acceptance means the
    household is really there — not relay-only."""
    assert is_relay_only("2026-09-20 10:00:00", "2026-09-20 10:00:00") is False
    assert is_relay_only("2026-09-20 10:00:00", "2026-09-20 11:00:00") is False


def test_not_relay_only_without_any_relay_acceptance():
    assert is_relay_only(None, None) is False
    assert is_relay_only(None, "2026-09-20 10:00:00") is False


# ─── Federated moderation (v_43) ────────────────────────────────────────


def test_moderation_event_types_round_trip():
    assert (
        FederationEventType("space_moderation_submitted")
        is FederationEventType.SPACE_MODERATION_SUBMITTED
    )
    assert (
        FederationEventType("space_moderation_decided")
        is FederationEventType.SPACE_MODERATION_DECIDED
    )


def test_a_submission_is_a_space_write_and_a_decision_is_not():
    """A submission is content (frozen by an archive, refused from a
    Follower household); a decision is a verdict whose sender the handler
    checks for content authority, and it must still land in an archived
    space (a reject works there)."""
    sub = FederationEventType.SPACE_MODERATION_SUBMITTED
    dec = FederationEventType.SPACE_MODERATION_DECIDED
    assert sub in SPACE_WRITE_EVENT_TYPES
    assert sub not in ARCHIVED_ALLOWED_REMOVAL_TYPES
    assert dec in SPACE_READER_EVENT_TYPES


def test_moderation_events_may_come_from_a_link_joined_household():
    """A link-joined member submits, and a link-joined moderator decides."""
    assert (
        FederationEventType.SPACE_MODERATION_SUBMITTED
        in SPACE_SESSION_ALLOWED_EVENT_TYPES
    )
    assert (
        FederationEventType.SPACE_MODERATION_DECIDED
        in SPACE_SESSION_ALLOWED_EVENT_TYPES
    )


# ─── gfs_relay_available: can the GFS fallback ever work with this peer ──


def _peer(**kw) -> RemoteInstance:
    base = RemoteInstance(
        id="peer",
        display_name="peer",
        remote_identity_pk="aa" * 32,
        key_self_to_remote="enc",
        key_remote_to_self="enc",
        remote_inbox_url="https://peer.example/inbox",
        local_inbox_id="wh-peer",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
        proto_version=54,
    )
    return replace(base, **kw)


def test_gfs_relay_available_for_a_v54_direct_pair():
    assert gfs_relay_available(_peer()) is True


def test_gfs_relay_available_for_a_v53_peer_whose_key_we_hold():
    """A pair made with a GFS reach exchanged keys at pairing time."""
    assert gfs_relay_available(_peer(proto_version=53, remote_keywrap_pk="ab" * 32))


def test_gfs_relay_not_available_for_a_v53_peer_without_its_key():
    """It never sends its key, so the switch could never complete."""
    assert gfs_relay_available(_peer(proto_version=53)) is False


def test_gfs_relay_not_available_below_route_discovery():
    assert (
        gfs_relay_available(_peer(proto_version=52, remote_keywrap_pk="ab" * 32))
        is False
    )


def test_gfs_relay_not_available_for_link_joined_or_pending_peers():
    assert gfs_relay_available(_peer(source=InstanceSource.SPACE_SESSION)) is False
    assert gfs_relay_available(_peer(status=PairingStatus.PENDING_SENT)) is False


def test_gfs_relay_switch_errors_are_coded():
    assert (GfsRelayPeerNotFoundError().status, GfsRelayPeerNotFoundError().code) == (
        404,
        "NOT_FOUND",
    )
    exc = GfsRelayNotAllowedError()
    assert (exc.status, exc.code) == (409, "GFS_RELAY_NOT_ALLOWED")
    assert isinstance(exc, ValueError)


def test_pending_pairing_cancel_errors_are_coded():
    missing = PendingPairingNotFoundError()
    assert (missing.status, missing.code) == (404, "NOT_FOUND")
    assert isinstance(missing, LookupError)
    raced = PairingAlreadyConfirmedError()
    assert (raced.status, raced.code) == (409, "PAIRING_CONFIRMED")


def test_pending_kind_names_each_handshake():
    assert pending_kind(_peer()) is None
    assert pending_kind(_peer(status=PairingStatus.UNPAIRING)) is None
    assert pending_kind(_peer(status=PairingStatus.PENDING_RECEIVED)) == "code"
    assert pending_kind(_peer(status=PairingStatus.PENDING_SENT)) == "approval"
    provisional = _peer(
        status=PairingStatus.PENDING_SENT,
        remote_identity_pk="",
        key_self_to_remote="",
    )
    assert pending_kind(provisional) == "request"


# ─── v_91: multi-recipient frames ────────────────────────────────────────


def test_multi_event_types_are_the_seat_vocabulary_minus_the_exclusions():
    assert MULTI_EVENT_TYPES == (
        SPACE_SESSION_ALLOWED_EVENT_TYPES - MULTI_SEND_EXCLUDED_EVENT_TYPES
    )
    assert MULTI_SEND_EXCLUDED_EVENT_TYPES <= SPACE_SESSION_ALLOWED_EVENT_TYPES


def test_single_recipient_key_and_routing_types_never_ride_a_multi_frame():
    for t in (
        FederationEventType.SPACE_MAILBOX_DIRECTORY,
        FederationEventType.SPACE_MEMBER_CARD,
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_ACK,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        FederationEventType.SPACE_ROUTED,
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
        FederationEventType.SPACE_SESSION_CLEANUP,
        FederationEventType.SPACE_SYNC_CHUNK,
        FederationEventType.SPACE_SYNC_DIRECT_FAILED,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        FederationEventType.BAZAAR_THREAD_MESSAGE,
    ):
        assert t in MULTI_SEND_EXCLUDED_EVENT_TYPES
        assert t not in MULTI_EVENT_TYPES


def test_space_content_rides_multi_frames():
    for t in (
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.SPACE_COMMENT_CREATED,
        FederationEventType.SPACE_CHAT_MESSAGE_CREATED,
        FederationEventType.SPACE_MEMBER_JOINED,
    ):
        assert t in MULTI_EVENT_TYPES


# ─── v_92: SPACE_MEDIA_WANTED ────────────────────────────────────────────


def test_space_media_wanted_rides_a_seat_one_household_at_a_time():
    """A member seated from an invite link (mailbox seat) asks for files
    too, so the type is in the seat vocabulary; it names ONE provider, so it
    never rides a multi frame; it lands nothing, so a follower's request is
    not a write (the provider re-checks membership)."""
    t = FederationEventType.SPACE_MEDIA_WANTED
    assert t.value == "space_media_wanted"
    assert t in SPACE_SESSION_ALLOWED_EVENT_TYPES
    assert t in MULTI_SEND_EXCLUDED_EVENT_TYPES
    assert t not in MULTI_EVENT_TYPES
    assert t in SPACE_READER_EVENT_TYPES
    assert t not in SPACE_WRITE_EVENT_TYPES


# ─── v_93: SPACE_POST_REACTION ───────────────────────────────────────────


def test_space_post_reaction_is_member_content_on_every_path():
    """A reaction on a space post is space content: a member seated from an
    invite link sends and takes it (seat vocabulary), identical bytes go to
    every member household (it rides a multi frame — apply is ordered by the
    reaction's own stamp, not by arrival), and it is a write (a follower-only
    household's is refused unless the space opts followers in; an archived
    space takes none — it is no ``*_DELETED`` removal)."""
    t = FederationEventType.SPACE_POST_REACTION
    assert t.value == "space_post_reaction"
    assert t in SPACE_SESSION_ALLOWED_EVENT_TYPES
    assert t not in MULTI_SEND_EXCLUDED_EVENT_TYPES
    assert t in MULTI_EVENT_TYPES
    assert t in SPACE_WRITE_EVENT_TYPES
    assert t not in SPACE_READER_EVENT_TYPES
    assert t not in ARCHIVED_ALLOWED_REMOVAL_TYPES


# ─── v_94: the signing seed reaches an admin on every path ───────────────


def test_admin_key_share_reaches_a_gfs_only_admin_one_household_at_a_time():
    """Every space admin is equal, whichever way its household is reached
    (owner decision 2026-11-15): an admin seated from an invite link or the
    GFS directory takes the space signing seed too, so the type is in the
    seat vocabulary. It is key material for ONE household, so it never rides
    a multi frame, whose body every listed household can read."""
    t = FederationEventType.SPACE_ADMIN_KEY_SHARE
    assert t in SPACE_SESSION_ALLOWED_EVENT_TYPES
    assert t in MULTI_SEND_EXCLUDED_EVENT_TYPES
    assert t not in MULTI_EVENT_TYPES


def test_the_sync_page_push_reaches_every_member_path_and_goes_multi():
    """Sync pages push: ``SPACE_SYNC_PAGE`` reaches a household seated
    through a GFS (space-session allowed), goes in one multi upload per GFS
    (not excluded from multi) and is space vocabulary a reader household
    may relay (authority-signed, never content)."""
    t = FederationEventType.SPACE_SYNC_PAGE
    assert t in SPACE_SESSION_ALLOWED_EVENT_TYPES
    assert t in MULTI_EVENT_TYPES
    assert t not in MULTI_SEND_EXCLUDED_EVENT_TYPES
    assert t in SPACE_READER_EVENT_TYPES


# ─── v_98: mesh seats ─────────────────────────────────────────────────────


def test_mesh_seat_card_is_a_single_recipient_seat_event():
    """``SPACE_SEAT_CARD`` (v_98) — a seat's repeat request is in its
    vocabulary, and it never rides a multi frame (one recipient)."""
    assert FederationEventType.SPACE_SEAT_CARD.value == "space_seat_card"
    assert FederationEventType.SPACE_SEAT_CARD in SPACE_SESSION_ALLOWED_EVENT_TYPES
    assert FederationEventType.SPACE_SEAT_CARD in MULTI_SEND_EXCLUDED_EVENT_TYPES


def test_join_answers_and_private_invite_accept_reach_a_seat():
    """v_98 peer-class audit: a household seated with us (now also over the
    mesh) still gets the answer to the join request it sent, and its
    acceptance of our private invite still reaches us. Each goes to one
    household, never on a multi frame."""
    for t in (
        FederationEventType.SPACE_PRIVATE_INVITE_ACCEPT,
        FederationEventType.SPACE_JOIN_REQUEST_APPROVED,
        FederationEventType.SPACE_JOIN_REQUEST_DENIED,
    ):
        assert t in SPACE_SESSION_ALLOWED_EVENT_TYPES
        assert t in MULTI_SEND_EXCLUDED_EVENT_TYPES
        assert t not in MULTI_EVENT_TYPES


def test_remote_instance_is_no_mesh_seat_by_default():
    assert _peer().seat_via_mesh is False
