"""App engine routes (v_78) — ``/api/apps/{app_id}/groups/{id}/engines/{engine}…``
against the real app: a gift draw among four people of one household (every
step runs on this household; no envelope leaves), and the registry's gate
(an engine the app didn't declare, one this Social Home doesn't have)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from socialhome.app_keys import app_engine_registry_key

from .conftest import _auth
from .test_app_groups import APP, _install, _member, _own

#: The exchange day: ahead of whatever day the test runs on.
DAY = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()


async def _settle(client) -> None:
    """Let the household's own draw steps (tasks) run to the end."""
    draw = client.app[app_engine_registry_key].get("draw")
    for _ in range(400):
        pending = [t for t in draw._tasks if not t.done()]
        if not pending:
            await asyncio.sleep(0.01)
            if not [t for t in draw._tasks if not t.done()]:
                return
            continue
        await asyncio.wait(pending, timeout=1.0)
    raise AssertionError("the draw never settled")


async def _table(client, *, engines=("draw",)) -> tuple[str, dict[str, str]]:
    db = client._db
    await _install(db, engines=engines)
    toks = {u: await _member(db, u) for u in ("bob", "carol", "dave")}
    own = await _own(client)
    targets = [
        {"instance_id": own, "user_ref": f"{u}-id", "is_local": True} for u in toks
    ]
    r = await client.post(
        f"/api/apps/{APP}/groups", json={"targets": targets}, headers=_auth(client._tok)
    )
    assert r.status_code == 201, r.text
    sid = r.json()["group"]["session_id"]
    for tok in toks.values():
        r = await client.post(f"/api/apps/{APP}/groups/{sid}/join", headers=_auth(tok))
        assert r.status_code == 200, r.text
    return sid, toks


async def test_a_draw_over_the_routes(client):
    sid, toks = await _table(client)
    base = f"/api/apps/{APP}/groups/{sid}/engines/draw"
    host = client._tok

    r = await client.get(base, headers=_auth(host))
    assert r.status_code == 200, r.text
    state = r.json()["state"]
    assert (state["state"], state["is_host"]) == ("gathering", True)

    r = await client.post(
        f"{base}/configure",
        json={"name": "Familie Müller", "budget": "20 €", "day": DAY},
        headers=_auth(host),
    )
    assert r.status_code == 200, r.text
    # A patch: a pair keeps the name, budget and day.
    r = await client.post(f"{base}/configure", json={"pairs": []}, headers=_auth(host))
    assert r.json()["state"]["settings"]["name"] == "Familie Müller"
    r = await client.post(
        f"{base}/configure", json={"name": "x"}, headers=_auth(toks["bob"])
    )
    assert (r.status_code, r.json()["error"]["code"]) == (403, "APP_DRAW_NOT_HOST")
    r = await client.post(
        f"{base}/wish", json={"text": "Lego"}, headers=_auth(toks["bob"])
    )
    assert r.status_code == 200 and r.json()["state"]["wish"] == "Lego"
    r = await client.post(f"{base}/wish", json={"text": 7}, headers=_auth(toks["bob"]))
    assert r.status_code == 422
    r = await client.get(f"{base}/result", headers=_auth(toks["bob"]))
    assert (r.status_code, r.json()["error"]["code"]) == (404, "APP_DRAW_NO_RESULT")

    r = await client.post(f"{base}/start", json={}, headers=_auth(host))
    assert r.status_code == 200, r.text
    await _settle(client)

    names = set()
    for tok in (host, *toks.values()):
        r = await client.get(base, headers=_auth(tok))
        state = r.json()["state"]
        assert (state["state"], state["has_result"]) == ("ready", True)
        r = await client.get(f"{base}/result", headers=_auth(tok))
        assert r.status_code == 200, r.text
        result = r.json()["result"]
        assert (result["budget"], result["day"]) == ("20 €", DAY)
        names.add(result["name"])
    assert len(names) == 4

    r = await client.post(f"{base}/start", json={"again": "yes"}, headers=_auth(host))
    assert r.status_code == 422
    r = await client.post(f"{base}/start", json={}, headers=_auth(host))
    assert (r.status_code, r.json()["error"]["code"]) == (409, "APP_DRAW_STATE")
    r = await client.post(f"{base}/start", json={"again": True}, headers=_auth(host))
    assert r.status_code == 200, r.text
    await _settle(client)
    r = await client.get(f"{base}/result", headers=_auth(host))
    assert r.json()["result"]["again"] == 1


async def test_only_engines_the_app_declares_and_this_home_has(client):
    sid, _toks = await _table(client, engines=("deal",))
    base = f"/api/apps/{APP}/groups/{sid}/engines"
    r = await client.get(f"{base}/draw", headers=_auth(client._tok))
    assert (r.status_code, r.json()["error"]["code"]) == (
        403,
        "APP_ENGINE_NOT_DECLARED",
    )
    r = await client.get(f"{base}/deal", headers=_auth(client._tok))
    assert (r.status_code, r.json()["error"]["code"]) == (
        409,
        "APP_ENGINE_UNSUPPORTED",
    )


async def test_unknown_actions_and_strangers(client):
    sid, _toks = await _table(client)
    base = f"/api/apps/{APP}/groups/{sid}/engines/draw"
    for method, action in (
        ("POST", "result"),
        ("GET", "start"),
        ("POST", "nope"),
        ("GET", "Bad!"),
    ):
        r = await client.request(
            method, f"{base}/{action}", json={}, headers=_auth(client._tok)
        )
        assert r.status_code == 404, (method, action)
    stranger = await _member(client._db, "eve")
    r = await client.get(base, headers=_auth(stranger))
    assert r.status_code == 404
    r = await client.get(f"{base}/result", headers=_auth(stranger))
    assert r.status_code == 404


async def test_settings_out_of_shape(client):
    sid, _toks = await _table(client)
    base = f"/api/apps/{APP}/groups/{sid}/engines/draw/configure"
    for body in (
        {"day": "24.12.2026"},
        {"pairs": [[1, 1]]},
        {"pairs": [[1, 2], [2, 3]]},
        {"name": "x" * 81},
    ):
        r = await client.post(base, json=body, headers=_auth(client._tok))
        assert r.status_code == 422, body
    r = await client.post(base, json={"pairs": [[1, 77]]}, headers=_auth(client._tok))
    assert (r.status_code, r.json()["error"]["code"]) == (422, "APP_DRAW_PAIRS")


async def test_the_runtime_names_the_engines_the_app_may_call(client):
    await _table(client, engines=("draw", "deal"))
    r = await client.get(f"/api/apps/{APP}/runtime", headers=_auth(client._tok))
    if r.status_code == 200:
        body = r.json()
        assert body["engines"] == ["draw"]
        assert body["engines_declared"] == ["draw", "deal"]
    r = await client.get("/api/apps", headers=_auth(client._tok))
    apps = r.json()
    listed = apps["apps"] if isinstance(apps, dict) else apps
    assert next(a for a in listed if a["app_id"] == APP)["engines"] == ["draw", "deal"]
