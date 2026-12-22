"""Tests for the SH-side ``/api/moments/public/*`` routes.

Stubs :class:`MomentPublicService` so the auth + routing wiring is
exercised end-to-end without a real GFS round-trip.
"""

from __future__ import annotations

import pytest

from socialhome.app_keys import moment_public_service_key
from socialhome.csp import MEDIA_CSP
from socialhome.domain.moment_public import (
    DIRECTORY_SORTS,
    MomentPublicDirectoryPage,
    MomentPublicFollow,
    MomentPublicRegistration,
)
from socialhome.services.moment_public_service import (
    MomentPublicError,
    MomentPublicFollowAtHomeError,
)

from .conftest import _auth, client_with_stubs


class _StubService:
    def __init__(self) -> None:
        self.regs: list[MomentPublicRegistration] = []
        self.follows: list[MomentPublicFollow] = []
        self.deregister_calls: list[tuple[str, str]] = []
        self.unfollow_calls: list[tuple[str, str, str]] = []
        self.set_default_calls: list[tuple[str, str, bool]] = []
        self.directory_calls: list = []
        self.directory_viewers: list = []
        self.directory_users: list[dict] = [
            {"user_id": "u-remote", "display_name": "Bob"}
        ]
        self.picture_calls: list[tuple[str, str]] = []
        self.picture_response: tuple[bytes, str, str] | None = (
            b"\x00",
            "image/webp",
            "abc",
        )
        self.register_raises: Exception | None = None
        #: ``default_share`` as each ``register`` call received it.
        self.register_defaults: list[bool | None] = []
        self.follow_raises: Exception | None = None
        self.directory_raises: Exception | None = None
        self.directory_sorts: list = []
        #: Whether the stubbed GFS echoes the order it was asked for.
        self.directory_ranks = True
        self.picture_raises: Exception | None = None
        #: GFS ids that proved ``encrypted_moments`` (v_62).
        self.encrypted: set[str] = {"g1"}

    async def encrypted_delivery(self, gfs_id):
        return gfs_id in self.encrypted

    async def follower_households_unable(self, *, user_id, gfs_id):
        return 2

    async def list_registrations(self, user_id):
        return [r for r in self.regs if r.user_id == user_id]

    async def register(self, *, user_id, gfs_id, default_share=None):
        self.register_defaults.append(default_share)
        if self.register_raises:
            raise self.register_raises
        reg = MomentPublicRegistration(
            user_id=user_id,
            gfs_id=gfs_id,
            registered_at="2026-05-06T12:00:00",
            default_share=bool(default_share),
        )
        self.regs.append(reg)
        return reg

    async def deregister(self, *, user_id, gfs_id):
        self.deregister_calls.append((user_id, gfs_id))
        self.regs = [
            r for r in self.regs if not (r.user_id == user_id and r.gfs_id == gfs_id)
        ]

    async def set_default_share(self, *, user_id, gfs_id, default_share):
        self.set_default_calls.append((user_id, gfs_id, default_share))

    async def list_follows(self, follower_user_id):
        return [f for f in self.follows if f.follower_user_id == follower_user_id]

    async def follow(self, *, follower_user_id, gfs_id, followed_user_id):
        if self.follow_raises:
            raise self.follow_raises
        f = MomentPublicFollow(
            follower_user_id=follower_user_id,
            followed_user_id=followed_user_id,
            gfs_id=gfs_id,
            followed_instance_pk="ab" * 32,
            followed_username="bob",
            followed_display_name="Bob",
            created_at="2026-05-06T12:00:00",
        )
        self.follows.append(f)
        return f

    async def unfollow(self, *, follower_user_id, gfs_id, followed_user_id):
        self.unfollow_calls.append((follower_user_id, gfs_id, followed_user_id))

    async def fetch_directory(self, gfs_id, *, q=None, sort=None, viewer_user_id=None):
        self.directory_viewers.append(viewer_user_id)
        self.directory_sorts.append(sort)
        self.directory_calls.append((gfs_id, q) if q else gfs_id)
        if self.directory_raises:
            raise self.directory_raises
        if sort is not None and sort not in DIRECTORY_SORTS:
            raise ValueError("unknown sort")
        return MomentPublicDirectoryPage(
            users=tuple(self.directory_users),
            sort=sort if self.directory_ranks else None,
        )

    async def fetch_picture(self, gfs_id, user_id):
        self.picture_calls.append((gfs_id, user_id))
        if self.picture_raises:
            raise self.picture_raises
        return self.picture_response


@pytest.fixture
def stub():
    return _StubService()


@pytest.fixture
async def client(request, make_client):
    """``client`` starts with :func:`stub` swapped in when a test asks for it."""
    return await client_with_stubs(
        request, make_client, {"stub": moment_public_service_key}
    )


# ── Registrations ───────────────────────────────────────────────────────


async def test_register_returns_201(client, stub):
    r = await client.post(
        "/api/moments/public/registrations",
        json={"gfs_id": "g1", "default_share": True},
        headers=_auth(client._tok),
    )
    assert r.status_code == 201
    body = r.json()
    assert body["gfs_id"] == "g1" and body["default_share"] is True
    assert body["delivery"] == "encrypted"


async def test_register_without_default_share_leaves_it_to_the_service(client, stub):
    """No ``default_share`` in the body → the service decides (off for a new
    registration, unchanged for an existing one — owner decision 4)."""
    r = await client.post(
        "/api/moments/public/registrations",
        json={"gfs_id": "g1"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 201
    assert stub.register_defaults == [None]
    assert r.json()["default_share"] is False


async def test_register_missing_gfs_id_returns_400(client, stub):
    r = await client.post(
        "/api/moments/public/registrations",
        json={},
        headers=_auth(client._tok),
    )
    assert r.status_code == 400


async def test_register_gfs_failure_maps_to_502(client, stub):
    stub.register_raises = MomentPublicError("GFS down")
    r = await client.post(
        "/api/moments/public/registrations",
        json={"gfs_id": "g1"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 502


async def test_list_registrations_returns_caller_only(client, stub):
    await stub.register(user_id=client._uid, gfs_id="g1")
    r = await client.get(
        "/api/moments/public/registrations", headers=_auth(client._tok)
    )
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1 and rows[0]["gfs_id"] == "g1"
    assert rows[0]["delivery"] == "encrypted"
    assert rows[0]["followers_unable"] == 2


async def test_a_server_without_encrypted_moments_reads_unsupported(client, stub):
    """v_62: the author is told a server gets no public moments until it
    proves ``encrypted_moments`` — never a silent plaintext fallback."""
    await stub.register(user_id=client._uid, gfs_id="g-old")
    r = await client.get(
        "/api/moments/public/registrations", headers=_auth(client._tok)
    )
    [row] = r.json()
    assert row["delivery"] == "unsupported_server"
    assert row["followers_unable"] is None


async def test_deregister_returns_204(client, stub):
    r = await client.delete(
        "/api/moments/public/registrations/g1", headers=_auth(client._tok)
    )
    assert r.status_code == 204
    assert stub.deregister_calls == [(client._uid, "g1")]


async def test_patch_default_share_returns_204(client, stub):
    r = await client.patch(
        "/api/moments/public/registrations/g1",
        json={"default_share": False},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    assert stub.set_default_calls == [(client._uid, "g1", False)]


async def test_patch_missing_default_share_returns_400(client, stub):
    r = await client.patch(
        "/api/moments/public/registrations/g1",
        json={},
        headers=_auth(client._tok),
    )
    assert r.status_code == 400


async def test_register_unauthenticated_returns_401(client):
    r = await client.post("/api/moments/public/registrations", json={"gfs_id": "g1"})
    assert r.status_code == 401


# ── Follows ─────────────────────────────────────────────────────────────


async def test_follow_returns_201(client, stub):
    r = await client.post(
        "/api/moments/public/follows",
        json={"gfs_id": "g1", "followed_user_id": "u-remote"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 201
    body = r.json()
    assert body["followed_user_id"] == "u-remote"
    assert body["followed_username"] == "bob"


async def test_follow_missing_args_returns_400(client, stub):
    r = await client.post(
        "/api/moments/public/follows",
        json={"gfs_id": "g1"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 400


async def test_follow_gfs_failure_maps_to_502(client, stub):
    stub.follow_raises = MomentPublicError("GFS down")
    r = await client.post(
        "/api/moments/public/follows",
        json={"gfs_id": "g1", "followed_user_id": "u-remote"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 502


async def test_follow_of_a_friend_maps_to_409(client, stub):
    stub.follow_raises = MomentPublicFollowAtHomeError("a friend")
    r = await client.post(
        "/api/moments/public/follows",
        json={"gfs_id": "g1", "followed_user_id": "u-paired"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "FOLLOW_AT_HOME"


async def test_list_follows_returns_caller_only(client, stub):
    await stub.follow(
        follower_user_id=client._uid, gfs_id="g1", followed_user_id="u-remote"
    )
    r = await client.get("/api/moments/public/follows", headers=_auth(client._tok))
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1 and rows[0]["followed_user_id"] == "u-remote"


async def test_unfollow_returns_204(client, stub):
    r = await client.delete(
        "/api/moments/public/follows/g1/u-remote",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    assert stub.unfollow_calls == [(client._uid, "g1", "u-remote")]


async def test_follow_unauthenticated_returns_401(client):
    r = await client.post(
        "/api/moments/public/follows",
        json={"gfs_id": "g1", "followed_user_id": "u-remote"},
    )
    assert r.status_code == 401


# ── Directory proxy ─────────────────────────────────────────────────────


async def test_directory_proxy_returns_users(client, stub):
    r = await client.get("/api/gfs/g1/moments/users", headers=_auth(client._tok))
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "users": [{"user_id": "u-remote", "display_name": "Bob", "picture_url": None}],
        "sort": None,
    }
    assert stub.directory_calls == ["g1"]
    # The service checks the viewer (a protected account never browses).
    assert stub.directory_viewers and stub.directory_viewers[0]


async def test_directory_picture_url_loads_without_a_bearer(client, stub):
    """The Momentum directory renders avatars via a plain ``<img src>``,
    which carries no bearer. The response's ``picture_url`` must be our
    own signed proxy path, so the browser loads it with a 200."""
    stub.directory_users = [
        {
            "user_id": "u-remote",
            "display_name": "Bob",
            "picture_digest": "abc",
            # The household's own string — never handed to the browser.
            "picture_url": "https://tracker.example/pixel.gif",
        }
    ]
    r = await client.get("/api/gfs/g1/moments/users", headers=_auth(client._tok))
    assert r.status_code == 200
    [user] = r.json()["users"]
    pic = user["picture_url"]
    assert pic.startswith("api/gfs/g1/moments/users/u-remote/picture?v=abc&"), pic
    assert "exp=" in pic and "sig=" in pic
    img = await client.get("/" + pic)  # no Authorization header
    assert img.status_code == 200
    assert (img.content) == b"\x00"
    # The unsigned path still needs a bearer.
    bare = await client.get("/api/gfs/g1/moments/users/u-remote/picture?v=abc")
    assert bare.status_code == 401


async def test_directory_drops_the_household_picture_url_without_digest(client, stub):
    """No GFS-mirrored picture → no avatar URL at all; the household's
    self-reported ``picture_url`` never reaches the browser."""
    stub.directory_users = [
        {
            "user_id": "u-remote",
            "picture_digest": None,
            "picture_url": "api/media/local-file.webp",
        },
        {"user_id": "../../media/x", "picture_digest": "abc"},
    ]
    r = await client.get("/api/gfs/g1/moments/users", headers=_auth(client._tok))
    users = r.json()["users"]
    assert [u["picture_url"] for u in users] == [None, None]


async def test_directory_proxy_failure_maps_to_502(client, stub):
    stub.directory_raises = MomentPublicError("GFS down")
    r = await client.get("/api/gfs/g1/moments/users", headers=_auth(client._tok))
    assert r.status_code == 502


async def test_directory_proxy_passes_search_query(client, stub):
    r = await client.get("/api/gfs/g1/moments/users?q=bern", headers=_auth(client._tok))
    assert r.status_code == 200
    assert stub.directory_calls == [("g1", "bern")]


async def test_directory_proxy_passes_the_sort_and_says_what_it_got(client, stub):
    r = await client.get(
        "/api/gfs/g1/moments/users?sort=followers", headers=_auth(client._tok)
    )
    assert r.status_code == 200
    assert r.json()["sort"] == "followers"
    assert stub.directory_sorts == ["followers"]
    # A GFS that doesn't rank (older): ``sort`` is null, the rows still come.
    stub.directory_ranks = False
    r = await client.get(
        "/api/gfs/g1/moments/users?sort=followers", headers=_auth(client._tok)
    )
    body = r.json()
    assert body["sort"] is None and len(body["users"]) == 1


async def test_directory_proxy_refuses_an_unknown_sort(client, stub):
    r = await client.get(
        "/api/gfs/g1/moments/users?sort=recent", headers=_auth(client._tok)
    )
    assert r.status_code == 422


# ── Picture proxy ────────────────────────────────────────────────────────


async def test_picture_proxy_returns_bytes(client, stub):
    r = await client.get(
        "/api/gfs/g1/moments/users/u-remote/picture", headers=_auth(client._tok)
    )
    assert r.status_code == 200
    assert r.headers["ETag"] == '"abc"'
    assert r.headers["Cache-Control"].startswith("public")
    assert r.headers["Content-Type"].split(";")[0] == "image/webp"
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP
    assert (r.content) == b"\x00"
    assert stub.picture_calls == [("g1", "u-remote")]


async def test_picture_proxy_never_reflects_a_script_capable_type(client, stub):
    """The ``Content-Type`` comes from the GFS's response — a hostile or
    broken GFS must not get ``text/html`` rendered on our origin."""
    stub.picture_response = (b"<script>alert(1)</script>", "text/html", "abc")
    r = await client.get(
        "/api/gfs/g1/moments/users/u-remote/picture", headers=_auth(client._tok)
    )
    assert r.status_code == 200
    assert r.headers["Content-Type"].split(";")[0] == "application/octet-stream"
    assert r.headers["Content-Disposition"].startswith("attachment;")
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP


async def test_picture_proxy_404_when_unknown(client, stub):
    stub.picture_response = None
    r = await client.get(
        "/api/gfs/g1/moments/users/u-nope/picture", headers=_auth(client._tok)
    )
    assert r.status_code == 404


async def test_picture_proxy_failure_maps_to_502(client, stub):
    stub.picture_raises = MomentPublicError("GFS down")
    r = await client.get(
        "/api/gfs/g1/moments/users/u-remote/picture", headers=_auth(client._tok)
    )
    assert r.status_code == 502
