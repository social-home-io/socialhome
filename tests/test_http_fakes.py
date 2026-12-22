"""The hand-rolled wirehawk stand-ins behave like the real response."""

from __future__ import annotations

from wirehawk import Headers

from tests.http_fakes import FakeResponse


def test_headers_are_case_insensitive_like_a_real_response() -> None:
    resp = FakeResponse(200, content=b"x", headers={"content-type": "text/plain"})
    assert isinstance(resp.headers, Headers)
    assert resp.headers.get("Content-Type") == "text/plain"
    assert resp.headers["CONTENT-TYPE"] == "text/plain"


def test_a_json_body_sets_its_type_unless_given() -> None:
    assert FakeResponse(json={}).headers["content-type"] == "application/json"
    given = FakeResponse(json={}, headers={"content-type": "application/x+json"})
    assert given.headers["Content-Type"] == "application/x+json"
