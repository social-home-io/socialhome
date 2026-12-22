"""Household side of open sign-up: :meth:`GfsConnectionService.pair_open_signup`.

The onboarding "Connect to the GFS" step pairs with the configured default
GFS without a QR scan. The household:

1. fetches ``/gfs/info`` once and verifies the signed capability block
   against the key in that same response (the key it is about to pin, TOFU —
   exactly what the QR flow trusts);
2. proceeds only when that block proves ``open_signup``;
3. asks ``POST /gfs/signup-token`` for a single-use token (no body);
4. registers with exactly what QR pairing sends — nothing new.

Most tests run against the REAL GFS app (real SQLite, real aiohttp), so the
token, the signature and the auto-accept policy are checked by the code that
runs in production.
"""

from __future__ import annotations

import socket

import pytest
from wirehawk import ConnectError
from wirehawk.client import AsyncClient

from socialhome.capabilities_sig import CAPS_SIG_SUITE_ED25519, sign_capabilities
from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.db.database import AsyncDatabase
from socialhome.global_server.app_keys import gfs_admin_repo_key, gfs_fed_repo_key
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.server import create_gfs_app
from socialhome.http_client import new_client
from socialhome.repositories.gfs_connection_repo import SqliteGfsConnectionRepo
from socialhome.services import gfs_connection_service
from socialhome.services.gfs_connection_service import (
    GfsConnectionService,
    GfsSignupError,
)
from tests.http_fakes import FakeResponse, StreamFromVerbs
from tests.http_harness import AsyncTestClient, AsyncTestServer

#: The id the household key derives (the GFS refuses any other).
ALPHA_ID = derive_instance_id(bytes.fromhex("aa" * 32))

OWN = {
    "own_instance_id": ALPHA_ID,
    "own_public_key_hex": "aa" * 32,
    "own_display_name": "Alpha House",
    "own_keywrap_public_key_hex": "cc" * 32,
    "own_keywrap_sig": "sig-over-keywrap",
}

#: The fields QR pairing already sends to ``/gfs/register``. Open sign-up must
#: not add a single one — and neither sends the household's address
#: (``inbox_url``): the GFS has no use for it.
QR_REGISTER_FIELDS = {
    "token",
    "instance_id",
    "public_key",
    "display_name",
    "keywrap_public_key",
    "kem_suite",
    "keywrap_sig",
}


class _Recorder:
    """Delegating aiohttp session that records every request the household
    makes (method, path, JSON body)."""

    def __init__(self, session: AsyncClient) -> None:
        self._s = session
        self.calls: list[tuple[str, str, object]] = []

    def get(self, url, **kw):
        self.calls.append(("GET", str(url), kw.get("json")))
        return self._s.get(url, **kw)

    def post(self, url, **kw):
        self.calls.append(("POST", str(url), kw.get("json")))
        return self._s.post(url, **kw)

    def stream(self, method, url, **kw):
        self.calls.append((method, str(url), kw.get("json")))
        return self._s.stream(method, url, **kw)


@pytest.fixture
async def repo(tmp_dir):
    db = AsyncDatabase(tmp_dir / "household.db", batch_timeout_ms=10)
    await db.startup()
    yield SqliteGfsConnectionRepo(db)
    await db.shutdown()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _gfs(tmp_dir, *, open_signup: bool):
    # Served at exactly its configured base_url: the household demands proof
    # of possession, which the GFS binds to that URL.
    port = _free_port()
    cfg = GfsConfig(
        host="127.0.0.1",
        port=port,
        base_url=f"http://127.0.0.1:{port}",
        data_dir=str(tmp_dir / "gfs"),
        instance_id="gfs-project",
        open_signup=open_signup,
    )
    (tmp_dir / "gfs").mkdir(exist_ok=True)
    return AsyncTestClient(
        AsyncTestServer(create_gfs_app(cfg), host="127.0.0.1", port=port)
    )


def _url(tc: AsyncTestClient) -> str:
    return tc.server.base_url


async def test_open_signup_pairs_with_the_real_gfs(tmp_dir, repo):
    async with await _gfs(tmp_dir, open_signup=True) as tc, new_client() as http:
        rec = _Recorder(http)
        svc = GfsConnectionService(repo, http_client=rec)  # type: ignore[arg-type]
        conn = await svc.pair_open_signup(_url(tc), **OWN)

        assert conn.status == "active"
        assert conn.inbox_url == _url(tc)
        info = (await tc.get("/gfs/info")).json()
        assert conn.display_name == info["server_name"]
        # Pinned exactly as the QR flow pins it: the key from /gfs/info.
        assert conn.public_key == info["public_key"]
        assert conn.gfs_instance_id == "gfs-project"
        assert (await repo.get(conn.id)) is not None

        # ONE descriptor fetch, one token, one proof of possession, one
        # registration — the key that was verified (and proven) is the key
        # that was pinned.
        paths = [(m, u.removeprefix(_url(tc))) for m, u, _ in rec.calls]
        assert paths == [
            ("GET", "/gfs/info"),
            ("POST", "/gfs/signup-token"),
            ("POST", "/gfs/proof"),
            ("POST", "/gfs/register"),
        ]
        # The token request carries nothing about this household; the proof
        # challenge only a random nonce.
        assert rec.calls[1][2] is None
        assert set(rec.calls[2][2]) == {"nonce"}  # type: ignore[arg-type]
        assert svc.possession_proven(conn) is True
        # Registration sends what QR pairing sends, and nothing new.
        assert set(rec.calls[3][2]) == QR_REGISTER_FIELDS  # type: ignore[arg-type]
        assert "inbox_url" not in rec.calls[3][2]  # type: ignore[operator]

        registered = await tc.server.app[gfs_fed_repo_key].get_instance(ALPHA_ID)
        assert registered is not None
        assert registered.display_name == "Alpha House"


async def test_open_signup_is_pending_when_the_gfs_wants_approval(tmp_dir, repo):
    async with await _gfs(tmp_dir, open_signup=True) as tc, new_client() as http:
        await tc.server.app[gfs_admin_repo_key].set_config("auto_accept_clients", "0")
        svc = GfsConnectionService(repo, http_client=http)
        conn = await svc.pair_open_signup(_url(tc), **OWN)
        assert conn.status == "pending"


async def test_open_signup_refused_when_the_gfs_does_not_offer_it(tmp_dir, repo):
    async with await _gfs(tmp_dir, open_signup=False) as tc, new_client() as http:
        rec = _Recorder(http)
        svc = GfsConnectionService(repo, http_client=rec)  # type: ignore[arg-type]
        with pytest.raises(GfsSignupError) as exc:
            await svc.pair_open_signup(_url(tc), **OWN)
        assert exc.value.reason == "closed"
        # Never asked for a token, never registered, nothing saved.
        assert [m for m, _u, _b in rec.calls] == ["GET"]
        assert await repo.list_all() == []
        assert (await tc.server.app[gfs_fed_repo_key].get_instance(ALPHA_ID)) is None


async def test_open_signup_refused_when_already_connected(tmp_dir, repo):
    async with await _gfs(tmp_dir, open_signup=True) as tc, new_client() as http:
        svc = GfsConnectionService(repo, http_client=http)
        await svc.pair_open_signup(_url(tc), **OWN)
        with pytest.raises(GfsSignupError) as exc:
            await svc.pair_open_signup(_url(tc) + "/", **OWN)
        assert exc.value.reason == "already_connected"


# ─── Stubbed GFS answers (the shapes the real one can't produce) ─────────


class _Resp(FakeResponse):
    def __init__(
        self, status: int, body: object = None, headers: dict | None = None
    ) -> None:
        super().__init__(status, json=body if body is not None else {}, headers=headers)


class _Stub(StreamFromVerbs):
    """Answers by path; an ``Exception`` value is raised instead, and a
    ``list`` answers its items in turn (one per request)."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, object]] = []

    def _answer(self, method: str, url: str, body: object):
        self.calls.append((method, url, body))
        path = url.split("://", 1)[1].split("/", 1)[1]
        ans = self.routes["/" + path]
        if isinstance(ans, list):
            ans = ans.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return ans

    def get(self, url, **kw):
        return self._answer("GET", url, kw.get("json"))

    def post(self, url, **kw):
        return self._answer("POST", url, kw.get("json"))


GFS_URL = "https://gfs.example.org"
_KP = generate_identity_keypair()


def _info(caps: dict | None, *, sign_with=None, suite=CAPS_SIG_SUITE_ED25519) -> dict:
    body: dict = {
        "gfs_instance_id": "gfs-x",
        "public_key": _KP.public_key.hex(),
        "server_name": "GFS X",
    }
    if caps is not None:
        sig, _ = sign_capabilities((sign_with or _KP).private_key, "gfs-x", caps)
        body.update(
            capabilities=caps, capabilities_sig=sig, capabilities_sig_suite=suite
        )
    return body


def _svc(repo, stub) -> GfsConnectionService:
    return GfsConnectionService(repo, http_client=stub)  # type: ignore[arg-type]


async def _reason(repo, stub) -> str:
    with pytest.raises(GfsSignupError) as exc:
        await _svc(repo, stub).pair_open_signup(GFS_URL, **OWN)
    return exc.value.reason


async def test_unsigned_open_signup_flag_is_not_trusted(repo):
    info = _info(None)
    info["open_signup"] = True
    info["capabilities"] = {"open_signup": True}  # no signature
    stub = _Stub({"/gfs/info": _Resp(200, info)})
    assert await _reason(repo, stub) == "closed"
    assert len(stub.calls) == 1


async def test_capability_signed_by_another_key_is_not_trusted(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(
                200, _info({"open_signup": True}, sign_with=generate_identity_keypair())
            )
        }
    )
    assert await _reason(repo, stub) == "closed"
    assert len(stub.calls) == 1


async def test_unknown_capability_suite_is_not_trusted(repo):
    stub = _Stub({"/gfs/info": _Resp(200, _info({"open_signup": True}, suite="rot13"))})
    assert await _reason(repo, stub) == "closed"


async def test_signup_token_404_means_closed(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(404, {"error": "not_found"}),
        }
    )
    assert await _reason(repo, stub) == "closed"


async def test_signup_token_429_means_busy(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(429, {"error": "rate_limited"}),
        }
    )
    assert await _reason(repo, stub) == "busy"


async def test_signup_token_without_a_token_is_refused(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": ""}),
        }
    )
    assert await _reason(repo, stub) == "refused"


async def test_unreachable_gfs(repo):
    stub = _Stub({"/gfs/info": ConnectError("down")})
    assert await _reason(repo, stub) == "unreachable"


async def test_gfs_info_server_error_is_unreachable(repo):
    stub = _Stub({"/gfs/info": _Resp(503)})
    assert await _reason(repo, stub) == "unreachable"


async def test_token_request_unreachable(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": ConnectError("reset"),
        }
    )
    assert await _reason(repo, stub) == "unreachable"


async def test_registration_refused(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": "t", "expires_in": 600}),
            "/gfs/register": _Resp(409, {"error": "id_in_use"}),
        }
    )
    assert await _reason(repo, stub) == "refused"
    assert await repo.list_all() == []


async def test_expired_or_used_code_is_not_a_refusal(repo):
    """Regression (community event): the GFS's 401 ``invalid_or_expired_token``
    — a code that expired or was already used — read "The GFS didn't accept
    this household". It is its own reason, so the admin is told to get a
    fresh code."""
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": "t", "expires_in": 600}),
            "/gfs/register": _Resp(401, {"error": "invalid_or_expired_token"}),
        }
    )
    assert await _reason(repo, stub) == "code_expired"
    assert await repo.list_all() == []


async def test_qr_code_that_expired_is_code_expired(repo):
    """The same for a scanned / pasted code (``pair``)."""
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({})),
            "/gfs/register": _Resp(401, {"error": "invalid_or_expired_token"}),
        }
    )
    with pytest.raises(GfsSignupError) as exc:
        await _svc(repo, stub).pair({"gfs_url": GFS_URL, "token": "old"}, **OWN)
    assert exc.value.reason == "code_expired"


async def test_registration_rate_limited_is_busy(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": "t", "expires_in": 600}),
            "/gfs/register": _Resp(429, {"error": "rate_limited"}),
        }
    )
    assert await _reason(repo, stub) == "busy"


# ─── A busy GFS: one retry after a short Retry-After ─────────────────────


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """Record the waits instead of sleeping them."""
    waited: list[float] = []

    async def _sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(gfs_connection_service.asyncio, "sleep", _sleep)
    return waited


async def test_signup_token_429_with_short_retry_after_retries_once(repo, sleeps):
    """At a community event several households connect at once and the GFS
    sheds some with 429 + ``Retry-After``. The household waits that long
    (when short) and asks once more instead of failing the one-click step."""
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": [
                _Resp(429, {"error": "rate_limited"}, {"Retry-After": "12"}),
                _Resp(200, {"token": "t", "expires_in": 600}),
            ],
            "/gfs/register": _Resp(200, {"status": "registered"}),
        }
    )
    conn = await _svc(repo, stub).pair_open_signup(GFS_URL, **OWN)
    assert conn.status == "active"
    assert sleeps == [12]
    assert [u.rsplit("/", 1)[1] for _m, u, _b in stub.calls].count("signup-token") == 2


async def test_signup_token_retries_only_once(repo, sleeps):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": [
                _Resp(429, {"error": "rate_limited"}, {"Retry-After": "60"}),
                _Resp(429, {"error": "rate_limited"}, {"Retry-After": "60"}),
            ],
        }
    )
    assert await _reason(repo, stub) == "busy"
    assert sleeps == [60]


@pytest.mark.parametrize("retry_after", [None, "61", "3600", "soon", "-5"])
async def test_signup_token_429_without_a_short_wait_is_busy_at_once(
    repo, sleeps, retry_after
):
    """No ``Retry-After``, a long one, or one that isn't delta-seconds: no
    waiting in the request — the existing "The GFS is busy" answer."""
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": [_Resp(429, {"error": "rate_limited"}, headers)],
        }
    )
    assert await _reason(repo, stub) == "busy"
    assert sleeps == []


async def test_registration_server_error_is_unreachable(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": "t", "expires_in": 600}),
            "/gfs/register": _Resp(502),
        }
    )
    assert await _reason(repo, stub) == "unreachable"


@pytest.mark.parametrize(
    "url",
    [
        "http://gfs.example.org",
        "ftp://gfs.example.org",
        "",
        "https://u:p@gfs.example.org",
    ],
)
async def test_insecure_or_malformed_url_sends_nothing(repo, url):
    stub = _Stub({})
    with pytest.raises(GfsSignupError) as exc:
        await _svc(repo, stub).pair_open_signup(url, **OWN)
    assert exc.value.reason == "invalid_url"
    assert stub.calls == []


async def test_seeds_the_capability_cache_from_the_verified_block(repo):
    caps = {"envelope_relay": True, "open_signup": True}
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info(caps)),
            "/gfs/signup-token": _Resp(200, {"token": "t", "expires_in": 600}),
            "/gfs/register": _Resp(200, {"status": "registered"}),
        }
    )
    svc = _svc(repo, stub)
    conn = await svc.pair_open_signup(GFS_URL, **OWN)
    assert await svc.envelope_relay_supported(conn) is True
    assert len(stub.calls) == 3


@pytest.mark.parametrize(("status", "reason"), [(500, "unreachable"), (400, "refused")])
async def test_signup_token_other_statuses(repo, status, reason):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(status),
        }
    )
    assert await _reason(repo, stub) == reason


async def test_descriptor_that_is_not_an_object_is_unreachable(repo):
    stub = _Stub({"/gfs/info": _Resp(200, ["not", "an", "object"])})
    assert await _reason(repo, stub) == "unreachable"


async def test_capability_block_without_a_suite_is_not_trusted(repo):
    info = _info({"open_signup": True})
    info["capabilities_sig_suite"] = None
    stub = _Stub({"/gfs/info": _Resp(200, info)})
    assert await _reason(repo, stub) == "closed"


async def test_missing_own_identity_sends_nothing(repo):
    stub = _Stub({})
    with pytest.raises(GfsSignupError) as exc:
        await _svc(repo, stub).pair_open_signup(
            GFS_URL, **{**OWN, "own_instance_id": ""}
        )
    assert exc.value.reason == "refused"
    assert stub.calls == []


async def test_register_answer_that_is_not_an_object_counts_as_registered(repo):
    stub = _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": "t"}),
            "/gfs/register": _Resp(200, ["odd"]),
        }
    )
    conn = await _svc(repo, stub).pair_open_signup(GFS_URL, **OWN)
    assert conn.status == "active"


# ─── Identity pin for the default GFS ────────────────────────────────────


def _open_stub() -> _Stub:
    return _Stub(
        {
            "/gfs/info": _Resp(200, _info({"open_signup": True})),
            "/gfs/signup-token": _Resp(200, {"token": "t"}),
            "/gfs/register": _Resp(200, {"status": "registered"}),
        }
    )


@pytest.mark.parametrize(
    "pin",
    [
        {"expect_instance_id": "gfs-somebody-else"},
        {"expect_public_key": "ee" * 32},
        {"expect_instance_id": "gfs-x", "expect_public_key": "ee" * 32},
    ],
)
async def test_pinned_identity_mismatch_stops_before_any_signup(repo, pin):
    stub = _open_stub()
    with pytest.raises(GfsSignupError) as exc:
        await _svc(repo, stub).pair_open_signup(GFS_URL, **OWN, **pin)
    assert exc.value.reason == "identity_mismatch"
    assert [m for m, _u, _b in stub.calls] == ["GET"]
    assert await repo.list_all() == []


async def test_pinned_identity_match_pairs(repo):
    stub = _open_stub()
    conn = await _svc(repo, stub).pair_open_signup(
        GFS_URL,
        **OWN,
        expect_instance_id="gfs-x",
        expect_public_key=_KP.public_key.hex().upper(),
    )
    assert conn.gfs_instance_id == "gfs-x"
    assert conn.public_key == _KP.public_key.hex()
