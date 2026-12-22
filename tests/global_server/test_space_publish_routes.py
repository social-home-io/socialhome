"""Tests for the global-space publish surface (``GET /gfs/spaces/{id}``,
``POST /gfs/spaces/{id}/publish``, ``DELETE /gfs/spaces/{id}/unpublish``)
plus the matching :class:`GfsFederationService` methods.

The publish wire flow is what an SH-side ``GfsConnectionService.publish_space``
hits when a household flips a local space to ``space_type=global``.
The GFS verifies the Ed25519 signature against the registered
``ClientInstance.public_key`` and upserts a ``GlobalSpace`` row at
``status='active'`` (or ``pending`` if the GFS admin has
``auto_accept_clients=0``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.authority_cert import sign_authority_cert
from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    generate_identity_keypair,
    sign_ed25519,
)
from socialhome.domain.media_constraints import (
    SPACE_IMAGE_DATA_URI_MAX_CHARS,
    SPACE_IMAGE_DATA_URI_PREFIX,
)
from socialhome.global_server import create_gfs_app
from socialhome.global_server.app_keys import (
    gfs_fed_repo_key,
)
from socialhome.global_server.domain import ClientInstance, GlobalSpace
from socialhome.global_server.public import SPACE_PUBLISH_MAX_BODY_BYTES
from socialhome.hardening import SECURITY_HEADERS
from tests.http_harness import AsyncTestClient


@pytest.fixture
async def gfs_client(tmp_path):
    app = create_gfs_app(db_path=tmp_path / "gfs.db")
    async with AsyncTestClient(app) as tc:
        yield tc


async def _register_owner(
    app,
    *,
    instance_id: str = "owner.home",
    auto_accept: bool = True,
) -> tuple[bytes, bytes]:
    """Insert a ClientInstance row and return its (seed, public-key-bytes).

    Tests sign their own publish bodies with ``seed`` so the signature
    verifies against the stored ``ClientInstance.public_key``.
    """
    kp = generate_identity_keypair()
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id=instance_id,
            display_name=instance_id,
            public_key=kp.public_key.hex(),
            status="active",
            auto_accept=auto_accept,
        )
    )
    return kp.private_key, kp.public_key


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _now_iso_offset(*, minutes: int) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()


def _sign_publish_body(body: dict, *, seed: bytes, ts: str | None = None) -> dict:
    """Compute the canonical signature the route verifier expects.

    Mirrors the body-shape ``GfsFederationService.publish_space``
    canonicalises before verifying — sorted keys, no whitespace,
    no ``signature`` field included in the signed bytes.

    ``ts`` (optional) folds a signed, replay-guarded timestamp into the body —
    the shape a current household sends, and the only one that can restore an
    owner-withdrawn listing. Omitting it reproduces a legacy household.
    """
    # The service canonicalises ``identity_public_key`` (Phase 5a TOFU pin)
    # into the signed body, defaulting to "" when none is supplied; mirror that
    # here so the recomputed canonical matches.
    body = {"identity_public_key": "", **body}
    if ts is not None:
        body = {**body, "ts": ts}
    canonical = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return {**body, "signature": b64url_encode(sign_ed25519(seed, canonical))}


# ── GET /gfs/spaces/{id} ────────────────────────────────────────────────


async def test_get_space_detail_returns_active_row(gfs_client):
    """A published, active space surfaces under ``GET /gfs/spaces/{id}``."""
    app = gfs_client.server.app
    await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-detail",
            owning_instance="owner.home",
            name="Detail Space",
            description="hello",
            cover_url="https://cdn.example/cover.jpg",
            status="active",
            published_at="2026-05-10T00:00:00Z",
        )
    )
    resp = await gfs_client.get("/gfs/spaces/sp-detail")
    assert resp.status_code == 200
    body = resp.json()
    assert body["space_id"] == "sp-detail"
    assert body["name"] == "Detail Space"
    assert body["cover_url"] == "https://cdn.example/cover.jpg"
    assert body["status"] == "active"


async def test_get_space_detail_404_when_missing(gfs_client):
    resp = await gfs_client.get("/gfs/spaces/nope")
    assert resp.status_code == 404


async def test_get_space_detail_404_when_banned(gfs_client):
    """Banned rows stay in the DB (audit trail) but disappear from the
    public surface — the same rule the listing endpoint follows."""
    app = gfs_client.server.app
    await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-banned",
            owning_instance="owner.home",
            name="Banned",
            status="banned",
        )
    )
    resp = await gfs_client.get("/gfs/spaces/sp-banned")
    assert resp.status_code == 404


# ── POST /gfs/spaces/{id}/publish ───────────────────────────────────────


async def test_publish_space_happy_path_active(gfs_client):
    """Auto-accepted owner with a valid signature lands as ``active``
    and shows up on ``GET /gfs/spaces``."""
    seed, _pk = await _register_owner(gfs_client.server.app, auto_accept=True)
    body = _sign_publish_body(
        {
            "space_id": "sp-1",
            "owning_instance": "owner.home",
            "name": "Local Birds",
            "description": "everyday birds in the neighbourhood",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-1/publish", json=body)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload == {
        "status": "active",
        "space_id": "sp-1",
        "identity_public_key": "",
    }

    listing = await gfs_client.get("/gfs/spaces")
    items = listing.json()["spaces"]
    assert any(sp["space_id"] == "sp-1" and sp["name"] == "Local Birds" for sp in items)


async def test_publish_space_pending_when_auto_accept_off(gfs_client):
    """A registered-but-not-auto-accepted owner lands as ``pending``;
    the row exists in the DB but the public listing hides it."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=False)
    body = _sign_publish_body(
        {
            "space_id": "sp-pending",
            "owning_instance": "owner.home",
            "name": "Pending",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-pending/publish", json=body)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "pending"

    listing = await gfs_client.get("/gfs/spaces")
    items = listing.json()["spaces"]
    assert all(sp["space_id"] != "sp-pending" for sp in items)


async def test_publish_space_missing_field_400(gfs_client):
    """``name`` is required by the route — missing it returns 400 even
    before signature verification kicks in."""
    seed, _pk = await _register_owner(gfs_client.server.app)
    body = _sign_publish_body(
        {
            "space_id": "sp-bad",
            "owning_instance": "owner.home",
            # ``name`` deliberately missing
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-bad/publish", json=body)
    assert resp.status_code == 400


async def test_publish_space_unknown_instance_403(gfs_client):
    """An owner the GFS hasn't registered cannot publish — 403."""
    body = {
        "space_id": "sp-unknown",
        "owning_instance": "ghost.home",
        "name": "Ghost",
        "signature": "AAAA",
    }
    resp = await gfs_client.post("/gfs/spaces/sp-unknown/publish", json=body)
    assert resp.status_code == 403
    err = resp.json()
    assert "ghost.home" in err["error"]


async def test_publish_space_invalid_signature_403(gfs_client):
    """The owner is known but the body signature fails verification —
    403 with ``Invalid Ed25519 signature``."""
    await _register_owner(gfs_client.server.app)
    # Sign with a *different* keypair than the one we registered on
    # the server. The body shape is otherwise valid; the verify call
    # is what trips.
    other_seed = generate_identity_keypair().private_key
    body = _sign_publish_body(
        {
            "space_id": "sp-badsig",
            "owning_instance": "owner.home",
            "name": "Wrong Key",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=other_seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-badsig/publish", json=body)
    assert resp.status_code == 403
    err = resp.json()
    assert "signature" in err["error"].lower()


async def test_publish_space_preserves_subscriber_count_across_publishes(gfs_client):
    """Subscriber count + posts_per_week + published_at belong to the
    GFS — a re-publish with new metadata must not zero them out."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    # Seed a row with non-zero counts.
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-keep",
            owning_instance="owner.home",
            name="Old Name",
            status="active",
            subscriber_count=42,
            posts_per_week=3.5,
            published_at="2026-05-01T00:00:00Z",
        )
    )
    body = _sign_publish_body(
        {
            "space_id": "sp-keep",
            "owning_instance": "owner.home",
            "name": "New Name",
            "description": "freshly renamed",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-keep/publish", json=body)
    assert resp.status_code == 200
    detail = (await gfs_client.get("/gfs/spaces/sp-keep")).json()
    assert detail["name"] == "New Name"
    # Relay seats are operator bookkeeping: kept, but never served publicly.
    assert "subscriber_count" not in detail
    assert (await fed_repo.get_space("sp-keep")).subscriber_count == 42
    assert detail["posts_per_week"] == 3.5
    assert detail["published_at"] == "2026-05-01T00:00:00Z"


async def test_publish_space_cannot_unban_a_banned_row(gfs_client):
    """A banned space stays banned even if the owner re-publishes —
    only the GFS admin can lift the ban (see admin portal)."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-banned-2",
            owning_instance="owner.home",
            name="Banned",
            status="banned",
        )
    )
    body = _sign_publish_body(
        {
            "space_id": "sp-banned-2",
            "owning_instance": "owner.home",
            "name": "Re-Published",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-banned-2/publish", json=body)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "banned"


# ── DELETE /gfs/spaces/{id}/unpublish ───────────────────────────────────


def _sign_unpublish(
    space_id: str,
    *,
    seed: bytes,
    owning_instance: str = "owner.home",
    ts: str | None = None,
    action: str = "unpublish",
) -> dict:
    """Build the signed unpublish body the GFS verifies.

    Mirrors ``GfsFederationService.hide_space``'s canonical payload
    ``{action, owning_instance, space_id, ts}``. ``action`` is settable so a
    test can sign a DIFFERENT action (domain separation) and watch the
    server reject the captured signature.
    """
    ts = ts or datetime.now(UTC).isoformat()
    canonical = json.dumps(
        {
            "action": action,
            "owning_instance": owning_instance,
            "space_id": space_id,
            "ts": ts,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return {
        "owning_instance": owning_instance,
        "ts": ts,
        "signature": b64url_encode(sign_ed25519(seed, canonical)),
    }


async def _listed(gfs_client, space_id: str) -> bool:
    """True when *space_id* shows up on the public ``GET /gfs/spaces`` list."""
    listing = await gfs_client.get("/gfs/spaces")
    items = listing.json()["spaces"]
    return any(sp["space_id"] == space_id for sp in items)


async def test_unpublish_space_unsigned_is_rejected_and_stays_listed(gfs_client):
    """REGRESSION (security): ``unpublish`` used to take NO authentication at
    all, so any internet caller could delist any space. An empty signature is
    now a hard 403 and the space stays publicly listed."""
    app = gfs_client.server.app
    await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-unsigned",
            owning_instance="owner.home",
            name="Still Here",
            status="active",
        )
    )
    resp = await gfs_client.delete(
        "/gfs/spaces/sp-unsigned/unpublish",
        json={
            "owning_instance": "owner.home",
            "ts": datetime.now(UTC).isoformat(),
            "signature": "",
        },
    )
    assert resp.status_code == 403
    assert await _listed(gfs_client, "sp-unsigned")
    assert (await gfs_client.get("/gfs/spaces/sp-unsigned")).status_code == 200


async def test_unpublish_space_by_non_owner_403(gfs_client):
    """A REGISTERED household that is not the owner has a perfectly valid
    signature — authentication alone is not authorization, so the owner check
    must reject it."""
    app = gfs_client.server.app
    await _register_owner(app)
    attacker_seed, _pk = await _register_owner(app, instance_id="attacker.home")
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-notmine",
            owning_instance="owner.home",
            name="Not Yours",
            status="active",
        )
    )
    body = _sign_unpublish(
        "sp-notmine",
        seed=attacker_seed,
        owning_instance="attacker.home",
    )
    resp = await gfs_client.delete("/gfs/spaces/sp-notmine/unpublish", json=body)
    assert resp.status_code == 403
    assert await _listed(gfs_client, "sp-notmine")


async def test_unpublish_space_stale_ts_403(gfs_client):
    """The ±300 s replay guard rejects a captured, correctly-signed body."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-stale",
            owning_instance="owner.home",
            name="Stale",
            status="active",
        )
    )
    stale = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    body = _sign_unpublish("sp-stale", seed=seed, ts=stale)
    resp = await gfs_client.delete("/gfs/spaces/sp-stale/unpublish", json=body)
    assert resp.status_code == 403
    assert await _listed(gfs_client, "sp-stale")


async def test_unpublish_space_signature_for_other_action_403(gfs_client):
    """Domain separation: a signature captured from a ``subscribe`` request
    can't be replayed as an unpublish — ``action`` is inside the signed bytes."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-action",
            owning_instance="owner.home",
            name="Action",
            status="active",
        )
    )
    body = _sign_unpublish("sp-action", seed=seed, action="subscribe")
    resp = await gfs_client.delete("/gfs/spaces/sp-action/unpublish", json=body)
    assert resp.status_code == 403
    assert await _listed(gfs_client, "sp-action")


async def test_unpublish_space_missing_field_400(gfs_client):
    """Each of the three body fields is required — a missing one is a 400
    (bad request), distinct from the 403 an unauthorized caller gets."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    full = _sign_unpublish("sp-400", seed=seed)
    for missing in ("owning_instance", "ts", "signature"):
        body = {k: v for k, v in full.items() if k != missing}
        resp = await gfs_client.delete("/gfs/spaces/sp-400/unpublish", json=body)
        assert resp.status_code == 400, missing


async def test_unpublish_space_signed_by_owner_withdraws_listing(gfs_client):
    """The happy path: a correctly-signed owner withdrawal drops the space
    from the public listing and detail endpoint, WITHOUT flipping ``status``
    to ``banned`` (that state belongs to the GFS moderator)."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-bye",
            owning_instance="owner.home",
            name="Bye",
            status="active",
            subscriber_count=10,
        )
    )
    body = _sign_unpublish("sp-bye", seed=seed)
    resp = await gfs_client.delete("/gfs/spaces/sp-bye/unpublish", json=body)
    assert resp.status_code == 200
    assert resp.json() == {"status": "unpublished"}
    assert not await _listed(gfs_client, "sp-bye")
    assert (await gfs_client.get("/gfs/spaces/sp-bye")).status_code == 404
    # Row survives for the audit trail; status is untouched, withdrawn is set.
    sp = await fed_repo.get_space("sp-bye")
    assert sp is not None
    assert sp.status == "active"
    assert sp.withdrawn is True
    assert sp.subscriber_count == 10


async def test_unpublish_space_post_method_also_works(gfs_client):
    """The router accepts both POST and DELETE on the unpublish endpoint
    (some HTTP clients struggle with DELETE bodies) — both are signed."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-bye-2",
            owning_instance="owner.home",
            name="Bye2",
            status="active",
        )
    )
    body = _sign_unpublish("sp-bye-2", seed=seed)
    resp = await gfs_client.post("/gfs/spaces/sp-bye-2/unpublish", json=body)
    assert resp.status_code == 200
    assert not await _listed(gfs_client, "sp-bye-2")


async def test_unpublish_space_idempotent_on_missing(gfs_client):
    """Unpublishing a space this GFS never saw is a signed no-op — the
    existence of the space is never leaked to an UNSIGNED caller (the
    signature is checked first), but a legitimate owner retrying after a
    partial fan-out sees a clean 200."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    body = _sign_unpublish("nope", seed=seed)
    resp = await gfs_client.delete("/gfs/spaces/nope/unpublish", json=body)
    assert resp.status_code == 200
    assert resp.json() == {"status": "unpublished"}


_BACK_META = {
    "owning_instance": "owner.home",
    "name": "Back Again",
    "description": "",
    "about_markdown": "",
    "cover_url": "",
    "min_age": 0,
    "category": "general",
    "accent_color": "#D2542A",
    "icon_url": "",
    "primary_color": "#D2542A",
}


async def test_republish_after_withdrawal_restores_listing(gfs_client):
    """The recovery path: owner withdrawal is REVERSIBLE — a later FRESH
    publish (one carrying a signed, replay-guarded ``ts``) from the same owner
    puts the space back on the public list."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    meta = {**_BACK_META, "space_id": "sp-back"}
    publish = _sign_publish_body(meta, seed=seed, ts=_now_iso())
    assert (
        await gfs_client.post("/gfs/spaces/sp-back/publish", json=publish)
    ).status_code == 200
    assert await _listed(gfs_client, "sp-back")

    body = _sign_unpublish("sp-back", seed=seed)
    assert (
        await gfs_client.delete("/gfs/spaces/sp-back/unpublish", json=body)
    ).status_code == 200
    assert not await _listed(gfs_client, "sp-back")

    # Re-publish, freshly signed → visible again (a ban would NOT come back).
    republish = _sign_publish_body(meta, seed=seed, ts=_now_iso())
    assert (
        await gfs_client.post("/gfs/spaces/sp-back/publish", json=republish)
    ).status_code == 200
    assert await _listed(gfs_client, "sp-back")
    assert (await gfs_client.get("/gfs/spaces/sp-back")).status_code == 200


async def test_replayed_stale_publish_cannot_undo_withdrawal(gfs_client):
    """SECURITY: a captured publish body is worthless once its signed ``ts``
    goes stale — it is rejected outright and the space stays withdrawn.

    Without the timestamp inside the signed bytes, anyone holding one
    historical publish body could re-list a space its owner deliberately
    delisted, repeatedly and indefinitely.
    """
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    fed_repo = app[gfs_fed_repo_key]
    meta = {**_BACK_META, "space_id": "sp-replay", "name": "Replay"}
    assert (
        await gfs_client.post(
            "/gfs/spaces/sp-replay/publish",
            json=_sign_publish_body(meta, seed=seed, ts=_now_iso()),
        )
    ).status_code == 200
    assert (
        await gfs_client.delete(
            "/gfs/spaces/sp-replay/unpublish",
            json=_sign_unpublish("sp-replay", seed=seed),
        )
    ).status_code == 200

    stale = _now_iso_offset(minutes=-30)
    resp = await gfs_client.post(
        "/gfs/spaces/sp-replay/publish",
        json=_sign_publish_body(meta, seed=seed, ts=stale),
    )
    assert resp.status_code == 403
    assert not await _listed(gfs_client, "sp-replay")
    stored = await fed_repo.get_space("sp-replay")
    assert stored is not None
    assert stored.withdrawn is True


async def test_legacy_publish_without_ts_updates_metadata_but_keeps_withdrawn(
    gfs_client,
):
    """Backward compatibility: an older household sends no ``ts``. Its publish
    still registers and refreshes metadata (so the core feature keeps working
    during a mixed-version window), but its body is replayable forever, so it
    must NOT restore an owner-withdrawn listing."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    fed_repo = app[gfs_fed_repo_key]
    meta = {**_BACK_META, "space_id": "sp-legacy", "name": "Legacy"}
    assert (
        await gfs_client.post(
            "/gfs/spaces/sp-legacy/publish",
            json=_sign_publish_body(meta, seed=seed),
        )
    ).status_code == 200
    assert await _listed(gfs_client, "sp-legacy")
    assert (
        await gfs_client.delete(
            "/gfs/spaces/sp-legacy/unpublish",
            json=_sign_unpublish("sp-legacy", seed=seed),
        )
    ).status_code == 200

    renamed = {**meta, "name": "Legacy Renamed"}
    resp = await gfs_client.post(
        "/gfs/spaces/sp-legacy/publish",
        json=_sign_publish_body(renamed, seed=seed),
    )
    assert resp.status_code == 200
    stored = await fed_repo.get_space("sp-legacy")
    assert stored is not None
    assert stored.name == "Legacy Renamed"  # metadata still refreshes
    assert stored.withdrawn is True  # …but the listing stays withdrawn
    assert not await _listed(gfs_client, "sp-legacy")


async def test_legacy_publish_without_ts_still_publishes_fresh_space(gfs_client):
    """A legacy (no-``ts``) publish of a space that was never withdrawn is
    listed normally — the compatibility branch is not a silent downgrade."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    meta = {**_BACK_META, "space_id": "sp-legacy-new", "name": "Legacy New"}
    assert (
        await gfs_client.post(
            "/gfs/spaces/sp-legacy-new/publish",
            json=_sign_publish_body(meta, seed=seed),
        )
    ).status_code == 200
    assert await _listed(gfs_client, "sp-legacy-new")


async def test_publish_with_naive_ts_is_403(gfs_client):
    """A signed but timezone-naive ``ts`` is untrusted — rejected, not
    silently treated as UTC."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    meta = {**_BACK_META, "space_id": "sp-naive", "name": "Naive"}
    naive = datetime.now().replace(tzinfo=None).isoformat()
    resp = await gfs_client.post(
        "/gfs/spaces/sp-naive/publish",
        json=_sign_publish_body(meta, seed=seed, ts=naive),
    )
    assert resp.status_code == 403


async def test_admin_ban_survives_withdrawal_and_republish(gfs_client):
    """Moderation is NOT reversible by the owner: a banned space stays
    banned (and hidden) through a withdraw + re-publish cycle."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    fed_repo = app[gfs_fed_repo_key]
    publish = _sign_publish_body(
        {
            "space_id": "sp-banned-3",
            "owning_instance": "owner.home",
            "name": "Naughty",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    await gfs_client.post("/gfs/spaces/sp-banned-3/publish", json=publish)
    await fed_repo.set_space_status("sp-banned-3", "banned")

    body = _sign_unpublish("sp-banned-3", seed=seed)
    await gfs_client.delete("/gfs/spaces/sp-banned-3/unpublish", json=body)
    resp = await gfs_client.post("/gfs/spaces/sp-banned-3/publish", json=publish)
    assert resp.status_code == 200
    assert resp.json()["status"] == "banned"
    assert not await _listed(gfs_client, "sp-banned-3")
    stored = await fed_repo.get_space("sp-banned-3")
    assert stored is not None
    assert stored.status == "banned"


async def test_unpublish_preserves_branding_fields(gfs_client):
    """Withdrawal must not silently drop ``icon_url`` / ``primary_color`` —
    the old row round-trip through ``upsert_space`` dropped both."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    fed_repo = app[gfs_fed_repo_key]
    publish = _sign_publish_body(
        {
            "space_id": "sp-brand",
            "owning_instance": "owner.home",
            "name": "Branded",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#123456",
            "icon_url": "data:image/webp;base64,AAAA",
            "primary_color": "#654321",
        },
        seed=seed,
        ts=_now_iso(),
    )
    await gfs_client.post("/gfs/spaces/sp-brand/publish", json=publish)
    body = _sign_unpublish("sp-brand", seed=seed)
    assert (
        await gfs_client.delete("/gfs/spaces/sp-brand/unpublish", json=body)
    ).status_code == 200

    stored = await fed_repo.get_space("sp-brand")
    assert stored is not None
    assert stored.icon_url == "data:image/webp;base64,AAAA"
    assert stored.primary_color == "#654321"
    assert stored.accent_color == "#123456"

    # And they survive the re-publish round-trip too.
    await gfs_client.post("/gfs/spaces/sp-brand/publish", json=publish)
    detail = (await gfs_client.get("/gfs/spaces/sp-brand")).json()
    assert detail["icon_url"] == "data:image/webp;base64,AAAA"
    assert detail["primary_color"] == "#654321"


async def test_unpublish_preserves_tofu_pinned_identity_key(gfs_client):
    """Withdrawal must not clear the TOFU-pinned space authority key, and a
    re-publish offering a DIFFERENT key must still keep the pinned one — the
    withdrawn row has to stay visible to ``publish_space``'s owner/TOFU
    checks, or a re-publish would look like a first publish."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    fed_repo = app[gfs_fed_repo_key]
    pinned = "11" * 32
    base = {
        "space_id": "sp-tofu",
        "owning_instance": "owner.home",
        "name": "Pinned",
        "description": "",
        "about_markdown": "",
        "cover_url": "",
        "min_age": 0,
        "category": "general",
        "accent_color": "#D2542A",
        "icon_url": "",
        "primary_color": "#D2542A",
    }
    first = _sign_publish_body({**base, "identity_public_key": pinned}, seed=seed)
    await gfs_client.post("/gfs/spaces/sp-tofu/publish", json=first)

    body = _sign_unpublish("sp-tofu", seed=seed)
    await gfs_client.delete("/gfs/spaces/sp-tofu/unpublish", json=body)
    stored = await fed_repo.get_space("sp-tofu")
    assert stored is not None
    assert stored.identity_public_key == pinned
    assert stored.owning_instance == "owner.home"

    swapped = _sign_publish_body({**base, "identity_public_key": "22" * 32}, seed=seed)
    assert (
        await gfs_client.post("/gfs/spaces/sp-tofu/publish", json=swapped)
    ).status_code == 200
    stored = await fed_repo.get_space("sp-tofu")
    assert stored is not None
    assert stored.identity_public_key == pinned


# ── POST /gfs/instance (signed display-name update) ─────────────────────


def _sign_body(body: dict, *, seed: bytes) -> dict:
    canonical = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return {**body, "signature": b64url_encode(sign_ed25519(seed, canonical))}


async def test_instance_update_happy_path_200(gfs_client):
    """A registered instance renames itself with a valid signature + fresh ts."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="rename.home")
    ts = datetime.now(UTC).isoformat()
    body = _sign_body(
        {"instance_id": "rename.home", "display_name": "Fresh Name", "ts": ts},
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/instance", json=body)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload == {"status": "ok", "instance_id": "rename.home"}

    stored = await app[gfs_fed_repo_key].get_instance("rename.home")
    assert stored is not None
    assert stored.display_name == "Fresh Name"


async def test_instance_update_unknown_instance_403(gfs_client):
    """An instance the GFS hasn't registered can't rename — 403."""
    ts = datetime.now(UTC).isoformat()
    body = {
        "instance_id": "ghost.home",
        "display_name": "Ghost",
        "ts": ts,
        "signature": "AAAA",
    }
    resp = await gfs_client.post("/gfs/instance", json=body)
    assert resp.status_code == 403


async def test_instance_update_bad_signature_403(gfs_client):
    """A signature from the wrong key fails verification — 403."""
    app = gfs_client.server.app
    await _register_owner(app, instance_id="known.home")
    other_seed = generate_identity_keypair().private_key
    ts = datetime.now(UTC).isoformat()
    body = _sign_body(
        {"instance_id": "known.home", "display_name": "Hijack", "ts": ts},
        seed=other_seed,
    )
    resp = await gfs_client.post("/gfs/instance", json=body)
    assert resp.status_code == 403
    err = resp.json()
    assert "signature" in err["error"].lower()


async def test_instance_update_stale_timestamp_403(gfs_client):
    """A stale ts is rejected with 403 (replay guard)."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="stale.home")
    ts = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    body = _sign_body(
        {"instance_id": "stale.home", "display_name": "Late", "ts": ts},
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/instance", json=body)
    assert resp.status_code == 403


async def test_instance_update_overlong_name_422(gfs_client):
    """A >80-char display_name maps to 422."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="long.home")
    ts = datetime.now(UTC).isoformat()
    name = "z" * 81
    body = _sign_body(
        {"instance_id": "long.home", "display_name": name, "ts": ts},
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/instance", json=body)
    assert resp.status_code == 422


async def test_instance_update_missing_field_400(gfs_client):
    """A missing required field is a 400 before any verification."""
    app = gfs_client.server.app
    await _register_owner(app, instance_id="incomplete.home")
    resp = await gfs_client.post(
        "/gfs/instance",
        json={"instance_id": "incomplete.home"},
    )
    assert resp.status_code == 400


async def test_publish_space_caps_about_markdown(gfs_client):
    """An oversized about_markdown is truncated at storage (DB-bloat /
    render-cost guard) — the signature still validates the full value."""
    from socialhome.global_server.federation import MAX_ABOUT_MARKDOWN_CHARS

    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, auto_accept=True)
    big = "x" * (MAX_ABOUT_MARKDOWN_CHARS + 5000)
    body = _sign_publish_body(
        {
            "space_id": "sp-big",
            "owning_instance": "owner.home",
            "name": "Big",
            "description": "",
            "about_markdown": big,
            "cover_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "icon_url": "",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-big/publish", json=body)
    assert resp.status_code == 200
    stored = await app[gfs_fed_repo_key].get_space("sp-big")
    assert stored is not None
    assert len(stored.about_markdown) == MAX_ABOUT_MARKDOWN_CHARS


# ── join_mode on the publish body / directory row ───────────────────────


async def test_publish_round_trips_join_mode(gfs_client):
    """A signed publish carrying ``join_mode`` stores it and serves it back
    on both directory reads — the GFS now KNOWS whether a listed space is
    publicly readable."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="jm.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-jm-open",
            "owning_instance": "jm.home",
            "name": "Open Space",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
            "join_mode": "open",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-jm-open/publish", json=body)
    assert resp.status_code == 200
    detail = (await gfs_client.get("/gfs/spaces/sp-jm-open")).json()
    assert detail["join_mode"] == "open"
    listing = (await gfs_client.get("/gfs/spaces")).json()
    assert [s["join_mode"] for s in listing["spaces"]] == ["open"]


async def test_publish_without_join_mode_is_invite_only(gfs_client):
    """An older household ships no ``join_mode`` — the GFS fails CLOSED and
    treats the listing as invite-only (not publicly readable) until the
    owner's next publish tells the truth."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="old.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-jm-legacy",
            "owning_instance": "old.home",
            "name": "Legacy",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-jm-legacy/publish", json=body)
    assert resp.status_code == 200
    detail = (await gfs_client.get("/gfs/spaces/sp-jm-legacy")).json()
    assert detail["join_mode"] == "invite_only"


async def test_publish_unknown_join_mode_falls_back_to_invite_only(gfs_client):
    """Never trust the wire: an unknown join mode normalises to the
    fail-closed value rather than being stored verbatim."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="weird.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-jm-weird",
            "owning_instance": "weird.home",
            "name": "Weird",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
            "join_mode": "everyone-welcome",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-jm-weird/publish", json=body)
    assert resp.status_code == 200
    detail = (await gfs_client.get("/gfs/spaces/sp-jm-weird")).json()
    assert detail["join_mode"] == "invite_only"


async def test_publish_join_mode_is_covered_by_the_signature(gfs_client):
    """``join_mode`` rides INSIDE the signed canonical body — flipping it in
    transit invalidates the signature (403), so a relay can't widen a
    listing's membership gate."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="tamper.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-jm-tamper",
            "owning_instance": "tamper.home",
            "name": "Tamper",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
            "join_mode": "invite_only",
        },
        seed=seed,
    )
    body["join_mode"] = "open"
    resp = await gfs_client.post("/gfs/spaces/sp-jm-tamper/publish", json=body)
    assert resp.status_code == 403


# ── allow_subscribers on the publish body / directory row ────────────────


async def test_publish_round_trips_allow_subscribers(gfs_client):
    """A signed publish carrying ``allow_subscribers`` stores it and serves
    it back on both directory reads — the GFS now KNOWS whether a listed
    space is publicly READABLE, which ``join_mode`` never told it."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="rd.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-readable",
            "owning_instance": "rd.home",
            "name": "Readable Space",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
            # Invite-only AND readable: the broadcast shape the old model
            # could not express at all.
            "join_mode": "invite_only",
            "allow_subscribers": True,
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-readable/publish", json=body)
    assert resp.status_code == 200
    detail = (await gfs_client.get("/gfs/spaces/sp-readable")).json()
    assert detail["allow_subscribers"] is True
    assert detail["join_mode"] == "invite_only"
    listing = (await gfs_client.get("/gfs/spaces")).json()
    assert [s["allow_subscribers"] for s in listing["spaces"]] == [True]


async def test_publish_without_allow_subscribers_is_not_readable(gfs_client):
    """Mixed version, old household → new GFS: the body omits the flag, so
    the GFS fails CLOSED and the listing is not publicly readable until the
    owner's next publish (which ``heal_space_pins`` fires on reconnect)."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="oldrd.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-rd-legacy",
            "owning_instance": "oldrd.home",
            "name": "Legacy",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
            "join_mode": "open",
        },
        seed=seed,
    )
    resp = await gfs_client.post("/gfs/spaces/sp-rd-legacy/publish", json=body)
    assert resp.status_code == 200
    detail = (await gfs_client.get("/gfs/spaces/sp-rd-legacy")).json()
    # Open to JOIN, but nothing to read — the two dials really are separate.
    assert detail["join_mode"] == "open"
    assert detail["allow_subscribers"] is False


async def test_publish_allow_subscribers_is_covered_by_the_signature(gfs_client):
    """The flag rides INSIDE the signed canonical body — flipping it in
    transit invalidates the signature (403), so a relay can't turn a private
    space into a publicly readable one."""
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app, instance_id="rdtamper.home")
    body = _sign_publish_body(
        {
            "space_id": "sp-rd-tamper",
            "owning_instance": "rdtamper.home",
            "name": "Tamper",
            "description": "",
            "about_markdown": "",
            "cover_url": "",
            "icon_url": "",
            "min_age": 0,
            "category": "general",
            "accent_color": "#D2542A",
            "primary_color": "#D2542A",
            "join_mode": "open",
            "allow_subscribers": False,
        },
        seed=seed,
    )
    body["allow_subscribers"] = True
    resp = await gfs_client.post("/gfs/spaces/sp-rd-tamper/publish", json=body)
    assert resp.status_code == 403


def _big_cover_body(space_id: str, *, cover_url: str, icon_url: str = "") -> dict:
    return {
        "space_id": space_id,
        "owning_instance": "owner.home",
        "name": "Big Cover",
        "description": "",
        "about_markdown": "",
        "cover_url": cover_url,
        "min_age": 0,
        "category": "general",
        "accent_color": "#D2542A",
        "icon_url": icon_url,
        "primary_color": "#D2542A",
    }


def _max_image_uri(fill: str = "A") -> str:
    """A ``data:`` URI exactly at the shared per-image bound."""
    return SPACE_IMAGE_DATA_URI_PREFIX + fill * (
        SPACE_IMAGE_DATA_URI_MAX_CHARS - len(SPACE_IMAGE_DATA_URI_PREFIX)
    )


async def test_publish_space_with_a_large_cover_is_not_rejected_as_too_large(
    gfs_client,
):
    """A publish carrying a maximal cover + icon must be READ, not bounced.

    The publish embeds the space's cover + icon as base64 ``data:`` URIs; a
    1200px WebP cover can base64 to over a megabyte. aiohttp's default 1 MiB
    ``client_max_size`` rejected that with "400 Invalid JSON body: Content
    Too Large" before the handler ran, so a space with a cover simply could
    not be published. The route now reads under its own
    ``SPACE_PUBLISH_MAX_BODY_BYTES``; a body with BOTH images at the shared
    bound (~4 MiB) publishes and both images are stored intact.
    """
    seed, _pk = await _register_owner(gfs_client.server.app, auto_accept=True)
    cover, icon = _max_image_uri("A"), _max_image_uri("B")
    body = _sign_publish_body(
        _big_cover_body("sp-big", cover_url=cover, icon_url=icon), seed=seed
    )
    assert len(json.dumps(body)) > 1024 * 1024  # past aiohttp's default
    resp = await gfs_client.post("/gfs/spaces/sp-big/publish", json=body)
    # The whole point: it is READ and accepted, not 400 "Content Too Large".
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "active"
    stored = await gfs_client.server.app[gfs_fed_repo_key].get_space("sp-big")
    assert stored.cover_url == cover
    assert stored.icon_url == icon


async def test_publish_space_drops_an_image_over_the_shared_bound(gfs_client):
    """An image past ``SPACE_IMAGE_DATA_URI_MAX_CHARS`` is not stored — the
    GFS keeps the same bound the household embeds under, so its DB can't be
    bloated by an oversized image — but the listing itself still publishes
    (a truncated data URI would be a broken image, so it is dropped)."""
    seed, _pk = await _register_owner(gfs_client.server.app, auto_accept=True)
    body = _sign_publish_body(
        _big_cover_body("sp-over", cover_url=_max_image_uri() + "A"), seed=seed
    )
    resp = await gfs_client.post("/gfs/spaces/sp-over/publish", json=body)
    assert resp.status_code == 200, resp.text
    stored = await gfs_client.server.app[gfs_fed_repo_key].get_space("sp-over")
    assert stored is not None
    assert stored.cover_url == ""
    assert stored.name == "Big Cover"


async def test_publish_space_body_over_the_route_cap_is_413(gfs_client):
    """The raised ceiling is still a ceiling: a body past
    ``SPACE_PUBLISH_MAX_BODY_BYTES`` is refused with 413 before it is parsed
    — whether it declares its length or streams chunked."""
    await _register_owner(gfs_client.server.app, auto_accept=True)
    oversized = b'{"pad":"' + b"A" * SPACE_PUBLISH_MAX_BODY_BYTES + b'"}'
    resp = await gfs_client.post(
        "/gfs/spaces/sp-huge/publish",
        content=oversized,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413

    async def _chunks():
        for off in range(0, len(oversized), 256 * 1024):
            yield oversized[off : off + 256 * 1024]

    resp = await gfs_client.post(
        "/gfs/spaces/sp-huge/publish",
        content=_chunks(),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


async def test_publish_space_non_object_body_is_400(gfs_client):
    resp = await gfs_client.post("/gfs/spaces/sp-x/publish", json=["not", "a", "dict"])
    assert resp.status_code == 400


async def test_other_gfs_routes_keep_the_default_body_limit(gfs_client):
    """The larger ceiling is scoped to the publish route: every other GFS
    route (here the unauthenticated ``/gfs/register``) still refuses a body
    past the server's 1 MiB default rather than buffering it."""
    big = {"instance_id": "x", "pad": "A" * (2 * 1024 * 1024)}
    resp = await gfs_client.post("/gfs/register", json=big)
    assert resp.status_code == 413


async def test_a_refused_body_still_carries_the_security_headers(gfs_client):
    """The server answers an oversized body itself, before any middleware
    runs: the security headers must still be on that answer."""
    big = {"instance_id": "x", "pad": "A" * (2 * 1024 * 1024)}
    resp = await gfs_client.post("/gfs/register", json=big)
    assert resp.status_code == 413
    for name, value in SECURITY_HEADERS.items():
        assert resp.headers.get(name) == value, name


def test_space_publish_cap_fits_two_maximal_images_and_metadata():
    """The household's embed bound and the GFS route cap agree: two maximal
    images plus generous metadata fit, so art can never sink a publish."""
    assert 2 * SPACE_IMAGE_DATA_URI_MAX_CHARS + 512 * 1024 < (
        SPACE_PUBLISH_MAX_BODY_BYTES
    )


# ── v_44: owner-certified re-pin over the wire ─────────────────────────────


async def test_publish_route_repins_and_detail_serves_only_key_and_seq(
    gfs_client,
):
    """``POST /gfs/spaces/{id}/publish`` with an owner cert re-pins, and
    ``GET /gfs/spaces/{id}`` serves the cert (so a subscriber can heal)
    with nothing in it beyond the space, owner and key facts."""
    from socialhome.authority_cert import sign_authority_cert
    from socialhome.crypto import derive_instance_id

    app = gfs_client.server.app
    owner = generate_identity_keypair()
    owner_id = derive_instance_id(owner.public_key)
    await _register_owner(app, instance_id=owner_id)
    # Re-register with the derivable key (``_register_owner`` mints its own).
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id=owner_id,
            display_name="o",
            public_key=owner.public_key.hex(),
            status="active",
            auto_accept=True,
        )
    )
    k1 = generate_identity_keypair()
    k2 = generate_identity_keypair()
    base = {
        "space_id": "sp-rot",
        "owning_instance": owner_id,
        "name": "Rot",
        "description": "",
        "about_markdown": "",
        "cover_url": "",
        "icon_url": "",
        "min_age": 0,
        "category": "general",
        "accent_color": "#D2542A",
        "primary_color": "#D2542A",
    }
    first = _sign_publish_body(
        {**base, "identity_public_key": k1.public_key.hex()},
        seed=owner.private_key,
        ts=_now_iso(),
    )
    assert (
        await gfs_client.post("/gfs/spaces/sp-rot/publish", json=first)
    ).status_code == 200
    cert = sign_authority_cert(
        space_id="sp-rot",
        owner_instance_id=owner_id,
        owner_seed=owner.private_key,
        owner_pk_hex=owner.public_key.hex(),
        authority_pk_hex=k2.public_key.hex(),
        key_epoch=1,
    )
    second = _sign_publish_body(
        {**base, "identity_public_key": k2.public_key.hex(), "authority_cert": cert},
        seed=owner.private_key,
        ts=_now_iso(),
    )
    assert (
        await gfs_client.post("/gfs/spaces/sp-rot/publish", json=second)
    ).status_code == 200
    body = (await gfs_client.get("/gfs/spaces/sp-rot")).json()
    assert body["identity_public_key"] == k2.public_key.hex()
    # The GFS's own +1-per-re-pin counter, never the owner's (wall-clock)
    # epoch: followers order pins without learning WHEN a revocation was.
    assert body["authority_rotation_seq"] == 1
    assert "authority_key_epoch" not in body
    # The cert stays inside the GFS: no owner identity key, no rotation
    # time on an unauthenticated page.
    assert "authority_cert" not in body
    blob = json.dumps(body)
    assert owner.public_key.hex() not in blob
    assert cert["issued_at"] not in blob
    listing = (await gfs_client.get("/gfs/spaces")).json()
    assert [s["authority_rotation_seq"] for s in listing["spaces"]] == [1]
    assert all("authority_cert" not in s for s in listing["spaces"])
    stored = await fed_repo.get_space("sp-rot")
    assert stored.authority_cert == cert


async def test_publish_route_rejects_a_non_object_cert(gfs_client):
    app = gfs_client.server.app
    seed, _pk = await _register_owner(app)
    body = _sign_publish_body(
        {
            "space_id": "sp-x",
            "owning_instance": "owner.home",
            "name": "X",
            "authority_cert": "not-an-object",
        },
        seed=seed,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-x/publish", json=body)
    assert resp.status_code == 400


async def test_a_re_publish_keeps_an_accepted_space_active(gfs_client):
    """Fourth review G2: on a GFS that doesn't auto-accept, a moderator
    accepts a pending space; the owner's next routine publish must not
    demote it to pending again (its media uploads would all be 403). A
    pending space stays pending, a banned one banned."""
    app = gfs_client.server.app
    fed_repo = app[gfs_fed_repo_key]
    seed, _pk = await _register_owner(app, auto_accept=False)

    async def publish(name: str) -> str:
        body = _sign_publish_body(
            {
                "space_id": "sp-acc",
                "owning_instance": "owner.home",
                "name": name,
                "description": "",
                "about_markdown": "",
                "cover_url": "",
                "min_age": 0,
                "category": "general",
                "accent_color": "#D2542A",
                "icon_url": "",
                "primary_color": "#D2542A",
            },
            seed=seed,
        )
        resp = await gfs_client.post("/gfs/spaces/sp-acc/publish", json=body)
        assert resp.status_code == 200
        return resp.json()["status"]

    assert await publish("First") == "pending"
    assert await publish("Still pending") == "pending"
    await fed_repo.set_space_status("sp-acc", "active")  # the moderator accepts
    assert await publish("Renamed") == "active"
    assert (await fed_repo.get_space("sp-acc")).status == "active"
    await fed_repo.set_space_status("sp-acc", "banned")
    assert await publish("Again") == "banned"


# ── ``withdrawn: true`` — a pin-only re-pin, and the pinned key in the answer ──


async def _derivable_owner(app):
    """Register an owner whose instance id DERIVES from its key, as an
    authority cert requires. Returns ``(keypair, instance_id)``."""
    owner = generate_identity_keypair()
    owner_id = derive_instance_id(owner.public_key)
    await app[gfs_fed_repo_key].upsert_instance(
        ClientInstance(
            instance_id=owner_id,
            display_name="o",
            public_key=owner.public_key.hex(),
            status="active",
            auto_accept=True,
        )
    )
    return owner, owner_id


def _pin_body(space_id: str, owner_id: str, *, name: str, key_hex: str) -> dict:
    return {
        "space_id": space_id,
        "owning_instance": owner_id,
        "name": name,
        "description": "",
        "about_markdown": "",
        "cover_url": "",
        "icon_url": "",
        "min_age": 0,
        "category": "general",
        "accent_color": "#D2542A",
        "primary_color": "#D2542A",
        "identity_public_key": key_hex,
    }


async def test_publish_answers_with_the_key_this_gfs_pins(gfs_client):
    """Every publish answers with the pinned authority key, so a household
    can tell whether its re-pin took: an uncertified swap is answered with
    the OLD key."""
    owner, owner_id = await _derivable_owner(gfs_client.server.app)
    k1 = generate_identity_keypair()
    k2 = generate_identity_keypair()
    first = _sign_publish_body(
        _pin_body("sp-pin", owner_id, name="Pin", key_hex=k1.public_key.hex()),
        seed=owner.private_key,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-pin/publish", json=first)
    assert resp.json() == {
        "status": "active",
        "space_id": "sp-pin",
        "identity_public_key": k1.public_key.hex(),
    }
    swap = _sign_publish_body(
        _pin_body("sp-pin", owner_id, name="Pin", key_hex=k2.public_key.hex()),
        seed=owner.private_key,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-pin/publish", json=swap)
    assert resp.json()["identity_public_key"] == k1.public_key.hex()


async def test_publish_without_a_key_answers_an_empty_pin(gfs_client):
    seed, _pk = await _register_owner(gfs_client.server.app)
    body = _sign_publish_body(
        _pin_body("sp-nk", "owner.home", name="NK", key_hex=""),
        seed=seed,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-nk/publish", json=body)
    assert resp.json()["identity_public_key"] == ""


async def _gfs_key(gfs_client) -> str:
    """The identity key this GFS serves — what a household pins and binds."""
    return ((await gfs_client.get("/gfs/info")).json())["public_key"]


@pytest.mark.security
async def test_unpublish_route_takes_the_addressed_server(gfs_client):
    seed, _pk = await _register_owner(gfs_client.server.app)
    first = _sign_publish_body(
        _pin_body("sp-ua", "owner.home", name="UA", key_hex=""),
        seed=seed,
        ts=_now_iso(),
    )
    assert (
        await gfs_client.post("/gfs/spaces/sp-ua/publish", json=first)
    ).status_code == 200
    fed_repo = gfs_client.server.app[gfs_fed_repo_key]
    for key, status, withdrawn in (
        ("6b" * 32, 403, False),
        (await _gfs_key(gfs_client), 200, True),
    ):
        ts = _now_iso()
        canonical = json.dumps(
            {
                "action": "unpublish",
                "gfs_key": key,
                "owning_instance": "owner.home",
                "space_id": "sp-ua",
                "ts": ts,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        body = {
            "owning_instance": "owner.home",
            "ts": ts,
            "gfs_key": key,
            "signature": b64url_encode(sign_ed25519(seed, canonical)),
        }
        resp = await gfs_client.post("/gfs/spaces/sp-ua/unpublish", json=body)
        assert resp.status_code == status
        assert (await fed_repo.get_space("sp-ua")).withdrawn is withdrawn


@pytest.mark.security
async def test_withdrawn_publish_route_repins_a_withdrawn_listing(gfs_client):
    app = gfs_client.server.app
    fed_repo = app[gfs_fed_repo_key]
    owner, owner_id = await _derivable_owner(app)
    k1 = generate_identity_keypair()
    k2 = generate_identity_keypair()
    first = _sign_publish_body(
        _pin_body("sp-wd", owner_id, name="Birds", key_hex=k1.public_key.hex()),
        seed=owner.private_key,
        ts=_now_iso(),
    )
    assert (
        await gfs_client.post("/gfs/spaces/sp-wd/publish", json=first)
    ).status_code == 200
    await fed_repo.set_space_withdrawn("sp-wd", True)
    cert = sign_authority_cert(
        space_id="sp-wd",
        owner_instance_id=owner_id,
        owner_seed=owner.private_key,
        owner_pk_hex=owner.public_key.hex(),
        authority_pk_hex=k2.public_key.hex(),
        key_epoch=1,
    )
    repin = _sign_publish_body(
        {
            **_pin_body("sp-wd", owner_id, name="", key_hex=k2.public_key.hex()),
            "authority_cert": cert,
            "withdrawn": True,
            "gfs_key": await _gfs_key(gfs_client),
        },
        seed=owner.private_key,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-wd/publish", json=repin)
    assert resp.status_code == 200
    # The same body minus the addressee, or for another server: refused.
    for other in ({}, {"gfs_key": "6b" * 32}):
        bad = _sign_publish_body(
            {
                **_pin_body("sp-wd", owner_id, name="", key_hex=k2.public_key.hex()),
                "authority_cert": cert,
                "withdrawn": True,
                **other,
            },
            seed=owner.private_key,
            ts=_now_iso(),
        )
        refused = await gfs_client.post("/gfs/spaces/sp-wd/publish", json=bad)
        assert refused.status_code == 403
    assert resp.json() == {
        "status": "active",
        "space_id": "sp-wd",
        "identity_public_key": k2.public_key.hex(),
    }
    stored = await fed_repo.get_space("sp-wd")
    assert stored.withdrawn is True
    assert stored.name == "Birds"
    assert stored.authority_cert == cert
    assert not await _listed(gfs_client, "sp-wd")


@pytest.mark.security
async def test_withdrawn_publish_route_unknown_space_is_404(gfs_client):
    seed, _pk = await _register_owner(gfs_client.server.app)
    body = _sign_publish_body(
        {
            **_pin_body("sp-gone", "owner.home", name="", key_hex=""),
            "withdrawn": True,
            "gfs_key": await _gfs_key(gfs_client),
        },
        seed=seed,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-gone/publish", json=body)
    assert resp.status_code == 404
    assert resp.json() == {"error": "not listed"}
    fed_repo = gfs_client.server.app[gfs_fed_repo_key]
    assert await fed_repo.get_space("sp-gone") is None
    # An unsigned caller gets the same 403 as for any space — never the 404.
    resp = await gfs_client.post(
        "/gfs/spaces/sp-gone/publish", json={**body, "signature": "AAAA"}
    )
    assert resp.status_code == 403


@pytest.mark.parametrize("value", [False, "yes", 1, None])
async def test_withdrawn_publish_route_rejects_anything_but_true(gfs_client, value):
    seed, _pk = await _register_owner(gfs_client.server.app)
    body = _sign_publish_body(
        {
            "space_id": "sp-bad",
            "owning_instance": "owner.home",
            "name": "Bad",
            "withdrawn": value,
        },
        seed=seed,
        ts=_now_iso(),
    )
    resp = await gfs_client.post("/gfs/spaces/sp-bad/publish", json=body)
    assert resp.status_code == 400
    fed_repo = gfs_client.server.app[gfs_fed_repo_key]
    assert await fed_repo.get_space("sp-bad") is None
