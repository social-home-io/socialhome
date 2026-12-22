"""Tests for the GFS public highlight routes (§highlights_public).

Exercises both surfaces:

* The public landing page (no auth) — one uniform viewer shell.
* The Ed25519-signed wire endpoints (publish / mint / revoke /
  unpublish) — full sign + verify path, mirroring
  ``test_federation`` so the auth middleware is live.
"""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from socialhome.global_server.app_keys import (
    gfs_fed_repo_key,
    gfs_highlight_pub_service_key,
    gfs_ws_registry_key,
)
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.domain import ClientInstance
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient

from .conftest import assert_strict_public_page


def _config(tmp_dir):
    return GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-test",
    )


def _make_keypair() -> tuple[bytes, str]:
    """Return ``(private_seed, public_key_hex)`` for a fresh Ed25519 pair."""
    sk = Ed25519PrivateKey.generate()
    seed = sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pk_hex = (
        sk.public_key()
        .public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        .hex()
    )
    return seed, pk_hex


def _sign(seed: bytes, body: dict) -> dict:
    """Return ``body`` with an appended urlsafe-base64 Ed25519 signature."""
    canonical = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sk = Ed25519PrivateKey.from_private_bytes(seed)
    sig = base64.urlsafe_b64encode(sk.sign(canonical)).rstrip(b"=").decode("ascii")
    return {**body, "signature": sig}


@pytest.fixture
async def keypair():
    return _make_keypair()


@pytest.fixture
async def client(tmp_dir, keypair):
    seed, pk_hex = keypair
    app = create_gfs_app(_config(tmp_dir))
    async with AsyncTestClient(app) as tc:
        tc._app = app
        tc._seed = seed
        # Seed the author instance — both the FK on
        # ``gfs_highlight_publications.instance_id`` and the signed-wire
        # auth middleware look it up.
        await app[gfs_fed_repo_key].upsert_instance(
            ClientInstance(
                instance_id="inst-author",
                display_name="Author",
                public_key=pk_hex,
                status="active",
            )
        )
        yield tc


def _mark_author_online(app, instance_id: str = "inst-author") -> None:
    """Stub the WS registry as if the author were connected."""

    class _StubWs:
        closed = False

    app[gfs_ws_registry_key]._by_instance[instance_id] = _StubWs()


# ── Public landing page ─────────────────────────────────────────────────


async def test_landing_returns_200_when_token_active_and_author_online(client):
    app = client._app
    registry = app[gfs_highlight_pub_service_key]
    tok, url = await registry.record_publish(
        highlight_id="s-1",
        instance_id="inst-author",
        expires_at=10_000_000_000,
        publish_signature="",
    )
    _mark_author_online(app)
    # ``url`` points at the configured base_url; we hit the local
    # path-only counterpart against the test client.
    path = f"/highlight/inst-author/s-1/{tok.token}"
    assert path in url

    resp = await client.get(path)
    assert resp.status_code == 200
    text = resp.text
    assert "Highlight coming soon" in text or "<html" in text
    # ``<base href>`` anchors the relative ``static/...`` script src to
    # the GFS root rather than the deep document URL — keeps the page
    # portable to a path-prefixed deployment.
    assert "<base href='/'>" in text
    assert "src='static/highlight_public_viewer.js'" in text
    assert "src='/static/highlight_public_viewer.js'" not in text


def _page_shape(resp, text: str) -> tuple:
    """Status + body + every header except the per-request ``Date``."""
    headers = sorted(
        (k.lower(), v) for k, v in resp.headers.items() if k.lower() != "date"
    )
    return resp.status_code, text, headers


@pytest.mark.security
async def test_landing_page_is_identical_for_every_publication_state(client):
    """The landing page must not be an author-presence (or token-validity)
    oracle: online, offline, revoked, unpublished, wrong highlight id and
    never-issued tokens all get the byte-identical viewer shell for the
    same URL. Only the streaming step can tell — and only on success."""
    app = client._app
    registry = app[gfs_highlight_pub_service_key]
    tok, _url = await registry.record_publish(
        highlight_id="s-1",
        instance_id="inst-author",
        expires_at=10_000_000_000,
        publish_signature="",
    )
    path = f"/highlight/inst-author/s-1/{tok.token}"
    shapes = []

    # Author offline, publication live.
    resp = await client.get(path)
    shapes.append(_page_shape(resp, resp.text))
    # Author online, publication live.
    _mark_author_online(app)
    resp = await client.get(path)
    shapes.append(_page_shape(resp, resp.text))
    # Token revoked (author still online).
    await registry.revoke_token(tok.token, "inst-author")
    resp = await client.get(path)
    shapes.append(_page_shape(resp, resp.text))
    # Publication gone entirely, author offline.
    await registry.remove_publish("s-1", "inst-author")
    app[gfs_ws_registry_key]._by_instance.pop("inst-author", None)
    resp = await client.get(path)
    shapes.append(_page_shape(resp, resp.text))

    assert all(shape == shapes[0] for shape in shapes), shapes
    status, text, _headers = shapes[0]
    assert status == 200
    assert "highlight_public_viewer.js" in text
    assert "offline" not in text.lower()


@pytest.mark.security
async def test_landing_page_never_names_author_presence(client):
    """Never-issued token and mismatched highlight id render the same
    neutral shell — no "offline" / "ended" wording the server could only
    pick by looking at state."""
    for path in (
        "/highlight/inst-author/s-1/never-issued",
        "/highlight/inst-nope/s-1/never-issued",
    ):
        resp = await client.get(path)
        assert resp.status_code == 200
        text = (resp.text).lower()
        assert "offline" not in text
        assert "has ended" not in text
        assert "unavailable" not in text


# ── Signed-wire endpoints ───────────────────────────────────────────────


async def test_publish_endpoint_rejects_missing_signature(client):
    """No signature on the body → 401 from `_rtc_authenticate`."""
    resp = await client.post(
        "/gfs/highlights/s-1/publish",
        json={"instance_id": "inst-author", "highlight_id": "s-1", "expires_at": 1},
    )
    assert resp.status_code in (401, 403)


async def test_publish_signed_creates_publication_and_returns_url(client):
    body = _sign(
        client._seed,
        {
            "instance_id": "inst-author",
            "highlight_id": "s-1",
            "expires_at": 10_000_000_000,
            "label": "twitter",
        },
    )
    resp = await client.post("/gfs/highlights/s-1/publish", json=body)
    assert resp.status_code == 201
    data = resp.json()
    assert data["token"]
    assert data["url"].startswith("http://gfs.test/highlight/inst-author/s-1/")
    assert data["label"] == "twitter"


async def test_publish_rejects_highlight_id_mismatch(client):
    """URL highlight_id and body highlight_id must agree."""
    body = _sign(
        client._seed,
        {
            "instance_id": "inst-author",
            "highlight_id": "s-OTHER",
            "expires_at": 10_000_000_000,
        },
    )
    resp = await client.post("/gfs/highlights/s-1/publish", json=body)
    assert resp.status_code == 422


async def test_publish_rejects_invalid_expires_at(client):
    body = _sign(
        client._seed,
        {
            "instance_id": "inst-author",
            "highlight_id": "s-1",
            "expires_at": 0,
        },
    )
    resp = await client.post("/gfs/highlights/s-1/publish", json=body)
    assert resp.status_code == 422


async def test_mint_extra_token_under_existing_pub(client):
    # First publish creates the parent + first token.
    body = _sign(
        client._seed,
        {
            "instance_id": "inst-author",
            "highlight_id": "s-1",
            "expires_at": 10_000_000_000,
        },
    )
    await client.post("/gfs/highlights/s-1/publish", json=body)
    # Then a second token under the same publication.
    extra = _sign(
        client._seed,
        {"instance_id": "inst-author", "label": "email"},
    )
    resp = await client.post("/gfs/highlights/s-1/tokens", json=extra)
    assert resp.status_code == 201
    data = resp.json()
    assert data["label"] == "email"


async def test_mint_token_without_publish_returns_404(client):
    extra = _sign(
        client._seed,
        {"instance_id": "inst-author", "label": "email"},
    )
    resp = await client.post("/gfs/highlights/s-no-pub/tokens", json=extra)
    assert resp.status_code == 404


async def test_revoke_signed_drops_token(client):
    publish = _sign(
        client._seed,
        {
            "instance_id": "inst-author",
            "highlight_id": "s-1",
            "expires_at": 10_000_000_000,
        },
    )
    publish_resp = await client.post("/gfs/highlights/s-1/publish", json=publish)
    token = publish_resp.json()["token"]

    revoke = _sign(client._seed, {"instance_id": "inst-author", "token": token})
    resp = await client.post(f"/gfs/highlight_tokens/{token}/revoke", json=revoke)
    assert resp.status_code == 200


async def test_revoke_unknown_token_returns_404(client):
    revoke = _sign(
        client._seed,
        {"instance_id": "inst-author", "token": "nope"},
    )
    resp = await client.post("/gfs/highlight_tokens/nope/revoke", json=revoke)
    assert resp.status_code == 404


async def test_unpublish_signed_removes_publication(client):
    publish = _sign(
        client._seed,
        {
            "instance_id": "inst-author",
            "highlight_id": "s-1",
            "expires_at": 10_000_000_000,
        },
    )
    await client.post("/gfs/highlights/s-1/publish", json=publish)

    unpublish = _sign(
        client._seed,
        {"instance_id": "inst-author", "highlight_id": "s-1"},
    )
    resp = await client.post("/gfs/highlights/s-1/unpublish", json=unpublish)
    assert resp.status_code == 200


async def test_unpublish_unknown_returns_404(client):
    unpublish = _sign(
        client._seed,
        {"instance_id": "inst-author", "highlight_id": "s-missing"},
    )
    resp = await client.post(
        "/gfs/highlights/s-missing/unpublish",
        json=unpublish,
    )
    assert resp.status_code == 404


# ── Strict CSP on the viewer + its fallback pages ───────────────────────


async def test_viewer_page_is_not_cached(client):
    """The URL (and the boot JSON in the body) carries the share token — a
    bearer credential — so no shared or browser cache may keep the page."""
    resp = await client.get("/highlight/inst-author/s-1/some-token")
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"


async def test_viewer_page_has_strict_csp(client):
    resp = await client.get("/highlight/inst-author/s-csp/nope")
    assert resp.status_code == 200
    assert_strict_public_page(resp, resp.text)


async def test_viewer_page_escapes_the_url_segments(client):
    """The shell echoes ``instance_id`` / ``highlight_id`` from the URL
    path into its boot JSON — percent-decoded by the router, so
    attacker-chosen. ``script_json`` must keep them from breaking out of
    the inline ``<script>`` (reflected markup on the GFS origin)."""
    resp = await client.get(
        "/highlight/%3Cscript%3E%3Cimg%20src%3Dx%3E/%3Cb%3Ehl/no-such-token"
    )
    assert resp.status_code == 200
    text = resp.text
    assert "<script><img src=x>" not in text
    assert "<img src=x>" not in text
    assert "<b>hl" not in text
    assert_strict_public_page(resp, text)


async def test_an_encoded_slash_never_lands_inside_one_segment(client):
    """The router decodes ``%2F`` before it matches, so an encoded slash
    splits the segment and the viewer route does not match: an id with a
    slash in it never reaches the page."""
    resp = await client.get(
        "/highlight/%3C%2Fscript%3E%3Cimg%20src%3Dx%3E/hl/no-such-token"
    )
    assert resp.status_code == 404
    assert "<img src=x>" not in resp.text
