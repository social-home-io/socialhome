"""Tests for socialhome.routes.calendar."""

import json
import uuid as _uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.household_admins import add_spare_admin

from .conftest import _auth


async def test_create_calendar(client):
    """POST /api/calendars creates a calendar."""
    r = await client.post(
        "/api/calendars", json={"name": "Work"}, headers=_auth(client._tok)
    )
    assert r.status == 201


async def test_list_calendars(client):
    """GET /api/calendars returns user's calendars."""
    await client.post(
        "/api/calendars", json={"name": "Personal"}, headers=_auth(client._tok)
    )
    r = await client.get("/api/calendars", headers=_auth(client._tok))
    assert r.status == 200
    assert len(await r.json()) >= 1


async def test_create_event(client):
    """POST /api/calendars/{id}/events creates an event."""
    r = await client.post(
        "/api/calendars", json={"name": "C"}, headers=_auth(client._tok)
    )
    cid = (await r.json())["id"]
    now = datetime.now(UTC)
    r2 = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Meeting",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    assert r2.status == 201


async def test_event_cover_round_trips_create_edit_clear(client):
    """``cover_url`` is a tri-state field: ``null``/missing means "no
    cover", a string sets it, and an explicit ``null`` on PATCH
    clears it. The route + service preserve this discipline so
    editing a non-cover field doesn't accidentally drop the cover."""
    r = await client.post(
        "/api/calendars", json={"name": "C"}, headers=_auth(client._tok)
    )
    cid = (await r.json())["id"]
    now = datetime.now(UTC)

    # 1. Create with a cover.
    r = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Picnic",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
            "cover_url": "/api/media/picnic.webp",
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    body = await r.json()
    # Responses now carry a signed ``cover_url`` so the SPA can drop
    # the URL into ``<img src>`` without a Bearer token. The canonical
    # path under the signature is what we asserted on before signing
    # was wired in.
    assert body["cover_url"].split("?", 1)[0] == "/api/media/picnic.webp"
    eid = body["id"]

    # 2. Edit the summary only — cover stays.
    r2 = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"summary": "Big Picnic"},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    assert (await r2.json())["cover_url"].split("?", 1)[0] == "/api/media/picnic.webp"

    # 3. Replace the cover.
    r3 = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"cover_url": "/api/media/picnic-2.webp"},
        headers=_auth(client._tok),
    )
    assert (await r3.json())["cover_url"].split("?", 1)[0] == "/api/media/picnic-2.webp"

    # 4. Clear the cover with explicit null.
    r4 = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"cover_url": None},
        headers=_auth(client._tok),
    )
    assert (await r4.json())["cover_url"] is None


async def test_event_patch_attaches_client_event_uuid(client):
    """PATCH can stamp a ``client_event_uuid`` onto a legacy event so
    fanned-out copies share a group id (#327)."""
    r = await client.post(
        "/api/calendars", json={"name": "C"}, headers=_auth(client._tok)
    )
    cid = (await r.json())["id"]
    now = datetime.now(UTC)
    r = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Picnic",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    body = await r.json()
    assert body["client_event_uuid"] is None
    eid = body["id"]

    grp = "11111111-2222-3333-4444-555555555555"
    r2 = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"summary": "Picnic — group", "client_event_uuid": grp},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    assert (await r2.json())["client_event_uuid"] == grp


# ─── Space-scoped calendar + RSVP (§23.7) ─────────────────────────────────


def _future_seed(*, days: int = 1) -> datetime:
    """A recurring-event seed whose whole window is still in the future.

    Hard-coded calendar dates rot. ``CalendarService.set_rsvp`` enforces
    the Phase E past-event lock — an RSVP to an occurrence that has
    already ended is a write into the past and raises (422) — so a
    fixture pinned to a literal date starts failing the day its last
    occurrence passes. ``test_rsvp_recurring_per_occurrence`` was seeded
    at 2026-08-03 with ``FREQ=WEEKLY;COUNT=4`` and duly went red once
    2026-08-24 was behind us.

    Seconds and microseconds are zeroed so ``seed.isoformat()``
    round-trips through storage and ``expand_rrule`` byte-for-byte —
    the tests compare ``occurrence_at`` strings.
    """
    return (datetime.now(UTC) + timedelta(days=days)).replace(
        second=0,
        microsecond=0,
    )


async def _seed_space(client):
    db = client._db
    # ``feature_calendar`` schema default is 0 — the 0008 migration
    # backfills existing rows to 1 and the SpaceFeatures dataclass
    # default is True, but raw INSERTs in test fixtures still need
    # an explicit value or the new route-level gate 403s.
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, space_type, feature_calendar) "
        "VALUES('sp-cal', 'Cal', 'iid', 'admin', ?, 'household', 1)",
        ("aa" * 32,),
    )
    # Membership is required to create / RSVP / edit — the test user
    # is already inserted as 'admin' by the client fixture, so add
    # them to the space as a member.
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp-cal', ?, 'admin')",
        (client._uid,),
    )


async def test_space_create_and_list_events(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Stand-up",
            "start": now.isoformat(),
            "end": (now + timedelta(minutes=30)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    eid = (await r.json())["id"]

    # Use Z-suffix so the `+` of +00:00 doesn't get URL-decoded to a space.
    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    r2 = await client.get(
        f"/api/spaces/sp-cal/calendar/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    events = await r2.json()
    assert any(e["id"] == eid for e in events)


async def test_space_create_event_requires_start_end(client):
    await _seed_space(client)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={"summary": "No times"},
        headers=_auth(client._tok),
    )
    assert r.status == 422


async def test_rsvp_roundtrip_and_broadcast(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Party",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]

    r2 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    body = await r2.json()
    assert body["counts"]["going"] == 1

    r3 = await client.get(
        f"/api/calendars/events/{eid}/rsvps",
        headers=_auth(client._tok),
    )
    assert r3.status == 200
    rsvps = (await r3.json())["rsvps"]
    assert any(r["status"] == "going" for r in rsvps)


async def test_rsvp_invalid_status_422(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "X",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "maybe-later"},
        headers=_auth(client._tok),
    )
    assert r2.status == 422


async def test_space_delete_event(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Gone",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.delete(
        f"/api/spaces/sp-cal/calendar/events/{eid}",
        headers=_auth(client._tok),
    )
    assert r2.status == 200


# ─── Non-member gating + PATCH route ────────────────────────────────────


async def _seed_outsider(client):
    """Register a second user with no space membership and return auth."""
    from socialhome.auth import sha256_token_hash

    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) "
        "VALUES('outsider', 'out-id', 'Out', 0)",
    )
    raw = "out-tok"
    await client._db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) "
        "VALUES('to1', 'out-id', 't', ?)",
        (sha256_token_hash(raw),),
    )
    return {"Authorization": f"Bearer {raw}"}


async def test_space_create_event_non_member_403(client):
    await _seed_space(client)
    outsider = await _seed_outsider(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Blocked",
            "start": now.isoformat(),
            "end": (now + timedelta(minutes=15)).isoformat(),
        },
        headers=outsider,
    )
    assert r.status == 403


async def test_rsvp_non_member_404(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Party",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    outsider = await _seed_outsider(client)
    r2 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=outsider,
    )
    # Non-members get the not-found answer (no existence oracle).
    assert r2.status == 404


async def test_space_event_patch_updates_fields(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Old title",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]

    r2 = await client.patch(
        f"/api/spaces/sp-cal/calendar/events/{eid}",
        json={"summary": "New title", "description": "hello"},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    body = await r2.json()
    assert body["summary"] == "New title"
    assert body["description"] == "hello"


async def test_space_event_patch_non_member_403(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "X",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    outsider = await _seed_outsider(client)
    r2 = await client.patch(
        f"/api/spaces/sp-cal/calendar/events/{eid}",
        json={"summary": "Y"},
        headers=outsider,
    )
    assert r2.status == 403


async def test_space_event_patch_missing_404(client):
    await _seed_space(client)
    r = await client.patch(
        "/api/spaces/sp-cal/calendar/events/nope",
        json={"summary": "x"},
        headers=_auth(client._tok),
    )
    assert r.status == 404


# ─── DELETE RSVP + occurrence_at (Phase A) ─────────────────────────────────


async def test_rsvp_delete_clears_response(client):
    """DELETE /api/calendars/events/{id}/rsvp removes the row."""
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Dinner",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    # Confirm the row is there.
    r2 = await client.get(
        f"/api/calendars/events/{eid}/rsvps",
        headers=_auth(client._tok),
    )
    assert len((await r2.json())["rsvps"]) == 1
    # DELETE clears it.
    r3 = await client.delete(
        f"/api/calendars/events/{eid}/rsvp",
        headers=_auth(client._tok),
    )
    assert r3.status == 200
    body = await r3.json()
    assert body["counts"]["going"] == 0
    r4 = await client.get(
        f"/api/calendars/events/{eid}/rsvps",
        headers=_auth(client._tok),
    )
    assert (await r4.json())["rsvps"] == []


async def test_rsvp_delete_non_member_404(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Anniversary",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    outsider = await _seed_outsider(client)
    r2 = await client.delete(
        f"/api/calendars/events/{eid}/rsvp",
        headers=outsider,
    )
    # Non-members get the not-found answer (no existence oracle).
    assert r2.status == 404


async def test_rsvp_recurring_per_occurrence(client):
    """Two POSTs with different occurrence_at values create two rows."""
    await _seed_space(client)
    seed = _future_seed()
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Weekly meet",
            "start": seed.isoformat(),
            "end": (seed + timedelta(minutes=30)).isoformat(),
            "rrule": "FREQ=WEEKLY;COUNT=4",
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    occ1 = seed.isoformat()
    occ2 = (seed + timedelta(weeks=1)).isoformat()
    r1 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going", "occurrence_at": occ1},
        headers=_auth(client._tok),
    )
    assert r1.status == 200
    r2 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "declined", "occurrence_at": occ2},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    # Per-occurrence count: only 1 going on occ1
    body1 = await r1.json()
    assert body1["counts"]["going"] == 1
    # Listing across all occurrences returns both
    listing = await client.get(
        f"/api/calendars/events/{eid}/rsvps",
        headers=_auth(client._tok),
    )
    rsvps = (await listing.json())["rsvps"]
    assert len(rsvps) == 2
    occs = {r["occurrence_at"] for r in rsvps}
    assert occs == {occ1, occ2}
    # Listing scoped to occurrence_at returns just one. URL-encode the
    # `+` in the timezone offset so it survives the query parser.
    from urllib.parse import quote

    listing2 = await client.get(
        f"/api/calendars/events/{eid}/rsvps?occurrence_at={quote(occ1)}",
        headers=_auth(client._tok),
    )
    assert len((await listing2.json())["rsvps"]) == 1


async def test_rsvp_recurring_without_occurrence_422(client):
    """Recurring event RSVP without occurrence_at → 422."""
    await _seed_space(client)
    seed = _future_seed()
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Weekly meet",
            "start": seed.isoformat(),
            "end": (seed + timedelta(minutes=30)).isoformat(),
            "rrule": "FREQ=WEEKLY;COUNT=2",
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    assert r2.status == 422


# ─── Phase C: capacity + request-to-join + waitlist ─────────────────────────


async def _seed_outsider_member(client, *, role="member"):
    """Outsider with auth + a membership row in sp-cal."""
    from socialhome.auth import sha256_token_hash

    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) "
        "VALUES('bob', 'uid-bob', 'Bob', 0)",
    )
    raw = "bob-tok"
    await client._db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) "
        "VALUES('to-bob', 'uid-bob', 't', ?)",
        (sha256_token_hash(raw),),
    )
    await client._db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES('sp-cal', ?, ?)",
        ("uid-bob", role),
    )
    return {"Authorization": f"Bearer {raw}"}


async def test_capacity_creates_event_with_capacity_field(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Limited",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "capacity": 5,
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    body = await r.json()
    assert body["capacity"] == 5


async def test_capped_event_member_rsvp_lands_in_pending_queue(client):
    await _seed_space(client)
    bob = await _seed_outsider_member(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Tiny",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "capacity": 5,
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=bob,
    )
    assert r2.status == 200
    counts = (await r2.json())["counts"]
    assert counts["requested"] == 1
    # Host fetches pending queue
    r3 = await client.get(
        f"/api/calendars/events/{eid}/pending",
        headers=_auth(client._tok),
    )
    assert r3.status == 200
    pending = (await r3.json())["pending"]
    assert len(pending) == 1
    assert pending[0]["user_id"] == "uid-bob"


async def test_approve_promotes_to_going(client):
    await _seed_space(client)
    bob = await _seed_outsider_member(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Tiny",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "capacity": 5,
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=bob,
    )
    r2 = await client.post(
        f"/api/calendars/events/{eid}/approve",
        json={"user_id": "uid-bob", "action": "approve"},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    body = await r2.json()
    assert body["new_status"] == "going"
    # Pending queue now empty.
    r3 = await client.get(
        f"/api/calendars/events/{eid}/pending",
        headers=_auth(client._tok),
    )
    assert (await r3.json())["pending"] == []


async def test_deny_clears_request(client):
    await _seed_space(client)
    bob = await _seed_outsider_member(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Tiny",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "capacity": 5,
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=bob,
    )
    r2 = await client.post(
        f"/api/calendars/events/{eid}/approve",
        json={"user_id": "uid-bob", "action": "deny"},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    counts = (await r2.json())["counts"]
    assert counts["requested"] == 0


async def _seed_third_member(client, *, role):
    from socialhome.auth import sha256_token_hash

    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) "
        "VALUES('cara', 'uid-cara', 'Cara', 0)",
    )
    raw = "cara-tok"
    await client._db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) "
        "VALUES('to-cara', 'uid-cara', 't', ?)",
        (sha256_token_hash(raw),),
    )
    await client._db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES('sp-cal', ?, ?)",
        ("uid-cara", role),
    )
    return {"Authorization": f"Bearer {raw}"}


@pytest.mark.parametrize(("role", "status"), [("moderator", 200), ("member", 403)])
async def test_rsvp_approval_of_others_events_is_content_authority(
    client, role, status
):
    """Approving a request on somebody else's event is moderation: a
    moderator may list and decide it, a plain member may not."""
    await _seed_space(client)
    bob = await _seed_outsider_member(client)
    cara = await _seed_third_member(client, role=role)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Tiny",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "capacity": 5,
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=bob,
    )
    listed = await client.get(f"/api/calendars/events/{eid}/pending", headers=cara)
    assert listed.status == status
    decided = await client.post(
        f"/api/calendars/events/{eid}/approve",
        json={"user_id": "uid-bob", "action": "approve"},
        headers=cara,
    )
    assert decided.status == status


# ─── Phase F: iCal export ───────────────────────────────────────────────────


async def test_event_ics_endpoint_returns_vcalendar(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Birthday",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.get(
        f"/api/calendars/events/{eid}/export.ics",
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    assert r2.headers["Content-Type"].startswith("text/calendar")
    body = await r2.text()
    assert "BEGIN:VCALENDAR" in body
    assert f"UID:{eid}" in body
    assert "SUMMARY:Birthday" in body


async def test_event_ics_is_an_authenticated_download_named_after_the_event(client):
    """The SPA fetches the file with the caller's credentials (bearer in
    standalone / ha, ingress headers in haos) and saves the Blob — a plain
    link navigation carries no bearer and gets 401. The response names the
    file after the event, so the saved file is not "export.ics"."""
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Grillfest im Garten",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    url = f"/api/calendars/events/{eid}/export.ics"
    assert (await client.get(url)).status == 401
    r2 = await client.get(url, headers=_auth(client._tok))
    assert r2.status == 200
    disposition = r2.headers["Content-Disposition"]
    assert disposition.startswith("attachment;")
    assert 'filename="Grillfest im Garten.ics"' in disposition
    # The caller's own reminders ride in it: revalidated every time.
    assert r2.headers["Cache-Control"] == "private, no-cache"
    # A conditional GET still answers 304 with no body.
    etag = r2.headers["ETag"]
    r3 = await client.get(url, headers={**_auth(client._tok), "If-None-Match": etag})
    assert r3.status == 304


async def test_event_ics_non_member_404(client):
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Members only",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    outsider = await _seed_outsider(client)
    r2 = await client.get(
        f"/api/calendars/events/{eid}/export.ics",
        headers=outsider,
    )
    # Non-members get the not-found answer (no existence oracle).
    assert r2.status == 404


async def test_event_ics_serves_a_household_event_to_the_household(client):
    """ "Add to my calendar" on a household event: the same id-only route
    saves it, under the read route's rule (household trust, §23.60) — a
    household user who did not create it gets it too. A weekly series'
    later occurrence (``<id>@<start>``, as the calendar lists it) saves the
    series, rule and all. Unknown ids stay 404."""
    r = await client.post(
        "/api/calendars", json={"name": "Home"}, headers=_auth(client._tok)
    )
    cid = (await r.json())["id"]
    start = datetime(2027, 3, 1, 18, tzinfo=UTC)
    r = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Elternabend",
            "start": start.isoformat(),
            "end": (start + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    url = f"/api/calendars/events/{eid}/export.ics"
    assert (await client.get(url)).status == 401
    r2 = await client.get(url, headers=_auth(client._tok))
    assert r2.status == 200
    assert r2.headers["Content-Type"].startswith("text/calendar")
    assert 'filename="Elternabend.ics"' in r2.headers["Content-Disposition"]
    body = await r2.text()
    assert f"UID:{eid}" in body
    assert "SUMMARY:Elternabend" in body
    # Another household user (no space, not the creator) may read it.
    other = await _seed_outsider(client)
    assert (await client.get(url, headers=other)).status == 200

    r = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Training",
            "start": start.isoformat(),
            "end": (start + timedelta(hours=1)).isoformat(),
            "rrule": "FREQ=WEEKLY",
        },
        headers=_auth(client._tok),
    )
    sid = (await r.json())["id"]
    later = (start + timedelta(weeks=1)).isoformat()
    r3 = await client.get(
        f"/api/calendars/events/{sid}@{later}/export.ics",
        headers=_auth(client._tok),
    )
    assert r3.status == 200
    series = await r3.text()
    assert f"UID:{sid}" in series
    assert "RRULE:FREQ=WEEKLY" in series

    for missing in ("nope", f"{eid}@{later}", "@x"):
        r4 = await client.get(
            f"/api/calendars/events/{missing}/export.ics",
            headers=_auth(client._tok),
        )
        assert r4.status == 404, missing


async def test_feed_token_lifecycle(client):
    """POST mints a token; the feed URL works; DELETE revokes it."""
    await _seed_space(client)
    # Mint a token
    r = await client.post(
        "/api/spaces/sp-cal/calendar/feed-token",
        json={},
        headers=_auth(client._tok),
    )
    assert r.status == 201
    body = await r.json()
    token = body["token"]
    assert token
    # Calendar apps poll from outside the SPA: the response carries the
    # absolute link on the deployment's public origin (the fixture's
    # ``[standalone].external_url``), next to the relative ``url``.
    assert body["url"] == f"/api/spaces/sp-cal/calendar/export.ics?token={token}"
    assert body["external_url"] == f"https://test.example{body['url']}"
    # Create an event so the feed has content.
    now = datetime.now(UTC)
    await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Feed test",
            "start": (now + timedelta(days=1)).isoformat(),
            "end": (now + timedelta(days=1, hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    # Subscribable feed works without auth, just the token.
    r2 = await client.get(f"/api/spaces/sp-cal/calendar/export.ics?token={token}")
    assert r2.status == 200
    feed_body = await r2.text()
    assert "BEGIN:VCALENDAR" in feed_body
    assert "SUMMARY:Feed test" in feed_body
    # Conditional GET — same ETag → 304.
    etag = r2.headers["ETag"]
    r3 = await client.get(
        f"/api/spaces/sp-cal/calendar/export.ics?token={token}",
        headers={"If-None-Match": etag},
    )
    assert r3.status == 304
    # Revoke
    r4 = await client.delete(
        "/api/spaces/sp-cal/calendar/feed-token",
        headers=_auth(client._tok),
    )
    assert r4.status == 200
    # Token now rejected.
    r5 = await client.get(f"/api/spaces/sp-cal/calendar/export.ics?token={token}")
    assert r5.status == 401


async def test_feed_token_required(client):
    """No token → 401."""
    await _seed_space(client)
    r = await client.get("/api/spaces/sp-cal/calendar/export.ics")
    assert r.status == 401


async def test_feed_token_for_wrong_space_rejected(client):
    """A token bound to space A can't be used to fetch space B's feed."""
    await _seed_space(client)
    # Create a second space + add the test user as a member.
    await client._db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, space_type, feature_calendar) "
        "VALUES('sp-other', 'Other', 'iid', 'admin', ?, 'household', 1)",
        ("aa" * 32,),
    )
    await client._db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) "
        "VALUES('sp-other', ?, 'admin')",
        (client._uid,),
    )
    r = await client.post(
        "/api/spaces/sp-cal/calendar/feed-token",
        json={},
        headers=_auth(client._tok),
    )
    token = (await r.json())["token"]
    # Try to use sp-cal's token on sp-other.
    r2 = await client.get(f"/api/spaces/sp-other/calendar/export.ics?token={token}")
    assert r2.status == 401


async def test_approve_non_creator_non_admin_403(client):
    """Random members can't approve other members' requests."""
    await _seed_space(client)
    bob = await _seed_outsider_member(client, role="member")
    # Add another non-admin member
    from socialhome.auth import sha256_token_hash

    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) "
        "VALUES('carol', 'uid-carol', 'Carol', 0)",
    )
    await client._db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) "
        "VALUES('to-carol', 'uid-carol', 't', ?)",
        (sha256_token_hash("carol-tok"),),
    )
    await client._db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) "
        "VALUES('sp-cal', 'uid-carol', 'member')",
    )
    carol_auth = {"Authorization": "Bearer carol-tok"}
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Tiny",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "capacity": 5,
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=bob,
    )
    # Carol (a regular member) tries to approve bob — must 403.
    r2 = await client.post(
        f"/api/calendars/events/{eid}/approve",
        json={"user_id": "uid-bob", "action": "approve"},
        headers=carol_auth,
    )
    assert r2.status == 403


async def _space(client) -> str:
    r = await client.post(
        "/api/spaces",
        json={"name": "Crew", "emoji": "📅"},
        headers=_auth(client._tok),
    )
    assert r.status == 201
    return (await r.json())["id"]


async def _now_iso(days_ahead: int = 1) -> str:
    from datetime import datetime, timedelta

    return (datetime.now(UTC) + timedelta(days=days_ahead)).isoformat()


async def test_space_event_not_in_feed_by_default(client):
    """§23.15 — a space calendar event lives in the Calendar tab; it does
    NOT mirror to the feed unless the creator announces it."""
    h = _auth(client._tok)
    sid = await _space(client)
    start = await _now_iso()
    r = await client.post(
        f"/api/spaces/{sid}/calendar/events",
        json={"summary": "Standup", "start": start, "end": start},
        headers=h,
    )
    assert r.status == 201, await r.text()
    feed = await (await client.get(f"/api/spaces/{sid}/feed", headers=h)).json()
    assert all(p["type"] != "event" for p in feed), feed


async def test_space_event_in_feed_when_announced(client):
    """``announce_in_feed=True`` mirrors the event into the space feed."""
    h = _auth(client._tok)
    sid = await _space(client)
    start = await _now_iso()
    r = await client.post(
        f"/api/spaces/{sid}/calendar/events",
        json={
            "summary": "Launch party",
            "start": start,
            "end": start,
            "announce_in_feed": True,
        },
        headers=h,
    )
    assert r.status == 201, await r.text()
    feed = await (await client.get(f"/api/spaces/{sid}/feed", headers=h)).json()
    assert any(p["type"] == "event" for p in feed), feed


# ─── Server-authoritative fan-out copies ────────────────────────────────


async def _seed_member_calendar(client, *, username, cal_id):
    """Add a household member plus a personal calendar they own."""
    await client._db.enqueue(
        "INSERT OR IGNORE INTO users(username, user_id, display_name) VALUES(?,?,?)",
        (username, f"uid-{username}", username.title()),
    )
    await client._db.enqueue(
        "INSERT INTO calendars(id, name, color, owner_username, calendar_type) "
        "VALUES(?,?,?,?,'personal')",
        (cal_id, username.title(), "#4a90e2", username),
    )
    return cal_id


async def test_event_copies_are_visibility_independent(client):
    """REGRESSION: an event fanned out to three member calendars reports
    ALL three copies even when only one calendar was queried.

    The SPA used to infer the sibling set from whichever calendars were
    visible in the agenda, so editing a shared event POSTed duplicates.
    The server is the authority now — querying calendar A alone still
    yields B's and C's copies.
    """
    cal_a = await _seed_member_calendar(client, username="anna", cal_id="cal-a")
    cal_b = await _seed_member_calendar(client, username="lina", cal_id="cal-b")
    cal_c = await _seed_member_calendar(client, username="max", cal_id="cal-c")
    now = datetime.now(UTC)
    grp = _uuid.uuid4().hex
    for cid in (cal_a, cal_b, cal_c):
        r = await client.post(
            f"/api/calendars/{cid}/events",
            json={
                "summary": "Family dinner",
                "start": now.isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
                "client_event_uuid": grp,
            },
            headers=_auth(client._tok),
        )
        assert r.status == 201
        assert {c["calendar_id"] for c in (await r.json())["copies"]} <= {
            cal_a,
            cal_b,
            cal_c,
        }

    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(hours=2)).replace(tzinfo=None).isoformat() + "Z"
    r = await client.get(
        f"/api/calendars/{cal_a}/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    assert r.status == 200
    events = await r.json()
    assert len(events) == 1
    copies = events[0]["copies"]
    assert {c["calendar_id"] for c in copies} == {cal_a, cal_b, cal_c}
    assert {c["owner_username"] for c in copies} == {"anna", "lina", "max"}
    assert all(c["event_id"] for c in copies)

    # Single-event reads carry the same authoritative set.
    eid = events[0]["id"]
    r = await client.get(f"/api/calendars/events/{eid}", headers=_auth(client._tok))
    assert r.status == 200
    assert {c["calendar_id"] for c in (await r.json())["copies"]} == {
        cal_a,
        cal_b,
        cal_c,
    }
    r = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"summary": "Family dinner — 7pm"},
        headers=_auth(client._tok),
    )
    assert r.status == 200
    assert {c["calendar_id"] for c in (await r.json())["copies"]} == {
        cal_a,
        cal_b,
        cal_c,
    }


async def test_recurring_event_copies_carry_stored_ids(client):
    """A recurring event expands into synthetic ``{id}@{iso}`` occurrence
    ids, but ``copies`` must carry the STORED row ids — the SPA PATCHes
    those, and an ``@``-suffixed id 404s."""
    cal_a = await _seed_member_calendar(client, username="rita", cal_id="cal-r1")
    cal_b = await _seed_member_calendar(client, username="rudi", cal_id="cal-r2")
    now = datetime.now(UTC).replace(microsecond=0)
    grp = _uuid.uuid4().hex
    stored_ids = set()
    for cid in (cal_a, cal_b):
        r = await client.post(
            f"/api/calendars/{cid}/events",
            json={
                "summary": "Weekly sync",
                "start": now.isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
                "rrule": "FREQ=DAILY;COUNT=5",
                "client_event_uuid": grp,
            },
            headers=_auth(client._tok),
        )
        assert r.status == 201
        stored_ids.add((await r.json())["id"])

    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(days=3)).replace(tzinfo=None).isoformat() + "Z"
    r = await client.get(
        f"/api/calendars/{cal_a}/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    events = await r.json()
    assert len(events) > 1, "expected expanded occurrences"
    # At least one returned row is a synthetic occurrence...
    assert any("@" in e["id"] for e in events)
    # ...but every copy id is a stored row id, never a synthetic one.
    for e in events:
        ids = {c["event_id"] for c in e["copies"]}
        assert ids == stored_ids, (e["id"], ids)
        assert not any("@" in i for i in ids)


async def test_remote_invite_mirror_never_appears_in_copies(client):
    """A ``remote_invite`` row carrying the peer's ``client_event_uuid``
    is not ours to edit — it must stay out of ``copies``."""
    cal_a = await _seed_member_calendar(client, username="nina", cal_id="cal-n1")
    now = datetime.now(UTC)
    grp = _uuid.uuid4().hex
    r = await client.post(
        f"/api/calendars/{cal_a}/events",
        json={
            "summary": "Ours",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "client_event_uuid": grp,
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    local_id = (await r.json())["id"]

    cal_m = await _seed_member_calendar(client, username="nolan", cal_id="cal-n2")
    await client._db.enqueue(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt,"
        " end_dt, created_by, origin, client_event_uuid, tz)"
        " VALUES(?,?,?,?,?,?,'remote_invite',?,'UTC')",
        (
            "mirror-1",
            cal_m,
            "Theirs",
            now.isoformat(),
            (now + timedelta(hours=1)).isoformat(),
            "uid-nolan",
            grp,
        ),
    )

    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(hours=2)).replace(tzinfo=None).isoformat() + "Z"
    # Guard the fixture itself: the mirror row really is there and really
    # carries the same group uuid, so the assertion below is meaningful.
    r = await client.get(
        f"/api/calendars/{cal_m}/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    mirrors = await r.json()
    assert [e["id"] for e in mirrors] == ["mirror-1"]
    assert mirrors[0]["client_event_uuid"] == grp
    # The mirror row reports NO copies of its own — see
    # ``test_remote_invite_mirror_reports_no_copies``.
    assert mirrors[0]["copies"] == []

    r = await client.get(
        f"/api/calendars/{cal_a}/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    events = await r.json()
    assert [c["event_id"] for c in events[0]["copies"]] == [local_id]


async def test_remote_invite_mirror_reports_no_copies(client):
    """A ``remote_invite`` mirror never gets a copies lookup.

    ``federation_inbound.personal_calendar`` stores the PEER's
    ``client_event_uuid`` verbatim — unvalidated and unbounded. On a
    collision with one of our own group uuids the mirror would render
    our household members' chips and seed the edit dialog with OUR
    rows, so a save would rewrite events the peer has no business
    touching. Only ``origin='local'`` rows get a copies lookup.
    """
    cal_a = await _seed_member_calendar(client, username="orin", cal_id="cal-o1")
    now = datetime.now(UTC)
    grp = _uuid.uuid4().hex
    r = await client.post(
        f"/api/calendars/{cal_a}/events",
        json={
            "summary": "Ours",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "client_event_uuid": grp,
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201

    cal_m = await _seed_member_calendar(client, username="opal", cal_id="cal-o2")
    # The collision: the peer's row carries the SAME uuid as our group.
    await client._db.enqueue(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt,"
        " end_dt, created_by, origin, client_event_uuid, tz)"
        " VALUES(?,?,?,?,?,?,'remote_invite',?,'UTC')",
        (
            "mirror-o",
            cal_m,
            "Theirs",
            now.isoformat(),
            (now + timedelta(hours=1)).isoformat(),
            "uid-opal",
            grp,
        ),
    )

    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(hours=2)).replace(tzinfo=None).isoformat() + "Z"
    r = await client.get(
        f"/api/calendars/{cal_m}/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    mirrors = await r.json()
    assert [e["id"] for e in mirrors] == ["mirror-o"]
    # Fixture guard: the collision really is set up.
    assert mirrors[0]["client_event_uuid"] == grp
    assert mirrors[0]["copies"] == []


async def test_event_without_client_event_uuid_has_empty_copies(client):
    """Legacy / ICS-imported rows carry no group uuid → ``copies: []``."""
    cal = await _seed_member_calendar(client, username="olga", cal_id="cal-o1")
    now = datetime.now(UTC)
    r = await client.post(
        f"/api/calendars/{cal}/events",
        json={
            "summary": "Solo",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    body = await r.json()
    assert body["copies"] == []
    r = await client.get(
        f"/api/calendars/events/{body['id']}", headers=_auth(client._tok)
    )
    assert (await r.json())["copies"] == []


async def test_space_event_payload_has_empty_copies(client):
    """Space events live in ``space_calendar_events`` and have no
    household fan-out — ``copies`` is always empty for them."""
    await _seed_space(client)
    now = datetime.now(UTC)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Stand-up",
            "start": now.isoformat(),
            "end": (now + timedelta(minutes=30)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    body = await r.json()
    assert body["copies"] == []
    r = await client.get(
        f"/api/calendars/events/{body['id']}", headers=_auth(client._tok)
    )
    assert r.status == 200
    assert (await r.json())["copies"] == []


async def test_post_twice_with_same_client_event_uuid_yields_one_row(client):
    """REGRESSION (endpoint level): re-POSTing a shared event to the same
    calendar with the same ``client_event_uuid`` updates the existing row
    (still ``201``) instead of minting a duplicate."""
    cal = await _seed_member_calendar(client, username="petra", cal_id="cal-p1")
    now = datetime.now(UTC)
    grp = _uuid.uuid4().hex
    payload = {
        "summary": "Book club",
        "start": now.isoformat(),
        "end": (now + timedelta(hours=1)).isoformat(),
        "client_event_uuid": grp,
    }
    r1 = await client.post(
        f"/api/calendars/{cal}/events", json=payload, headers=_auth(client._tok)
    )
    assert r1.status == 201
    first = await r1.json()
    r2 = await client.post(
        f"/api/calendars/{cal}/events",
        json={**payload, "summary": "Book club — moved"},
        headers=_auth(client._tok),
    )
    assert r2.status == 201
    second = await r2.json()
    assert second["id"] == first["id"]
    assert second["summary"] == "Book club — moved"

    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(hours=2)).replace(tzinfo=None).isoformat() + "Z"
    r = await client.get(
        f"/api/calendars/{cal}/events?start={start_q}&end={end_q}",
        headers=_auth(client._tok),
    )
    assert len(await r.json()) == 1


async def test_patch_with_uuid_taken_on_same_calendar_is_422(client):
    """PATCHing a ``client_event_uuid`` that another local row on the same
    calendar already holds violates ``ux_calendar_events_fanout`` — the
    endpoint answers 422, never a 500 with a stack trace."""
    cal = await _seed_member_calendar(client, username="quinn", cal_id="cal-q1")
    now = datetime.now(UTC)
    grp = _uuid.uuid4().hex
    r = await client.post(
        f"/api/calendars/{cal}/events",
        json={
            "summary": "Taken",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "client_event_uuid": grp,
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    r = await client.post(
        f"/api/calendars/{cal}/events",
        json={
            "summary": "Legacy",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    legacy_id = (await r.json())["id"]

    r = await client.patch(
        f"/api/calendars/events/{legacy_id}",
        json={"client_event_uuid": grp},
        headers=_auth(client._tok),
    )
    assert r.status == 422, await r.text()


# ── Local media only (docs/principles.md "No third-party fetches") ───────

_LEGACY_COVER = "https://cdn.example/old-cover.jpg"


def _window(now: datetime) -> str:
    start_q = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z"
    end_q = (now + timedelta(hours=2)).replace(tzinfo=None).isoformat() + "Z"
    return f"start={start_q}&end={end_q}"


async def test_legacy_external_event_cover_is_served_null_and_stays_editable(client):
    """A cover stored before the local-only rule never reaches an ``<img>``
    (served as ``null`` on every read) and never blocks an edit — whether
    the client omits ``cover_url``, echoes the stored value or sends null."""
    h = _auth(client._tok)
    cid = (
        await (
            await client.post("/api/calendars", json={"name": "C"}, headers=h)
        ).json()
    )["id"]
    now = datetime.now(UTC)
    r = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Picnic",
            "start": now.isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        },
        headers=h,
    )
    eid = (await r.json())["id"]
    await client._db.enqueue(
        "UPDATE calendar_events SET cover_url=? WHERE id=?", (_LEGACY_COVER, eid)
    )

    detail = await (await client.get(f"/api/calendars/events/{eid}", headers=h)).json()
    assert detail["cover_url"] is None
    listed = await (
        await client.get(f"/api/calendars/{cid}/events?{_window(now)}", headers=h)
    ).json()
    assert [e["cover_url"] for e in listed if e["id"] == eid] == [None]

    for i, extra in enumerate(({}, {"cover_url": _LEGACY_COVER}, {"cover_url": None})):
        r = await client.patch(
            f"/api/calendars/events/{eid}",
            json={"summary": f"Picnic {i}", **extra},
            headers=h,
        )
        assert r.status == 200, (extra, await r.text())
        body = await r.json()
        assert body["summary"] == f"Picnic {i}"
        assert body["cover_url"] is None

    r = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"cover_url": "https://other.example/x.jpg"},
        headers=h,
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "INVALID_MEDIA_URL"


async def test_space_event_cover_must_be_local_and_legacy_is_served_null(client):
    """Space events: a new external cover is ``INVALID_MEDIA_URL`` (create and
    edit); a legacy stored one is served as ``null`` and doesn't block edits."""
    await _seed_space(client)
    h = _auth(client._tok)
    now = datetime.now(UTC)
    base = {
        "summary": "Stand-up",
        "start": now.isoformat(),
        "end": (now + timedelta(minutes=30)).isoformat(),
    }
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={**base, "cover_url": "https://cdn.example/c.jpg"},
        headers=h,
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "INVALID_MEDIA_URL"

    r = await client.post("/api/spaces/sp-cal/calendar/events", json=base, headers=h)
    assert r.status == 201
    eid = (await r.json())["id"]
    r = await client.patch(
        f"/api/spaces/sp-cal/calendar/events/{eid}",
        json={"cover_url": "//evil.example/c.jpg"},
        headers=h,
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "INVALID_MEDIA_URL"

    await client._db.enqueue(
        "UPDATE space_calendar_events SET cover_url=? WHERE id=?",
        (_LEGACY_COVER, eid),
    )
    listed = await (
        await client.get(
            f"/api/spaces/sp-cal/calendar/events?{_window(now)}", headers=h
        )
    ).json()
    assert [e["cover_url"] for e in listed if e["id"] == eid] == [None]
    r = await client.patch(
        f"/api/spaces/sp-cal/calendar/events/{eid}",
        json={"summary": "Retro", "cover_url": _LEGACY_COVER},
        headers=h,
    )
    assert r.status == 200, await r.text()
    body = await r.json()
    assert body["summary"] == "Retro"
    assert body["cover_url"] is None


async def test_space_date_only_all_day_event_lists_alongside_timed(client):
    """Regression: one all-day event created with date-only bounds made
    ``GET …/calendar/events`` 500 for the whole space (naive vs aware
    compare). The bounds are normalised on write to UTC instants of the
    day in the event's tz; the list answers 200 with both events."""
    await _seed_space(client)
    timed = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Timed",
            "start": "2026-10-19T09:00:00Z",
            "end": "2026-10-19T10:00:00Z",
        },
        headers=_auth(client._tok),
    )
    assert timed.status == 201
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Day off",
            "start": "2026-10-20",
            "end": "2026-10-20",
            "all_day": True,
            "tz": "Europe/Zurich",
        },
        headers=_auth(client._tok),
    )
    assert r.status == 201
    created = await r.json()
    assert created["start"] == "2026-10-19T22:00:00+00:00"
    assert created["end"] == "2026-10-20T22:00:00+00:00"
    assert created["tz"] == "Europe/Zurich"

    r2 = await client.get(
        "/api/spaces/sp-cal/calendar/events"
        "?start=2026-10-01T00:00:00Z&end=2026-11-01T00:00:00Z",
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    events = await r2.json()
    assert [e["summary"] for e in events] == ["Timed", "Day off"]
    day_off = events[1]
    assert day_off["all_day"] is True
    assert day_off["start"] == "2026-10-19T22:00:00+00:00"


async def test_space_patch_date_only_start_on_timed_event(client):
    """A PATCH that sends a date-only bound against an event whose other
    bound is stored tz-aware compared naive vs aware (500) — it now
    normalises like the create."""
    await _seed_space(client)
    r = await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Trip",
            "start": "2026-10-20T09:00:00Z",
            "end": "2026-10-22T09:00:00Z",
            "tz": "UTC",
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.patch(
        f"/api/spaces/sp-cal/calendar/events/{eid}",
        json={"start": "2026-10-20", "all_day": True},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    body = await r2.json()
    assert body["start"] == "2026-10-20T00:00:00+00:00"


async def test_personal_date_only_all_day_event_lists(client):
    """The household calendar has the same create / list path."""
    r = await client.post(
        "/api/calendars", json={"name": "C"}, headers=_auth(client._tok)
    )
    cid = (await r.json())["id"]
    for body in (
        {
            "summary": "Timed",
            "start": "2026-10-19T09:00:00Z",
            "end": "2026-10-19T10:00:00Z",
        },
        {
            "summary": "Day off",
            "start": "2026-10-20",
            "end": "2026-10-20",
            "all_day": True,
            "tz": "UTC",
        },
    ):
        r = await client.post(
            f"/api/calendars/{cid}/events", json=body, headers=_auth(client._tok)
        )
        assert r.status == 201
    r2 = await client.get(
        f"/api/calendars/{cid}/events"
        "?start=2026-10-01T00:00:00Z&end=2026-11-01T00:00:00Z",
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    events = await r2.json()
    assert [e["summary"] for e in events] == ["Timed", "Day off"]
    assert events[1]["start"] == "2026-10-20T00:00:00+00:00"
    assert events[1]["end"] == "2026-10-21T00:00:00+00:00"


async def test_personal_patch_date_only_end(client):
    """The household PATCH normalises a date-only end too."""
    r = await client.post(
        "/api/calendars", json={"name": "C"}, headers=_auth(client._tok)
    )
    cid = (await r.json())["id"]
    r = await client.post(
        f"/api/calendars/{cid}/events",
        json={
            "summary": "Trip",
            "start": "2026-10-20T09:00:00Z",
            "end": "2026-10-20T10:00:00Z",
            "tz": "UTC",
        },
        headers=_auth(client._tok),
    )
    eid = (await r.json())["id"]
    r2 = await client.patch(
        f"/api/calendars/events/{eid}",
        json={"end": "2026-10-21"},
        headers=_auth(client._tok),
    )
    assert r2.status == 200
    assert (await r2.json())["end"] == "2026-10-22T00:00:00+00:00"


async def test_space_list_accepts_date_only_window(client):
    """A date-only ``?start=`` / ``?end=`` window is UTC midnight — not a
    naive bound that breaks recurrence expansion."""
    await _seed_space(client)
    await client.post(
        "/api/spaces/sp-cal/calendar/events",
        json={
            "summary": "Weekly",
            "start": "2026-10-05T09:00:00Z",
            "end": "2026-10-05T10:00:00Z",
            "rrule": "FREQ=WEEKLY;COUNT=3",
        },
        headers=_auth(client._tok),
    )
    r = await client.get(
        "/api/spaces/sp-cal/calendar/events?start=2026-10-01&end=2026-11-01",
        headers=_auth(client._tok),
    )
    assert r.status == 200
    assert len(await r.json()) == 3


# ─── Answers to a personal-calendar invite (§23.60) ───────────────────────


async def _seed_invite_copy(client, *, cal_id: str, attendees: list[str], row_id: str):
    """An invitee's copy of another household's invite, as the inbound
    handler stores it (``origin='remote_invite'``, answers asked for)."""
    now = datetime.now(UTC) + timedelta(days=2)
    await client._db.enqueue(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt,"
        " created_by, attendees_json, rsvp_enabled, origin, remote_event_id,"
        " remote_instance_id, tz)"
        " VALUES(?,?,?,?,?,?,?,1,'remote_invite','org-evt-1','peer-x','UTC')",
        (
            row_id,
            cal_id,
            "Garden party",
            now.isoformat(),
            (now + timedelta(hours=2)).isoformat(),
            "u-bob-remote",
            json.dumps(attendees),
        ),
    )
    return row_id


async def _stored_answers(client, event_id: str) -> list[tuple[str, str]]:
    rows = await client._db.fetchall(
        "SELECT user_id, status FROM calendar_event_rsvps WHERE event_id=?"
        " ORDER BY user_id",
        (event_id,),
    )
    return [(r["user_id"], r["status"]) for r in rows]


async def test_an_invitee_answers_and_withdraws_on_their_own_invite(client):
    """The invitee answers going / maybe / can't make it with the same
    words as a space event; the copy stores the invite's own status, the
    read gives the answer back, and withdrawing clears it."""
    cal = await _seed_member_calendar(client, username="admin", cal_id="cal-adm")
    eid = await _seed_invite_copy(
        client, cal_id=cal, attendees=[client._uid], row_id="ri-adm"
    )
    r = await client.get(f"/api/calendars/events/{eid}", headers=_auth(client._tok))
    assert (await r.json())["origin"] == "remote_invite"

    for answer, stored in (
        ("going", "accepted"),
        ("maybe", "tentative"),
        ("declined", "declined"),
    ):
        r = await client.post(
            f"/api/calendars/events/{eid}/rsvp",
            json={"status": answer},
            headers=_auth(client._tok),
        )
        assert r.status == 200, await r.text()
        assert await _stored_answers(client, eid) == [(client._uid, stored)]
        r = await client.get(
            f"/api/calendars/events/{eid}/rsvps", headers=_auth(client._tok)
        )
        assert r.status == 200
        assert [(x["user_id"], x["status"]) for x in (await r.json())["rsvps"]] == [
            (client._uid, answer)
        ]

    r = await client.delete(
        f"/api/calendars/events/{eid}/rsvp", headers=_auth(client._tok)
    )
    assert r.status == 200, await r.text()
    assert await _stored_answers(client, eid) == []


async def test_an_invite_answer_takes_only_the_three_answers(client):
    cal = await _seed_member_calendar(client, username="admin", cal_id="cal-adm")
    eid = await _seed_invite_copy(
        client, cal_id=cal, attendees=[client._uid], row_id="ri-adm"
    )
    for bad in ("accepted", "requested", "waitlist", ""):
        r = await client.post(
            f"/api/calendars/events/{eid}/rsvp",
            json={"status": bad},
            headers=_auth(client._tok),
        )
        assert r.status == 422, bad
    assert await _stored_answers(client, eid) == []


async def test_a_household_member_cannot_answer_anothers_invite(client):
    """Household trust lets the caller read Nolan's calendar, never answer
    Nolan's invite: 403, nothing stored — the answer would reach the
    organiser in Nolan's name."""
    cal = await _seed_member_calendar(client, username="nolan", cal_id="cal-nol")
    eid = await _seed_invite_copy(
        client, cal_id=cal, attendees=["uid-nolan"], row_id="ri-nol"
    )
    r = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    assert r.status == 403
    assert (await r.json())["error"]["code"] == "INVITE_ANSWER_REFUSED"
    r = await client.delete(
        f"/api/calendars/events/{eid}/rsvp", headers=_auth(client._tok)
    )
    assert r.status == 403
    assert await _stored_answers(client, eid) == []


async def _protect(client, user_id: str) -> None:
    await add_spare_admin(client._db)
    await client._db.enqueue(
        # A protected account is not an admin (migration 0167).
        "UPDATE users SET child_protection_enabled=1, is_minor=1, declared_age=10,"
        " is_admin=0"
        " WHERE user_id=?",
        (user_id,),
    )


async def _pair(
    client,
    instance_id: str,
    *,
    relay_via: str | None,
    hide: str | None = None,
    allow: str | None = None,
) -> None:
    """A confirmed pair: by QR (``relay_via`` None) or introduced by the
    §11 trust relay (``relay_via`` the introducer); ``hide`` / ``allow``: a
    local user the admin hid from it or allowed on it (the per-pair
    visibility — a protected account is hidden until allowed)."""
    await client._db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, relay_via)"
        " VALUES(?, 'Org', ?, 'k1', 'k2', 'https://org/wh', 'wh-org',"
        " 'confirmed', 'manual', ?)",
        (instance_id, "00" * 32, relay_via),
    )
    if hide is not None:
        await client._db.enqueue(
            "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
            " VALUES(?, ?, 0)",
            (instance_id, hide),
        )
    if allow is not None:
        await client._db.enqueue(
            "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
            " VALUES(?, ?, 1)",
            (instance_id, allow),
        )


async def _answer_flags(client, eid: str) -> tuple[bool, str | None]:
    r = await client.get(
        f"/api/calendars/events/{eid}/rsvps", headers=_auth(client._tok)
    )
    assert r.status == 200
    body = await r.json()
    return body["can_answer"], body["answer_refused"]


async def test_a_protected_invitee_cannot_answer_a_household_she_may_not_message(
    client,
):
    """Owner 2026-12-01: the DM rule decides — a household the protected
    account is hidden from (owner 2026-12-02) is not one it may message, so
    its invite can't be answered or withdrawn (403
    ``INVITE_ANSWER_NEEDS_GUARDIAN``) and the read says so for the SPA's
    disabled buttons (``can_answer: false`` with the reason)."""
    cal = await _seed_member_calendar(client, username="admin", cal_id="cal-adm")
    eid = await _seed_invite_copy(
        client, cal_id=cal, attendees=[client._uid], row_id="ri-adm"
    )
    await _pair(client, "peer-x", relay_via=None, hide=client._uid)
    assert await _answer_flags(client, eid) == (True, None)
    await _protect(client, client._uid)

    r = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    assert r.status == 403
    assert (await r.json())["error"]["code"] == "INVITE_ANSWER_NEEDS_GUARDIAN"
    r = await client.delete(
        f"/api/calendars/events/{eid}/rsvp", headers=_auth(client._tok)
    )
    assert r.status == 403
    assert await _stored_answers(client, eid) == []
    assert await _answer_flags(client, eid) == (
        False,
        "INVITE_ANSWER_NEEDS_GUARDIAN",
    )


async def test_a_protected_invitee_answers_a_household_that_may_see_her(client):
    """A trust-relay pair an admin allowed her on is allowed (owner
    2026-12-02: a protected account is hidden until allowed)."""
    cal = await _seed_member_calendar(client, username="admin", cal_id="cal-adm")
    eid = await _seed_invite_copy(
        client, cal_id=cal, attendees=[client._uid], row_id="ri-adm"
    )
    await _pair(client, "peer-x", relay_via="peer-introducer", allow=client._uid)
    await _protect(client, client._uid)
    assert await _answer_flags(client, eid) == (True, None)
    r = await client.post(
        f"/api/calendars/events/{eid}/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    assert r.status == 200, await r.text()
    assert await _stored_answers(client, eid) == [(client._uid, "accepted")]


async def test_answer_flags_on_someone_elses_invite_and_an_own_event(client):
    """Only the invitee answers: another member's copy, and an event of
    this household, read ``can_answer: false`` with the plain refusal."""
    cal = await _seed_member_calendar(client, username="nolan", cal_id="cal-nol")
    eid = await _seed_invite_copy(
        client, cal_id=cal, attendees=["uid-nolan"], row_id="ri-nol"
    )
    assert await _answer_flags(client, eid) == (False, "INVITE_ANSWER_REFUSED")


async def test_the_organiser_reads_who_answered_what(client):
    """On the organiser's household the event holds every invitee's
    answer (from ``PERSONAL_CALENDAR_RSVP_*``); the read gives each in
    the app's words. The organiser has nothing to answer (422)."""
    cal = await _seed_member_calendar(client, username="admin", cal_id="cal-adm")
    now = datetime.now(UTC) + timedelta(days=2)
    start = now.isoformat()
    await client._db.enqueue(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt,"
        " created_by, attendees_json, rsvp_enabled, tz)"
        " VALUES('ev-own',?,'Picnic',?,?,?,?,1,'UTC')",
        (
            cal,
            start,
            (now + timedelta(hours=1)).isoformat(),
            client._uid,
            json.dumps(["u-bob", "u-cat", "u-dan"]),
        ),
    )
    for uid, status in (("u-bob", "accepted"), ("u-cat", "declined")):
        await client._db.enqueue(
            "INSERT INTO calendar_event_rsvps(event_id, user_id, occurrence_at,"
            " status, updated_at) VALUES('ev-own',?,?,?,?)",
            (uid, start, status, start),
        )
    r = await client.get(
        "/api/calendars/events/ev-own/rsvps", headers=_auth(client._tok)
    )
    assert r.status == 200
    assert sorted((x["user_id"], x["status"]) for x in (await r.json())["rsvps"]) == [
        ("u-bob", "going"),
        ("u-cat", "declined"),
    ]

    r = await client.post(
        "/api/calendars/events/ev-own/rsvp",
        json={"status": "going"},
        headers=_auth(client._tok),
    )
    assert r.status == 422


async def test_answers_of_an_unknown_event_are_404(client):
    for method, url in (
        ("GET", "/api/calendars/events/nope/rsvps"),
        ("POST", "/api/calendars/events/nope/rsvp"),
        ("DELETE", "/api/calendars/events/nope/rsvp"),
    ):
        r = await client.request(
            method, url, json={"status": "going"}, headers=_auth(client._tok)
        )
        assert r.status == 404, (method, url)
