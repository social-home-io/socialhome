"""Tests for socialhome.auth (authentication strategies)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from wirehawk.testing import make_mocked_async_request

from socialhome.auth import (
    BearerTokenStrategy,
    ChainedStrategy,
    HaIngressStrategy,
    require_auth,
    sha256_token_hash,
)


class _FakeRequest:
    """Minimal stand-in for a request, as used by auth strategies."""

    def __init__(self, headers: dict | None = None, query: dict | None = None):
        self.headers = headers or {}
        self.query = query or {}


@pytest.fixture
async def env(tmp_dir):
    """Auth-focused env: real DB + UserService + a provisioned user with a token."""
    from socialhome.crypto import derive_instance_id, generate_identity_keypair
    from socialhome.db.database import AsyncDatabase
    from socialhome.infrastructure.event_bus import EventBus
    from socialhome.repositories.user_repo import SqliteUserRepo
    from socialhome.services.user_service import UserService

    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )

    class Env:
        pass

    e = Env()
    e.db = db
    e.kp = kp
    e.iid = iid
    e.bus = EventBus()
    e.user_repo = SqliteUserRepo(db)
    e.user_svc = UserService(e.user_repo, e.bus, own_instance_public_key=kp.public_key)

    e.user = await e.user_svc.provision(username="testuser", display_name="Test User")
    _, e.raw_token = await e.user_svc.create_api_token("testuser", label="test")
    e.token_hash = sha256_token_hash(e.raw_token)

    yield e
    await db.shutdown()


async def test_bearer_strategy_header(env):
    """Bearer token in Authorization header authenticates and returns AuthContext."""
    strategy = BearerTokenStrategy(env.user_repo)
    req = _FakeRequest(headers={"Authorization": f"Bearer {env.raw_token}"})
    ctx = await strategy.authenticate(req)
    assert ctx is not None
    assert ctx.username == "testuser"
    assert ctx.auth_method == "api_token"


async def test_bearer_strategy_query(env):
    """Token in ?token= query param authenticates (simulates WebSocket)."""
    strategy = BearerTokenStrategy(env.user_repo)
    req = _FakeRequest(query={"token": env.raw_token})
    ctx = await strategy.authenticate(req)
    assert ctx is not None
    assert ctx.username == "testuser"


async def test_bearer_strategy_bad_token(env):
    """Invalid token returns None rather than raising."""
    strategy = BearerTokenStrategy(env.user_repo)
    req = _FakeRequest(headers={"Authorization": "Bearer totally-invalid-token"})
    ctx = await strategy.authenticate(req)
    assert ctx is None


async def test_bearer_strategy_no_creds(env):
    """Missing Authorization header and no query param returns None."""
    strategy = BearerTokenStrategy(env.user_repo)
    req = _FakeRequest()
    ctx = await strategy.authenticate(req)
    assert ctx is None


async def test_ha_ingress_strategy(env):
    """X-Remote-User-Name authenticates the user when accompanied by
    the canonical ``X-Hass-Source: core.ingress`` marker — Core set
    that header by direct assignment on every ingress hop, so its
    presence proves the request passed Core's auth before reaching us."""
    strategy = HaIngressStrategy(env.user_repo)
    req = _FakeRequest(
        headers={
            "X-Hass-Source": "core.ingress",
            "X-Remote-User-Name": "testuser",
        }
    )
    ctx = await strategy.authenticate(req)
    assert ctx is not None
    assert ctx.username == "testuser"
    assert ctx.auth_method == "ha_ingress"


async def test_ha_ingress_missing_header(env):
    """Missing X-Remote-User-Name returns None."""
    strategy = HaIngressStrategy(env.user_repo)
    assert await strategy.authenticate(_FakeRequest()) is None


async def test_ha_ingress_username_without_hass_source_rejected(env):
    """A request carrying ``X-Remote-User-Name`` but missing
    ``X-Hass-Source: core.ingress`` did not pass through Core's
    ingress proxy and must not be trusted — even if the username
    matches a real local user."""
    strategy = HaIngressStrategy(env.user_repo)
    req = _FakeRequest(headers={"X-Remote-User-Name": "testuser"})
    assert await strategy.authenticate(req) is None


async def test_ha_ingress_unknown_user(env):
    """Header carries a username we don't have a row for → None."""
    strategy = HaIngressStrategy(env.user_repo)
    req = _FakeRequest(
        headers={
            "X-Hass-Source": "core.ingress",
            "X-Remote-User-Name": "stranger",
        }
    )
    assert await strategy.authenticate(req) is None


async def test_chained_strategy(env):
    """First matching strategy wins; no match across all strategies returns None."""
    bearer = BearerTokenStrategy(env.user_repo)
    ingress = HaIngressStrategy(env.user_repo)
    chained = ChainedStrategy(bearer, ingress)

    req_bearer = _FakeRequest(headers={"Authorization": f"Bearer {env.raw_token}"})
    ctx = await chained.authenticate(req_bearer)
    assert ctx is not None
    assert ctx.username == "testuser"

    req_ingress = _FakeRequest(
        headers={
            "X-Hass-Source": "core.ingress",
            "X-Remote-User-Name": "testuser",
            "X-Ingress-Token": "tok",
        }
    )
    ctx2 = await chained.authenticate(req_ingress)
    assert ctx2 is not None
    assert ctx2.username == "testuser"

    ctx3 = await chained.authenticate(_FakeRequest())
    assert ctx3 is None


# ── Middleware + helpers ──────────────────────────────────────────────────


async def test_require_auth_blocks_unauthenticated():
    """require_auth middleware returns 401 for unauthenticated requests."""
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.auth import require_auth

    class NullStrategy:
        async def authenticate(self, request):
            return None

    middleware = require_auth(NullStrategy())
    # Build a minimal mock request
    req = MagicMock()
    req.path = req.raw_path = "/api/protected"
    handler = AsyncMock()

    resp = await middleware(req, handler)
    assert resp.status == 401
    handler.assert_not_called()


async def test_require_auth_passes_authenticated():
    """require_auth attaches AuthContext and calls handler."""
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.auth import USER_KEY, AuthContext, require_auth
    from socialhome.domain.user import User

    user = User(user_id="u1", username="admin", display_name="Admin", is_admin=True)
    ctx = AuthContext.from_user(user, auth_method="test")

    class GoodStrategy:
        async def authenticate(self, request):
            return ctx

    middleware = require_auth(GoodStrategy())
    req = MagicMock()
    req.path = req.raw_path = "/api/protected"
    req.__setitem__ = MagicMock()
    handler = AsyncMock(return_value=MagicMock(status=200))

    _resp = await middleware(req, handler)
    handler.assert_called_once()
    req.__setitem__.assert_called_with(USER_KEY, ctx)


async def test_require_auth_skips_public_paths():
    """Public paths bypass authentication entirely."""
    from unittest.mock import AsyncMock, MagicMock

    from socialhome.auth import require_auth

    class NullStrategy:
        async def authenticate(self, request):
            return None

    middleware = require_auth(NullStrategy())
    req = MagicMock()
    req.path = req.raw_path = "/healthz"
    handler = AsyncMock(return_value=MagicMock(status=200))

    _resp = await middleware(req, handler)
    handler.assert_called_once()  # bypassed auth


@pytest.mark.parametrize(
    "raw_path",
    [
        "/api/apps/x%2Fbundle%2Fy/store",
        "/api/spaces/x%2Fcalendar%2Fexport.ics",
        "/api%2Fme",
    ],
)
async def test_an_encoded_slash_does_not_make_a_path_public(raw_path):
    """An app named ``x/bundle/y`` is no bundle, ``/api%2Fme`` no SPA page."""

    class NullStrategy:
        async def authenticate(self, request):
            return None

    async def handler(request):
        raise AssertionError("reached without a session")

    request = make_mocked_async_request("GET", raw_path)
    resp = await require_auth(NullStrategy())(request, handler)
    assert resp.status == 401


def test_current_user_raises_without_context():
    """current_user raises RuntimeError if no auth context attached."""
    from unittest.mock import MagicMock

    from socialhome.auth import current_user

    req = MagicMock()
    req.get.return_value = None
    with pytest.raises(RuntimeError, match="auth middleware"):
        current_user(req)


def test_current_user_returns_context():
    """current_user returns the attached AuthContext."""
    from unittest.mock import MagicMock

    from socialhome.auth import AuthContext, current_user
    from socialhome.domain.user import User

    user = User(user_id="u1", username="a", display_name="A", is_admin=False)
    ctx = AuthContext.from_user(user, auth_method="test")
    req = MagicMock()
    req.get.return_value = ctx
    assert current_user(req) == ctx


def test_require_admin_non_admin_raises():
    """require_admin raises HTTPForbidden for non-admin user."""
    from unittest.mock import MagicMock

    from wirehawk import web

    from socialhome.auth import AuthContext, require_admin
    from socialhome.domain.user import User

    user = User(user_id="u1", username="a", display_name="A", is_admin=False)
    ctx = AuthContext.from_user(user, auth_method="test")
    req = MagicMock()
    req.get.return_value = ctx
    with pytest.raises(web.HTTPForbidden):
        require_admin(req)


def test_require_admin_admin_ok():
    """require_admin returns context for admin user."""
    from unittest.mock import MagicMock

    from socialhome.auth import AuthContext, require_admin
    from socialhome.domain.user import User

    user = User(user_id="u1", username="a", display_name="A", is_admin=True)
    ctx = AuthContext.from_user(user, auth_method="test")
    req = MagicMock()
    req.get.return_value = ctx
    assert require_admin(req) == ctx


def test_auth_context_from_user():
    """AuthContext.from_user populates all fields."""
    from socialhome.auth import AuthContext
    from socialhome.domain.user import User

    user = User(user_id="u1", username="test", display_name="Test", is_admin=True)
    ctx = AuthContext.from_user(user, auth_method="session", metadata={"k": "v"})
    assert ctx.user_id == "u1"
    assert ctx.is_admin
    assert ctx.auth_method == "session"
    assert ctx.metadata == {"k": "v"}


class _FakeSignedRequest:
    """Minimal request for :class:`SignedMediaStrategy` (path + query + app)."""

    def __init__(self, path: str, query: dict, app: SimpleNamespace):
        self.path = path
        self.query = query
        self.app = app


def _signed_env(path: str, *, ttl: int = 3600):
    """Return a (strategy, request) pair for a freshly signed ``path``."""
    from socialhome.app_keys import media_signer_key
    from socialhome.auth import SignedMediaStrategy
    from socialhome.media_signer import MediaUrlSigner

    signer = MediaUrlSigner(key=b"k" * 32)
    signed = signer.sign(path, ttl=ttl)
    query = dict(
        pair.split("=", 1) for pair in signed.split("?", 1)[1].split("&") if "=" in pair
    )
    app = SimpleNamespace(state={media_signer_key: signer})
    return SignedMediaStrategy(), _FakeSignedRequest(path, query, app)


async def test_signed_strategy_authorises_map_tiles():
    """Map tiles are reachable via a signed URL.

    Leaflet loads tiles through ``<img>``, which carries no
    ``Authorization`` header — and under HA ingress the SPA has no token
    at all — so the signature is the only auth that can work here.
    """
    from socialhome.auth import SIGNED_URL_PRINCIPAL

    strategy, request = _signed_env("/api/map/tiles")
    # Leaflet substitutes the coordinates into the query string; they sit
    # outside the signed envelope, so one signature covers every tile.
    request.query.update({"z": "3", "x": "4", "y": "5"})

    ctx = await strategy.authenticate(request)
    assert ctx is not None
    assert ctx.user_id == SIGNED_URL_PRINCIPAL
    assert ctx.auth_method == "signed_url"
    assert not ctx.is_admin


async def test_signed_strategy_rejects_tile_signature_from_other_path():
    """A signature minted for another resource does not authorise tiles."""
    strategy, request = _signed_env("/api/media/photo.png")
    request.path = "/api/map/tiles"
    request.query.update({"z": "3", "x": "4", "y": "5"})

    assert await strategy.authenticate(request) is None


async def test_signed_strategy_declines_unlisted_path():
    """Paths outside the allow-list are never signed-URL authorised."""
    strategy, request = _signed_env("/api/map/config")
    assert await strategy.authenticate(request) is None


async def test_a_deprovisioned_users_token_no_longer_authenticates(env):
    """Fable: a soft-deleted person's bearer token (admin rights included)
    kept working. Deprovisioning revokes it (owner decision): bringing the
    person back doesn't bring their old sessions back."""
    strategy = BearerTokenStrategy(env.user_repo)
    req = _FakeRequest(headers={"Authorization": f"Bearer {env.raw_token}"})
    await env.user_svc.deprovision("testuser")
    assert await strategy.authenticate(req) is None
    await env.user_svc.provision(username="testuser", display_name="Test User")
    assert await strategy.authenticate(req) is None


async def test_ha_ingress_refuses_a_deprovisioned_user(env):
    strategy = HaIngressStrategy(env.user_repo)
    req = _FakeRequest(
        headers={"X-Hass-Source": "core.ingress", "X-Remote-User-Name": "testuser"}
    )
    await env.user_svc.deprovision("testuser")
    assert await strategy.authenticate(req) is None
    await env.user_svc.provision(username="testuser", display_name="Test User")
    assert await strategy.authenticate(req) is not None


def test_a_protected_account_carries_no_admin_rights():
    """A protected account is not an admin, whatever its row says (a legacy
    row from before the rule): no admin route opens for it."""
    from socialhome.auth import AuthContext
    from socialhome.domain.user import User

    user = User(
        user_id="u1",
        username="kid",
        display_name="Kid",
        is_admin=True,
        child_protection_enabled=True,
    )
    assert AuthContext.from_user(user, auth_method="api_token").is_admin is False
