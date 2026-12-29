"""Tests for socialhome.auth (authentication strategies)."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import quote

import pytest
from wirehawk import web
from wirehawk.testing import make_mocked_async_request

from socialhome.app_keys import media_signer_key
from socialhome.auth import (
    BearerTokenStrategy,
    ChainedStrategy,
    HaIngressStrategy,
    SignedMediaStrategy,
    ingress_request_key,
    require_auth,
    sha256_token_hash,
    token_request_key,
)
from socialhome.media_signer import MediaUrlSigner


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

    @property
    def raw_path(self) -> str:
        return quote(self.path)


def _signed_env(path: str, *, ttl: int = 3600):
    """Return a (strategy, request) pair for a freshly signed ``path``."""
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


async def _signed_request_auth(signed_path: str, sent_path: str):
    """Send *sent_path* with the signature minted for *signed_path*."""
    signer = MediaUrlSigner(key=b"k" * 32)
    app = web.Application()
    app.state[media_signer_key] = signer
    query = signer.sign(signed_path).partition("?")[2]
    request = make_mocked_async_request("GET", f"{sent_path}?{query}", app=app)
    return await SignedMediaStrategy().authenticate(request)


@pytest.mark.parametrize(
    ("signed_path", "sent_path"),
    [
        ("/api/spaces/s1/cover", "/api/spaces/s1%2Fcover"),
        ("/api/spaces/s1/icon", "/api/spaces/s1%2ficon"),
        ("/api/users/u1/picture", "/api/users%2Fu1/picture"),
        ("/api/media/a.webp", "/api%2Fmedia%2Fa.webp"),
        # An encoded slash in a name is no path of its own either.
        ("/api/media/a/b.webp", "/api/media/a%2Fb.webp"),
    ],
)
async def test_a_signature_does_not_open_a_path_with_an_encoded_slash(
    signed_path, sent_path
):
    """``/api/spaces/s1%2Fcover`` routes to the space named ``s1/cover``: the
    signature of the cover of ``s1`` opens that picture only."""
    assert await _signed_request_auth(signed_path, sent_path) is None


@pytest.mark.parametrize(
    ("signed_path", "sent_path"),
    [
        ("/api/media/a.webp", "/api/media/a.webp"),
        ("/api/media/a.webp", "/api/media/%61.webp"),
        ("/api/users/ann lee/picture", "/api/users/ann%20lee/picture"),
        ("/api/users/zoë/picture", "/api/users/zo%C3%AB/picture"),
        ("/api/users/50%/picture", "/api/users/50%25/picture"),
        (
            "/api/spaces/s/members/@a:b/picture",
            "/api/spaces/s/members/%40a%3Ab/picture",
        ),
    ],
)
async def test_a_signed_url_may_escape_any_other_character(signed_path, sent_path):
    ctx = await _signed_request_auth(signed_path, sent_path)
    assert ctx is not None
    assert ctx.auth_method == "signed_url"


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


async def test_an_ingress_request_ends_with_its_person(env):
    """Filed under the name before the lookup; a deprovision closes it."""
    closed = []

    class _Active:
        def add(self, request, *keys):
            closed.append(("add", keys))

        def close(self, *keys, keep=None, reason=""):
            closed.append(("close", keys))

    env.user_svc._active = _Active()
    strategy = HaIngressStrategy(env.user_repo, _Active())
    req = _FakeRequest(
        headers={"X-Hass-Source": "core.ingress", "X-Remote-User-Name": "testuser"}
    )
    assert await strategy.authenticate(req) is not None
    await env.user_svc.deprovision("testuser")
    [(_, added), (_, ended)] = closed
    assert added == (ingress_request_key("testuser"),)
    assert set(added) < set(ended)
    assert token_request_key(sha256_token_hash(env.raw_token)) in ended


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
