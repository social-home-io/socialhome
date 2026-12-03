"""Tests for :class:`SpacePublicInbound` — a space's opaque channel items.

Since v_96 the only GFS-borne space content is the channel's: a member's
own ``space_item`` (author-signed, writer cert inside) or the host's
authority item (the inner signed by the space authority, binding the
epoch). Both are decrypted under the per-space content key, the author is
self-certified, items dedupe by id and persist. Every check is
defence-in-depth — the channel and the GFS are never trusted: a forged
authority signature, an author self-cert mismatch, a missing content key
(epoch not held) all drop. The space-keyed ``space_post_public`` /
``space_item`` frames are no longer taken at all (``app`` drops them).
"""

from __future__ import annotations

import json
import logging
import zlib
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    derive_user_id,
    generate_identity_keypair,
    generate_space_keypair,
    sign_ed25519,
)
from socialhome.db.database import AsyncDatabase
from socialhome.domain.events import (
    CommentDeleted,
    PostDeleted,
    SpaceContentKeyImported,
    SpacePostCreated,
)
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.file_hashes import FileHash
from socialhome.domain.post import Comment, CommentType, Post, PostType
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceType,
)
from socialhome.domain.space_item import (
    AUTHORITY_KIND_APPROVED_POST,
    AUTHORITY_KIND_FIELD,
    AUTHORITY_KIND_REMOVAL,
    AuthorityRemoval,
)
from socialhome.domain.space_media_fields import SPACE_MEDIA_ITEMS, item_media_urls
from socialhome.domain.space_media_ref import SpaceMediaLocalization
from socialhome.federation.owner_bound_id import (
    SPACE_COMMENT_KIND,
    SPACE_POST_KIND,
    mint_owner_bound_id,
)
from socialhome.federation.pending_parent_buffer import PendingParentBuffer
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.key_manager import KeyManager
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.space_key_repo import SqliteSpaceKeyRepo
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.pending_decrypts_cache import PendingDecryptsCache
from socialhome.services.space_crypto_service import SpaceContentEncryption
from socialhome.services.space_item_author import build_signed_item_inner
from socialhome.services.space_mentions import SpaceMentionResolver
from socialhome.services.space_public_author import (
    author_signing_bytes,
    build_signed_author_inner,
    files_signing_bytes,
    link_preview_signing_bytes,
    media_refs_signing_bytes,
)
from socialhome.services.space_public_authority import (
    channel_authority_plaintext,
    open_channel_authority,
)
from socialhome.services.space_public_inbound import (
    KEY_WAIT_MAX_AHEAD,
    SpacePublicInbound,
    _only_described_files,
)
from socialhome.services.space_writer_cert_service import SpaceWriterCertService
from socialhome.writer_cert import bind_writer_users, sign_writer_cert
from tests.space_media_items import synthetic_object


async def _relay(inbound, frame: dict, **_kw) -> None:
    """Hand an item to the reader the way it arrives since v_96: through the
    space's opaque channel (the channel id already mapped to the space)."""
    await inbound.handle_channel_item(
        frame["space_id"], epoch=frame["epoch"], payload=frame["payload"]
    )


@pytest.fixture
async def env(tmp_dir):
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    kek = KeyManager.from_data_dir(tmp_dir)
    space_repo = SqliteSpaceRepo(db, key_manager=kek)
    key_repo = SqliteSpaceKeyRepo(db)
    crypto = SpaceContentEncryption(key_repo, kek)
    post_repo = SqliteSpacePostRepo(db)
    bus = EventBus()

    # The remote author household's identity (the one that signed the post).
    author_kp = generate_identity_keypair()
    author_user_id = derive_user_id(author_kp.public_key, "bob")
    # The author's household: its instance id is the fingerprint of the key
    # that signs the inner (the relay paths require exactly that).
    author_origin = derive_instance_id(author_kp.public_key)
    # The space identity (seed lives on the relaying household, only the
    # public key is mirrored locally here).
    space_kp = generate_space_keypair()

    await space_repo.save(
        Space(
            id="sp-1",
            name="S",
            owner_instance_id="remote.home",
            owner_username="bob",
            identity_public_key=space_kp.public_key.hex(),
            config_sequence=0,
            features=SpaceFeatures(),
            space_type=SpaceType.PUBLIC,
            join_mode=JoinMode.OPEN,
        )
    )
    await crypto.initialise_for_space("sp-1")

    events: list[SpacePostCreated] = []

    async def _record(e: SpacePostCreated) -> None:
        events.append(e)

    bus.subscribe(SpacePostCreated, _record)

    inbound = SpacePublicInbound(
        bus=bus,
        space_repo=space_repo,
        space_crypto=crypto,
        space_post_repo=post_repo,
    )
    inbound.attach_identity(own_instance_id="us.home")
    # The channel path refuses to persist anything without the writer-cert
    # service (a member item's cert, an authority copy's cert).
    certs = SpaceWriterCertService(
        space_repo=space_repo,
        remote_member_repo=SqliteSpaceRemoteMemberRepo(db),
        space_key_repo=SqliteSpaceKeyRepo(db),
        own_instance_id="us.home",
        own_identity_pk=generate_identity_keypair().public_key,
    )
    inbound.attach_writer_certs(certs)
    yield {
        "certs": certs,
        "db": db,
        "space_repo": space_repo,
        "crypto_obj": crypto,
        "own_iid": "us.home",
        "bus": bus,
        "crypto": crypto,
        "post_repo": post_repo,
        "inbound": inbound,
        "author_kp": author_kp,
        "author_user_id": author_user_id,
        "author_origin": author_origin,
        "space_kp": space_kp,
        "events": events,
    }
    await db.shutdown()


async def _make_envelope(
    env,
    *,
    space_id: str = "sp-1",
    post_id: str = "post-1",
    author_user_id: str | None = None,
    author_pk: bytes | None = None,
    author_sign_seed: bytes | None = None,
    omit_author_sig: bool = False,
    space_seed: bytes | None = None,
    identity_anchor: str | None = None,
    content: str = "secret space content",
    link_preview: dict | None = None,
    tamper_preview: dict | None = None,
    preview_suite: str = "ed25519",
    writer_cert: dict | None = None,
    plaintext: bytes | None = None,
    signed_extra: dict | None = None,
    unsigned_extra: dict | None = None,
    media_refs: dict | None = None,
    files: dict | None = None,
    files_sig_seed: bytes | None = None,
):
    """Build a relayed envelope.

    ``signed_extra`` joins the inner before the author signs it,
    ``unsigned_extra`` after (like the writer cert or ``media_refs``).

    ``plaintext`` replaces the encrypted bytes outright.

    By default the inner ``author_sig`` is produced by the real author's
    identity seed (``author_kp.private_key``). ``author_sign_seed`` overrides
    the signing key (to forge a sig from a different key); ``omit_author_sig``
    drops it entirely.
    """
    author_user_id = author_user_id or env["author_user_id"]
    author_pk = author_pk if author_pk is not None else env["author_kp"].public_key
    space_seed = space_seed if space_seed is not None else env["space_kp"].private_key
    sign_seed = (
        author_sign_seed
        if author_sign_seed is not None
        else env["author_kp"].private_key
    )
    inner = {
        "post_id": post_id,
        "space_id": space_id,
        "author_user_id": author_user_id,
        "author_pk": author_pk.hex(),
        "author_username": "bob",
        "type": "text",
        "content": content,
        "created_at": datetime(2026, 6, 10, tzinfo=UTC).isoformat(),
        "origin_instance_id": env["author_origin"],
    }
    if identity_anchor is not None:
        inner["identity_anchor"] = identity_anchor
    inner.update(signed_extra or {})
    if not omit_author_sig:
        inner["author_sig"] = b64url_encode(
            sign_ed25519(sign_seed, author_signing_bytes(inner))
        )
    if link_preview is not None:
        inner["link_preview"] = link_preview
        inner["link_preview_sig_suite"] = preview_suite
        inner["link_preview_sig"] = b64url_encode(
            sign_ed25519(sign_seed, link_preview_signing_bytes(inner))
        )
        if tamper_preview is not None:
            inner["link_preview"] = tamper_preview
    if media_refs is not None:
        # The author's separate signature over the descriptor (v_80).
        inner["media_refs"] = media_refs
        inner["media_refs_sig_suite"] = "ed25519"
        inner["media_refs_sig"] = b64url_encode(
            sign_ed25519(sign_seed, media_refs_signing_bytes(inner))
        )
    if files is not None:
        # v_92 — the post's file hashes, under the author's separate
        # signature (``files_sig_seed`` forges it with another key).
        inner["files"] = files
        inner["files_suite"] = "sha256"
        inner["files_sig_suite"] = "ed25519"
        inner["files_sig"] = b64url_encode(
            sign_ed25519(files_sig_seed or sign_seed, files_signing_bytes(inner))
        )
    if writer_cert is not None:
        inner["writer_cert"] = writer_cert
    inner.update(unsigned_extra or {})
    if plaintext is None:
        plaintext = channel_authority_plaintext(
            inner,
            space_id=space_id,
            epoch=await env["crypto"].get_current_epoch(space_id),
            space_seed=space_seed,
        )
    epoch, ct = await env["crypto"].encrypt(space_id, plaintext)
    return {"space_id": space_id, "epoch": epoch, "payload": ct}


def _frame(envelope: dict) -> dict:
    """The channel item as the reader receives it (``space_id`` mapped from
    the channel id locally)."""
    return envelope


async def test_valid_relay_decrypts_persists_and_publishes(env):
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None
    space_id, post = got
    assert space_id == "sp-1"
    assert post.content == "secret space content"
    assert post.author == env["author_user_id"]
    assert len(env["events"]) == 1
    assert env["events"][0].origin_instance_id == env["author_origin"]


async def test_relayed_post_resolves_mentions_against_local_member_view(env):
    """The subscriber household parses the decrypted relayed post against
    its own member view — a member resolves, a non-member never does."""
    for uname in ("anna", "dave"):
        await env["db"].enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (uname, f"u-{uname}", uname.title()),
        )
    await env["space_repo"].save_member(
        SpaceMember(space_id="sp-1", user_id="u-anna", role="member", joined_at="")
    )
    inbound = SpacePublicInbound(
        bus=env["bus"],
        space_repo=env["space_repo"],
        space_crypto=env["crypto_obj"],
        space_post_repo=env["post_repo"],
        mention_resolver=SpaceMentionResolver(
            env["space_repo"], SqliteUserRepo(env["db"])
        ),
    )
    inbound.attach_identity(own_instance_id="us.home")
    inbound.attach_writer_certs(env["certs"])
    envelope = await _make_envelope(env, content="hi @anna and @dave")
    await _relay(inbound, _frame(envelope), gfs_id="g1")
    assert [m.user_id for m in env["events"][0].mentions] == ["u-anna"]


async def test_relay_without_resolver_carries_no_mentions(env):
    envelope = await _make_envelope(env, content="hi @anna")
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert env["events"][0].mentions == ()


async def test_dedupe_same_envelope_twice_persists_once(env):
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None
    # The second delivery is dropped — only one bus event published.
    assert len(env["events"]) == 1


async def test_forged_authority_sig_dropped(env):
    """The authority signature over the inner is tampered (inside the
    ciphertext): dropped."""
    inner = {
        "post_id": "post-1",
        "space_id": "sp-1",
        "author_user_id": env["author_user_id"],
        "author_pk": env["author_kp"].public_key.hex(),
        "author_username": "bob",
        "type": "text",
        "content": "secret space content",
        "created_at": datetime(2026, 6, 10, tzinfo=UTC).isoformat(),
        "origin_instance_id": env["author_origin"],
    }
    inner["author_sig"] = b64url_encode(
        sign_ed25519(env["author_kp"].private_key, author_signing_bytes(inner))
    )
    body = json.loads(
        channel_authority_plaintext(
            inner,
            space_id="sp-1",
            epoch=await env["crypto"].get_current_epoch("sp-1"),
            space_seed=env["space_kp"].private_key,
        )
    )
    sig = body["inner"]["authority_sig"]
    body["inner"]["authority_sig"] = ("A" if sig[0] != "A" else "B") + sig[1:]
    epoch, ct = await env["crypto"].encrypt("sp-1", json.dumps(body).encode())
    await _relay(env["inbound"], {"space_id": "sp-1", "epoch": epoch, "payload": ct})
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_wrong_space_seed_sig_dropped(env):
    """An envelope signed by a DIFFERENT seed (not the space's) → drop."""
    other = generate_space_keypair()
    envelope = await _make_envelope(env, space_seed=other.private_key)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_author_self_cert_mismatch_dropped(env):
    """author_pk that doesn't derive to author_user_id → drop."""
    impostor = generate_identity_keypair()
    # Sign correctly with the space seed, but the inner author_pk is the
    # impostor's key while author_user_id stays the real bob.
    envelope = await _make_envelope(env, author_pk=impostor.public_key)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_a_bound_post_id_claimed_by_another_author_is_dropped(env, caplog):
    """v_36: a post id commits to its author. Another household's user can
    sign a valid inner for an id it has seen, but not one bound to itself —
    the claim is dropped, and the real author's post still lands."""
    post_id = mint_owner_bound_id(
        SPACE_POST_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
    )
    eve = generate_identity_keypair()
    eve_user_id = derive_user_id(eve.public_key, "bob")
    squat = await _make_envelope(
        env,
        post_id=post_id,
        author_user_id=eve_user_id,
        author_pk=eve.public_key,
        author_sign_seed=eve.private_key,
    )
    with caplog.at_level(logging.WARNING):
        await _relay(env["inbound"], _frame(squat), gfs_id="g1")
    assert await env["post_repo"].get(post_id) is None
    assert "not bound to" in caplog.text
    genuine = await _make_envelope(env, post_id=post_id)
    await _relay(env["inbound"], _frame(genuine), gfs_id="g1")
    got = await env["post_repo"].get(post_id)
    assert got is not None and got[1].author == env["author_user_id"]


async def test_anchor_derived_author_accepted(env):
    """An author whose ``author_user_id`` derives from a uuid ``identity_anchor``
    (NOT the username) is accepted when the anchor is carried + signed."""
    anchor = "2f3c9d1e4b5a6789abcdef0123456789"
    author_kp = env["author_kp"]
    anchored_user_id = derive_user_id(author_kp.public_key, anchor)
    # Sanity: username derivation would NOT yield this id.
    assert derive_user_id(author_kp.public_key, "bob") != anchored_user_id
    envelope = await _make_envelope(
        env, author_user_id=anchored_user_id, identity_anchor=anchor
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None
    _space_id, post = got
    assert post.author == anchored_user_id
    assert len(env["events"]) == 1


async def test_forged_anchor_dropped(env):
    """A wrong ``identity_anchor`` (user_id no longer derives from it) → drop.
    The anchor is part of the signed bytes, so author_sig also breaks."""
    anchor = "2f3c9d1e4b5a6789abcdef0123456789"
    author_kp = env["author_kp"]
    anchored_user_id = derive_user_id(author_kp.public_key, anchor)
    envelope = await _make_envelope(
        env,
        author_user_id=anchored_user_id,
        identity_anchor="ffffffffffffffffffffffffffffffff",
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_impersonation_no_author_sig_dropped(env):
    """A seed-holder relays an envelope claiming the victim's
    author_user_id/author_pk but carries NO author_sig → DROPPED.

    Self-cert (pk↔user_id) passes — both are public — so without a per-author
    signature this is an impersonation. Must not persist.
    """
    envelope = await _make_envelope(env, omit_author_sig=True)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_impersonation_author_sig_wrong_key_dropped(env):
    """An author_sig signed by a DIFFERENT key than author_pk → DROPPED.

    A malicious seed-holder can't mint a valid author_sig for a victim's pk
    (it lacks the victim's identity seed), so any sig it can produce is over
    its own key and fails verification against the claimed author_pk.
    """
    impostor = generate_identity_keypair()
    # author_pk stays the real bob (self-cert passes), but the sig is made
    # with the impostor's seed — verification against author_pk fails.
    envelope = await _make_envelope(env, author_sign_seed=impostor.private_key)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_malformed_author_sig_dropped(env):
    """A non-base64 / garbage author_sig → DROPPED, no crash."""
    envelope = await _make_envelope(env, omit_author_sig=True)
    # Inject a malformed author_sig into the (already-encrypted) inner: rebuild.
    inner = {
        "post_id": "post-1",
        "author_user_id": env["author_user_id"],
        "author_pk": env["author_kp"].public_key.hex(),
        "author_username": "bob",
        "type": "text",
        "content": "secret space content",
        "created_at": datetime(2026, 6, 10, tzinfo=UTC).isoformat(),
        "origin_instance_id": env["author_origin"],
        "author_sig": "!!!not base64!!!",
    }
    envelope = await _authority_envelope(env, inner)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_valid_author_sig_round_trip_persists(env):
    """An envelope with a valid per-author signature → verified + persisted."""
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None
    assert len(env["events"]) == 1


async def test_tampered_ciphertext_invalid_tag_dropped(env):
    """A base64-valid but TAMPERED payload raises InvalidTag inside
    aead.decrypt — must be caught and dropped gracefully, no exception
    escapes, nothing persisted."""
    envelope = await _make_envelope(env)
    ct = envelope["payload"]
    # The format is "<nonce_b64>:<ct_b64>"; mutate the ct portion.
    head, _, tail = ct.partition(":")
    assert tail, "expected nonce:ct ciphertext shape"
    flipped = ("B" if tail[0] != "B" else "C") + tail[1:]
    envelope["payload"] = f"{head}:{flipped}"
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def test_missing_content_key_dropped_gracefully(env):
    """Envelope references an epoch this household doesn't hold → drop,
    no crash, no persist (subscribers get the key in Phase 5b)."""
    envelope = await _make_envelope(env)
    # Bump the epoch to one with no key.
    envelope["epoch"] = 99
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


async def _lose_key(env) -> tuple[int, bytes]:
    """Drop this household's copy of the current key; return it."""
    epoch, raw = await env["crypto"].export_current_key("sp-1")
    await env["db"].enqueue("DELETE FROM space_keys WHERE space_id='sp-1'")
    await env["db"].fetchone("SELECT 1")
    return epoch, raw


async def test_a_frame_under_a_missing_key_is_held_and_lands_once_it_comes(env):
    """#5b: a frame that beats its key is held (nothing is asked for — the
    key arrives by federation) and lands when the key does."""
    envelope = await _make_envelope(env)
    epoch, raw = await _lose_key(env)
    pending = PendingDecryptsCache(bus=env["bus"])
    env["inbound"].attach_key_wait(pending)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert len(pending) == 1

    await env["crypto"].import_key("sp-1", epoch, raw)
    await env["bus"].publish(SpaceContentKeyImported(space_id="sp-1", epoch=epoch))
    assert await env["post_repo"].get("post-1") is not None
    assert len(env["events"]) == 1


async def test_a_missing_key_older_than_ours_is_not_held(env):
    """A rekey delivers the CURRENT key, so an older epoch we lack would
    never come; and the frame epoch is plaintext, so holding such frames
    would let a relay fill the hold."""
    envelope = await _make_envelope(env)
    old_epoch = envelope["epoch"]
    await env["crypto"].rotate_epoch("sp-1")
    await env["db"].enqueue(
        "DELETE FROM space_keys WHERE space_id='sp-1' AND epoch=?", (old_epoch,)
    )
    await env["db"].fetchone("SELECT 1")
    pending = PendingDecryptsCache(bus=env["bus"])
    env["inbound"].attach_key_wait(pending)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert len(pending) == 0


async def test_a_frame_far_ahead_of_our_key_is_not_held(env):
    """The frame epoch is plaintext: a frame claiming an epoch far past the
    next rekey would only crowd genuine waiting frames out of the hold."""
    envelope = await _make_envelope(env)
    held = await env["crypto"].get_current_epoch("sp-1")
    pending = PendingDecryptsCache(bus=env["bus"])
    env["inbound"].attach_key_wait(pending)
    far = {**envelope, "epoch": held + KEY_WAIT_MAX_AHEAD + 1}
    await _relay(env["inbound"], far)
    assert len(pending) == 0
    near = {**envelope, "epoch": held + KEY_WAIT_MAX_AHEAD}
    await _relay(env["inbound"], near)
    assert len(pending) == 1


async def test_without_a_key_wait_a_missing_key_still_drops(env):
    envelope = await _make_envelope(env)
    await _lose_key(env)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None


async def test_unknown_local_space_dropped(env):
    """An envelope for a space we don't mirror locally → drop (no pubkey
    to verify against, no key to decrypt)."""
    envelope = {"space_id": "sp-unknown", "epoch": 0, "payload": "x:y"}
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert env["events"] == []


async def test_cross_space_inner_dropped(env):
    """A relayed envelope for space "sp-1" whose decrypted inner is validly
    signed for a DIFFERENT space ("sp-other") → cross-space injection. The
    subscriber drops it (post not persisted, no event published) — the inner's
    signed ``space_id`` must equal the outer envelope ``space_id``."""
    # Build an inner author-signed for "sp-other" (a valid, self-certifying
    # author sig — only the space_id differs from the envelope below).
    inner = {
        "post_id": "post-1",
        "space_id": "sp-other",
        "author_user_id": env["author_user_id"],
        "author_pk": env["author_kp"].public_key.hex(),
        "author_username": "bob",
        "type": "text",
        "content": "secret space content",
        "created_at": datetime(2026, 6, 10, tzinfo=UTC).isoformat(),
        "origin_instance_id": env["author_origin"],
    }
    inner["author_sig"] = b64url_encode(
        sign_ed25519(env["author_kp"].private_key, author_signing_bytes(inner))
    )
    # Encrypt + authority-sign under the OUTER space ("sp-1").
    envelope = await _authority_envelope(env, inner)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


# ── Identity-free GFS fan-out (the GFS never sees which household relayed) ──


def _anonymous_frame(envelope: dict) -> dict:
    return envelope


async def test_frame_without_from_instance_uses_inner_origin(env):
    """A four-key frame (no ``from_instance``) is processed normally and the
    published origin comes from the encrypted, authority-signed inner."""
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _anonymous_frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None
    assert got[1].content == "secret space content"
    assert len(env["events"]) == 1
    assert env["events"][0].origin_instance_id == env["author_origin"]


async def test_spoofed_outer_from_instance_is_ignored(env, caplog):
    """A legacy/hostile frame whose outer ``from_instance`` names a victim must
    never become the attribution — the inner wins and the spoofed value lands
    in no stored field and no log record."""
    caplog.set_level(logging.DEBUG, logger="socialhome")
    envelope = await _make_envelope(env)
    frame = _anonymous_frame(envelope)
    frame["from_instance"] = "victim.home"
    await _relay(env["inbound"], frame, gfs_id="g1")

    got = await env["post_repo"].get("post-1")
    assert got is not None
    assert len(env["events"]) == 1
    assert env["events"][0].origin_instance_id == env["author_origin"]
    assert "victim.home" not in repr(got)
    leaked = [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("socialhome") and "victim.home" in r.getMessage()
    ]
    assert leaked == []


async def test_self_echo_dropped_before_any_write(env, caplog):
    """The GFS no longer excludes the publisher from its own fan-out, so our
    own post comes back to us. An inner origin equal to our own instance id is
    dropped at DEBUG before any persist."""
    caplog.set_level(logging.DEBUG, logger="socialhome")
    inner = {
        "post_id": "post-echo",
        "space_id": "sp-1",
        "author_user_id": env["author_user_id"],
        "author_pk": env["author_kp"].public_key.hex(),
        "author_username": "bob",
        "type": "text",
        "content": "our own post, echoed back",
        "created_at": datetime(2026, 6, 10, tzinfo=UTC).isoformat(),
        "origin_instance_id": env["own_iid"],
    }
    inner["author_sig"] = b64url_encode(
        sign_ed25519(env["author_kp"].private_key, author_signing_bytes(inner))
    )
    envelope = await _authority_envelope(env, inner)

    await _relay(env["inbound"], _anonymous_frame(envelope), gfs_id="g1")

    assert await env["post_repo"].get("post-echo") is None
    assert env["events"] == []
    noisy = [
        r
        for r in caplog.records
        if r.name.startswith("socialhome") and r.levelno > logging.DEBUG
    ]
    assert noisy == []


_CARD = {
    "url": "https://example.com/a",
    "title": "Card",
    "description": "Desc",
    "site_name": None,
    "thumbnail_url": "api/media/lp.webp",
}


async def test_relayed_link_preview_kept_when_author_signed(env):
    """The card counts under the author's signature; its picture reaches a
    GFS reader only through a signed descriptor — without one the card
    shows without its picture (never a same-named file of ours)."""
    envelope = await _make_envelope(env, link_preview=_CARD)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    _, post = await env["post_repo"].get("post-1")
    assert post.link_preview is not None
    assert post.link_preview.title == "Card"
    assert post.link_preview.thumbnail_url is None


async def test_a_relayed_cards_described_picture_takes_its_gfs_name(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    envelope = await _make_envelope(
        env, link_preview=_CARD, media_refs={"lp.webp": _REFS_A["p.webp"]}
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    _, post = await env["post_repo"].get("post-1")
    assert post.link_preview is not None
    assert post.link_preview.thumbnail_url == "api/media/sg-lp.webp"


async def test_relayed_link_preview_altered_by_relayer_dropped(env):
    envelope = await _make_envelope(
        env,
        link_preview=_CARD,
        tamper_preview={**_CARD, "url": "https://evil.example/"},
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None  # the post still lands
    assert got[1].link_preview is None


async def test_relayed_link_preview_unknown_suite_dropped(env, caplog):
    envelope = await _make_envelope(env, link_preview=_CARD, preview_suite="future")
    with caplog.at_level("WARNING"):
        await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    got = await env["post_repo"].get("post-1")
    assert got is not None and got[1].link_preview is None
    assert "link preview dropped" in caplog.text


@pytest.mark.parametrize("reason", [None, "dissolved"])
async def test_a_relayed_post_into_an_archived_space_is_dropped(env, reason):
    """An archived space is a read-only snapshot on every inbound door; the
    relay frame names no household, so not even the host is exempt."""
    await env["space_repo"].set_archived("sp-1", True, reason=reason)
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []


# ── v_44: a relayed post signed by a retired authority key ─────────────


async def test_old_key_post_is_refused_after_a_rotation(env):
    """Spec §8.5: once the pin moved to K2, a K1-signed relayed post is
    refused."""
    k1_seed = env["space_kp"].private_key
    k2 = generate_space_keypair()
    await env["space_repo"].adopt_authority_key("sp-1", k2.public_key.hex(), 1)
    await _relay(env["inbound"], _frame(await _make_envelope(env, space_seed=k1_seed)))
    assert await env["post_repo"].get("post-1") is None


# ─── v_49: a relayed item's writer cert is verified when present ────────


async def _cert(env, *, users: object = "author", **over):
    """A cert for the author household — v2 (user-bound to the author) by
    default; ``users=None`` gives a v1 cert, a list binds those users."""
    kw = {
        "space_seed": env["space_kp"].private_key,
        "space_id": "sp-1",
        "epoch": await env["crypto"].get_current_epoch("sp-1"),
        "instance_pk": env["author_kp"].public_key,
        "scope": "write",
    }
    kw.update(over)
    cert = sign_writer_cert(**kw)
    if users is not None:
        cert = bind_writer_users(
            cert,
            space_seed=kw["space_seed"],
            user_ids=[env["author_user_id"]] if users == "author" else users,
        )
    return cert.to_wire()


async def test_relayed_post_with_a_valid_writer_cert_is_accepted(env):
    envelope = await _make_envelope(env, writer_cert=await _cert(env))
    await _relay(env["inbound"], _frame(envelope))
    assert await env["post_repo"].get("post-1") is not None


@pytest.mark.parametrize(
    "case", ["forged", "old_epoch", "other_space", "other_household", "comment"]
)
async def test_relayed_post_with_a_bad_writer_cert_is_dropped(env, case, caplog):
    over: dict = {
        "forged": {"space_seed": generate_space_keypair().private_key},
        "old_epoch": {"epoch": 0},
        "other_space": {"space_id": "sp-2"},
        "other_household": {"instance_pk": generate_identity_keypair().public_key},
        "comment": {"scope": "comment"},
    }[case]
    if case == "old_epoch":
        await env["crypto"].rotate_epoch("sp-1")
    envelope = await _make_envelope(env, writer_cert=await _cert(env, **over))
    with caplog.at_level(logging.WARNING):
        await _relay(env["inbound"], _frame(envelope))
    assert await env["post_repo"].get("post-1") is None
    assert env["events"] == []
    assert "writer cert" in caplog.text


async def test_relayed_post_with_a_malformed_writer_cert_is_dropped(env, caplog):
    envelope = await _make_envelope(env, writer_cert={"cert_suite": "ed25519"})
    with caplog.at_level(logging.WARNING):
        await _relay(env["inbound"], _frame(envelope))
    assert await env["post_repo"].get("post-1") is None


async def test_relayed_post_without_a_cert_keeps_todays_path(env):
    """Pre-v49 author: no cert → accepted on the authority signature."""
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _frame(envelope))
    assert await env["post_repo"].get("post-1") is not None


# ─── v_49: member-published ``space_item`` frames (trusted mode) ────────


@pytest.fixture
async def item_env(env):
    """``env`` (the writer-cert service is attached there)."""
    return env


def _signed_inner(
    env,
    *,
    post_id="post-1",
    space_id="sp-1",
    origin=None,
    item_type="post",
    target=None,
):
    origin = origin or env["author_origin"]
    inner = {
        "post_id": post_id,
        "space_id": space_id,
        "author_user_id": env["author_user_id"],
        "author_pk": env["author_kp"].public_key.hex(),
        "author_username": "bob",
        "type": "text",
        "content": "member-published content",
        "created_at": datetime(2026, 6, 10, tzinfo=UTC).isoformat(),
        "origin_instance_id": origin,
    }
    if item_type is not None:
        inner["item_type"] = item_type
        inner["item_target"] = target or post_id
    inner["author_sig"] = b64url_encode(
        sign_ed25519(env["author_kp"].private_key, author_signing_bytes(inner))
    )
    return inner


def _v1(cert: dict) -> dict:
    return {
        k: v
        for k, v in cert.items()
        if k not in ("writer_user_ids", "users_sig", "users_sig_suite")
    }


async def _item_frame(
    env,
    *,
    inner: dict | None = None,
    cert: dict | None = None,
    frame_cert: dict | None = None,
    item_type: str = "post",
    epoch: int | None = None,
    plaintext: bytes | None = None,
    payload_suite: str | None = None,
) -> dict:
    inner = dict(inner if inner is not None else _signed_inner(env))
    cert = cert if cert is not None else await _cert(env)
    inner["writer_cert"] = cert
    body = {"item_type": item_type, "inner": inner}
    if plaintext is None:
        plaintext = (
            # What a compressing pre-P7 publisher sealed: zlib bytes.
            zlib.compress(json.dumps(body).encode(), 9)
            if payload_suite in ("zlib1", "zlib1+dict1")
            else json.dumps(body).encode()
        )
    sealed_epoch, ct = await env["crypto"].encrypt("sp-1", plaintext)
    frame = {
        "type": "relay",
        "space_id": "sp-1",
        "event_type": "space_item",
        "epoch": sealed_epoch if epoch is None else epoch,
        "payload": ct,
    }
    if frame_cert is not None:
        # An older GFS still forwarding an identified publish's v1 cert.
        frame["writer_cert"] = frame_cert
    if payload_suite is not None:
        frame["payload_suite"] = payload_suite
    return frame


async def test_a_member_published_post_with_a_valid_cert_is_persisted(item_env):
    await _relay(item_env["inbound"], await _item_frame(item_env))
    got = await item_env["post_repo"].get("post-1")
    assert got is not None
    space_id, post = got
    assert (space_id, post.content) == ("sp-1", "member-published content")
    assert item_env["events"][0].origin_instance_id == item_env["author_origin"]


async def test_a_member_item_without_the_frame_cert_is_persisted(item_env):
    """The frame never carries a cert (v_90): the inner cert gets every
    check and is the one that counts."""
    frame = await _item_frame(item_env)
    assert "writer_cert" not in frame
    await _relay(item_env["inbound"], frame)
    got = await item_env["post_repo"].get("post-1")
    assert got is not None and got[1].content == "member-published content"


@pytest.mark.security
async def test_without_the_frame_cert_a_bad_inner_cert_still_drops(item_env):
    frame = await _item_frame(item_env, cert=await _cert(item_env, scope="comment"))
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


@pytest.mark.parametrize("suite", ["zlib1", "zlib1+dict1"])
async def test_a_compressed_item_on_the_channel_is_never_opened(item_env, suite):
    """A channel carries JSON only (the frame names no suite): compressed
    bytes are not inflated and the item is dropped."""
    await _relay(item_env["inbound"], await _item_frame(item_env, payload_suite=suite))
    assert await item_env["post_repo"].get("post-1") is None


async def test_a_duplicate_of_the_federated_copy_is_dropped(item_env):
    frame = await _item_frame(item_env)
    await _relay(item_env["inbound"], frame)
    await _relay(item_env["inbound"], frame)
    assert len(item_env["events"]) == 1


async def test_our_own_echo_is_dropped(item_env):
    frame = await _item_frame(item_env, inner=_signed_inner(item_env, origin="us.home"))
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


@pytest.mark.parametrize(
    "case", ["forged", "other_space", "other_household", "comment_scope"]
)
async def test_a_bad_cert_drops_the_item(item_env, case, caplog):
    over: dict = {
        "forged": {"space_seed": generate_space_keypair().private_key},
        "other_space": {"space_id": "sp-2"},
        "other_household": {"instance_pk": generate_identity_keypair().public_key},
        # The GFS can only require ``comment``: the real type (a post) needs
        # ``write``, enforced here.
        "comment_scope": {"scope": "comment"},
    }[case]
    frame = await _item_frame(item_env, cert=await _cert(item_env, **over))
    with caplog.at_level(logging.WARNING):
        await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


async def test_a_stale_epoch_is_dropped_by_the_freshness_gate(item_env, caplog):
    old_epoch = await item_env["crypto"].get_current_epoch("sp-1")
    old_cert = await _cert(item_env)
    inner = dict(_signed_inner(item_env))
    inner["writer_cert"] = old_cert
    _e, ct = await item_env["crypto"].encrypt(
        "sp-1", json.dumps({"item_type": "post", "inner": inner}).encode()
    )
    # Two rotations later the old epoch is no longer open (not even the grace).
    await item_env["crypto"].rotate_epoch("sp-1")
    await item_env["crypto"].rotate_epoch("sp-1")
    frame = {
        "type": "relay",
        "space_id": "sp-1",
        "event_type": "space_item",
        "epoch": old_epoch,
        "writer_cert": _v1(old_cert),
        "payload": ct,
    }
    with caplog.at_level(logging.WARNING):
        await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None
    assert "no longer open" in caplog.text


async def test_an_outer_frame_cert_is_ignored_the_inner_one_decides(item_env):
    """An older GFS may still put a cert on the frame: it is never trusted or
    compared — the inner cert alone decides (here it is valid)."""
    other = await _cert(item_env, issued_at=1)
    frame = await _item_frame(item_env, frame_cert=_v1(other))
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is not None


@pytest.mark.security
async def test_a_valid_outer_frame_cert_never_rescues_a_bad_inner_one(item_env):
    frame = await _item_frame(
        item_env,
        cert=await _cert(item_env, scope="comment"),
        frame_cert=_v1(await _cert(item_env)),
    )
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


async def test_a_forged_author_signature_is_dropped(item_env):
    inner = _signed_inner(item_env)
    inner["content"] = "edited after signing"
    await _relay(item_env["inbound"], await _item_frame(item_env, inner=inner))
    assert await item_env["post_repo"].get("post-1") is None


async def test_an_inner_for_another_space_is_dropped(item_env):
    inner = _signed_inner(item_env, space_id="sp-2")
    await _relay(item_env["inbound"], await _item_frame(item_env, inner=inner))
    assert await item_env["post_repo"].get("post-1") is None


async def test_an_owner_bound_id_claimed_by_another_author_is_dropped(item_env):
    """A household can't announce a post id bound to someone else's user."""
    other_user = derive_user_id(generate_identity_keypair().public_key, "eve")
    bound = mint_owner_bound_id(
        SPACE_POST_KIND, space_id="sp-1", owner_user_id=other_user
    )
    inner = _signed_inner(item_env, post_id=bound)
    await _relay(item_env["inbound"], await _item_frame(item_env, inner=inner))
    assert await item_env["post_repo"].get(bound) is None


async def test_an_owner_bound_id_of_the_author_is_accepted(item_env):
    bound = mint_owner_bound_id(
        SPACE_POST_KIND, space_id="sp-1", owner_user_id=item_env["author_user_id"]
    )
    inner = _signed_inner(item_env, post_id=bound)
    await _relay(item_env["inbound"], await _item_frame(item_env, inner=inner))
    assert await item_env["post_repo"].get(bound) is not None


@pytest.mark.parametrize(
    "plaintext",
    [
        b"not json",
        b"[1]",
        json.dumps({"item_type": "comment", "inner": {}}).encode(),
        json.dumps({"item_type": "post", "inner": "x"}).encode(),
    ],
)
async def test_an_unsupported_or_malformed_item_is_dropped(item_env, plaintext):
    await _relay(item_env["inbound"], await _item_frame(item_env, plaintext=plaintext))
    assert item_env["events"] == []


async def test_a_malformed_frame_is_dropped(item_env):
    await item_env["inbound"].handle_channel_item("sp-1", epoch=-1, payload="")
    assert item_env["events"] == []


async def test_an_undecryptable_item_is_dropped(item_env):
    frame = await _item_frame(item_env)
    frame["epoch"] = 999
    await _relay(item_env["inbound"], frame)
    assert item_env["events"] == []


async def test_an_item_for_an_unknown_space_is_dropped(item_env):
    frame = await _item_frame(item_env)
    frame["space_id"] = "sp-unknown"
    await _relay(item_env["inbound"], frame)
    assert item_env["events"] == []


async def test_without_the_cert_service_nothing_is_persisted(env):
    frame = {
        "type": "relay",
        "space_id": "sp-1",
        "event_type": "space_item",
        "epoch": 0,
        "writer_cert": await _cert(env),
        "payload": "x",
    }
    await _relay(env["inbound"], frame)
    assert env["events"] == []


# ─── v_49 v2: user binding, bound item type, origin, access levels ──────


async def test_a_v1_cert_without_a_user_binding_is_refused(item_env):
    frame = await _item_frame(item_env, cert=await _cert(item_env, users=None))
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


async def test_an_author_outside_the_cert_binding_is_refused(item_env):
    """P3: the household holds a write cert, but its binding does not name
    this author (no seat, kicked, banned, or a follower-only user)."""
    frame = await _item_frame(
        item_env, cert=await _cert(item_env, users=["someone-else"])
    )
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


@pytest.mark.parametrize(
    ("item_type", "target"),
    [(None, None), ("comment", None), ("post", "another-post")],
)
async def test_the_item_type_and_target_must_be_author_bound(
    item_env, item_type, target
):
    """A signed post can't be re-wrapped as another type (or for another
    target) by anybody holding the content key."""
    inner = _signed_inner(item_env, item_type=item_type, target=target)
    await _relay(item_env["inbound"], await _item_frame(item_env, inner=inner))
    assert await item_env["post_repo"].get("post-1") is None


async def test_an_origin_not_derived_from_the_author_key_is_refused(item_env):
    """P4: a signed inner can't be credited to another household."""
    inner = _signed_inner(item_env, origin="victim.home")
    await _relay(item_env["inbound"], await _item_frame(item_env, inner=inner))
    assert item_env["events"] == []


async def test_the_host_relay_path_also_binds_the_origin(env):
    envelope = await _make_envelope(env)
    inner = await _decrypted_inner(env, envelope)
    assert inner["origin_instance_id"] == env["author_origin"]
    bad = dict(inner, origin_instance_id="victim.home")
    bad["author_sig"] = b64url_encode(
        sign_ed25519(env["author_kp"].private_key, author_signing_bytes(bad))
    )
    await _relay(env["inbound"], await _authority_envelope(env, bad))
    assert env["events"] == []


class _Access:
    def __init__(self, admits: bool) -> None:
        self.admits = admits
        self.calls: list[dict] = []

    async def item_access_admits(self, **kw):
        self.calls.append(kw)
        return self.admits


async def _seat_us(env, role: str) -> None:
    await env["db"].enqueue(
        "INSERT OR IGNORE INTO users(username, user_id, display_name)"
        " VALUES('us', 'us-user', 'Us')"
    )
    await env["space_repo"].save_member(
        SpaceMember(space_id="sp-1", user_id="us-user", role=role, joined_at="x")
    )


@pytest.mark.parametrize("level", ["admin_only", "moderated"])
async def test_a_member_household_applies_the_posts_access_level(item_env, level):
    """P1 / P2 defence in depth: a member household (it holds the roster
    and the levels) refuses a member-published post its own rules refuse."""
    await _seat_us(item_env, "member")
    access = _Access(False)
    item_env["inbound"].attach_authorship(access)
    await _relay(item_env["inbound"], await _item_frame(item_env))
    assert await item_env["post_repo"].get("post-1") is None
    assert access.calls[0] == {
        "origin_instance_id": item_env["author_origin"],
        "space_id": "sp-1",
        "feature": "posts",
        "author_user_id": item_env["author_user_id"],
    }


async def test_a_member_household_admits_what_its_rules_admit(item_env):
    await _seat_us(item_env, "member")
    item_env["inbound"].attach_authorship(_Access(True))
    await _relay(item_env["inbound"], await _item_frame(item_env))
    assert await item_env["post_repo"].get("post-1") is not None


async def test_a_follower_household_relies_on_the_cert_alone(item_env):
    """A follower holds no roster: the access check is not asked."""
    await _seat_us(item_env, "subscriber")
    access = _Access(False)
    item_env["inbound"].attach_authorship(access)
    await _relay(item_env["inbound"], await _item_frame(item_env))
    assert await item_env["post_repo"].get("post-1") is not None
    assert access.calls == []


async def test_the_hosts_mirrored_people_do_not_make_us_a_member_household(
    item_env,
):
    """``space_members`` may also hold the host's people, mirrored by the
    §25.6 ``members`` sync (no ``users`` row here). They are not a writer
    seat of ours: a household whose own people only follow still relies on
    the cert alone."""
    await _seat_us(item_env, "subscriber")
    await item_env["space_repo"].save_member(
        SpaceMember(
            space_id="sp-1", user_id="u-host-owner", role="owner", joined_at="x"
        )
    )
    access = _Access(False)
    item_env["inbound"].attach_authorship(access)
    await _relay(item_env["inbound"], await _item_frame(item_env))
    assert await item_env["post_repo"].get("post-1") is not None
    assert access.calls == []


# ─── v_49 PR 3: post edits and generic items over the member relay ──────


def _now_iso(seconds: float = 0) -> str:
    from datetime import timedelta

    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


def _signed_edit(env, *, content: str, edited_at: str, post_id: str = "post-1"):
    inner = _signed_inner(env, post_id=post_id, item_type="post_edit")
    inner = {k: v for k, v in inner.items() if k != "author_sig"}
    inner["content"] = content
    inner["edited_at"] = edited_at
    inner["author_sig"] = b64url_encode(
        sign_ed25519(env["author_kp"].private_key, author_signing_bytes(inner))
    )
    return inner


async def test_the_author_edits_their_post_over_the_relay(item_env):
    await _relay(item_env["inbound"], await _item_frame(item_env))
    frame = await _item_frame(
        item_env,
        inner=_signed_edit(item_env, content="edited", edited_at=_now_iso(-10)),
        item_type="post_edit",
    )
    await _relay(item_env["inbound"], frame)
    _sid, post = await item_env["post_repo"].get("post-1")
    assert post.content == "edited"
    assert post.edited_at is not None


async def test_out_of_order_post_edits_keep_the_newest(item_env):
    await _relay(item_env["inbound"], await _item_frame(item_env))
    for content, at in (("newer", -5), ("older", -50)):
        await _relay(
            item_env["inbound"],
            await _item_frame(
                item_env,
                inner=_signed_edit(item_env, content=content, edited_at=_now_iso(at)),
                item_type="post_edit",
            ),
        )
    assert (await item_env["post_repo"].get("post-1"))[1].content == "newer"


async def test_a_post_edit_before_its_create_is_the_post_at_its_newest_content(
    item_env,
):
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env,
            inner=_signed_edit(item_env, content="edited", edited_at=_now_iso(-5)),
            item_type="post_edit",
        ),
    )
    # The create lands afterwards and is a duplicate.
    await _relay(item_env["inbound"], await _item_frame(item_env))
    _sid, post = await item_env["post_repo"].get("post-1")
    assert post.content == "edited"
    assert len(item_env["events"]) == 1


async def test_a_post_edit_never_resurrects_a_deleted_post(item_env):
    await _relay(item_env["inbound"], await _item_frame(item_env))
    await item_env["post_repo"].soft_delete("post-1", space_id="sp-1")
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env,
            inner=_signed_edit(item_env, content="back", edited_at=_now_iso()),
            item_type="post_edit",
        ),
    )
    _sid, post = await item_env["post_repo"].get("post-1")
    assert post.deleted and post.content is None


async def test_a_post_edit_by_someone_else_is_refused(item_env):
    """The stored post belongs to another author: the edit's signer, even
    with a valid cert of its own, may not change it."""
    from socialhome.domain.post import Post, PostType

    await item_env["post_repo"].save(
        "sp-1",
        Post(
            id="post-1",
            author="someone-else",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="theirs",
        ),
    )
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env,
            inner=_signed_edit(item_env, content="hijack", edited_at=_now_iso()),
            item_type="post_edit",
        ),
    )
    assert (await item_env["post_repo"].get("post-1"))[1].content == "theirs"


async def test_a_comment_scope_cert_cannot_edit_a_post(item_env):
    await _relay(item_env["inbound"], await _item_frame(item_env))
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env,
            inner=_signed_edit(item_env, content="edited", edited_at=_now_iso()),
            cert=await _cert(item_env, scope="comment"),
            item_type="post_edit",
        ),
    )
    assert (await item_env["post_repo"].get("post-1"))[1].content == (
        "member-published content"
    )


async def test_a_post_edit_without_a_stamp_is_refused(item_env):
    await _relay(item_env["inbound"], await _item_frame(item_env))
    inner = _signed_inner(item_env, item_type="post_edit")
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=inner, item_type="post_edit"),
    )
    assert (await item_env["post_repo"].get("post-1"))[1].edited_at is None


async def test_a_signed_post_cannot_be_rewrapped_as_an_edit(item_env):
    """A post inner (``item_type: post``) inside a ``post_edit`` wrapper."""
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env, inner=_signed_inner(item_env), item_type="post_edit"
        ),
    )
    assert await item_env["post_repo"].get("post-1") is None


def _generic(env, item_type: str, target: str, post_id: str, **kw) -> dict:
    from socialhome.services.space_item_author import build_signed_item_inner

    return build_signed_item_inner(
        item_type=item_type,
        item_target=target,
        space_id=kw.pop("space_id", "sp-1"),
        post_id=post_id,
        author_user_id=env["author_user_id"],
        author_username="bob",
        author_pk=env["author_kp"].public_key,
        author_identity_seed=env["author_kp"].private_key,
        origin_instance_id=kw.pop("origin", env["author_origin"]),
        ts=kw.pop("ts", _now_iso(-1)),
        **kw,
    )


async def _seed_post(env) -> str:
    bound = mint_owner_bound_id(
        SPACE_POST_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
    )
    await _relay(
        env["inbound"], await _item_frame(env, inner=_signed_inner(env, post_id=bound))
    )
    return bound


def _comment_id(env) -> str:
    from socialhome.federation.owner_bound_id import SPACE_COMMENT_KIND

    return mint_owner_bound_id(
        SPACE_COMMENT_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
    )


async def test_a_member_published_comment_is_persisted(item_env):
    post_id = await _seed_post(item_env)
    cid = _comment_id(item_env)
    inner = _generic(
        item_env, "comment", cid, post_id, comment_type="text", content="nice"
    )
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env,
            inner=inner,
            cert=await _cert(item_env, scope="comment"),
            item_type="comment",
        ),
    )
    got = await item_env["post_repo"].get_comment(cid)
    assert got is not None and got.content == "nice"


@pytest.mark.parametrize(
    "case", ["rewrap", "forged", "other_space", "origin", "post_shape", "suite"]
)
async def test_a_generic_item_is_refused_unless_signed_for_what_it_is(item_env, case):
    post_id = await _seed_post(item_env)
    cid = _comment_id(item_env)
    inner = _generic(
        item_env, "comment", cid, post_id, comment_type="text", content="nice"
    )
    item_type = "comment"
    if case == "rewrap":
        item_type = "comment_edit"  # signed as a comment
    elif case == "forged":
        inner["content"] = "changed after signing"
    elif case == "other_space":
        inner = _generic(
            item_env,
            "comment",
            cid,
            post_id,
            space_id="sp-2",
            comment_type="text",
            content="x",
        )
    elif case == "origin":
        inner = _generic(
            item_env,
            "comment",
            cid,
            post_id,
            origin="victim.home",
            comment_type="text",
            content="x",
        )
    elif case == "post_shape":
        item_type = "post_delete"
        inner = _signed_inner(item_env, post_id=post_id, item_type="post_delete")
    elif case == "suite":
        inner["author_sig_suite"] = "mldsa65"
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=inner, item_type=item_type),
    )
    assert await item_env["post_repo"].get_comment(cid) is None
    assert not (await item_env["post_repo"].get(post_id))[1].deleted


async def test_a_post_delete_needs_a_write_cert(item_env):
    post_id = await _seed_post(item_env)
    inner = _generic(item_env, "post_delete", post_id, post_id)
    await _relay(
        item_env["inbound"],
        await _item_frame(
            item_env,
            inner=inner,
            cert=await _cert(item_env, scope="comment"),
            item_type="post_delete",
        ),
    )
    assert not (await item_env["post_repo"].get(post_id))[1].deleted
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=inner, item_type="post_delete"),
    )
    assert (await item_env["post_repo"].get(post_id))[1].deleted


async def test_a_member_published_delete_is_refused_at_a_stale_epoch(item_env):
    post_id = await _seed_post(item_env)
    old_epoch = await item_env["crypto"].get_current_epoch("sp-1")
    old_cert = await _cert(item_env)
    inner = dict(_generic(item_env, "post_delete", post_id, post_id))
    inner["writer_cert"] = old_cert
    _e, ct = await item_env["crypto"].encrypt(
        "sp-1", json.dumps({"item_type": "post_delete", "inner": inner}).encode()
    )
    await item_env["crypto"].rotate_epoch("sp-1")
    await item_env["crypto"].rotate_epoch("sp-1")
    await _relay(
        item_env["inbound"],
        {
            "type": "relay",
            "space_id": "sp-1",
            "event_type": "space_item",
            "epoch": old_epoch,
            "writer_cert": _v1(old_cert),
            "payload": ct,
        },
    )
    assert not (await item_env["post_repo"].get(post_id))[1].deleted


async def test_a_member_household_hands_its_roster_view_to_the_applier(item_env):
    await _seat_us(item_env, "member")

    class _Seat(_Access):
        async def item_seat_admits(self, **kw):
            self.calls.append(kw)
            return False

    access = _Seat(True)
    item_env["inbound"].attach_authorship(access)
    post_id = await _seed_post(item_env)
    cid = _comment_id(item_env)
    inner = _generic(
        item_env, "comment", cid, post_id, comment_type="text", content="nice"
    )
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=inner, item_type="comment"),
    )
    assert await item_env["post_repo"].get_comment(cid) is None
    assert access.calls[-1]["subscriber_ok"] is False


# ── Strict-mode frames (v_50): no plaintext cert ─────────────────────────


def _strict(frame: dict) -> dict:
    """A strict-mode fan-out frame: the GFS relays no cert at all."""
    return {k: v for k, v in frame.items() if k != "writer_cert"}


async def test_a_strict_frame_takes_its_cert_from_inside_the_ciphertext(item_env):
    await _relay(item_env["inbound"], _strict(await _item_frame(item_env)))
    got = await item_env["post_repo"].get("post-1")
    assert got is not None and got[1].content == "member-published content"


@pytest.mark.parametrize(
    "case", ["forged", "other_space", "other_household", "comment_scope"]
)
async def test_a_strict_frame_runs_every_cert_check(item_env, case):
    over: dict = {
        "forged": {"space_seed": generate_space_keypair().private_key},
        "other_space": {"space_id": "sp-2"},
        "other_household": {"instance_pk": generate_identity_keypair().public_key},
        "comment_scope": {"scope": "comment"},
    }[case]
    frame = _strict(await _item_frame(item_env, cert=await _cert(item_env, **over)))
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


async def test_a_strict_frame_without_an_inner_cert_is_dropped(item_env):
    inner = dict(_signed_inner(item_env))
    _e, ct = await item_env["crypto"].encrypt(
        "sp-1", json.dumps({"item_type": "post", "inner": inner}).encode()
    )
    frame = {
        "type": "relay",
        "space_id": "sp-1",
        "event_type": "space_item",
        "epoch": _e,
        "payload": ct,
    }
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


async def test_a_strict_frame_needs_the_user_binding(item_env):
    cert = await _cert(item_env)
    frame = _strict(await _item_frame(item_env, cert=_v1(cert)))
    await _relay(item_env["inbound"], frame)
    assert await item_env["post_repo"].get("post-1") is None


# ── Private-space channel items (v_51) ───────────────────────────────────


async def test_a_channel_item_gets_the_strict_frame_checks(item_env):
    """The channel frame names no space; the household maps it locally and
    the item then passes exactly the strict-frame checks."""
    frame = _strict(await _item_frame(item_env))
    await item_env["inbound"].handle_channel_item(
        "sp-1", epoch=frame["epoch"], payload=frame["payload"]
    )
    got = await item_env["post_repo"].get("post-1")
    assert got is not None and got[1].content == "member-published content"


async def test_a_channel_item_mapped_to_another_space_is_dropped(item_env):
    """A channel item lands only in the space its channel maps to: under any
    other space id it neither decrypts nor matches the inner's signed
    ``space_id``."""
    frame = _strict(await _item_frame(item_env))
    await item_env["inbound"].handle_channel_item(
        "sp-other", epoch=frame["epoch"], payload=frame["payload"]
    )
    assert await item_env["post_repo"].get("post-1") is None


@pytest.mark.parametrize("case", ["forged", "other_household"])
async def test_a_channel_item_runs_every_cert_check(item_env, case):
    over: dict = {
        "forged": {"space_seed": generate_space_keypair().private_key},
        "other_household": {"instance_pk": generate_identity_keypair().public_key},
    }[case]
    frame = _strict(await _item_frame(item_env, cert=await _cert(item_env, **over)))
    await item_env["inbound"].handle_channel_item(
        "sp-1", epoch=frame["epoch"], payload=frame["payload"]
    )
    assert await item_env["post_repo"].get("post-1") is None


# ─── Authority-only notices: removals and approved posts ────────────────


async def _authority_envelope(
    env, inner: dict, *, space_id: str = "sp-1", space_seed: bytes | None = None
) -> dict:
    """An authority item over ``inner`` on the space's channel (padded, as
    the seed holder sends it)."""
    plain = channel_authority_plaintext(
        inner,
        space_id=space_id,
        epoch=await env["crypto"].get_current_epoch(space_id),
        space_seed=space_seed
        if space_seed is not None
        else env["space_kp"].private_key,
    )
    epoch, ct = await env["crypto"].encrypt(space_id, plain)
    return {"space_id": space_id, "epoch": epoch, "payload": ct}


async def _held_post(env, post_id: str = "post-held", *, space_id: str = "sp-1"):
    await env["post_repo"].save(
        space_id,
        Post(
            id=post_id,
            author=env["author_user_id"],
            type=PostType.TEXT,
            content="visible words",
            created_at=datetime(2026, 6, 10, tzinfo=UTC),
        ),
    )


def _removal(
    target: str, item_id: str, post_id: str, space_id="sp-1", author: str = ""
) -> dict:
    return AuthorityRemoval(
        space_id=space_id,
        target=target,
        item_id=item_id,
        post_id=post_id,
        author_user_id=author,
    ).to_inner()


def _record(env, event_type):
    seen: list = []

    async def _rec(e):
        seen.append(e)

    env["bus"].subscribe(event_type, _rec)
    return seen


async def test_a_removal_soft_deletes_a_held_post(env):
    await _held_post(env)
    deleted = _record(env, PostDeleted)
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(env, _removal("post", "post-held", "post-held"))
        ),
    )
    _space, row = await env["post_repo"].get("post-held")
    assert row.deleted
    assert row.content is None
    assert len(deleted) == 1
    # Applied from the relay: never fanned back out (origin set) and never
    # attributed to anybody's household but the space's.
    assert deleted[0].origin_instance_id == "remote.home"
    assert deleted[0].space_id == "sp-1"


async def test_a_late_create_after_a_removal_is_not_resurrected(env):
    await _held_post(env, "post-1")
    await _relay(
        env["inbound"],
        _frame(await _authority_envelope(env, _removal("post", "post-1", "post-1"))),
    )
    # The host relay re-delivers the original create (a retry, a second GFS).
    await _relay(env["inbound"], _frame(await _make_envelope(env, post_id="post-1")))
    _space, row = await env["post_repo"].get("post-1")
    assert row.deleted


async def test_a_removal_before_its_create_leaves_a_tombstone(env):
    pid = mint_owner_bound_id(
        SPACE_POST_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
    )
    deleted = _record(env, PostDeleted)
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(
                env, _removal("post", pid, pid, author=env["author_user_id"])
            )
        ),
    )
    space_id, row = await env["post_repo"].get(pid)
    assert space_id == "sp-1"
    assert row.deleted
    assert row.author == env["author_user_id"]
    # Nothing was visible here, so nothing to announce.
    assert deleted == []
    await _relay(env["inbound"], _frame(await _make_envelope(env, post_id=pid)))
    _space, row = await env["post_repo"].get(pid)
    assert row.deleted
    assert env["events"] == []


@pytest.mark.parametrize("case", ["no_author", "legacy_id", "other_space_id"])
async def test_a_removal_never_tombstones_an_id_not_bound_to_this_space(env, case):
    """A seed holder of this space cannot pre-empt another space's row on a
    household that follows both: no tombstone without an id owner-bound to
    the named author in THIS space."""
    author = env["author_user_id"]
    if case == "no_author":
        pid = mint_owner_bound_id(
            SPACE_POST_KIND, space_id="sp-1", owner_user_id=author
        )
        author = ""
    elif case == "legacy_id":
        pid = "legacy-post-id"
    else:
        pid = mint_owner_bound_id(
            SPACE_POST_KIND, space_id="sp-2", owner_user_id=author
        )
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(env, _removal("post", pid, pid, author=author))
        ),
    )
    assert await env["post_repo"].get(pid) is None


async def test_a_duplicate_removal_changes_nothing(env):
    await _held_post(env)
    deleted = _record(env, PostDeleted)
    env_ = await _authority_envelope(env, _removal("post", "post-held", "post-held"))
    await _relay(env["inbound"], _frame(env_))
    await _relay(env["inbound"], _frame(env_))
    assert len(deleted) == 1


async def test_a_removal_never_touches_another_space(env):
    await env["space_repo"].save(
        Space(
            id="sp-2",
            name="Other",
            owner_instance_id="remote.home",
            owner_username="bob",
            identity_public_key=generate_space_keypair().public_key.hex(),
            config_sequence=0,
            features=SpaceFeatures(),
            space_type=SpaceType.PUBLIC,
            join_mode=JoinMode.OPEN,
        )
    )
    await _held_post(env, "post-elsewhere", space_id="sp-2")
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(
                env, _removal("post", "post-elsewhere", "post-elsewhere")
            )
        ),
    )
    _space, row = await env["post_repo"].get("post-elsewhere")
    assert not row.deleted


async def _held_comment(env, comment_id="c-1", post_id="post-held"):
    await env["post_repo"].add_comment(
        Comment(
            id=comment_id,
            post_id=post_id,
            author=env["author_user_id"],
            type=CommentType.TEXT,
            content="a comment",
            created_at=datetime(2026, 6, 10, tzinfo=UTC),
        ),
        space_id="sp-1",
    )
    await env["post_repo"].increment_comment_count(post_id, space_id="sp-1")


async def test_a_removal_soft_deletes_a_held_comment(env):
    await _held_post(env)
    await _held_comment(env)
    seen = _record(env, CommentDeleted)
    await _relay(
        env["inbound"],
        _frame(await _authority_envelope(env, _removal("comment", "c-1", "post-held"))),
    )
    comment = await env["post_repo"].get_comment("c-1")
    assert comment.deleted
    _space, post = await env["post_repo"].get("post-held")
    assert post.comment_count == 0
    assert len(seen) == 1
    assert seen[0].origin_instance_id == "remote.home"


async def test_a_comment_removal_before_its_create_leaves_a_tombstone(env):
    await _held_post(env)
    cid = mint_owner_bound_id(
        SPACE_COMMENT_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
    )
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(
                env,
                _removal("comment", cid, "post-held", author=env["author_user_id"]),
            )
        ),
    )
    comment = await env["post_repo"].get_comment(cid)
    assert comment is not None and comment.deleted
    _space, post = await env["post_repo"].get("post-held")
    assert post.comment_count == 0


async def test_a_comment_removal_of_an_unbound_id_leaves_no_tombstone(env):
    await _held_post(env)
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(
                env,
                _removal(
                    "comment", "c-legacy", "post-held", author=env["author_user_id"]
                ),
            )
        ),
    )
    assert await env["post_repo"].get_comment("c-legacy") is None


async def test_a_comment_removal_for_a_post_not_held_is_dropped(env):
    await _relay(
        env["inbound"],
        _frame(await _authority_envelope(env, _removal("comment", "c-9", "post-x"))),
    )
    assert await env["post_repo"].get_comment("c-9") is None


async def test_a_comment_removal_naming_the_wrong_post_is_dropped(env):
    await _held_post(env)
    await _held_post(env, "post-other")
    await _held_comment(env)
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(env, _removal("comment", "c-1", "post-other"))
        ),
    )
    assert not (await env["post_repo"].get_comment("c-1")).deleted


@pytest.mark.parametrize("case", ["forged_sig", "wrong_space", "author_signed"])
async def test_a_forged_removal_is_refused(env, case, caplog):
    """No authority signature from the space key, an inner for another
    space, or an inner that carries an author signature (a member's own
    pre-signed inner is always read as a post) — nothing is removed."""
    await _held_post(env)
    inner = _removal("post", "post-held", "post-held")
    seed = None
    if case == "forged_sig":
        # A household that does not hold the space seed signs it itself.
        seed = generate_space_keypair().private_key
    elif case == "wrong_space":
        inner["space_id"] = "sp-2"
    else:
        inner["author_sig"] = b64url_encode(b"\0" * 64)
    caplog.set_level(logging.INFO)
    await _relay(
        env["inbound"], _frame(await _authority_envelope(env, inner, space_seed=seed))
    )
    _space, row = await env["post_repo"].get("post-held")
    assert not row.deleted


@pytest.mark.parametrize(
    "inner",
    [
        {AUTHORITY_KIND_FIELD: "promote"},
        {AUTHORITY_KIND_FIELD: AUTHORITY_KIND_REMOVAL, "space_id": "sp-1"},
        {"post_id": "post-held"},
    ],
)
async def test_an_unsigned_inner_that_is_no_known_notice_is_dropped(env, inner):
    await _held_post(env)
    await _relay(env["inbound"], _frame(await _authority_envelope(env, inner)))
    _space, row = await env["post_repo"].get("post-held")
    assert not row.deleted


def _approved_post_obj(env, *, post_id=None, content="released words") -> Post:
    return Post(
        id=post_id
        or mint_owner_bound_id(
            SPACE_POST_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
        ),
        author=env["author_user_id"],
        type=PostType.TEXT,
        content=content,
        created_at=datetime(2026, 6, 11, tzinfo=UTC),
    )


async def _approved_inner(env, *, cert="comment", post=None, mark=True) -> dict:
    """The author's signed inner as the host relays an approved post: the
    seed holder's ``approved_post`` mark and the author household's cert,
    both outside the author signature."""
    inner = build_signed_author_inner(
        post=post or _approved_post_obj(env),
        space_id="sp-1",
        author_username="bob",
        author_pk=env["author_kp"].public_key,
        author_identity_seed=env["author_kp"].private_key,
        origin_instance_id=env["author_origin"],
    )
    if mark:
        inner[AUTHORITY_KIND_FIELD] = AUTHORITY_KIND_APPROVED_POST
    if cert is not None:
        epoch = await env["crypto"].get_current_epoch("sp-1")
        inner["writer_cert"] = sign_writer_cert(
            space_seed=env["space_kp"].private_key,
            space_id="sp-1",
            epoch=epoch,
            instance_pk=env["author_kp"].public_key,
            scope=cert,
        ).to_wire()
    return inner


async def test_an_approved_post_reaches_the_follower_with_its_author(env):
    post = _approved_post_obj(env)
    await _relay(
        env["inbound"],
        _frame(await _authority_envelope(env, await _approved_inner(env, post=post))),
    )
    space_id, row = await env["post_repo"].get(post.id)
    assert space_id == "sp-1"
    assert row.author == env["author_user_id"]
    assert row.content == "released words"
    assert len(env["events"]) == 1
    assert env["events"][0].origin_instance_id == env["author_origin"]


async def test_an_approved_post_with_a_write_cert_is_accepted_too(env):
    post = _approved_post_obj(env)
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(
                env, await _approved_inner(env, post=post, cert="write")
            )
        ),
    )
    assert await env["post_repo"].get(post.id) is not None


@pytest.mark.parametrize("case", ["no_cert", "unmarked_comment_cert", "forged_cert"])
async def test_an_approved_post_needs_the_mark_and_a_valid_cert(env, case):
    """Without the authority's mark a comment-scope cert is no right to
    post; with the mark the cert is still required, and must verify."""
    post = _approved_post_obj(env)
    if case == "no_cert":
        inner = await _approved_inner(env, post=post, cert=None)
    elif case == "unmarked_comment_cert":
        inner = await _approved_inner(env, post=post, mark=False)
    else:
        inner = await _approved_inner(env, post=post)
        inner["writer_cert"] = sign_writer_cert(
            space_seed=generate_space_keypair().private_key,
            space_id="sp-1",
            epoch=await env["crypto"].get_current_epoch("sp-1"),
            instance_pk=env["author_kp"].public_key,
            scope="comment",
        ).to_wire()
    await _relay(env["inbound"], _frame(await _authority_envelope(env, inner)))
    assert await env["post_repo"].get(post.id) is None


async def test_an_unsigned_approved_post_is_dropped(env):
    """An approved post always carries its author's signature: a seed
    holder can't attribute a post on its own word."""
    post = _approved_post_obj(env)
    inner = await _approved_inner(env, post=post)
    del inner["author_sig"]
    await _relay(env["inbound"], _frame(await _authority_envelope(env, inner)))
    assert await env["post_repo"].get(post.id) is None


async def test_an_approved_post_after_its_removal_stays_removed(env):
    post = _approved_post_obj(env)
    await _relay(
        env["inbound"],
        _frame(
            await _authority_envelope(
                env,
                _removal("post", post.id, post.id, author=env["author_user_id"]),
            )
        ),
    )
    await _relay(
        env["inbound"],
        _frame(await _authority_envelope(env, await _approved_inner(env, post=post))),
    )
    _space, row = await env["post_repo"].get(post.id)
    assert row.deleted
    assert env["events"] == []


# ── An item that overtook its post ─────────────────────────────────────────


def _early_comment(env, post_id: str = "post-late") -> dict:
    return build_signed_item_inner(
        item_type="comment",
        item_target=mint_owner_bound_id(
            SPACE_COMMENT_KIND, space_id="sp-1", owner_user_id=env["author_user_id"]
        ),
        space_id="sp-1",
        post_id=post_id,
        author_user_id=env["author_user_id"],
        author_username="bob",
        author_pk=env["author_kp"].public_key,
        author_identity_seed=env["author_kp"].private_key,
        origin_instance_id=env["author_origin"],
        ts=datetime.now(UTC).isoformat(),
        comment_type="text",
        content="early",
    )


async def test_an_early_comment_without_a_buffer_is_dropped(item_env, caplog):
    inner = _early_comment(item_env)
    with caplog.at_level(logging.INFO):
        await _relay(
            item_env["inbound"],
            await _item_frame(item_env, inner=inner, item_type="comment"),
        )
    assert await item_env["post_repo"].get_comment(inner["item_target"]) is None
    assert any("dropped" in r.getMessage() for r in caplog.records)


async def test_an_early_comment_is_held_and_replayed_with_its_post(item_env):
    buffer = PendingParentBuffer()
    buffer.attach_bus(item_env["bus"])
    item_env["inbound"].attach_pending_parents(buffer)
    inner = _early_comment(item_env, post_id="post-1")
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=inner, item_type="comment"),
    )
    assert len(buffer) == 1
    await _relay(item_env["inbound"], await _item_frame(item_env))  # post-1
    assert await item_env["post_repo"].get_comment(inner["item_target"]) is not None
    assert len(buffer) == 0


# ── v_80 — a follower keeps a relayed post's media_refs ─────────────────


class _GfsMediaSink:
    """Renames each described file ``sg-<name>``; records what it kept."""

    def __init__(self):
        self.received: list[tuple] = []
        self.items: list[tuple] = []
        #: The ``hashes`` each localize call got (v_92 one name).
        self.hashes: list[object] = []
        self.kept: list[dict] = []
        self.kept_items: set[tuple[str, str]] = set()
        self._pending: dict[int, tuple[str, str]] = {}

    async def localize(
        self, space_id, raw_refs, media_urls, *, item_id, origin, hashes=None
    ):
        urls = [u for u in media_urls if u]
        if isinstance(raw_refs, dict):
            self.received.append((space_id, raw_refs, urls))
        self.items.append((item_id, origin))
        self.hashes.append(hashes)
        described = raw_refs if isinstance(raw_refs, dict) else {}
        # A file the signed hashes cover takes its content name, as the
        # real fetcher does; any other its reader name.
        names = {
            u.rsplit("/", 1)[-1]: (
                "sc-" if hashes and u.rsplit("/", 1)[-1] in hashes else "sg-"
            )
            + u.rsplit("/", 1)[-1]
            for u in urls
            if u.rsplit("/", 1)[-1] in described
        }
        loc = SpaceMediaLocalization(names=names, refs=(object(),) if names else ())
        self._pending[id(loc)] = (space_id, item_id)
        return loc

    async def keep(self, loc, *, prefetch=True):
        if loc.refs:
            self.kept.append(dict(loc.names))
            self.kept_items.add(self._pending[id(loc)])
        return []

    async def has_item_refs(self, space_id, item_id):
        return (space_id, item_id) in self.kept_items


async def test_a_followers_relayed_post_keeps_its_media_refs(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    refs = {"p.webp": {"blob_id": "f" * 64, "suite": "s", "epoch": 0, "size": 9}}
    envelope = await _make_envelope(
        env,
        signed_extra={"type": "image", "image_urls": ["api/media/p.webp"]},
        # Signed by the author (#1309 round 3).
        media_refs=refs,
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    held = await env["post_repo"].get("post-1")
    assert held is not None
    assert sink.received == [("sp-1", refs, ["api/media/p.webp"])]
    # Named for the post and its author household (the signed inner's
    # origin) — the follower's own name for the file is what it shows.
    assert sink.items[0][0] == "post-1" and sink.items[0][1]
    assert sink.kept == [{"p.webp": "sg-p.webp"}]
    post = held[1] if isinstance(held, tuple) else held
    assert post.image_urls == ("api/media/sg-p.webp",)


async def test_a_relayed_post_without_media_refs_keeps_nothing(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    envelope = await _make_envelope(env)
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert sink.received == []
    assert sink.kept == []


_REFS_A = {"p.webp": {"blob_id": "a" * 64, "suite": "s", "epoch": 0, "size": 9}}
_REFS_M = {"p.webp": {"blob_id": "e" * 64, "suite": "s", "epoch": 0, "size": 9}}


async def test_a_republished_inner_with_swapped_media_refs_is_refused(env):
    """Regression (#1309 round 3): a member holding the writer group key
    re-published A's signed inner with a descriptor of its own blobs; the
    author signature still verified (the descriptor sat outside it) and
    followers fetched M's bytes for A's post. The signed digest no longer
    matches: the post lands, the swapped descriptor does not."""
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    envelope = await _make_envelope(
        env,
        signed_extra={"type": "image", "image_urls": ["api/media/p.webp"]},
        media_refs=_REFS_A,
        unsigned_extra={"media_refs": _REFS_M},
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is not None
    assert sink.received == []
    assert sink.kept == []


async def test_an_unsigned_media_refs_is_never_taken(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    envelope = await _make_envelope(
        env,
        signed_extra={"type": "image", "image_urls": ["api/media/p.webp"]},
        unsigned_extra={"media_refs": _REFS_M},
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert await env["post_repo"].get("post-1") is not None
    assert sink.kept == []


async def test_an_edit_before_its_create_keeps_the_signed_media_refs(item_env):
    """#1309 round 3: a follower's post edit that overtakes its create IS
    the post (the later create is a duplicate), so it localizes its signed
    descriptor too — else the follower never gets the pictures."""
    sink = _GfsMediaSink()
    item_env["inbound"].attach_gfs_media(sink)
    inner = _signed_inner(item_env, item_type="post_edit")
    inner = {k: v for k, v in inner.items() if k != "author_sig"}
    inner.update(
        content="edited",
        edited_at=_now_iso(-5),
        type="image",
        image_urls=["api/media/p.webp"],
    )
    seed = item_env["author_kp"].private_key
    inner["author_sig"] = b64url_encode(sign_ed25519(seed, author_signing_bytes(inner)))
    inner.update(media_refs=_REFS_A, media_refs_sig_suite="ed25519")
    inner["media_refs_sig"] = b64url_encode(
        sign_ed25519(seed, media_refs_signing_bytes(inner))
    )
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=inner, item_type="post_edit"),
    )
    _sid, post = await item_env["post_repo"].get("post-1")
    assert post.content == "edited"
    assert post.image_urls == ("api/media/sg-p.webp",)
    assert sink.kept == [{"p.webp": "sg-p.webp"}]


# ── #1309 round 4: a stripped copy that won the race heals, add-only ────


async def _decrypted_inner(env, envelope: dict) -> dict:
    pt = await env["crypto"].decrypt(
        envelope["space_id"], envelope["epoch"], envelope["payload"]
    )
    inner = open_channel_authority(
        pt,
        space_id=envelope["space_id"],
        epoch=envelope["epoch"],
        space_pubkey_hex=env["space_kp"].public_key.hex(),
    )
    assert inner is not None
    return inner


async def test_a_stripped_copy_first_then_the_real_one_brings_the_pictures(env):
    """A member re-published A's inner WITHOUT its media_refs (A's author
    signature still verifies) and won the race: followers stored the post
    without pictures and dropped A's real copy as a duplicate. The real
    copy now heals the stored post — add-only."""
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    picture = {"type": "image", "image_urls": ["api/media/p.webp"]}
    stripped = await _make_envelope(env, signed_extra=picture)
    real = await _make_envelope(env, signed_extra=picture, media_refs=_REFS_A)
    await _relay(env["inbound"], _frame(stripped), gfs_id="g1")
    _sid, post = await env["post_repo"].get("post-1")
    assert post.image_urls == ()  # undescribed: never shown on this path
    await _relay(env["inbound"], _frame(real), gfs_id="g2")
    _sid, post = await env["post_repo"].get("post-1")
    assert post.image_urls == ("api/media/sg-p.webp",)
    assert sink.kept == [{"p.webp": "sg-p.webp"}]


_SD = "sd-" + "c" * 40 + ".webp"


async def test_a_relayed_post_never_shows_an_undescribed_file(env):
    """On the GFS relay path a file reaches this household only through its
    signed descriptor (renamed to an ``sg-`` reader name). Any other name —
    an ``sd-`` file received from some household over federation, or a
    plain name that may be one of this household's own uploads (from
    another space, even) — would show a file the relayed author never sent:
    dropped."""
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    picture = {"type": "image", "image_urls": [f"api/media/{_SD}", "api/media/p.webp"]}
    await _relay(
        env["inbound"],
        _frame(await _make_envelope(env, signed_extra=picture)),
        gfs_id="g1",
    )
    _sid, post = await env["post_repo"].get("post-1")
    assert post.image_urls == ()


async def test_a_relayed_post_keeps_a_described_direct_file_under_its_gfs_name(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    picture = {"type": "image", "image_urls": [f"api/media/{_SD}"]}
    refs = {_SD: _REFS_A["p.webp"]}
    await _relay(
        env["inbound"],
        _frame(await _make_envelope(env, signed_extra=picture, media_refs=refs)),
        gfs_id="g1",
    )
    _sid, post = await env["post_repo"].get("post-1")
    assert post.image_urls == (f"api/media/sg-{_SD}",)


async def test_a_stripped_copy_after_the_real_one_changes_nothing(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    picture = {"type": "image", "image_urls": ["api/media/p.webp"]}
    real = await _make_envelope(env, signed_extra=picture, media_refs=_REFS_A)
    stripped = await _make_envelope(env, signed_extra=picture)
    await _relay(env["inbound"], _frame(real), gfs_id="g1")
    await _relay(env["inbound"], _frame(stripped), gfs_id="g2")
    # And a second signed copy never replaces what the post has.
    await _relay(env["inbound"], _frame(real), gfs_id="g2")
    _sid, post = await env["post_repo"].get("post-1")
    assert post.image_urls == ("api/media/sg-p.webp",)
    assert sink.kept == [{"p.webp": "sg-p.webp"}]


async def test_a_duplicate_from_another_author_never_heals(env):
    """The heal applies only to a duplicate of the SAME author's post in the
    same space."""
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    picture = {"type": "image", "image_urls": ["api/media/p.webp"]}
    await _relay(
        env["inbound"],
        _frame(await _make_envelope(env, signed_extra=picture)),
        gfs_id="g1",
    )
    real = await _make_envelope(env, signed_extra=picture, media_refs=_REFS_A)
    inner = await _decrypted_inner(env, real)
    await env["inbound"]._persist(
        "sp-1", "post-1", "someone-else", env["author_origin"], inner
    )
    _sid, post = await env["post_repo"].get("post-1")
    assert post.image_urls == ()
    assert sink.kept == []


async def test_a_real_edit_heals_a_post_a_stripped_copy_created(item_env):
    """The edit-first path: the stored post came from a copy without its
    descriptor; the author's signed edit heals it, add-only."""
    sink = _GfsMediaSink()
    item_env["inbound"].attach_gfs_media(sink)
    seed = item_env["author_kp"].private_key

    def _edit(at: str, *, with_refs: bool) -> dict:
        inner = _signed_inner(item_env, item_type="post_edit")
        inner = {k: v for k, v in inner.items() if k != "author_sig"}
        inner.update(
            content="edited " + at,
            edited_at=at,
            type="image",
            image_urls=["api/media/p.webp"],
        )
        inner["author_sig"] = b64url_encode(
            sign_ed25519(seed, author_signing_bytes(inner))
        )
        if with_refs:
            inner.update(media_refs=_REFS_A, media_refs_sig_suite="ed25519")
            inner["media_refs_sig"] = b64url_encode(
                sign_ed25519(seed, media_refs_signing_bytes(inner))
            )
        return inner

    first = _edit(_now_iso(-10), with_refs=False)
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=first, item_type="post_edit"),
    )
    _sid, post = await item_env["post_repo"].get("post-1")
    assert post.image_urls == ()
    second = _edit(_now_iso(-5), with_refs=True)
    await _relay(
        item_env["inbound"],
        await _item_frame(item_env, inner=second, item_type="post_edit"),
    )
    _sid, post = await item_env["post_repo"].get("post-1")
    assert post.image_urls == ("api/media/sg-p.webp",)
    assert sink.kept == [{"p.webp": "sg-p.webp"}]


# ─── Registry tripwire: the relay path filters every post field ──────────


def test_only_described_files_filters_every_registered_post_field():
    """``_only_described_files`` (hand-written over the typed Post) keeps
    exactly the names the localization produced — a reader ``sg-`` name or,
    with signed hashes, a content ``sc-`` name — and drops any other, in
    EVERY field the registry lists for a post."""
    post = synthetic_object("posts")
    urls = item_media_urls("posts", post)
    assert len(urls) == len(SPACE_MEDIA_ITEMS["posts"].fields)
    none = SpaceMediaLocalization()
    assert item_media_urls("posts", _only_described_files(post, none)) == []
    for prefix in ("sg-", "sc-"):
        names = {u.rsplit("/", 1)[-1]: prefix + u.rsplit("/", 1)[-1] for u in urls}
        media = SpaceMediaLocalization(names=names)
        described = media.post(post)
        kept = item_media_urls("posts", _only_described_files(described, media))
        assert kept == item_media_urls("posts", described)
        assert len(kept) == len(urls)
        assert all(u.rsplit("/", 1)[-1].startswith(prefix) for u in kept)
        # A name the localization did not produce never survives, even a
        # well-formed reader or content name.
        assert item_media_urls("posts", _only_described_files(described, none)) == []


# ── v_92 — one name on every path: the relay carries the file hashes ─────


async def test_a_relayed_posts_signed_file_hashes_name_its_files_by_content(env):
    """A member that gets the GFS relay copy of a post first must name its
    file by content (``sc-``) as the direct copy does — so the relay passes
    the author-signed hashes on to the localization."""
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    envelope = await _make_envelope(
        env,
        signed_extra={"type": "image", "image_urls": ["api/media/p.webp"]},
        media_refs=_REFS_A,
        files={"p.webp": {"h": "c" * 64}},
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert sink.hashes == [{"p.webp": FileHash("c" * 64)}]
    # …and the stored post shows that content name (regression: the relay's
    # own filter used to keep only ``sg-`` names and dropped it).
    held = await env["post_repo"].get("post-1")
    post = held[1] if isinstance(held, tuple) else held
    assert post.image_urls == ("api/media/sc-p.webp",)


async def test_relayed_file_hashes_another_key_signed_are_never_taken(env):
    sink = _GfsMediaSink()
    env["inbound"].attach_gfs_media(sink)
    envelope = await _make_envelope(
        env,
        signed_extra={"type": "image", "image_urls": ["api/media/p.webp"]},
        media_refs=_REFS_A,
        files={"p.webp": {"h": "c" * 64}},
        files_sig_seed=generate_identity_keypair().private_key,
    )
    await _relay(env["inbound"], _frame(envelope), gfs_id="g1")
    assert sink.hashes == [{}]


# ── v_96: authority items on a space's opaque channel ────────────────────


async def _channel_authority(env, inner: dict, *, space_seed: bytes | None = None):
    """The ``(epoch, payload)`` of an authority item on the channel: the
    inner signed by the space authority inside the ciphertext."""
    plain = channel_authority_plaintext(
        inner,
        space_id="sp-1",
        epoch=await env["crypto"].get_current_epoch("sp-1"),
        space_seed=space_seed
        if space_seed is not None
        else env["space_kp"].private_key,
    )
    return await env["crypto"].encrypt("sp-1", plain)


@pytest.mark.security
async def test_a_channel_removal_soft_deletes_a_held_post(item_env):
    await _held_post(item_env)
    epoch, ct = await _channel_authority(
        item_env, _removal("post", "post-held", "post-held")
    )
    await item_env["inbound"].handle_channel_item("sp-1", epoch=epoch, payload=ct)
    _space, row = await item_env["post_repo"].get("post-held")
    assert row.deleted


@pytest.mark.security
async def test_a_channel_authority_item_with_a_forged_signature_is_dropped(item_env):
    await _held_post(item_env)
    epoch, ct = await _channel_authority(
        item_env,
        _removal("post", "post-held", "post-held"),
        space_seed=generate_space_keypair().private_key,
    )
    await item_env["inbound"].handle_channel_item("sp-1", epoch=epoch, payload=ct)
    _space, row = await item_env["post_repo"].get("post-held")
    assert not row.deleted


@pytest.mark.security
async def test_a_channel_authority_item_mapped_to_another_space_is_dropped(item_env):
    await _held_post(item_env)
    epoch, ct = await _channel_authority(
        item_env, _removal("post", "post-held", "post-held")
    )
    await item_env["inbound"].handle_channel_item("sp-other", epoch=epoch, payload=ct)
    _space, row = await item_env["post_repo"].get("post-held")
    assert not row.deleted


async def test_a_member_post_the_host_put_on_the_channel_lands_once(item_env):
    """The host's authority copy of a member's post and the author's own
    channel item (or its federation copy) dedupe by post id: one row, one
    event."""
    inner = _signed_inner(item_env)
    inner["writer_cert"] = await _cert(item_env)
    epoch, ct = await _channel_authority(item_env, inner)
    await item_env["inbound"].handle_channel_item("sp-1", epoch=epoch, payload=ct)
    got = await item_env["post_repo"].get("post-1")
    assert got is not None and got[1].content == "member-published content"
    frame = _strict(await _item_frame(item_env))
    await item_env["inbound"].handle_channel_item(
        "sp-1", epoch=frame["epoch"], payload=frame["payload"]
    )
    await item_env["inbound"].handle_channel_item("sp-1", epoch=epoch, payload=ct)
    assert len(item_env["events"]) == 1


async def test_a_channel_item_that_beats_its_rekey_lands_once_the_key_does(item_env):
    """A channel item under an epoch whose key has not reached this
    household yet is held and applied when the key lands by federation —
    never dropped."""
    inner = _signed_inner(item_env)
    inner["writer_cert"] = await _cert(item_env)
    epoch, ct = await _channel_authority(item_env, inner)
    _epoch, raw = await _lose_key(item_env)
    pending = PendingDecryptsCache(bus=item_env["bus"])
    item_env["inbound"].attach_key_wait(pending)
    await item_env["inbound"].handle_channel_item("sp-1", epoch=epoch, payload=ct)
    assert await item_env["post_repo"].get("post-1") is None
    assert len(pending) == 1

    await item_env["crypto"].import_key("sp-1", epoch, raw)
    await item_env["bus"].publish(SpaceContentKeyImported(space_id="sp-1", epoch=epoch))
    got = await item_env["post_repo"].get("post-1")
    assert got is not None and got[1].content == "member-published content"
    assert len(item_env["events"]) == 1


# ── v_97: an event-shaped item goes to the one receiver ──────────────────


class _RecordingDispatch:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.senders: list = []

    async def apply(self, space, *, epoch, item_type, inner, sender=None) -> bool:
        self.calls.append((space.id, epoch, item_type, inner))
        self.senders.append(sender)
        return True


async def test_an_event_shaped_item_reaches_the_item_dispatch(item_env):
    dispatch = _RecordingDispatch()
    item_env["inbound"].attach_item_dispatch(dispatch)
    inner = {"item_type": "space_task_created", "body": {"task_id": "t"}}
    frame = await _item_frame(item_env, inner=inner, item_type="space_task_created")
    await _relay(item_env["inbound"], frame)
    ((space_id, epoch, item_type, got),) = dispatch.calls
    assert (space_id, item_type) == ("sp-1", "space_task_created")
    assert epoch == frame["epoch"]
    assert got["body"] == {"task_id": "t"}
    # Nothing went down the v1 path.
    assert await item_env["post_repo"].get("post-1") is None
    # A channel frame names no household: no sender to compare.
    assert dispatch.senders == [None]


async def test_an_event_shaped_item_without_a_dispatch_is_dropped(item_env):
    inner = {"item_type": "space_task_created", "body": {}}
    frame = await _item_frame(item_env, inner=inner, item_type="space_task_created")
    await _relay(item_env["inbound"], frame)
    assert item_env["events"] == []


async def test_an_event_shaped_item_into_an_archived_space_reaches_the_gates(
    item_env,
):
    """The archived-space decision for an item is the federation gate's
    (a removal and the host's own write still land) — never a blanket
    drop before the item is even read."""
    space = await item_env["space_repo"].get("sp-1")
    await item_env["space_repo"].save(replace(space, archived=True))
    dispatch = _RecordingDispatch()
    item_env["inbound"].attach_item_dispatch(dispatch)
    inner = {"item_type": "space_post_deleted", "body": {"post_id": "p"}}
    frame = await _item_frame(item_env, inner=inner, item_type="space_post_deleted")
    await _relay(item_env["inbound"], frame)
    assert [c[2] for c in dispatch.calls] == ["space_post_deleted"]


class _Registry:
    def __init__(self) -> None:
        self.handlers: dict = {}

    def register(self, event_type, handler) -> None:
        self.handlers[event_type] = handler


def _item_event(event_type, payload, *, space_id="sp-1"):
    return FederationEvent(
        msg_id="m",
        event_type=event_type,
        from_instance="peer",
        to_instance="us.home",
        timestamp=datetime.now(UTC).isoformat(),
        payload=payload,
        space_id=space_id,
    )


@pytest.mark.parametrize(
    "event_type",
    [FederationEventType.SPACE_ITEM, FederationEventType.SPACE_MENTION_NOTE],
)
async def test_space_item_and_mention_note_take_the_channel_door(item_env, event_type):
    """v_97 — a mesh space's SPACE_ITEM (and a mention note) is opened by the
    very code a channel item is: decrypt, then the one receiver."""
    dispatch = _RecordingDispatch()
    inbound = item_env["inbound"]
    inbound.attach_item_dispatch(dispatch)
    fed = SimpleNamespace(_event_registry=_Registry())
    inbound.attach_to(fed)
    handler = fed._event_registry.handlers[event_type]
    inner = {"item_type": "space_task_created", "body": {"task_id": "t"}}
    frame = await _item_frame(item_env, inner=inner, item_type="space_task_created")
    payload = {"space_id": "sp-1", "epoch": frame["epoch"], "item": frame["payload"]}
    await handler(_item_event(event_type, payload))
    assert [c[2] for c in dispatch.calls] == ["space_task_created"]
    # The envelope's sender goes along: the receiver requires it to be the
    # item's origin (nobody forwards another household's item).
    assert dispatch.senders == ["peer"]


@pytest.mark.parametrize(
    "payload",
    [
        {"space_id": "sp-other", "epoch": 1, "item": "x"},
        {"space_id": "sp-1", "epoch": "1", "item": "x"},
        {"space_id": "sp-1", "epoch": True, "item": "x"},
        {"space_id": "sp-1", "epoch": -1, "item": "x"},
        {"space_id": "sp-1", "epoch": 1, "item": ""},
        {"space_id": 3, "epoch": 1, "item": "x"},
    ],
)
async def test_a_malformed_space_item_is_dropped(item_env, payload):
    dispatch = _RecordingDispatch()
    inbound = item_env["inbound"]
    inbound.attach_item_dispatch(dispatch)
    fed = SimpleNamespace(_event_registry=_Registry())
    inbound.attach_to(fed)
    handler = fed._event_registry.handlers[FederationEventType.SPACE_ITEM]
    await handler(_item_event(FederationEventType.SPACE_ITEM, payload))
    assert dispatch.calls == []


@pytest.mark.security
async def test_a_host_statement_on_the_channel_is_never_applied(item_env):
    """Owner 2026-11-27 (option A): host statements keep their NEVER_DROP
    event until v_98 orders them, so nothing applies one that arrives on the
    channel — even under a valid space authority signature."""
    dispatch = _RecordingDispatch()
    item_env["inbound"].attach_item_dispatch(dispatch)
    inner = {
        "authority_kind": "space_event",
        "item_type": "space_member_banned",
        "space_id": "sp-1",
        "body": {"space_id": "sp-1", "user_id": "u-x"},
    }
    epoch = await item_env["crypto"].get_current_epoch("sp-1")
    plaintext = channel_authority_plaintext(
        inner, space_id="sp-1", epoch=epoch, space_seed=item_env["space_kp"].private_key
    )
    sealed_epoch, ct = await item_env["crypto"].encrypt("sp-1", plaintext)
    await item_env["inbound"].handle_channel_item(
        "sp-1", epoch=sealed_epoch, payload=ct
    )
    assert dispatch.calls == []


async def test_a_removal_frees_the_removed_posts_picture(env, tmp_path):
    """A post removed from the channel frees the picture it showed, as a
    live delete does — the relay wires the media dir into the applier."""
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    (media_dir / "pic.webp").write_bytes(b"x")
    inbound = SpacePublicInbound(
        bus=env["bus"],
        space_repo=env["space_repo"],
        space_crypto=env["crypto_obj"],
        space_post_repo=env["post_repo"],
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(env["db"]),
    )
    inbound.attach_identity(own_instance_id="us.home")
    inbound.attach_writer_certs(env["certs"])
    await _held_post(env)
    await env["db"].enqueue(
        "UPDATE space_posts SET type='image', media_url=? WHERE id=?",
        ("api/media/pic.webp", "post-held"),
    )
    await _relay(
        inbound,
        _frame(
            await _authority_envelope(env, _removal("post", "post-held", "post-held"))
        ),
    )
    assert (await env["post_repo"].get("post-held"))[1].deleted
    assert not (media_dir / "pic.webp").exists()
