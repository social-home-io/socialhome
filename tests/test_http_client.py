"""Tests for :mod:`socialhome.http_client` — the one outbound-client factory."""

from __future__ import annotations

import pytest
from wirehawk import WirehawkError
from wirehawk.testing import MockRouter

from socialhome.http_client import (
    DEFAULT_TIMEOUT,
    JSON_CODEC,
    UnexpectedContentType,
    new_client,
    response_json,
    total_timeout,
)

URL = "https://peer.example/api/thing"


def test_new_client_pins_the_defaults() -> None:
    client = new_client()
    assert client.config.trust_env is False
    assert client.config.timeout == DEFAULT_TIMEOUT
    assert client.config.json is JSON_CODEC


def test_new_client_takes_overrides() -> None:
    client = new_client(trust_env=True, cookie_jar=False, timeout=total_timeout(5))
    assert client.config.trust_env is True
    assert client.config.cookie_jar is False
    assert client.config.timeout.total == 5


def test_default_timeout_matches_the_old_session_budget() -> None:
    assert DEFAULT_TIMEOUT.total == 300.0
    assert DEFAULT_TIMEOUT.connect == 30.0
    assert DEFAULT_TIMEOUT.read is None


def test_total_timeout_is_one_deadline() -> None:
    t = total_timeout(12)
    assert t.total == 12
    assert (t.connect, t.read, t.write, t.pool) == (None, None, None, None)


async def test_json_bodies_use_nbjson_with_non_str_keys(
    wirehawk_mock: MockRouter,
) -> None:
    route = wirehawk_mock.add("POST", URL, status=204)
    async with new_client() as client:
        await client.post(URL, json={1: "a", "b": [1, 2]})
    assert route.calls[0].request.content == b'{"1":"a","b":[1,2]}'


async def test_response_json_parses_a_json_answer(wirehawk_mock: MockRouter) -> None:
    wirehawk_mock.add(
        "GET",
        URL,
        content=b'{"ok": true}',
        headers={"Content-Type": "application/problem+json; charset=utf-8"},
    )
    async with new_client() as client:
        resp = await client.get(URL)
    assert response_json(resp) == {"ok": True}


async def test_response_json_refuses_a_non_json_type(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add(
        "GET", URL, status=502, content=b"<html>", headers={"Content-Type": "text/html"}
    )
    async with new_client() as client:
        resp = await client.get(URL)
    with pytest.raises(UnexpectedContentType) as info:
        response_json(resp)
    assert isinstance(info.value, WirehawkError)
    assert info.value.status == 502
    assert info.value.content_type == "text/html"


async def test_response_json_without_type_check_parses_anyway(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add(
        "GET", URL, content=b"[1]", headers={"Content-Type": "text/plain"}
    )
    async with new_client() as client:
        resp = await client.get(URL)
    assert response_json(resp, check_type=False) == [1]


async def test_response_json_reads_an_empty_body_as_none(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add("GET", URL, headers={"Content-Type": "application/json"})
    async with new_client() as client:
        resp = await client.get(URL)
    assert response_json(resp) is None


async def test_response_json_raises_value_error_on_garbage(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add(
        "GET", URL, content=b"{nope", headers={"Content-Type": "application/json"}
    )
    async with new_client() as client:
        resp = await client.get(URL)
    with pytest.raises(ValueError):
        response_json(resp)
