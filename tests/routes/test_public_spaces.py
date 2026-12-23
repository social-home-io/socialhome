"""HTTP tests for /api/public_spaces."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from socialhome.app_keys import config_key, notification_delivery_key
from socialhome.auth import sha256_token_hash
from socialhome.repositories.public_space_repo import (
    PublicSpaceListing,
    SqlitePublicSpaceRepo,
)
from socialhome.routes import public_spaces as public_spaces_routes
from socialhome.services.gfs_connection_service import GfsConnectionService

from .conftest import _auth


async def _seed(
    client,
    *,
    space_id: str = "sp-1",
    instance_id: str = "remote-1",
    member_count: int = 5,
    join_mode: str = "invite_only",
    allow_subscribers: bool = False,
):
    repo = SqlitePublicSpaceRepo(client._db)
    await repo.upsert(
        PublicSpaceListing(
            space_id=space_id,
            instance_id=instance_id,
            name=f"Space {space_id}",
            member_count=member_count,
            join_mode=join_mode,
            allow_subscribers=allow_subscribers,
        )
    )


async def test_list_returns_the_real_join_mode(client):
    """The directory now carries the host's real ``join_mode`` — the SPA used
    to fabricate ``'request'`` for every listing because the field was absent,
    and so offered Subscribe on spaces nobody may read."""
    await _seed(client, space_id="sp-open", join_mode="open")
    await _seed(client, space_id="sp-inv", join_mode="invite_only")
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    modes = {s["space_id"]: s["join_mode"] for s in r.json()}
    assert modes["sp-open"] == "open"
    assert modes["sp-inv"] == "invite_only"


async def test_list_join_mode_fails_closed_for_an_unknown_value(client):
    """A directory row whose join mode is unknown (an older GFS, a hostile
    one) reads as invite-only — never as something more permissive."""
    await _seed(client, space_id="sp-weird", join_mode="everyone")
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    entry = next(s for s in r.json() if s["space_id"] == "sp-weird")
    assert entry["join_mode"] == "invite_only"


async def test_list_returns_allow_subscribers(client):
    """The browser needs the host's readability opt-in BEFORE any local row
    for the space exists — it is what decides whether Subscribe is offered.
    Note ``sp-broadcast`` is invite-only AND readable: the two dials are
    independent."""
    await _seed(
        client,
        space_id="sp-broadcast",
        join_mode="invite_only",
        allow_subscribers=True,
    )
    await _seed(
        client,
        space_id="sp-open-private",
        join_mode="open",
        allow_subscribers=False,
    )
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    rows = {s["space_id"]: s for s in r.json()}
    assert rows["sp-broadcast"]["allow_subscribers"] is True
    assert rows["sp-broadcast"]["join_mode"] == "invite_only"
    assert rows["sp-open-private"]["allow_subscribers"] is False
    assert rows["sp-open-private"]["join_mode"] == "open"


async def test_list_allow_subscribers_defaults_closed(client):
    """A row cached before migration 0051 (or by an older GFS that reports
    no flag) reads as not-readable — never as something more permissive."""
    await _seed(client, space_id="sp-nodata")
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    entry = next(s for s in r.json() if s["space_id"] == "sp-nodata")
    assert entry["allow_subscribers"] is False


# ─── List ────────────────────────────────────────────────────────────────


async def test_list_requires_auth(client):
    r = await client.get("/api/public_spaces")
    assert r.status_code == 401


async def test_list_empty(client):
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.json() == []


async def test_list_returns_seeded_listings(client):
    await _seed(client, space_id="sp-A")
    await _seed(client, space_id="sp-B", member_count=99)
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    body = r.json()
    ids = [s["space_id"] for s in body]
    assert "sp-A" in ids and "sp-B" in ids
    # Higher member_count first.
    assert ids.index("sp-B") < ids.index("sp-A")


async def test_list_clamps_limit(client):
    for i in range(10):
        await _seed(client, space_id=f"sp-{i}")
    r = await client.get(
        "/api/public_spaces?limit=99999",
        headers=_auth(client._tok),
    )
    body = r.json()
    assert len(body) <= 200


async def test_list_invalid_limit_falls_back(client):
    r = await client.get(
        "/api/public_spaces?limit=not-a-number",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200


# ─── Hide ────────────────────────────────────────────────────────────────


async def test_hide_removes_from_visible_list(client):
    await _seed(client, space_id="sp-1")
    await _seed(client, space_id="sp-2")
    r = await client.post(
        "/api/public_spaces/sp-1/hide",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    body = r.json()
    assert all(s["space_id"] != "sp-1" for s in body)


async def test_hide_requires_auth(client):
    r = await client.post("/api/public_spaces/sp-1/hide")
    assert r.status_code == 401


# ─── Block instance ─────────────────────────────────────────────────────


async def test_block_instance_admin_succeeds(client):
    r = await client.post(
        "/api/public_spaces/blocked_instances/bad-inst",
        json={"reason": "spam"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204


@pytest.mark.parametrize("body", ["[]", '"spam"', "null", "{"])
async def test_block_instance_body_that_is_no_object_reads_as_none(client, body):
    """Regression: a list or a string was a 500, broken JSON was not."""
    r = await client.post(
        "/api/public_spaces/blocked_instances/bad-inst",
        content=body,
        headers=_auth(client._tok),
    )
    assert r.status_code == 204, r.text


async def test_block_instance_non_admin_403(client):
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES('bob3', 'bob3-id', 'Bob', 0)",
    )
    raw = "bob3-tok"
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES('tb3', 'bob3-id', 't', ?)",
        (sha256_token_hash(raw),),
    )
    r = await client.post(
        "/api/public_spaces/blocked_instances/some-inst",
        json={},
        headers=_auth(raw),
    )
    assert r.status_code == 403


async def test_block_then_list_excludes_blocked_instance(client):
    await _seed(client, space_id="sp-A", instance_id="bad-inst")
    await _seed(client, space_id="sp-B", instance_id="ok-inst")
    r = await client.post(
        "/api/public_spaces/blocked_instances/bad-inst",
        json={},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    body = r.json()
    assert all(s["instance_id"] != "bad-inst" for s in body)


# ─── Join request (POST /api/public_spaces/{id}/join-request) ────────────


async def test_join_request_requires_auth(client):
    r = await client.post(
        "/api/public_spaces/sp-1/join-request",
        json={"host_instance_id": "remote-1"},
    )
    assert r.status_code == 401


async def test_join_request_requires_host_instance_id(client):
    r = await client.post(
        "/api/public_spaces/sp-1/join-request",
        json={},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


@pytest.mark.parametrize("body", ["[]", '"remote-1"', "null", "{"])
async def test_join_request_body_that_is_no_object_names_no_host(client, body):
    """Regression: a list or a string was a 500, broken JSON was not."""
    r = await client.post(
        "/api/public_spaces/sp-1/join-request",
        content=body,
        headers=_auth(client._tok),
    )
    assert r.status_code == 422, r.text


async def test_join_request_paired_host_federates(client, monkeypatch):
    """A paired-host global space federates the join request via
    ``request_join_remote`` and returns 202 with the request id."""
    from socialhome.services.space_service import SpaceService

    captured: dict = {}

    async def _fake(
        self,
        space_id,
        *,
        applicant_user_id,
        host_instance_id,
        message=None,
        share_location=False,
    ):
        captured.update(
            space_id=space_id,
            applicant_user_id=applicant_user_id,
            host_instance_id=host_instance_id,
            message=message,
            share_location=share_location,
        )
        return "req-xyz"

    monkeypatch.setattr(SpaceService, "request_join_remote", _fake)
    r = await client.post(
        "/api/public_spaces/sp-global/join-request",
        json={"host_instance_id": "remote-1", "message": "hi"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 202
    assert r.json()["request_id"] == "req-xyz"
    assert captured["space_id"] == "sp-global"
    assert captured["host_instance_id"] == "remote-1"
    assert captured["applicant_user_id"] == client._uid
    assert captured["message"] == "hi"
    # No consent in the body → nothing about the home is sent.
    assert captured["share_location"] is False
    r = await client.post(
        "/api/public_spaces/sp-global/join-request",
        json={"host_instance_id": "remote-1", "share_location": True},
        headers=_auth(client._tok),
    )
    assert r.status_code == 202
    assert captured["share_location"] is True


async def test_join_request_unpaired_host_403(client, monkeypatch):
    """An unpaired host can't be join-requested — ``request_join_remote``
    raises ``SpacePermissionError`` ("pair first"), which the BaseView
    exception map surfaces as 403 FORBIDDEN so the SPA can fall back to
    the pairing flow."""
    from socialhome.domain.space import SpacePermissionError
    from socialhome.services.space_service import SpaceService

    async def _fake(
        self,
        space_id,
        *,
        applicant_user_id,
        host_instance_id,
        message=None,
        share_location=False,
    ):
        raise SpacePermissionError(
            "host household is not a CONFIRMED peer — pair first",
        )

    monkeypatch.setattr(SpaceService, "request_join_remote", _fake)
    r = await client.post(
        "/api/public_spaces/sp-global/join-request",
        json={"host_instance_id": "not-paired"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 403


# ─── §CP.F1 — minor discovery filter ────────────────────────────────────


async def _seed_with_age(
    client, *, space_id: str, min_age: int, category: str = "general"
):
    repo = SqlitePublicSpaceRepo(client._db)
    await repo.upsert(
        PublicSpaceListing(
            space_id=space_id,
            instance_id="remote-1",
            name=f"Space {space_id}",
            min_age=min_age,
            category=category,
        )
    )


async def _seed_minor(client, *, declared_age: int) -> str:
    """Add a protected-minor user with their own API token. Returns the token."""
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin,"
        " is_minor, child_protection_enabled, declared_age)"
        " VALUES('kid', 'kid-id', 'Kid', 0, 1, 1, ?)",
        (declared_age,),
    )
    tok = "kid-tok"
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash)"
        " VALUES('tk', 'kid-id', 't', ?)",
        (sha256_token_hash(tok),),
    )
    return tok


async def test_minor_is_hidden_from_age_gated_listings(client):
    await _seed_with_age(client, space_id="sp-adult", min_age=18)
    await _seed_with_age(client, space_id="sp-teen", min_age=13)
    await _seed_with_age(client, space_id="sp-open", min_age=0)
    tok = await _seed_minor(client, declared_age=12)
    r = await client.get(
        "/api/public_spaces",
        headers={"Authorization": f"Bearer {tok}"},
    )
    body = r.json()
    ids = {s["space_id"] for s in body}
    assert "sp-open" in ids
    assert "sp-teen" not in ids
    assert "sp-adult" not in ids


async def test_adult_sees_all_listings(client):
    await _seed_with_age(client, space_id="sp-adult", min_age=18)
    await _seed_with_age(client, space_id="sp-open", min_age=0)
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    body = r.json()
    ids = {s["space_id"] for s in body}
    assert {"sp-adult", "sp-open"} <= ids
    # Payload exposes min_age so UI can show the age badge.
    adult = next(s for s in body if s["space_id"] == "sp-adult")
    assert adult["min_age"] == 18
    assert adult["category"] == "general"


async def test_list_carries_the_pin_and_its_radius_hint(client):
    """A global row's pin and radius hint, for the browser to compare with
    its OWN home — the request carries no location of ours."""
    repo = SqlitePublicSpaceRepo(client._db)
    await repo.upsert(
        PublicSpaceListing(
            space_id="sp-pin",
            instance_id="remote-1",
            name="Chess",
            lat=47.3769,
            lon=8.5417,
            radius_km=10.0,
        )
    )
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    entry = next(s for s in r.json() if s["space_id"] == "sp-pin")
    assert (entry["lat"], entry["lon"], entry["radius_km"]) == (47.3769, 8.5417, 10.0)


async def _remote_instance(client, iid: str, display_name: str) -> None:
    await client._db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status) VALUES(?, ?, 'pk', 'k1', 'k2', '', ?,"
        " 'confirmed')",
        (iid, display_name, f"inbox-{iid}"),
    )


async def test_list_never_names_an_unknown_host_by_its_instance_id(client):
    """A GFS directory carries no host name — the GFS shields households
    from each other — so a listing whose host we don't know has no name.
    It is ``null``, never the raw instance id standing in for one."""
    await _seed(client, space_id="sp-far", instance_id="x7qk2m9vbe4wt5ny8hc3rj6dpa")
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    entry = next(s for s in r.json() if s["space_id"] == "sp-far")
    assert entry["host_display_name"] is None
    assert entry["host_is_paired"] is False
    assert entry["host_instance_id"] == "x7qk2m9vbe4wt5ny8hc3rj6dpa"


async def test_a_space_session_seat_with_the_host_is_no_pairing(client):
    """We joined ANOTHER space of this host by link or through the GFS: that
    seat is no pairing (an "Ask to join" goes through the GFS, v_83), and
    its stand-in name is not one a pairing told us."""
    await _remote_instance(client, "hh-seat", "hh-seat"[:8])
    await client._db.enqueue(
        "UPDATE remote_instances SET source='space_session' WHERE id='hh-seat'"
    )
    await _seed(client, space_id="sp-seat", instance_id="hh-seat")
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    entry = next(s for s in r.json() if s["space_id"] == "sp-seat")
    assert entry["host_is_paired"] is False
    assert entry["host_display_name"] is None


async def test_list_names_a_paired_host_and_never_an_unnamed_one_by_id(client):
    await _remote_instance(client, "hh-keller", "Keller household")
    await _remote_instance(client, "hh-blank", "")
    await _seed(client, space_id="sp-keller", instance_id="hh-keller")
    await _seed(client, space_id="sp-blank", instance_id="hh-blank")
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    rows = {s["space_id"]: s for s in r.json()}
    assert rows["sp-keller"]["host_display_name"] == "Keller household"
    assert rows["sp-keller"]["host_is_paired"] is True
    assert rows["sp-blank"]["host_display_name"] is None
    assert rows["sp-blank"]["host_is_paired"] is True


async def test_list_says_which_listings_can_be_asked_or_followed_through_the_gfs(
    client, monkeypatch
):
    """``gfs_askable`` (v_84): a request-mode listing with a usable pinned
    contact. ``gfs_followable`` (v_96): a listing that takes followers with
    a usable pinned contact, whatever its join mode."""
    monkeypatch.setattr(
        public_spaces_routes,
        "usable_contact",
        lambda raw: ({"instance_id": "h"}, "https://gfs") if raw == "ok" else None,
    )
    repo = SqlitePublicSpaceRepo(client._db)
    cases = {
        "sp-ask": ("request", False, "ok"),
        "sp-follow": ("invite_only", True, "ok"),
        "sp-both": ("request", True, "ok"),
        "sp-no-contact": ("request", True, "bad"),
        "sp-closed": ("invite_only", False, "ok"),
    }
    for sid, (mode, subs, pin) in cases.items():
        await _seed(client, space_id=sid, join_mode=mode, allow_subscribers=subs)
        await repo.set_pin(sid, pin)
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    rows = {s["space_id"]: s for s in r.json()}
    got = {
        sid: (rows[sid]["gfs_askable"], rows[sid]["gfs_followable"]) for sid in cases
    }
    assert got == {
        "sp-ask": (True, False),
        "sp-follow": (False, True),
        "sp-both": (True, True),
        "sp-no-contact": (False, False),
        "sp-closed": (False, False),
    }


async def test_list_returns_the_declared_counts_or_null(client):
    """The counts the host declared in its signed GFS listing; a listing
    from an older host or GFS has none — ``null``, never 0."""
    repo = SqlitePublicSpaceRepo(client._db)
    await repo.upsert(
        PublicSpaceListing(
            space_id="sp-new",
            instance_id="remote-1",
            name="New",
            member_count=12,
            follower_count=40,
        )
    )
    await repo.upsert(
        PublicSpaceListing(space_id="sp-old", instance_id="remote-1", name="Old")
    )
    r = await client.get("/api/public_spaces", headers=_auth(client._tok))
    rows = {s["space_id"]: s for s in r.json()}
    assert (rows["sp-new"]["member_count"], rows["sp-new"]["follower_count"]) == (
        12,
        40,
    )
    assert (rows["sp-old"]["member_count"], rows["sp-old"]["follower_count"]) == (
        None,
        None,
    )


# ── v_97: joining a GFS space needs a GFS connection ─────────────────────


async def _global_listing(client, space_id="sp-g"):
    await SqlitePublicSpaceRepo(client._db).upsert(
        PublicSpaceListing(
            space_id=space_id,
            instance_id="remote-1",
            name="Global",
            join_mode="open",
            allow_subscribers=True,
        )
    )


async def _no_ring(monkeypatch):
    async def none(self, only=None):
        return False

    monkeypatch.setattr(GfsConnectionService, "ring_connected", none)


async def test_join_preflight_says_a_global_space_needs_a_gfs(client, monkeypatch):
    await _no_ring(monkeypatch)
    await _global_listing(client)
    r = await client.get(
        "/api/public_spaces/sp-g/join-preflight", headers=_auth(client._tok)
    )
    assert r.status_code == 200
    body = r.json()
    assert (body["gfs_space"], body["connected"], body["may_connect"]) == (
        True,
        False,
        True,
    )
    # What "Connect and join" would connect: the household's default GFS,
    # by its host — or null when none is configured / already connected.
    url = client.app[config_key].gfs_default_url
    assert body["default_gfs"] == (urlsplit(url).hostname if url else None)


async def test_join_preflight_names_no_default_already_connected(client, monkeypatch):
    await _no_ring(monkeypatch)
    await _global_listing(client)
    url = client.app[config_key].gfs_default_url or "https://gfs.example"

    async def connected(self):
        return [SimpleNamespace(inbox_url=url + "/")]

    monkeypatch.setattr(GfsConnectionService, "list_connections", connected)
    r = await client.get(
        "/api/public_spaces/sp-g/join-preflight", headers=_auth(client._tok)
    )
    assert r.json()["default_gfs"] is None


async def test_join_preflight_ignores_the_clients_space_type(client, monkeypatch):
    """The server decides from what it knows: a GFS directory listing is a
    GFS space whatever the SPA claims; an unknown id is none."""
    await _no_ring(monkeypatch)
    await _global_listing(client)
    r = await client.get(
        "/api/public_spaces/sp-g/join-preflight?space_type=public",
        headers=_auth(client._tok),
    )
    assert r.json()["gfs_space"] is True
    r = await client.get(
        "/api/public_spaces/sp-unknown/join-preflight?space_type=global",
        headers=_auth(client._tok),
    )
    body = r.json()
    assert (body["gfs_space"], body["connected"]) == (False, True)


async def test_join_preflight_is_quiet_for_a_mesh_space(client):
    r = await client.get(
        "/api/public_spaces/sp-p/join-preflight", headers=_auth(client._tok)
    )
    body = r.json()
    assert (body["gfs_space"], body["connected"]) == (False, True)


async def test_join_preflight_needs_a_session(client):
    r = await client.get("/api/public_spaces/sp-g/join-preflight")
    assert r.status_code == 401


async def test_joining_a_gfs_space_without_a_gfs_is_409(client, monkeypatch):
    """The join itself is refused, not only the SPA's preflight — nothing
    is sent."""
    await _no_ring(monkeypatch)
    await _global_listing(client)
    r = await client.post(
        "/api/public_spaces/sp-g/join-request",
        json={"host_instance_id": "remote-1"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "GFS_CONNECTION_REQUIRED"


async def test_following_a_gfs_space_without_a_gfs_is_409(client, monkeypatch):
    await _no_ring(monkeypatch)
    await _global_listing(client)
    r = await client.post(
        "/api/spaces/sp-g/subscribe", json={}, headers=_auth(client._tok)
    )
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "GFS_CONNECTION_REQUIRED"


async def _seed_member_tok(db, username: str = "bob", user_id: str = "bob-id") -> str:
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        (username, user_id, username.capitalize()),
    )
    raw = f"{username}-raw-tok"
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        (f"tok-{username}", user_id, "t", sha256_token_hash(raw)),
    )
    return raw


async def test_a_member_asks_the_admins_to_connect(client, monkeypatch):
    """Owner 2026-11-28 — "Ask an admin of your household": a member who
    can't connect asks; each admin gets one "Needs you" row opening the
    Connect flow. A space that needs no connection asks nobody (409)."""
    await _no_ring(monkeypatch)
    await _global_listing(client)
    tok = await _seed_member_tok(client._db)
    r = await client.post(
        "/api/public_spaces/sp-g/ask-admin",
        json={"action": "join"},
        headers=_auth(tok),
    )
    assert r.status_code == 202, r.text
    assert r.json()["asked"] >= 1
    await client.app[notification_delivery_key].drain()
    rows = await client._db.fetchall(
        "SELECT title, link_url FROM notifications WHERE type='space_gfs_asked'"
    )
    assert rows and all("Global" in row["title"] for row in rows)
    assert all(row["link_url"].startswith("/connections") for row in rows)
    r = await client.post(
        "/api/public_spaces/sp-p/ask-admin",
        json={"action": "join"},
        headers=_auth(tok),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOTHING_TO_ASK"


async def test_asking_the_admins_needs_a_session(client):
    r = await client.post("/api/public_spaces/sp-g/ask-admin", json={})
    assert r.status_code == 401
