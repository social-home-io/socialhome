"""The GFS serving TLS (and HTTP/3) itself, from ``[tls]`` — on a real
server, with a self-signed certificate minted in ``tmp_path``."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from wirehawk.client import AsyncClient, ClientConfig, HTTPVersion
from wirehawk.tls import TLSConfig, TLSVersion

from socialhome.global_server import server
from socialhome.global_server.admin import SESSION_COOKIE, hash_password
from socialhome.global_server.app_keys import (
    gfs_admin_repo_key,
    gfs_fed_repo_key,
    gfs_highlight_pub_service_key,
    gfs_ws_registry_key,
)
from socialhome.global_server.config import GfsConfig, TlsConfig
from socialhome.global_server.domain import ClientInstance
from socialhome.global_server.server import create_gfs_app, gfs_server_config
from tests.global_server.tls_material import write_other_key, write_self_signed


def _config(tmp_path, *, http3: bool = False, **overrides) -> GfsConfig:
    cert, key = write_self_signed(tmp_path)
    return GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="https://gfs.test",
        data_dir=str(tmp_path),
        instance_id="gfs-test",
        tls=TlsConfig(cert_file=str(cert), key_file=str(key), http3=http3),
        **overrides,
    )


def _client(cfg: GfsConfig, **kw) -> AsyncClient:
    """A client that trusts only the test certificate."""
    assert cfg.tls is not None
    tls = TLSConfig(ca_file=cfg.tls.cert_file, use_system_store=False)
    return AsyncClient(config=ClientConfig(tls=tls, trust_env=False, **kw))


@asynccontextmanager
async def _serving(cfg: GfsConfig):
    """The GFS app on its own ``ServerConfig`` — the listener ``main()``
    binds, TLS included — on a free port."""
    app = create_gfs_app(cfg)
    srv = app.make_async_server(app.config)
    await srv.start()
    try:
        yield app, f"https://127.0.0.1:{srv.addresses[0].port}"
    finally:
        await srv.stop()


# ── The listener gfs_server_config builds ────────────────────────────────


def test_no_tls_is_a_plain_listener():
    (listen,) = gfs_server_config(GfsConfig()).listen
    assert (listen.tls, listen.http3) == (None, False)


def test_tls_reaches_the_listener(tmp_path):
    cfg = _config(tmp_path, http3=True)
    assert cfg.tls is not None
    cfg = replace(cfg, tls=replace(cfg.tls, min_version="1.3"))
    (listen,) = gfs_server_config(cfg).listen
    assert listen.tls is not None
    assert str(listen.tls.cert_file) == cfg.tls.cert_file
    assert str(listen.tls.key_file) == cfg.tls.key_file
    assert listen.tls.minimum_version is TLSVersion.TLSv1_3
    assert listen.http3 is True
    assert listen.scheme == "https"


def test_main_binds_the_tls_listener(tmp_path, monkeypatch):
    """``main()`` hands ``run_app`` the app's own config: with host / port
    it would rebuild the listener and serve plain HTTP."""
    cfg = _config(tmp_path)
    captured: dict = {}
    monkeypatch.setattr(server.GfsConfig, "load", lambda *_a, **_k: cfg)
    monkeypatch.setattr(
        server.web, "run_app", lambda app, **kw: captured.update(app=app, kw=kw)
    )
    monkeypatch.setattr(server.sys, "argv", ["socialhome-global-server"])
    server.main()
    assert captured["kw"] == {"config": captured["app"].config}
    (listen,) = captured["kw"]["config"].listen
    assert listen.tls is not None


def test_a_mismatched_key_never_starts_the_server(tmp_path, monkeypatch):
    cert, _key = write_self_signed(tmp_path)
    other = write_other_key(tmp_path)
    p = tmp_path / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://gfs.test"\n'
        f'data_dir = "{tmp_path}"\n'
        f'[tls]\ncert_file = "{cert}"\nkey_file = "{other}"\n'
    )
    started: list = []
    monkeypatch.setattr(server.web, "run_app", lambda *a, **k: started.append(a))
    monkeypatch.setattr(
        server.sys, "argv", ["socialhome-global-server", "--config", str(p)]
    )
    with pytest.raises(ValueError, match="does not match"):
        server.main()
    assert started == []


# ── On a real server ─────────────────────────────────────────────────────


async def test_an_https_request(tmp_path):
    cfg = _config(tmp_path)
    async with _serving(cfg) as (_app, base), _client(cfg) as c:
        r = await c.get(f"{base}/healthz")
    assert r.status_code == 200
    assert r.http_version in ("HTTP/1.1", "HTTP/2")


async def test_plain_http_is_not_served_on_the_tls_port(tmp_path):
    cfg = _config(tmp_path)
    async with _serving(cfg) as (_app, base):
        port = int(base.rsplit(":", 1)[1])
        rd, wr = await asyncio.open_connection("127.0.0.1", port)
        try:
            wr.write(b"GET /healthz HTTP/1.1\r\nHost: gfs.test\r\n\r\n")
            await wr.drain()
            try:
                got = await asyncio.wait_for(rd.read(64), 5)
            except ConnectionResetError:
                got = b""
        finally:
            wr.close()
    assert not got.startswith(b"HTTP/1.1 200")


@pytest.mark.parametrize("http3", [False, True], ids=["https", "http3"])
async def test_the_admin_session_cookie_is_secure_over_tls(tmp_path, http3):
    """``request.secure`` is true over TLS and over HTTP/3, so the admin
    session cookie carries ``Secure``."""
    cfg = _config(tmp_path, http3=http3)
    kw = {"http3": True, "http_version": HTTPVersion.HTTP_3} if http3 else {}
    async with _serving(cfg) as (app, base):
        await app[gfs_admin_repo_key].set_config(
            "admin_password_hash", hash_password("test-pw-123")
        )
        async with _client(cfg, **kw) as c:
            r = await c.post(f"{base}/admin/login", json={"password": "test-pw-123"})
    assert r.status_code == 200
    assert r.http_version == ("HTTP/3" if http3 else r.http_version)
    cookie = r.cookies[SESSION_COOKIE]
    assert cookie.secure is True
    assert cookie.http_only is True


async def test_a_websocket_over_wss(tmp_path):
    """``/gfs/ws`` upgrades over TLS: a first frame that is no hello is
    closed 4400 by the GFS, which proves the socket reached the handler."""
    cfg = _config(tmp_path)
    async with _serving(cfg) as (_app, base), _client(cfg) as c:
        ws = await c.websocket(base.replace("https://", "wss://") + "/gfs/ws")
        await ws.send_text(json.dumps({"type": "not-a-hello"}))
        msg = await ws.receive(timeout=5)
        await ws.close()
    assert msg.type.name in ("CLOSE", "CLOSED")
    assert ws.close_code == 4400


async def test_an_http3_request_and_its_peer_address(tmp_path, caplog):
    """HTTP/3 on the same port number over UDP; the access log (and so the
    rate limiters, which read the same ``remote_address``) sees the real
    peer."""
    cfg = _config(tmp_path, http3=True)
    caplog.set_level(logging.INFO, logger="wirehawk.access")
    async with (
        _serving(cfg) as (_app, base),
        _client(cfg, http3=True, http_version=HTTPVersion.HTTP_3) as c,
    ):
        r = await c.get(f"{base}/healthz")
        await asyncio.sleep(0.1)
    assert r.status_code == 200
    assert r.http_version == "HTTP/3"
    lines = [
        rec.getMessage() for rec in caplog.records if rec.name == "wirehawk.access"
    ]
    assert any(line.startswith('127.0.0.1 "GET /healthz HTTP/3') for line in lines), (
        lines
    )


async def test_alt_svc_names_the_listen_port(tmp_path):
    """wirehawk advertises HTTP/3 on the port it listens on — why a
    container that maps another public port gets the startup warning."""
    cfg = _config(tmp_path, http3=True)
    async with _serving(cfg) as (_app, base), _client(cfg) as c:
        r = await c.get(f"{base}/healthz")
    port = base.rsplit(":", 1)[1]
    assert r.headers["Alt-Svc"].startswith(f'h3=":{port}"')


def _relay_headers(seed: bytes, instance_id: str, relay_id: str) -> dict[str, str]:
    ts = int(time.time())
    body = {"instance_id": instance_id, "relay_id": relay_id, "ts": ts}
    canonical = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    sig = Ed25519PrivateKey.from_private_bytes(seed).sign(canonical)
    return {
        "X-SH-Instance": instance_id,
        "X-SH-Timestamp": str(ts),
        "X-SH-Signature": base64.urlsafe_b64encode(sig).rstrip(b"=").decode(),
    }


class _AuthorWs:
    """The author's socket, as the registry sees it: records the pushes."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False

    async def send_text(self, msg: str) -> None:
        self.sent.append(json.loads(msg))


@pytest.mark.parametrize("http3", [False, True], ids=["https", "http3"])
async def test_the_highlight_relay_streams_over_tls(tmp_path, http3):
    """The streamed relay: a viewer's GET is piped the author's signed
    upload, a few MiB, over TLS (and over HTTP/3)."""
    cfg = _config(tmp_path, http3=http3)
    sk = Ed25519PrivateKey.generate()
    seed = sk.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    pk_hex = (
        sk.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )
    framed = b"\x00\x00\x00\x04meta" + bytes(range(256)) * (3 * 4096)
    kw = {"http3": True, "http_version": HTTPVersion.HTTP_3} if http3 else {}
    async with _serving(cfg) as (app, base):
        await app[gfs_fed_repo_key].upsert_instance(
            ClientInstance(
                instance_id="inst-author",
                display_name="Author",
                public_key=pk_hex,
                status="active",
            )
        )
        author = _AuthorWs()
        app[gfs_ws_registry_key]._by_instance["inst-author"] = author
        tok, _url = await app[gfs_highlight_pub_service_key].record_publish(
            highlight_id="s-1",
            instance_id="inst-author",
            expires_at=10_000_000_000,
            publish_signature="",
        )
        async with _client(cfg, **kw) as viewer, _client(cfg, **kw) as uploader:
            get = asyncio.create_task(
                viewer.get(
                    f"{base}/gfs/highlight_rtc/relay/inst-author/s-1?token={tok.token}"
                )
            )
            for _ in range(200):
                offers = [f for f in author.sent if f.get("kind") == "relay_offer"]
                if offers:
                    break
                await asyncio.sleep(0.01)
            relay_id = offers[0]["relay_id"]
            up = await uploader.post(
                f"{base}/gfs/highlight_rtc/relay-stream/{relay_id}",
                content=framed,
                headers=_relay_headers(seed, "inst-author", relay_id),
            )
            resp = await asyncio.wait_for(get, 30)
    assert up.status_code == 200
    assert resp.status_code == 200
    assert resp.content == framed


# ── Alt-Svc port warning ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("base_url", "port", "http3", "warned"),
    [
        ("https://gfs.example", 8765, True, True),  # base_url means 443
        ("https://gfs.example", 443, True, False),
        ("https://gfs.example:8443", 8443, True, False),
        ("https://gfs.example:8443", 8765, True, True),
        ("https://gfs.example", 8765, False, False),  # no HTTP/3, no Alt-Svc
    ],
)
def test_check_alt_svc_warns_when_the_public_port_differs(
    tmp_path, caplog, base_url, port, http3, warned
):
    cfg = replace(_config(tmp_path, http3=http3), base_url=base_url, port=port)
    caplog.set_level(logging.WARNING)
    cfg.check_alt_svc()
    hits = [r for r in caplog.records if "Alt-Svc" in r.getMessage()]
    assert bool(hits) is warned
    if warned:
        assert hits[0].levelno == logging.WARNING
