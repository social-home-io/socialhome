"""The GFS serving TLS (and HTTP/3) itself, from ``[tls]`` — on a real
server, with a self-signed certificate minted in ``tmp_path``."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import signal
import socket
import ssl
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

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
from tests.global_server.tls_material import (
    write_encrypted_key,
    write_other_key,
    write_self_signed,
)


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
    assert r.http_version == ("HTTP/3" if http3 else "HTTP/2")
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


@pytest.mark.parametrize("published", [None, 443])
async def test_alt_svc_names_the_published_port(tmp_path, published):
    """HTTP/3 is advertised on ``[tls] alt_svc_port``, without one on the
    port the server listens on."""
    cfg = _config(tmp_path, http3=True)
    assert cfg.tls is not None
    cfg = replace(cfg, tls=replace(cfg.tls, alt_svc_port=published))
    async with _serving(cfg) as (_app, base), _client(cfg) as c:
        r = await c.get(f"{base}/healthz")
    port = published or base.rsplit(":", 1)[1]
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
    ("base_url", "port", "http3", "alt_svc_port", "warned"),
    [
        ("https://gfs.example", 8765, True, None, True),  # base_url means 443
        ("https://gfs.example", 443, True, None, False),
        ("https://gfs.example:8443", 8443, True, None, False),
        ("https://gfs.example:8443", 8765, True, None, True),
        ("https://gfs.example", 8765, False, None, False),  # no HTTP/3, no Alt-Svc
        ("https://gfs.example", 8765, True, 443, False),
        ("https://gfs.example", 443, True, 8443, True),
    ],
)
def test_check_alt_svc_warns_when_the_public_port_differs(
    tmp_path, caplog, base_url, port, http3, alt_svc_port, warned
):
    cfg = replace(_config(tmp_path, http3=http3), base_url=base_url, port=port)
    assert cfg.tls is not None
    cfg = replace(cfg, tls=replace(cfg.tls, alt_svc_port=alt_svc_port))
    caplog.set_level(logging.WARNING)
    cfg.check_alt_svc()
    hits = [r for r in caplog.records if "Alt-Svc" in r.getMessage()]
    assert bool(hits) is warned
    if warned:
        assert hits[0].levelno == logging.WARNING


# ── Certificate renewal: SIGHUP to the real process ──────────────────────


class _Gfs:
    """The running ``socialhome-global-server`` process and its log."""

    def __init__(self, proc: asyncio.subprocess.Process, log: Path, port: int):
        self.proc = proc
        self.log = log
        self.port = port

    async def wait_for_log(self, text: str, count: int = 1) -> None:
        for _ in range(300):
            if self.log.read_text().count(text) >= count:
                return
            assert self.proc.returncode is None, self.log.read_text()
            await asyncio.sleep(0.05)
        raise AssertionError(f"{text!r} not logged:\n{self.log.read_text()}")


@asynccontextmanager
async def _gfs_process(tmp_path: Path, tls_lines: str = "") -> AsyncIterator[_Gfs]:
    """``main()`` in a process of its own, as the image starts it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    scheme = "https" if tls_lines else "http"
    toml = tmp_path / "global_server.toml"
    toml.write_text(
        f'[server]\nhost = "127.0.0.1"\nport = {port}\n'
        f'base_url = "{scheme}://127.0.0.1:{port}"\ndata_dir = "{tmp_path}"\n'
        + (f"[tls]\n{tls_lines}\n" if tls_lines else "")
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GFS_")}
    log = tmp_path / "gfs.log"
    with log.open("wb") as out:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from socialhome.global_server.server import main; main()",
            "--config",
            str(toml),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            env=env,
        )
    try:
        for _ in range(600):
            assert proc.returncode is None, log.read_text()
            try:
                _rd, wr = await asyncio.open_connection("127.0.0.1", port)
            except ConnectionRefusedError:
                await asyncio.sleep(0.05)
                continue
            wr.close()
            break
        yield _Gfs(proc, log, port)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 15)
            except TimeoutError:
                proc.kill()
                await proc.wait()


async def _open_tls(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the certificate is compared by its bytes
    return await asyncio.open_connection("127.0.0.1", port, ssl=ctx)


async def _healthz(rd: asyncio.StreamReader, wr: asyncio.StreamWriter) -> bytes:
    wr.write(b"GET /healthz HTTP/1.1\r\nHost: gfs.test\r\n\r\n")
    await wr.drain()
    head = await asyncio.wait_for(rd.readuntil(b"\r\n\r\n"), 5)
    length = next(
        int(line.split(b":")[1])
        for line in head.splitlines()
        if line.lower().startswith(b"content-length:")
    )
    await rd.readexactly(length)
    return head.split()[1]


async def _served_certificate(port: int) -> bytes:
    """The certificate a new connection gets, as DER."""
    _rd, wr = await _open_tls(port)
    try:
        return wr.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        wr.close()


async def test_sighup_renews_the_certificate_without_a_restart(tmp_path):
    """New connections get the new certificate, over HTTP/3 too, and an open
    one carries on. A renewal that is broken keeps the certificate in use."""
    cert, key = write_self_signed(tmp_path)
    first = ssl.PEM_cert_to_DER_cert(cert.read_text())
    lines = f'cert_file = "{cert}"\nkey_file = "{key}"\nhttp3 = true'
    async with _gfs_process(tmp_path, lines) as gfs:
        assert await _served_certificate(gfs.port) == first
        rd, wr = await _open_tls(gfs.port)
        assert await _healthz(rd, wr) == b"200"

        write_self_signed(tmp_path)  # the same paths, a new certificate and key
        second = ssl.PEM_cert_to_DER_cert(cert.read_text())
        assert second != first
        gfs.proc.send_signal(signal.SIGHUP)
        await gfs.wait_for_log("reloaded the TLS certificates")

        assert await _healthz(rd, wr) == b"200"
        assert await _served_certificate(gfs.port) == second
        trusted = TLSConfig(ca_file=str(cert), use_system_store=False)
        async with AsyncClient(
            config=ClientConfig(
                tls=trusted,
                trust_env=False,
                http3=True,
                http_version=HTTPVersion.HTTP_3,
            )
        ) as c:
            r = await c.get(f"https://127.0.0.1:{gfs.port}/healthz")
        assert (r.status_code, r.http_version) == (200, "HTTP/3")

        good = key.read_bytes()
        broken = [
            write_other_key(tmp_path).read_bytes(),
            write_encrypted_key(tmp_path).read_bytes(),
            b"",
        ]
        for n, bad in enumerate(broken, 1):
            key.write_bytes(bad)
            gfs.proc.send_signal(signal.SIGHUP)
            await gfs.wait_for_log("TLS reload failed, keeping the current", n)
            assert await _served_certificate(gfs.port) == second
        assert "PRIVATE KEY" not in gfs.log.read_text()

        key.write_bytes(good)
        gfs.proc.send_signal(signal.SIGHUP)
        await gfs.wait_for_log("reloaded the TLS certificates", 2)
        assert await _healthz(rd, wr) == b"200"
        wr.close()


async def test_sighup_without_tls_leaves_the_server_running(tmp_path):
    async with _gfs_process(tmp_path) as gfs:
        gfs.proc.send_signal(signal.SIGHUP)
        await gfs.wait_for_log("nothing to reload")
        rd, wr = await asyncio.open_connection("127.0.0.1", gfs.port)
        assert await _healthz(rd, wr) == b"200"
        wr.close()
        assert gfs.proc.returncode is None
