"""Tests for socialhome.access_log — query-string redaction."""

from __future__ import annotations

import logging

import aiohttp
import pytest
from aiohttp import web
from wirehawk import web as wh_web
from wirehawk.client import AsyncClient
from wirehawk.testing import make_mocked_async_request

from socialhome.access_log import (
    SECRETS_LOG_FILTER,
    RedactingAccessLogger,
    redact_query_string,
    redact_secrets,
    redacting_access_log_formatter,
)


def test_redact_strips_token_value():
    out = redact_query_string("/api/ws?token=abc123xyz")
    assert out == "/api/ws?token=***"


def test_redact_preserves_path_and_other_params():
    out = redact_query_string("/api/ws?space_id=sp-1&token=secret&limit=10")
    assert out == "/api/ws?space_id=sp-1&token=***&limit=10"


def test_redact_request_line_shape():
    line = "GET /api/ws?token=abcd HTTP/1.1"
    assert redact_query_string(line) == "GET /api/ws?token=*** HTTP/1.1"


def test_redact_handles_api_key_and_access_token():
    assert redact_query_string("/x?api_key=foo").endswith("api_key=***")
    assert redact_query_string("/x?access_token=foo").endswith(
        "access_token=***",
    )


def test_redact_handles_password_value():
    assert redact_query_string("/x?password=hunter2").endswith("password=***")


def test_redact_preserves_lookalike_substrings():
    """``tokenize`` should NOT match the ``token`` param."""
    out = redact_query_string("/api/x?tokenize=maybe&token=real")
    assert "tokenize=maybe" in out
    assert "token=***" in out


def test_redact_noop_on_empty_input():
    assert redact_query_string("") == ""


def test_redact_noop_when_no_sensitive_params():
    assert redact_query_string("/api/x?q=hello") == "/api/x?q=hello"


def test_redact_case_insensitive_param_name():
    assert redact_query_string("/x?TOKEN=abc") == "/x?TOKEN=***"


def test_redact_percent_encoded_param_name():
    """``%74oken`` decodes to ``token`` server-side — redact it too."""
    out = redact_query_string("/api/ws?%74oken=abc123")
    assert out == "/api/ws?%74oken=***"
    out = redact_query_string("/x?a=1&%61pi%5Fkey=foo")
    assert out == "/x?a=1&%61pi%5Fkey=***"


def test_redact_does_not_touch_short_lookalike_params():
    """``tz`` / ``at`` / ``%74z`` must never be mistaken for a secret."""
    line = "/x?tz=Europe%2FZurich&at=2026-01-01&%74z=UTC"
    assert redact_query_string(line) == line


# ─── Bearer tokens carried in the URL *path* (GFS share / invite links) ───


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("GET /join/tok123 HTTP/1.1", "GET /join/*** HTTP/1.1"),
        ("/join/tok123?x=1", "/join/***?x=1"),
        (
            "GET /highlight/inst/hl-1/tok123 HTTP/1.1",
            "GET /highlight/inst/hl-1/*** HTTP/1.1",
        ),
        (
            "POST /gfs/highlight_tokens/tok123/revoke HTTP/1.1",
            "POST /gfs/highlight_tokens/***/revoke HTTP/1.1",
        ),
        (
            "DELETE /gfs/spaces/sp-1/invite/tok123 HTTP/1.1",
            "DELETE /gfs/spaces/sp-1/invite/*** HTTP/1.1",
        ),
        # Referer: a full URL, path anchored after the authority.
        ("https://gfs.example/join/tok123", "https://gfs.example/join/***"),
        (
            "https://gfs.example:8443/highlight/i/h/tok123#x",
            "https://gfs.example:8443/highlight/i/h/***#x",
        ),
    ],
)
def test_redact_path_bearer_tokens(line, expected):
    assert redact_secrets(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        # No token segment at all.
        "GET /join HTTP/1.1",
        "GET /join/ HTTP/1.1",
        "POST /gfs/spaces/sp-1/invite HTTP/1.1",
        "GET /highlight/inst/hl HTTP/1.1",
        # Lookalike prefixes / non-root positions.
        "GET /joined/abc HTTP/1.1",
        "GET /api/spaces/join/abc HTTP/1.1",
        "GET /api/me/join-requests HTTP/1.1",
        "GET /gfs/highlights/hl-1/publish HTTP/1.1",
        "GET /gfs/highlight_rtc/relay/inst/hl HTTP/1.1",
        "GET /static/highlight/a/b/c.js HTTP/1.1",
        "GET /spaces/my-space HTTP/1.1",
    ],
)
def test_redact_path_leaves_non_token_paths_alone(line):
    assert redact_secrets(line) == line


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        # Percent-encoded letters in the route prefix still reach the route
        # (the router decodes them), so they must not hide the token.
        ("GET /%6aoin/TOKjoin1 HTTP/1.1", "TOKjoin1"),
        ("GET /%6A%6F%69%6E/TOKjoin2 HTTP/1.1", "TOKjoin2"),
        ("GET /h%69ghlight/inst/hl/TOKhl1 HTTP/1.1", "TOKhl1"),
        ("GET /highlight%2Finst%2Fhl%2FTOKhl2 HTTP/1.1", "TOKhl2"),
        ("GET /join%2FTOKjoin3 HTTP/1.1", "TOKjoin3"),
        ("GET /join%2fTOKjoin4 HTTP/1.1", "TOKjoin4"),
        ("POST /gfs/highlight%5Ftokens/TOKrev1/revoke HTTP/1.1", "TOKrev1"),
        ("POST /gfs/highlight_tokens/TOKrev2/revoke/ HTTP/1.1", "TOKrev2"),
        ("DELETE /gfs/spaces/sp/invite%2FTOKinv1 HTTP/1.1", "TOKinv1"),
        ("GET /%61pi/invite-links/TOKhh1/code HTTP/1.1", "TOKhh1"),
        # A trailing slash after the token.
        ("GET /join/TOKjoin5/ HTTP/1.1", "TOKjoin5"),
        ("GET /highlight/inst/hl/TOKhl3/ HTTP/1.1", "TOKhl3"),
        ("DELETE /gfs/spaces/sp/invite/TOKinv2/ HTTP/1.1", "TOKinv2"),
        # Error-log shape: ``Error handling METHOD <raw path>``.
        ("Error handling GET /join/TOKerr1", "TOKerr1"),
        ("Error handling POST /gfs/highlight_tokens/TOKerr2/revoke", "TOKerr2"),
    ],
)
def test_redact_path_tokens_in_any_spelling(line, secret):
    assert secret not in redact_secrets(line)


def test_redaction_stays_linear_on_a_long_path():
    """No backtracking blow-up on an 8 KiB path of encoded slashes."""
    line = "GET /highlight" + "%2Fa" * 2000 + " HTTP/1.1"
    assert redact_secrets(line).startswith("GET /highlight")


def test_the_log_filter_redacts_message_and_traceback(caplog):
    logger = logging.getLogger("test.redacting_filter")
    logger.addFilter(SECRETS_LOG_FILTER)
    try:
        caplog.set_level(logging.ERROR, logger="test.redacting_filter")
        try:
            raise KeyError("/join/TOKexc")
        except KeyError:
            logger.exception("Error handling %s %s", "GET", "/join/TOKmsg")
        text = caplog.text
    finally:
        logger.removeFilter(SECRETS_LOG_FILTER)
    assert "TOKmsg" not in text
    assert "TOKexc" not in text
    assert "/join/***" in text


def test_redact_path_and_query_together():
    line = "GET /join/tok123?token=abc HTTP/1.1"
    assert redact_secrets(line) == "GET /join/***?token=*** HTTP/1.1"


# ─── Integration: the logger actually wired into a running server ─────────


async def test_running_server_never_logs_secrets(caplog):
    """Real aiohttp server + ``access_log_class`` — mirrors ``run_app``.

    Asserts neither the query-string token nor the Referer token reaches
    the formatted message or any attribute aiohttp attaches via ``extra``.
    """
    app = web.Application()
    runner = web.AppRunner(app, access_log_class=RedactingAccessLogger)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    caplog.set_level(logging.INFO, logger="aiohttp.access")
    try:
        async with aiohttp.ClientSession() as session:
            for path in (
                "/api/ws?token=SECRET123",
                "/api/ws?space_id=sp-1&%74oken=SECRET456",
            ):
                async with session.get(
                    f"http://127.0.0.1:{port}{path}",
                    headers={"Referer": "http://x/?token=SECRETREF"},
                ) as resp:
                    assert resp.status == 404
    finally:
        await runner.cleanup()

    records = [r for r in caplog.records if r.name == "aiohttp.access"]
    assert len(records) == 2
    for record in records:
        blob = record.getMessage() + repr(vars(record))
        for secret in ("SECRET123", "SECRET456", "SECRETREF"):
            assert secret not in blob
        assert "/api/ws?" in record.getMessage()
        assert record.first_request_line.startswith("GET /api/ws?")
        assert record.request_header["Referer"] == "http://x/?token=***"


def test_redact_dashboard_setup_token_param():
    """The household dashboard's ``/enter?t=<setup token>`` link."""
    assert redact_query_string("GET /enter?t=s3cr3t HTTP/1.1") == (
        "GET /enter?t=*** HTTP/1.1"
    )
    assert redact_query_string("/x?at=1&tz=UTC") == "/x?at=1&tz=UTC"


# ─── Household path-carried bearer tokens ─────────────────────────────────


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # Public invite-link → pasteable code lookup (the token IS the link).
        (
            "GET /api/invite-links/tok123/code HTTP/1.1",
            "GET /api/invite-links/***/code HTTP/1.1",
        ),
        # Remote space invite accept / decline.
        (
            "POST /api/remote_invites/tok123/accept HTTP/1.1",
            "POST /api/remote_invites/***/accept HTTP/1.1",
        ),
        (
            "POST /api/remote_invites/tok123/decline HTTP/1.1",
            "POST /api/remote_invites/***/decline HTTP/1.1",
        ),
        # Admin revoking a space invite link.
        (
            "DELETE /api/spaces/sp-1/invite-tokens/tok123 HTTP/1.1",
            "DELETE /api/spaces/sp-1/invite-tokens/*** HTTP/1.1",
        ),
        # Owner revoking one highlight share token.
        (
            "DELETE /api/highlights/hl-1/publish/tok123 HTTP/1.1",
            "DELETE /api/highlights/hl-1/publish/*** HTTP/1.1",
        ),
        # A mistyped / unknown suffix still carries the credential.
        (
            "POST /api/remote_invites/tok123/bogus?x=1 HTTP/1.1",
            "POST /api/remote_invites/***/bogus?x=1 HTTP/1.1",
        ),
        ("/api/invite-links/tok123", "/api/invite-links/***"),
        # Referer (absolute URL) form.
        (
            "https://home.example/api/invite-links/tok123/code",
            "https://home.example/api/invite-links/***/code",
        ),
    ],
)
def test_redact_household_path_bearer_tokens(line, expected):
    assert redact_secrets(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        # Collection endpoints — no token segment.
        "GET /api/remote_invites HTTP/1.1",
        "GET /api/remote_invites/ HTTP/1.1",
        "POST /api/spaces/sp-1/invite-tokens HTTP/1.1",
        "POST /api/highlights/hl-1/publish HTTP/1.1",
        "GET /api/invite-links HTTP/1.1",
        # Lookalikes: plain-id siblings must stay readable.
        "POST /api/local_invites/inv-1/accept HTTP/1.1",
        "GET /api/highlights/hl-1/share HTTP/1.1",
        "GET /api/highlights/hl-1 HTTP/1.1",
        "GET /api/spaces/sp-1/invite-tokensx/abc HTTP/1.1",
        "GET /api/me/tokens/tok-id-1 HTTP/1.1",
        "GET /api/spaces/sp-1/members/u-1 HTTP/1.1",
        # Non-root position — not the household API shape.
        "GET /static/api/invite-links/abc/code HTTP/1.1",
        "GET /federation/inbox/inbox-1 HTTP/1.1",
    ],
)
def test_redact_household_paths_leaves_non_token_paths_alone(line):
    assert redact_secrets(line) == line


def test_redact_signed_media_sig_param():
    """A signed media / app-bundle URL's ``sig`` is a bearer for its TTL.

    ``exp`` stays readable (an operator debugging a 403 needs it); only
    the HMAC that grants access is replaced.
    """
    line = "GET /api/media/a.webp?exp=1760000000&sig=AbC-_123 HTTP/1.1"
    assert redact_query_string(line) == (
        "GET /api/media/a.webp?exp=1760000000&sig=*** HTTP/1.1"
    )
    assert redact_query_string("/api/apps/chess/bundle/index.html?sig=x&exp=1") == (
        "/api/apps/chess/bundle/index.html?sig=***&exp=1"
    )
    # Lookalikes stay put.
    line = "/x?signal=1&sig_suite=ed25519&design=2"
    assert redact_query_string(line) == line


async def test_running_server_never_logs_household_path_tokens(caplog):
    """Path-carried household tokens + ``sig`` never reach the access log."""
    app = web.Application()
    runner = web.AppRunner(app, access_log_class=RedactingAccessLogger)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    caplog.set_level(logging.INFO, logger="aiohttp.access")
    try:
        async with aiohttp.ClientSession() as session:
            for path in (
                "/api/invite-links/SECRETPATH1/code",
                "/api/media/a.webp?exp=1&sig=SECRETSIG",
            ):
                async with session.get(
                    f"http://127.0.0.1:{port}{path}",
                    headers={
                        "Referer": "http://h/api/remote_invites/SECRETREF2/accept",
                    },
                ) as resp:
                    assert resp.status == 404
    finally:
        await runner.cleanup()

    records = [r for r in caplog.records if r.name == "aiohttp.access"]
    assert len(records) == 2
    for record in records:
        blob = record.getMessage() + repr(vars(record))
        for secret in ("SECRETPATH1", "SECRETSIG", "SECRETREF2"):
            assert secret not in blob


# ─── wirehawk: the access-log formatter (the GFS) ─────────────────────────


def test_wirehawk_formatter_redacts_path_tokens():
    """The wirehawk line (``remote "METHOD path HTTP/x" status ms``) with
    every bearer token in the path replaced."""
    request = make_mocked_async_request(
        "GET", "/join/SECRETJOIN?token=SECRETQUERY", remote=("10.0.0.7", 5555)
    )
    line = redacting_access_log_formatter(request, wh_web.Response(status=200), 0.0015)
    assert line is not None
    assert "SECRETJOIN" not in line
    assert "SECRETQUERY" not in line
    assert line.startswith('10.0.0.7 "GET /join/*** HTTP/1.1" 200 ')


def test_wirehawk_formatter_logs_a_websocket_session():
    """``response`` is ``None`` for a WebSocket session — still one line."""
    request = make_mocked_async_request("GET", "/highlight/i/h/SECRETSHARE")
    line = redacting_access_log_formatter(request, None, 0.0)
    assert line is not None
    assert "SECRETSHARE" not in line
    assert '"GET /highlight/i/h/*** HTTP/1.1" 101 ' in line


async def test_wirehawk_server_never_logs_secrets(caplog):
    """A real wirehawk server with the formatter: no secret reaches the
    ``wirehawk.access`` record."""
    app = wh_web.Application(
        config=wh_web.ServerConfig(
            access_log=wh_web.AccessLogConfig(
                enabled=True, formatter=redacting_access_log_formatter
            )
        )
    )
    server = app.make_async_server(
        wh_web.ServerConfig(
            listen=[wh_web.ListenConfig(host="127.0.0.1", port=0)],
            access_log=app.config.access_log,
        )
    )
    await server.start()
    port = server.addresses[0].port
    caplog.set_level(logging.INFO, logger="wirehawk.access")
    try:
        async with AsyncClient(trust_env=False) as client:
            for path in (
                "/join/SECRETJOIN",
                "/api/ws?token=SECRET123",
                "/gfs/spaces/sp-1/invite/SECRETINVITE",
            ):
                resp = await client.get(
                    f"http://127.0.0.1:{port}{path}",
                    headers={"Referer": "http://x/join/SECRETREF"},
                )
                assert resp.status_code == 404
    finally:
        await server.stop()

    records = [r for r in caplog.records if r.name == "wirehawk.access"]
    assert len(records) == 3
    for record in records:
        blob = record.getMessage() + repr(vars(record))
        for secret in ("SECRETJOIN", "SECRET123", "SECRETINVITE", "SECRETREF"):
            assert secret not in blob
    assert any('"GET /join/*** HTTP/1.1" 404' in r.getMessage() for r in records)
