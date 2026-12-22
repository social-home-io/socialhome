"""Tests for ``/api/spaces/{id}/zones`` (§23.8.7) +
``/api/spaces/{id}/members/me/location-sharing`` (§23.8.8).

These exercise the full HTTP route → service → repo path through
``app_client`` so the central exception map, auth, and JSON
shape all stay covered.
"""

from __future__ import annotations

import json

import pytest

from socialhome.app_keys import event_bus_key
from socialhome.domain.events import SpaceMemberLocationOptedOut

from .conftest import _auth


async def _create_space(client, *, name: str = "Family") -> str:
    r = await client.post(
        "/api/spaces",
        json={"name": name, "space_type": "household", "join_mode": "open"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _enable_location(client, space_id: str) -> None:
    await client._db.enqueue(
        "UPDATE spaces SET feature_location=1 WHERE id=?",
        (space_id,),
    )


# ─── GET / POST collection ──────────────────────────────────────────────


async def test_list_zones_empty(client):
    space_id = await _create_space(client)
    r = await client.get(
        f"/api/spaces/{space_id}/zones",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert body == {"zones": []}


async def test_create_zone_returns_201(client):
    space_id = await _create_space(client)
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={
            "name": "Office",
            "latitude": 47.3769,
            "longitude": 8.5417,
            "radius_m": 150,
            "color": "#3b82f6",
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "Office"
    assert body["latitude"] == 47.3769
    assert body["longitude"] == 8.5417
    assert body["radius_m"] == 150
    assert body["color"] == "#3b82f6"
    assert body["id"].startswith("z_")


async def test_create_zone_invalid_radius_422(client):
    space_id = await _create_space(client)
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={
            "name": "Tiny",
            "latitude": 47.0,
            "longitude": 8.0,
            "radius_m": 5,  # below min 25
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


@pytest.mark.parametrize(
    "over",
    [
        {"name": "Office\x00"},
        {"name": "Off\u2028ice"},
        {"name": "x" * 10_240},
        {"color": "red;background:url(x)"},
    ],
)
async def test_create_zone_hostile_name_or_color_422(client, over):
    space_id = await _create_space(client)
    body = {
        "name": "Office",
        "latitude": 47.0,
        "longitude": 8.0,
        "radius_m": 150,
        **over,
    }
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json=body,
        headers=_auth(client._tok),
    )
    assert r.status_code == 422, r.text
    r = await client.get(f"/api/spaces/{space_id}/zones", headers=_auth(client._tok))
    assert r.json() == {"zones": []}


@pytest.mark.parametrize(
    ("over", "status"),
    [
        ({"latitude": True}, 422),
        ({"longitude": 1e300}, 422),
        ({"radius_m": 1e300}, 422),
        # No number the JSON parser takes.
        ({"latitude": 10**400}, 400),
        ({"longitude": float("inf")}, 400),
        ({"radius_m": float("inf")}, 400),
        ({"radius_m": 10**400}, 400),
    ],
)
async def test_create_zone_bad_number_is_refused(client, over, status):
    """The route hands raw values to the domain validators: a bool is not a
    coordinate, and a huge or infinite number is a 4xx, never a 500."""
    space_id = await _create_space(client)
    body = {
        "name": "Office",
        "latitude": 47.0,
        "longitude": 8.0,
        "radius_m": 150,
        **over,
    }
    # Raw JSON: big integers and infinities aren't JSON the client encodes.
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        content=json.dumps(body),
        headers={**_auth(client._tok), "Content-Type": "application/json"},
    )
    assert r.status_code == status, r.text


@pytest.mark.parametrize(
    ("over", "status"),
    [
        ({"latitude": True}, 422),
        ({"radius_m": 1e300}, 422),
        ({"latitude": 10**400}, 400),
        ({"radius_m": float("inf")}, 400),
    ],
)
async def test_patch_zone_bad_number_is_refused(client, over, status):
    space_id = await _create_space(client)
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={"name": "Office", "latitude": 47.0, "longitude": 8.0, "radius_m": 150},
        headers=_auth(client._tok),
    )
    zone_id = r.json()["id"]
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/{zone_id}",
        content=json.dumps(over),
        headers={**_auth(client._tok), "Content-Type": "application/json"},
    )
    assert r.status_code == status, r.text


async def test_create_zone_duplicate_name_409(client):
    space_id = await _create_space(client)
    body = {
        "name": "Office",
        "latitude": 47.0,
        "longitude": 8.0,
        "radius_m": 200,
    }
    r1 = await client.post(
        f"/api/spaces/{space_id}/zones",
        json=body,
        headers=_auth(client._tok),
    )
    assert r1.status_code == 201
    r2 = await client.post(
        f"/api/spaces/{space_id}/zones",
        json=body,
        headers=_auth(client._tok),
    )
    assert r2.status_code == 409


async def test_create_zone_non_admin_403(client):
    space_id = await _create_space(client)
    # Drop ourselves to a regular member so admin-gate fires.
    await client._db.enqueue(
        "UPDATE space_members SET role='member' WHERE space_id=?",
        (space_id,),
    )
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={
            "name": "Office",
            "latitude": 47.0,
            "longitude": 8.0,
            "radius_m": 200,
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 403


# ─── PATCH / DELETE detail ──────────────────────────────────────────────


async def _seed_zone(client, space_id: str, **over) -> str:
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={
            "name": over.get("name", "Office"),
            "latitude": over.get("latitude", 47.0),
            "longitude": over.get("longitude", 8.0),
            "radius_m": over.get("radius_m", 200),
            "color": over.get("color", "#3b82f6"),
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 201
    return r.json()["id"]


async def test_patch_zone_partial_update(client):
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/{zid}",
        json={"radius_m": 400},
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["radius_m"] == 400
    assert body["name"] == "Office"  # untouched
    assert body["color"] == "#3b82f6"  # untouched


async def test_patch_zone_clear_color(client):
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/{zid}",
        json={"color": None},
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    assert r.json()["color"] is None


# ─── Icon ───────────────────────────────────────────────────────────────


async def test_create_zone_with_icon_round_trips(client):
    space_id = await _create_space(client)
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={
            "name": "School",
            "latitude": 47.0,
            "longitude": 8.0,
            "radius_m": 200,
            "icon": "🏫",
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 201, r.text
    assert r.json()["icon"] == "🏫"
    r = await client.get(f"/api/spaces/{space_id}/zones", headers=_auth(client._tok))
    [zone] = r.json()["zones"]
    assert zone["icon"] == "🏫"


async def test_create_zone_without_icon_returns_null(client):
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    r = await client.get(f"/api/spaces/{space_id}/zones", headers=_auth(client._tok))
    [zone] = r.json()["zones"]
    assert zone["id"] == zid and zone["icon"] is None


async def test_patch_zone_sets_keeps_and_clears_icon(client):
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    url = f"/api/spaces/{space_id}/zones/{zid}"
    r = await client.patch(url, json={"icon": "⚽"}, headers=_auth(client._tok))
    assert r.status_code == 200, r.text
    assert r.json()["icon"] == "⚽"
    r = await client.patch(url, json={"radius_m": 300}, headers=_auth(client._tok))
    assert r.json()["icon"] == "⚽"  # omitted → untouched
    r = await client.patch(url, json={"icon": None}, headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.json()["icon"] is None


@pytest.mark.parametrize("icon", ["school", "🏫🏠", "", "<b>", 5])
async def test_zone_invalid_icon_422(client, icon):
    space_id = await _create_space(client)
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={
            "name": "School",
            "latitude": 47.0,
            "longitude": 8.0,
            "radius_m": 200,
            "icon": icon,
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 422, r.text
    zid = await _seed_zone(client, space_id)
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/{zid}",
        json={"icon": icon},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422, r.text


async def test_patch_zone_unknown_id_404(client):
    space_id = await _create_space(client)
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/z_nope",
        json={"radius_m": 400},
        headers=_auth(client._tok),
    )
    assert r.status_code == 404


async def test_delete_zone_returns_204(client):
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    r = await client.delete(
        f"/api/spaces/{space_id}/zones/{zid}",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204


async def test_delete_zone_unknown_id_404(client):
    space_id = await _create_space(client)
    r = await client.delete(
        f"/api/spaces/{space_id}/zones/z_nope",
        headers=_auth(client._tok),
    )
    assert r.status_code == 404


async def test_delete_zone_non_admin_403(client):
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    await client._db.enqueue(
        "UPDATE space_members SET role='member' WHERE space_id=?",
        (space_id,),
    )
    r = await client.delete(
        f"/api/spaces/{space_id}/zones/{zid}",
        headers=_auth(client._tok),
    )
    assert r.status_code == 403


# ─── Member self-service location-sharing toggle (§23.8.8) ──────────────


async def test_member_location_sharing_patch_enabled(client):
    space_id = await _create_space(client)
    await _enable_location(client, space_id)
    r = await client.patch(
        f"/api/spaces/{space_id}/members/me/location-sharing",
        json={"enabled": True},
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    assert r.json()["location_share_enabled"] is True
    # And the row is actually flipped.
    row = await client._db.fetchone(
        "SELECT location_share_enabled FROM space_members"
        " WHERE space_id=? AND user_id=?",
        (space_id, client._uid),
    )
    assert row["location_share_enabled"] == 1


async def test_member_location_sharing_patch_disable(client):
    space_id = await _create_space(client)
    await _enable_location(client, space_id)
    # Start enabled.
    await client.patch(
        f"/api/spaces/{space_id}/members/me/location-sharing",
        json={"enabled": True},
        headers=_auth(client._tok),
    )
    stopped: list[SpaceMemberLocationOptedOut] = []

    async def _record(event: SpaceMemberLocationOptedOut) -> None:
        stopped.append(event)

    client.app[event_bus_key].subscribe(SpaceMemberLocationOptedOut, _record)
    r = await client.patch(
        f"/api/spaces/{space_id}/members/me/location-sharing",
        json={"enabled": False},
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    assert r.json()["location_share_enabled"] is False
    # #1117 residual: stopping takes the pin off the member households' maps.
    assert [(e.space_id, e.user_id) for e in stopped] == [(space_id, client._uid)]


async def test_member_location_sharing_invalid_body_422(client):
    space_id = await _create_space(client)
    r = await client.patch(
        f"/api/spaces/{space_id}/members/me/location-sharing",
        json={"enabled": "yes"},  # not a bool
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


async def test_zones_unauthenticated_get_401(client):
    space_id = await _create_space(client)
    r = await client.get(f"/api/spaces/{space_id}/zones")  # no auth header
    assert r.status_code == 401


async def test_zones_unauthenticated_post_401(client):
    space_id = await _create_space(client)
    r = await client.post(
        f"/api/spaces/{space_id}/zones",
        json={"name": "X", "latitude": 0, "longitude": 0, "radius_m": 200},
    )
    assert r.status_code == 401


async def test_zones_unauthenticated_patch_401(client):
    space_id = await _create_space(client)
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/z_x",
        json={"radius_m": 400},
    )
    assert r.status_code == 401


async def test_zones_unauthenticated_delete_401(client):
    space_id = await _create_space(client)
    r = await client.delete(f"/api/spaces/{space_id}/zones/z_x")
    assert r.status_code == 401


async def test_patch_zone_full_field_set(client):
    """Hits every field branch in the PATCH handler — name, latitude,
    longitude, radius_m, color all in one request."""
    space_id = await _create_space(client)
    zid = await _seed_zone(client, space_id)
    r = await client.patch(
        f"/api/spaces/{space_id}/zones/{zid}",
        json={
            "name": "Renamed",
            "latitude": 48.0,
            "longitude": 9.0,
            "radius_m": 300,
            "color": "#10b981",
        },
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Renamed"
    assert body["latitude"] == 48.0
    assert body["longitude"] == 9.0
    assert body["radius_m"] == 300
    assert body["color"] == "#10b981"


async def test_member_location_sharing_non_member_403(client):
    """No seat (here a household admin, whom the seat gate lets through):
    the read gate's own 403, like every other space route."""
    space_id = await _create_space(client)
    # Drop ourselves from the members table.
    await client._db.enqueue(
        "DELETE FROM space_members WHERE space_id=?",
        (space_id,),
    )
    r = await client.patch(
        f"/api/spaces/{space_id}/members/me/location-sharing",
        json={"enabled": True},
        headers=_auth(client._tok),
    )
    assert r.status_code == 403
    assert r.json()["error"]["detail"] == "Not a space member."
