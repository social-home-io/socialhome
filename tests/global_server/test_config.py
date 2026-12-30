"""Tests for :class:`GfsConfig` + TOML loader + env fallback."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from socialhome.config import PROJECT_PINNED_VIEWER_URL
from socialhome.db.database import DEFAULT_WRITE_BATCH_WINDOW_MS
from socialhome.global_server.config import (
    DEFAULT_TRUSTED_PROXIES,
    DEFAULT_TURN_TTL_SECONDS,
    EXAMPLE_TOML,
    GfsConfig,
    HttpServerConfig,
    SpaceMediaOnDemandConfig,
    TlsConfig,
    set_password_in_toml,
    write_example_config,
)
from tests.global_server.tls_material import (
    write_encrypted_key,
    write_other_key,
    write_self_signed,
)


def test_from_toml_parses_all_sections(tmp_dir):
    """Every section in a fully-populated TOML round-trips correctly."""
    toml = """
[server]
host     = "1.2.3.4"
port     = 9000
base_url = "https://test.example.com"
data_dir = "/tmp/sh-gfs"
instance_id = "gfs-test"

[branding]
server_name       = "Test GFS"
landing_markdown  = "# hi"
header_image_file = "hero.webp"

[policy]
auto_accept_clients = false
auto_accept_spaces  = true
fraud_threshold     = 10

[admin]
password_hash = "$2b$12$fake"

[webrtc]
stun_urls   = ["stun:custom:19302"]
turn_url    = "turn:turn.example.com"
turn_secret = "s3cret"

[cluster]
enabled = true
node_id = "node-a"
peers   = ["https://peer1", "https://peer2"]
"""
    p = tmp_dir / "global_server.toml"
    p.write_text(toml)
    cfg = GfsConfig.from_toml(p)
    assert cfg.host == "1.2.3.4"
    assert cfg.port == 9000
    assert cfg.base_url == "https://test.example.com"
    assert cfg.server_name == "Test GFS"
    assert cfg.auto_accept_clients is False
    assert cfg.auto_accept_spaces is True
    assert cfg.fraud_threshold == 10
    assert cfg.admin_password_hash == "$2b$12$fake"
    assert cfg.stun_urls == ("stun:custom:19302",)
    assert cfg.turn_url == "turn:turn.example.com"
    assert cfg.cluster_enabled is True
    assert cfg.cluster_peers == ("https://peer1", "https://peer2")
    assert cfg.db_path.endswith("/gfs.db")


def test_from_toml_missing_base_url_raises(tmp_dir):
    """A TOML without base_url is rejected — public URLs would break."""
    toml = """
[server]
host = "0.0.0.0"
port = 8765
"""
    p = tmp_dir / "global_server.toml"
    p.write_text(toml)
    with pytest.raises(ValueError, match="base_url"):
        GfsConfig.from_toml(p)


def test_from_env_fallback_maps_legacy_vars(monkeypatch):
    monkeypatch.setenv("GFS_HOST", "127.0.0.1")
    monkeypatch.setenv("GFS_PORT", "4321")
    monkeypatch.setenv("GFS_INSTANCE_ID", "gfs-legacy")
    cfg = GfsConfig.from_env_fallback()
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 4321
    assert cfg.instance_id == "gfs-legacy"
    assert cfg.base_url == "http://127.0.0.1:4321"


def test_load_discovers_config(tmp_dir, monkeypatch):
    """``GfsConfig.load`` walks the documented search order."""
    toml = """
[server]
host = "0.0.0.0"
port = 9999
base_url = "https://discovered.example"
data_dir = "/tmp/disc"
"""
    p = tmp_dir / "global_server.toml"
    p.write_text(toml)
    monkeypatch.setenv("SOCIAL_HOME_GFS_CONFIG", str(p))
    cfg = GfsConfig.load()
    assert cfg.port == 9999
    assert cfg.base_url == "https://discovered.example"


def test_load_falls_back_to_env_without_toml(monkeypatch, tmp_dir):
    monkeypatch.delenv("SOCIAL_HOME_GFS_CONFIG", raising=False)
    monkeypatch.delenv("SOCIAL_HOME_GFS_DATA", raising=False)
    monkeypatch.setenv("GFS_HOST", "0.0.0.0")
    monkeypatch.setenv("GFS_PORT", "8765")
    # Chdir somewhere without a global_server.toml.
    monkeypatch.chdir(tmp_dir)
    cfg = GfsConfig.load()
    assert cfg.base_url == "http://0.0.0.0:8765"


def test_toml_host_port_apply_without_env(tmp_dir, monkeypatch):
    """Issue #563 (core): with no ``GFS_*`` env set, a ``--config``
    TOML's ``[server] host``/``port`` are honoured. The shipped image
    must not bake env that silently shadows them."""
    toml = """
[server]
host = "127.0.0.1"
port = 7654
base_url = "https://cfg.example"
"""
    p = tmp_dir / "global_server.toml"
    p.write_text(toml)
    for var in (
        "GFS_HOST",
        "GFS_PORT",
        "GFS_BASE_URL",
        "GFS_DATA_DIR",
        "GFS_DB_PATH",
        "GFS_INSTANCE_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = GfsConfig.load(p)
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 7654


def test_env_overrides_toml(tmp_dir, monkeypatch):
    """Issue #563 (model): an explicit ``GFS_*`` env var overrides the
    TOML's ``[server]`` value (env > file > defaults), consistent with
    :class:`socialhome.config.Config`. Unset vars leave the file value
    intact, so a single override doesn't disturb the rest of the file."""
    toml = """
[server]
host = "10.0.0.1"
port = 9000
base_url = "https://file.example"
data_dir = "/file/dir"
instance_id = "from-file"
"""
    p = tmp_dir / "global_server.toml"
    p.write_text(toml)
    monkeypatch.delenv("SOCIAL_HOME_GFS_CONFIG", raising=False)
    monkeypatch.delenv("SOCIAL_HOME_GFS_DATA", raising=False)
    monkeypatch.setenv("GFS_PORT", "5555")
    monkeypatch.setenv("GFS_BASE_URL", "https://env.example")
    monkeypatch.setenv("GFS_DATA_DIR", "/env/dir")
    monkeypatch.setenv("GFS_INSTANCE_ID", "from-env")
    monkeypatch.delenv("GFS_HOST", raising=False)
    monkeypatch.delenv("GFS_DB_PATH", raising=False)
    cfg = GfsConfig.load(p)
    assert cfg.port == 5555  # env wins
    assert cfg.base_url == "https://env.example"  # env wins
    assert cfg.data_dir == "/env/dir"  # env wins
    assert cfg.instance_id == "from-env"  # env wins
    assert cfg.host == "10.0.0.1"  # file (no env override)


def test_env_db_path_pins_data_dir_to_parent(tmp_dir, monkeypatch):
    """``GFS_DB_PATH`` continues to pin ``data_dir`` to the DB file's
    parent directory, layered over a TOML the same as the dev fallback."""
    toml = """
[server]
base_url = "https://cfg.example"
data_dir = "/file/dir"
"""
    p = tmp_dir / "global_server.toml"
    p.write_text(toml)
    monkeypatch.delenv("SOCIAL_HOME_GFS_CONFIG", raising=False)
    monkeypatch.delenv("SOCIAL_HOME_GFS_DATA", raising=False)
    monkeypatch.setenv("GFS_DB_PATH", "/custom/db/gfs.db")
    monkeypatch.delenv("GFS_DATA_DIR", raising=False)
    cfg = GfsConfig.load(p)
    assert cfg.data_dir == "/custom/db"


def test_gfs_dockerfile_does_not_bake_host_port():
    """Issue #563 guard: the published image must NOT bake
    ``ENV GFS_HOST`` / ``ENV GFS_PORT`` — that would pin them above the
    ``--config`` file (env > file) and silently shadow its ``[server]``
    host/port. They are opt-in run-time overrides only."""
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile = (repo_root / "Dockerfile.gfs").read_text(encoding="utf-8")
    assert "ENV GFS_HOST" not in dockerfile
    assert "ENV GFS_PORT" not in dockerfile


def test_write_example_config_refuses_overwrite(tmp_dir):
    target = tmp_dir / "global_server.toml"
    write_example_config(target)
    assert target.is_file()
    import pytest

    with pytest.raises(FileExistsError):
        write_example_config(target)


def test_set_password_in_toml_updates_admin_section(tmp_dir):
    target = tmp_dir / "global_server.toml"
    write_example_config(target)
    set_password_in_toml(target, "$2b$12$somehash")
    cfg = GfsConfig.from_toml(target)
    assert cfg.admin_password_hash == "$2b$12$somehash"


# ─── Trusted proxies ─────────────────────────────────────────────────


def test_trusted_proxies_default_is_loopback_and_private():
    """The default keeps existing docker / reverse-proxy deployments (proxy on
    the same host or private network) doing per-client rate limiting with no
    configuration, while an internet-facing peer can never spoof."""
    cfg = GfsConfig()
    assert "127.0.0.0/8" in cfg.trusted_proxies
    assert "::1/128" in cfg.trusted_proxies
    assert "10.0.0.0/8" in cfg.trusted_proxies
    assert "172.16.0.0/12" in cfg.trusted_proxies
    assert "192.168.0.0/16" in cfg.trusted_proxies
    assert "fc00::/7" in cfg.trusted_proxies


def test_from_toml_parses_trusted_proxies(tmp_dir):
    p = Path(tmp_dir) / "gfs.toml"
    p.write_text(
        '[server]\nbase_url = "https://x.example"\n'
        'trusted_proxies = ["203.0.113.7", "198.51.100.0/24"]\n',
        encoding="utf-8",
    )
    cfg = GfsConfig.from_toml(p)
    assert cfg.trusted_proxies == ("203.0.113.7", "198.51.100.0/24")


def test_an_unparseable_trusted_proxy_is_named_and_ignored(caplog):
    """An operator's typo is a WARNING, not a failed start."""
    cfg = GfsConfig(
        base_url="https://x.example",
        instance_id="x",
        trusted_proxies=("10.0.0.5/8", "bogus-entry"),
    )
    with caplog.at_level("WARNING"):
        cfg.check_trusted_proxies()
    (record,) = caplog.records
    assert "bogus-entry" in record.getMessage()
    assert [str(net) for _entry, net in cfg.trusted_proxy_networks()] == ["10.0.0.0/8"]


def test_from_toml_empty_trusted_proxies_disables_forwarded_for(tmp_dir):
    """An explicit empty list must stay empty — not fall back to the default."""
    p = Path(tmp_dir) / "gfs-none.toml"
    p.write_text(
        '[server]\nbase_url = "https://x.example"\ntrusted_proxies = []\n',
        encoding="utf-8",
    )
    assert GfsConfig.from_toml(p).trusted_proxies == ()


def test_env_overrides_trusted_proxies(monkeypatch):
    monkeypatch.setenv("GFS_TRUSTED_PROXIES", "203.0.113.7, 198.51.100.0/24")
    cfg = GfsConfig.from_env_fallback()
    assert cfg.trusted_proxies == ("203.0.113.7", "198.51.100.0/24")


def test_env_can_clear_trusted_proxies(monkeypatch):
    """``GFS_TRUSTED_PROXIES=""`` is the internet-facing posture."""
    monkeypatch.setenv("GFS_TRUSTED_PROXIES", "")
    assert GfsConfig.from_env_fallback().trusted_proxies == ()


def test_example_toml_documents_trusted_proxies():
    from socialhome.global_server.config import EXAMPLE_TOML

    assert "trusted_proxies" in EXAMPLE_TOML


def test_signing_seed_hex_loads_from_toml(tmp_dir):
    """Operators who manage secrets externally pin the GFS identity seed in
    ``[server] signing_seed_hex`` instead of letting the data dir own it."""
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f'[server]\nbase_url = "https://g.example"\nsigning_seed_hex = "{"ab" * 32}"\n'
    )
    assert GfsConfig.from_toml(p).signing_seed_hex == "ab" * 32


def test_signing_seed_hex_defaults_to_empty(tmp_dir):
    """No key in the file → empty, i.e. "use the persisted seed file"."""
    p = tmp_dir / "global_server.toml"
    p.write_text('[server]\nbase_url = "https://g.example"\n')
    assert GfsConfig.from_toml(p).signing_seed_hex == ""


def test_gfs_signing_seed_env_overrides_the_file(tmp_dir, monkeypatch):
    """``GFS_SIGNING_SEED`` wins over the file, like every other [server] key."""
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f'[server]\nbase_url = "https://g.example"\nsigning_seed_hex = "{"ab" * 32}"\n'
    )
    monkeypatch.setenv("GFS_SIGNING_SEED", "cd" * 32)
    assert GfsConfig.load(p).signing_seed_hex == "cd" * 32


def test_write_batch_window_defaults_to_the_interactive_window():
    """The GFS no longer runs the old 500 ms coalescing window.

    The writer waits the whole window for companion statements before it
    commits, so every sequential write a request makes (publish, register,
    relay bookkeeping, invite mint) cost up to one window — half a second
    each, with no knob to turn it down.
    """
    assert GfsConfig().write_batch_window_ms == DEFAULT_WRITE_BATCH_WINDOW_MS
    assert DEFAULT_WRITE_BATCH_WINDOW_MS <= 20


def test_write_batch_window_loads_from_toml(tmp_dir):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\nwrite_batch_window_ms = 37\n'
    )
    assert GfsConfig.from_toml(p).write_batch_window_ms == 37


def test_write_batch_window_missing_from_toml_uses_default(tmp_dir):
    p = tmp_dir / "global_server.toml"
    p.write_text('[server]\nbase_url = "https://g.example"\n')
    assert GfsConfig.from_toml(p).write_batch_window_ms == DEFAULT_WRITE_BATCH_WINDOW_MS


def test_write_batch_window_zero_in_toml_is_kept(tmp_dir):
    """``0`` is a real value (commit each statement alone), not "unset"."""
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\nwrite_batch_window_ms = 0\n'
    )
    assert GfsConfig.from_toml(p).write_batch_window_ms == 0


def test_write_batch_window_env_overrides_the_file(tmp_dir, monkeypatch):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\nwrite_batch_window_ms = 37\n'
    )
    monkeypatch.setenv("GFS_WRITE_BATCH_WINDOW_MS", "3")
    assert GfsConfig.load(p).write_batch_window_ms == 3


def test_negative_write_batch_window_is_rejected(tmp_dir):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\nwrite_batch_window_ms = -1\n'
    )
    with pytest.raises(ValueError, match="write_batch_window_ms"):
        GfsConfig.from_toml(p)


def test_example_toml_documents_write_batch_window():
    from socialhome.global_server.config import EXAMPLE_TOML

    assert f"write_batch_window_ms = {DEFAULT_WRITE_BATCH_WINDOW_MS}\n" in EXAMPLE_TOML


def test_cluster_peers_are_normalised_at_load(tmp_dir, caplog):
    """``[cluster] peers`` go through the same normaliser as an admin
    add-peer, so a configured URL matches the stored row's URL (and the
    HELLO names its recipient); an unusable entry is dropped with a
    WARNING, never sent to."""
    p = tmp_dir / "global_server.toml"
    p.write_text(
        """
[server]
base_url = "https://gfs.example.com"

[cluster]
enabled = true
peers = [
  "HTTP://Peer-B.Example:8080/",
  "https://peer-c.example",
  "http://169.254.169.254",
  "http://h:80\\r\\nX-Inj: 1",
  42,
]
"""
    )
    with caplog.at_level("WARNING"):
        cfg = GfsConfig.from_toml(p)
    assert cfg.cluster_peers == ("http://peer-b.example:8080", "https://peer-c.example")
    warned = " ".join(r.getMessage() for r in caplog.records)
    assert "169.254.169.254" in warned
    # The unsafe value is logged escaped: no raw line break reaches the log.
    assert "\r" not in warned and "\n" not in warned


def _cluster_toml(tmp_dir, cluster_body: str):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f"""
[server]
base_url = "https://gfs.example.com"

[cluster]
enabled = true
{cluster_body}
"""
    )
    return p


def test_cluster_advertise_url_is_loaded_and_normalised(tmp_dir):
    p = _cluster_toml(tmp_dir, 'advertise_url = "HTTP://10.0.0.5:28467/"')
    cfg = GfsConfig.from_toml(p)
    assert cfg.cluster_advertise_url == "http://10.0.0.5:28467"
    assert cfg.cluster_self_url == "http://10.0.0.5:28467"


def test_cluster_self_url_defaults_to_base_url(tmp_dir):
    cfg = GfsConfig.from_toml(_cluster_toml(tmp_dir, ""))
    assert cfg.cluster_advertise_url == ""
    assert cfg.cluster_self_url == "https://gfs.example.com"


@pytest.mark.parametrize("bad", ["https://u:p@x.test", "not a url"])
def test_cluster_advertise_url_unusable_is_a_config_error(tmp_dir, bad):
    p = _cluster_toml(tmp_dir, f'advertise_url = "{bad}"')
    with pytest.raises(ValueError, match="advertise_url"):
        GfsConfig.from_toml(p)


def test_env_cluster_advertise_url_overrides_the_file(tmp_dir, monkeypatch):
    p = _cluster_toml(tmp_dir, 'advertise_url = "http://10.0.0.5:1"')
    monkeypatch.setenv("GFS_CLUSTER_ADVERTISE_URL", "http://10.0.0.9:2/")
    cfg = GfsConfig.from_toml(p)._with_env_overrides()
    assert cfg.cluster_self_url == "http://10.0.0.9:2"


def test_env_cluster_advertise_url_unusable_is_a_config_error(monkeypatch):
    monkeypatch.setenv("GFS_CLUSTER_ADVERTISE_URL", "ftp://x.test")
    with pytest.raises(ValueError, match="advertise_url"):
        GfsConfig(base_url="https://gfs.example.com")._with_env_overrides()


@pytest.mark.parametrize("blank", ["", "   "])
def test_env_cluster_advertise_url_empty_is_unset(tmp_dir, monkeypatch, blank):
    """A templated-but-empty env var (e.g. a Nomad template that rendered
    nothing) must not clear the file's value: falling back to ``base_url``
    would advertise the load balancer — the failure advertise_url fixes."""
    p = _cluster_toml(tmp_dir, 'advertise_url = "http://10.0.0.5:1"')
    monkeypatch.setenv("GFS_CLUSTER_ADVERTISE_URL", blank)
    cfg = GfsConfig.from_toml(p)._with_env_overrides()
    assert cfg.cluster_self_url == "http://10.0.0.5:1"


def test_cluster_route_tag_is_loaded(tmp_dir):
    p = _cluster_toml(tmp_dir, 'route_tag = "0b1c2d3e-aaaa-bbbb-cccc-0123456789ab"')
    cfg = GfsConfig.from_toml(p)
    assert cfg.cluster_route_tag == "0b1c2d3e-aaaa-bbbb-cccc-0123456789ab"


def test_cluster_route_tag_defaults_to_none(tmp_dir):
    assert GfsConfig.from_toml(_cluster_toml(tmp_dir, "")).cluster_route_tag == ""


@pytest.mark.parametrize("bad", ["a.b", "a b", "x" * 65, "ä"])
def test_cluster_route_tag_unusable_is_a_config_error(tmp_dir, bad):
    """A tag the balancer cannot route by must not be dropped silently —
    every session of the node would be unroutable."""
    p = _cluster_toml(tmp_dir, f'route_tag = "{bad}"')
    with pytest.raises(ValueError, match="route_tag"):
        GfsConfig.from_toml(p)


def test_env_cluster_route_tag_overrides_the_file(tmp_dir, monkeypatch):
    p = _cluster_toml(tmp_dir, 'route_tag = "from-file"')
    monkeypatch.setenv("GFS_CLUSTER_ROUTE_TAG", " from-env ")
    cfg = GfsConfig.from_toml(p)._with_env_overrides()
    assert cfg.cluster_route_tag == "from-env"


@pytest.mark.parametrize("blank", ["", "   "])
def test_env_cluster_route_tag_empty_is_unset(tmp_dir, monkeypatch, blank):
    p = _cluster_toml(tmp_dir, 'route_tag = "from-file"')
    monkeypatch.setenv("GFS_CLUSTER_ROUTE_TAG", blank)
    cfg = GfsConfig.from_toml(p)._with_env_overrides()
    assert cfg.cluster_route_tag == "from-file"


def test_env_cluster_route_tag_unusable_is_a_config_error(monkeypatch):
    monkeypatch.setenv("GFS_CLUSTER_ROUTE_TAG", "a/b")
    with pytest.raises(ValueError, match="route_tag"):
        GfsConfig(base_url="https://gfs.example.com")._with_env_overrides()


def test_a_cluster_without_a_route_tag_is_warned_about(caplog):
    with caplog.at_level("WARNING"):
        GfsConfig(
            base_url="https://g.test", cluster_enabled=True
        ).check_cluster_routing()
    assert any("route_tag is empty" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "cfg",
    [
        GfsConfig(base_url="https://g.test"),
        GfsConfig(
            base_url="https://g.test", cluster_enabled=True, cluster_route_tag="t"
        ),
    ],
)
def test_a_single_node_or_a_tagged_one_is_not_warned_about(caplog, cfg):
    with caplog.at_level("WARNING"):
        cfg.check_cluster_routing()
    assert caplog.records == []


# ── Public identity: instance_id aliases + cluster node_id ──────────────


def _server_toml(tmp_dir, server_body: str, cluster_body: str = ""):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f"""
[server]
base_url = "https://gfs.example.com"
{server_body}

[cluster]
{cluster_body}
"""
    )
    return p


def test_instance_id_aliases_default_to_none():
    assert GfsConfig().instance_id_aliases == ()


def test_instance_id_aliases_load_from_toml(tmp_dir):
    p = _server_toml(
        tmp_dir,
        'instance_id = "gfs-shared"\n'
        'instance_id_aliases = ["gfs-0", " gfs-1 ", "", "gfs-shared", "gfs-0"]',
    )
    cfg = GfsConfig.from_toml(p)
    assert cfg.instance_id == "gfs-shared"
    # Trimmed, de-duplicated, empty entries and the id itself dropped.
    assert cfg.instance_id_aliases == ("gfs-0", "gfs-1")


def test_instance_id_aliases_env_overrides_the_file(tmp_dir, monkeypatch):
    p = _server_toml(tmp_dir, 'instance_id_aliases = ["gfs-0"]')
    monkeypatch.setenv("GFS_INSTANCE_ID_ALIASES", "gfs-2, gfs-3,")
    cfg = GfsConfig.load(p)
    assert cfg.instance_id_aliases == ("gfs-2", "gfs-3")


def test_instance_id_aliases_env_empty_clears(tmp_dir, monkeypatch):
    p = _server_toml(tmp_dir, 'instance_id_aliases = ["gfs-0"]')
    monkeypatch.setenv("GFS_INSTANCE_ID_ALIASES", "")
    assert GfsConfig.load(p).instance_id_aliases == ()


def test_an_alias_equal_to_an_env_instance_id_is_dropped(tmp_dir, monkeypatch):
    p = _server_toml(tmp_dir, 'instance_id_aliases = ["gfs-0", "gfs-new"]')
    monkeypatch.setenv("GFS_INSTANCE_ID", "gfs-new")
    assert GfsConfig.load(p).instance_id_aliases == ("gfs-0",)


def test_an_empty_node_id_with_aliases_is_logged_not_refused(caplog):
    """No breaking change: node_id still falls back to instance_id. On a
    cluster moving to one shared id (aliases set) that fallback gives every
    node the same node_id — an ERROR, never a refusal."""
    with caplog.at_level("ERROR"):
        GfsConfig(
            cluster_enabled=True,
            cluster_node_id=" ",
            instance_id="gfs-shared",
            instance_id_aliases=("gfs-0",),
        ).check_cluster_identity()
    assert any("node_id" in r.getMessage() for r in caplog.records)
    caplog.clear()
    with caplog.at_level("ERROR"):
        # Set, no aliases, or cluster mode off: silent.
        GfsConfig(
            cluster_enabled=True, cluster_node_id="gfs-0", instance_id_aliases=("x",)
        ).check_cluster_identity()
        GfsConfig(cluster_enabled=True, cluster_node_id="").check_cluster_identity()
        GfsConfig(
            cluster_enabled=False, instance_id_aliases=("x",)
        ).check_cluster_identity()
    assert caplog.records == []


def test_example_toml_documents_the_shared_public_identity():
    assert "instance_id_aliases" in EXAMPLE_TOML
    assert "MUST be identical on every node" in EXAMPLE_TOML
    assert "GFS_INSTANCE_ID_ALIASES" in EXAMPLE_TOML


# ─── [webrtc] short-lived TURN credentials ───────────────────────────────


def _webrtc_toml(tmp_dir, webrtc: str) -> Path:
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "https://g.example"\n[webrtc]\n{webrtc}')
    return p


def test_turn_ttl_defaults_to_ten_minutes(tmp_dir):
    assert GfsConfig().turn_ttl_seconds == DEFAULT_TURN_TTL_SECONDS == 600
    p = _webrtc_toml(tmp_dir, 'turn_url = "turn:t.example:3478"\n')
    assert GfsConfig.from_toml(p).turn_ttl_seconds == 600


def test_turn_settings_load_from_toml(tmp_dir):
    p = _webrtc_toml(
        tmp_dir,
        'turn_url = "turn:t.example:3478"\nturn_secret = "s3"\n'
        "turn_ttl_seconds = 900\n",
    )
    cfg = GfsConfig.from_toml(p)
    assert (cfg.turn_url, cfg.turn_secret, cfg.turn_ttl_seconds) == (
        "turn:t.example:3478",
        "s3",
        900,
    )


@pytest.mark.parametrize("ttl", [0, 59, 86_401])
def test_out_of_range_turn_ttl_is_rejected(tmp_dir, ttl):
    p = _webrtc_toml(tmp_dir, f"turn_ttl_seconds = {ttl}\n")
    with pytest.raises(ValueError, match="turn_ttl_seconds"):
        GfsConfig.from_toml(p)


def test_turn_env_overrides_the_file(tmp_dir, monkeypatch):
    """A vault injects the secret: ``GFS_TURN_*`` win over the file."""
    p = _webrtc_toml(
        tmp_dir, 'turn_url = "turn:file:3478"\nturn_secret = "file-secret"\n'
    )
    monkeypatch.setenv("GFS_TURN_URL", "turns:env:5349")
    monkeypatch.setenv("GFS_TURN_SECRET", "env-secret")
    monkeypatch.setenv("GFS_TURN_TTL_SECONDS", "120")
    cfg = GfsConfig.load(p)
    assert (cfg.turn_url, cfg.turn_secret, cfg.turn_ttl_seconds) == (
        "turns:env:5349",
        "env-secret",
        120,
    )


def test_check_turn_warns_only_for_a_url_without_a_secret(caplog):
    with caplog.at_level("WARNING"):
        GfsConfig().check_turn()
        GfsConfig(turn_url="turn:t:3478", turn_secret="s").check_turn()
    assert caplog.text == ""
    with caplog.at_level("WARNING"):
        GfsConfig(turn_url="turn:t:3478").check_turn()
    assert "turn_secret is empty" in caplog.text


def test_example_toml_documents_turn_ttl():
    assert "turn_ttl_seconds = 600\n" in EXAMPLE_TOML
    assert "GFS_TURN_SECRET" in EXAMPLE_TOML


def test_public_viewer_defaults_to_the_project_viewer(tmp_dir):
    p = Path(tmp_dir) / "g.toml"
    p.write_text('[server]\nbase_url = "https://gfs.example.org"\n')
    assert GfsConfig.from_toml(p).public_viewer_base_url == PROJECT_PINNED_VIEWER_URL
    assert GfsConfig().public_viewer_base_url == PROJECT_PINNED_VIEWER_URL


def test_public_viewer_can_be_turned_off_in_toml(tmp_dir):
    p = Path(tmp_dir) / "g.toml"
    p.write_text(
        '[server]\nbase_url = "https://gfs.example.org"\npublic_viewer_base_url = ""\n'
    )
    assert GfsConfig.from_toml(p).public_viewer_base_url == ""


def test_public_viewer_env_overrides_the_file(tmp_dir, monkeypatch):
    p = Path(tmp_dir) / "g.toml"
    p.write_text(
        '[server]\nbase_url = "https://gfs.example.org"\n'
        'public_viewer_base_url = "https://viewer.example.org"\n'
    )
    monkeypatch.setenv("GFS_PUBLIC_VIEWER_BASE_URL", " ")
    assert GfsConfig.load(p).public_viewer_base_url == ""
    monkeypatch.setenv("GFS_PUBLIC_VIEWER_BASE_URL", "https://v2.example.org")
    assert GfsConfig.load(p).public_viewer_base_url == "https://v2.example.org"


def test_the_example_config_names_the_project_viewer():
    assert f'public_viewer_base_url = "{PROJECT_PINNED_VIEWER_URL}"' in EXAMPLE_TOML


def test_landing_space_list_is_on_by_default(tmp_dir):
    p = Path(tmp_dir) / "g.toml"
    p.write_text('[server]\nbase_url = "https://gfs.example.org"\n')
    assert GfsConfig.from_toml(p).landing_space_list is True
    assert GfsConfig().landing_space_list is True


def test_landing_space_list_can_be_turned_off_in_toml(tmp_dir):
    p = Path(tmp_dir) / "g.toml"
    p.write_text(
        '[server]\nbase_url = "https://gfs.example.org"\nlanding_space_list = false\n'
    )
    assert GfsConfig.from_toml(p).landing_space_list is False


def test_landing_space_list_env_overrides_the_file(tmp_dir, monkeypatch):
    p = Path(tmp_dir) / "g.toml"
    p.write_text(
        '[server]\nbase_url = "https://gfs.example.org"\nlanding_space_list = false\n'
    )
    monkeypatch.setenv("GFS_LANDING_SPACE_LIST", "true")
    assert GfsConfig.load(p).landing_space_list is True
    monkeypatch.setenv("GFS_LANDING_SPACE_LIST", "0")
    assert GfsConfig.load(p).landing_space_list is False


def test_the_example_config_documents_the_landing_space_list():
    assert "landing_space_list = true\n" in EXAMPLE_TOML
    assert "GFS_LANDING_SPACE_LIST" in EXAMPLE_TOML


# ─── [space_media] the encrypted space media cache ──────────────────────


def _space_media_toml(tmp_dir, body: str) -> Path:
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "https://g.example"\n[space_media]\n{body}')
    return p


def test_space_media_defaults():
    cfg = GfsConfig()
    assert cfg.space_media_max_bytes == 5 * 1024**3
    assert cfg.space_media_ttl_seconds == 3 * 86_400
    assert cfg.space_media_space_max_bytes == 256 * 1024**2
    assert cfg.space_media_space_uploads_per_hour == 300


def test_space_media_loads_from_toml(tmp_dir):
    p = _space_media_toml(
        tmp_dir,
        "max_bytes = 1073741824\nttl_seconds = 86400\n"
        "space_max_bytes = 10485760\nspace_uploads_per_hour = 50\n",
    )
    cfg = GfsConfig.from_toml(p)
    assert (
        cfg.space_media_max_bytes,
        cfg.space_media_ttl_seconds,
        cfg.space_media_space_max_bytes,
        cfg.space_media_space_uploads_per_hour,
    ) == (1024**3, 86_400, 10 * 1024**2, 50)


def test_space_media_zero_max_bytes_turns_the_cache_off(tmp_dir):
    p = _space_media_toml(tmp_dir, "max_bytes = 0\n")
    assert GfsConfig.from_toml(p).space_media_max_bytes == 0


@pytest.mark.parametrize(
    "body",
    [
        "max_bytes = -1\n",
        "ttl_seconds = 599\n",
        "ttl_seconds = 604801\n",
        "space_max_bytes = 0\n",
        "space_uploads_per_hour = 0\n",
    ],
)
def test_space_media_out_of_range_is_a_config_error(tmp_dir, body):
    p = _space_media_toml(tmp_dir, body)
    with pytest.raises(ValueError, match="space_media"):
        GfsConfig.from_toml(p)


def test_space_media_env_overrides_the_file(tmp_dir, monkeypatch):
    p = _space_media_toml(tmp_dir, "max_bytes = 1073741824\n")
    monkeypatch.setenv("GFS_SPACE_MEDIA_MAX_BYTES", "2147483648")
    monkeypatch.setenv("GFS_SPACE_MEDIA_TTL_SECONDS", "3600")
    monkeypatch.setenv("GFS_SPACE_MEDIA_SPACE_MAX_BYTES", "1048576")
    monkeypatch.setenv("GFS_SPACE_MEDIA_SPACE_UPLOADS_PER_HOUR", "10")
    cfg = GfsConfig.load(p)
    assert (
        cfg.space_media_max_bytes,
        cfg.space_media_ttl_seconds,
        cfg.space_media_space_max_bytes,
        cfg.space_media_space_uploads_per_hour,
    ) == (2 * 1024**3, 3_600, 1024**2, 10)


def test_space_media_env_out_of_range_is_a_config_error(monkeypatch):
    monkeypatch.setenv("GFS_SPACE_MEDIA_TTL_SECONDS", "5")
    with pytest.raises(ValueError, match="space_media"):
        GfsConfig.from_env_fallback()


def test_example_toml_documents_space_media(tmp_dir):
    assert "[space_media]" in EXAMPLE_TOML
    assert "GFS_SPACE_MEDIA_MAX_BYTES" in EXAMPLE_TOML
    p = tmp_dir / "example.toml"
    write_example_config(p)
    cfg = GfsConfig.from_toml(p)
    # The example spells out the defaults.
    assert cfg.space_media_max_bytes == GfsConfig().space_media_max_bytes
    assert cfg.space_media_ttl_seconds == GfsConfig().space_media_ttl_seconds


def test_space_media_ip_bytes_per_hour(tmp_dir, monkeypatch):
    """Security review F1 backstop: a per-address upload byte budget an
    hour, 1 GiB by default, from the file or GFS_SPACE_MEDIA_IP_BYTES_PER_HOUR;
    the example TOML documents it."""
    assert GfsConfig().space_media_ip_bytes_per_hour == 1024**3
    p = _space_media_toml(tmp_dir, "ip_bytes_per_hour = 1048576\n")
    assert GfsConfig.from_toml(p).space_media_ip_bytes_per_hour == 1024**2
    monkeypatch.setenv("GFS_SPACE_MEDIA_IP_BYTES_PER_HOUR", "2097152")
    assert GfsConfig.load(p).space_media_ip_bytes_per_hour == 2 * 1024**2
    with pytest.raises(ValueError, match="space_media"):
        GfsConfig.from_toml(_space_media_toml(tmp_dir, "ip_bytes_per_hour = 0\n"))
    assert "ip_bytes_per_hour" in EXAMPLE_TOML
    assert "GFS_SPACE_MEDIA_IP_BYTES_PER_HOUR" in EXAMPLE_TOML


def test_no_per_household_channel_count_any_more():
    """Third review A4: a count of channels per household refused a legit
    member's 6th private space — gone (fairness is per household)."""
    assert not hasattr(GfsConfig(), "space_media_channels_per_household")
    assert "channels_per_household" not in EXAMPLE_TOML


def test_space_media_on_demand_defaults():
    """v_83 — the cache-vs-stream thresholds sit next to the cache bounds,
    with sensible defaults."""
    od = GfsConfig().space_media_on_demand
    assert od == SpaceMediaOnDemandConfig()
    assert od.enabled is True
    assert od.fresh_seconds == 7 * 86_400
    assert od.cache_after_requests == 3
    assert od.request_window_seconds == 3600
    assert od.coalesce_seconds == 60
    assert od.full_percent == 95
    assert od.stream_wait_seconds == 25
    assert od.max_streams == 16
    assert od.scope_max_streams == 4
    assert od.scope_stream_bytes_per_hour == 512 * 1024**2
    assert od.prefix_wanted_per_hour == 240


def test_space_media_on_demand_from_toml_and_env(tmp_dir, monkeypatch):
    p = _space_media_toml(
        tmp_dir,
        "on_demand = false\nfresh_seconds = 3600\ncache_after_requests = 5\n"
        "full_percent = 80\nscope_max_streams = 2\n",
    )
    od = GfsConfig.from_toml(p).space_media_on_demand
    assert (od.enabled, od.fresh_seconds, od.cache_after_requests) == (
        False,
        3600,
        5,
    )
    assert (od.full_percent, od.scope_max_streams) == (80, 2)
    monkeypatch.setenv("GFS_SPACE_MEDIA_ON_DEMAND", "1")
    monkeypatch.setenv("GFS_SPACE_MEDIA_CACHE_AFTER_REQUESTS", "7")
    od = GfsConfig.load(p).space_media_on_demand
    assert (od.enabled, od.cache_after_requests, od.fresh_seconds) == (True, 7, 3600)


@pytest.mark.parametrize(
    "body",
    [
        "cache_after_requests = 0\n",
        "full_percent = 101\n",
        "stream_wait_seconds = 0\n",
        "stream_wait_seconds = 61\n",
        "coalesce_seconds = 0\n",
        "max_streams = 0\n",
        "fresh_seconds = -1\n",
        'on_demand = "maybe"\n',
    ],
)
def test_space_media_on_demand_out_of_range(tmp_dir, body):
    with pytest.raises(ValueError, match="space_media"):
        GfsConfig.from_toml(_space_media_toml(tmp_dir, body))


def test_example_toml_documents_on_demand(tmp_dir):
    for key in ("on_demand", "fresh_seconds", "cache_after_requests", "full_percent"):
        assert key in EXAMPLE_TOML
    p = tmp_dir / "example.toml"
    write_example_config(p)
    assert GfsConfig.from_toml(p).space_media_on_demand == SpaceMediaOnDemandConfig()


# ── [envelope_relay] media keys (v_87) ───────────────────────────────────


def test_envelope_media_defaults():
    m = GfsConfig().envelope_media
    assert m.enabled is True
    assert m.media_ip_bytes_per_minute == 64 * 1024**2
    assert m.media_queue_bytes_per_recipient == 16 * 1024**2
    assert m.media_queue_ttl_seconds == 3600


def test_envelope_media_loads_from_toml_and_env_wins(tmp_dir, monkeypatch):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\n'
        "[envelope_relay]\nmedia = false\nmedia_queue_ttl_seconds = 600\n"
        "media_ip_bytes_per_minute = 1048576\n"
    )
    m = GfsConfig.from_toml(p).envelope_media
    assert (m.enabled, m.media_queue_ttl_seconds) == (False, 600)
    assert m.media_ip_bytes_per_minute == 1048576
    monkeypatch.setenv("GFS_ENVELOPE_RELAY_MEDIA", "on")
    monkeypatch.setenv("GFS_ENVELOPE_RELAY_MEDIA_QUEUE_TTL_SECONDS", "120")
    m = GfsConfig.load(p).envelope_media
    assert (m.enabled, m.media_queue_ttl_seconds) == (True, 120)
    assert m.media_ip_bytes_per_minute == 1048576


@pytest.mark.parametrize(
    "line",
    [
        "media_queue_ttl_seconds = 5",
        'media_queue_bytes_per_recipient = "lots"',
        'media = "maybe"',
        "media_max_inflight_bytes = 1",
    ],
)
def test_envelope_media_bad_values_are_refused(tmp_dir, line):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f'[server]\nbase_url = "https://g.example"\n[envelope_relay]\n{line}\n'
    )
    with pytest.raises(ValueError, match="envelope_relay"):
        GfsConfig.from_toml(p)


# ── [envelope_relay] mailbox keys (GFS redesign PR 1) ────────────────────


def test_envelope_mailbox_defaults():
    m = GfsConfig().envelope_mailbox
    assert m.enabled is True
    assert m.mailbox_max_per_ip == 200
    assert m.mailbox_idle_days == 30


def test_envelope_mailbox_loads_from_toml_and_env_wins(tmp_dir, monkeypatch):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\n'
        "[envelope_relay]\nmailboxes = false\nmailbox_max_per_ip = 5\n"
        "mailbox_idle_days = 7\n"
    )
    m = GfsConfig.from_toml(p).envelope_mailbox
    assert (m.enabled, m.mailbox_max_per_ip, m.mailbox_idle_days) == (False, 5, 7)
    monkeypatch.setenv("GFS_ENVELOPE_RELAY_MAILBOXES", "on")
    monkeypatch.setenv("GFS_ENVELOPE_RELAY_MAILBOX_IDLE_DAYS", "60")
    m = GfsConfig.load(p).envelope_mailbox
    assert (m.enabled, m.mailbox_max_per_ip, m.mailbox_idle_days) == (True, 5, 60)


@pytest.mark.parametrize(
    "line",
    ["mailbox_max_per_ip = 0", "mailbox_idle_days = 0", 'mailboxes = "maybe"'],
)
def test_envelope_mailbox_bad_values_are_refused(tmp_dir, line):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f'[server]\nbase_url = "https://g.example"\n[envelope_relay]\n{line}\n'
    )
    with pytest.raises(ValueError, match="envelope_relay"):
        GfsConfig.from_toml(p)


def test_envelope_mailbox_queue_and_socket_caps(tmp_dir, monkeypatch):
    m = GfsConfig().envelope_mailbox
    # v_89: ONE mailbox per household per GFS carries all its spaces —
    # sized for a household in ~10 spaces offline for a day.
    assert (m.mailbox_queue_max_per_recipient, m.mailbox_queue_bytes_per_recipient) == (
        2000,
        32 * 1024**2,
    )
    assert m.mailbox_queue_max_total_bytes == 256 * 1024**2
    assert m.mailbox_media_queue_bytes_per_recipient == 16 * 1024**2
    assert (m.mailbox_tickets_per_day, m.mailbox_ticket_epoch_days) == (50, 30)
    assert m.mailbox_max_sockets_per_ip == 512
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\n'
        "[envelope_relay]\nmailbox_max_sockets_per_ip = 3\n"
    )
    assert GfsConfig.from_toml(p).envelope_mailbox.mailbox_max_sockets_per_ip == 3
    monkeypatch.setenv("GFS_ENVELOPE_RELAY_MAILBOX_TICKETS_PER_DAY", "7")
    assert GfsConfig.load(p).envelope_mailbox.mailbox_tickets_per_day == 7


def test_envelope_mailbox_leftover_server_cap_key_is_ignored(tmp_dir, monkeypatch):
    """The server-wide ``mailbox_max_new_per_day`` cap is gone (tickets
    bound mailboxes now): a leftover TOML key or env var neither fails the
    boot nor sets anything."""
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\n'
        "[envelope_relay]\nmailbox_max_new_per_day = 7\n"
    )
    monkeypatch.setenv("GFS_ENVELOPE_RELAY_MAILBOX_MAX_NEW_PER_DAY", "7")
    m = GfsConfig.load(p).envelope_mailbox
    assert not hasattr(m, "mailbox_max_new_per_day")
    assert m.mailbox_tickets_per_day == 50


# ── [channel_ring] (v_97, sized for an active 10 000-seat space) ─────────


def test_channel_ring_defaults_are_the_active_10k_sizing():
    r = GfsConfig().channel_ring
    assert (r.max_bytes, r.max_items) == (256 * 1024**2, 131_072)
    assert (r.durable_ttl_seconds, r.ephemeral_ttl_seconds) == (86_400, 900)
    assert r.server_max_bytes == 8 * 1024**3
    assert r.capability() == {
        "max_bytes": 256 * 1024**2,
        "max_items": 131_072,
        "durable_ttl_seconds": 86_400,
        "ephemeral_ttl_seconds": 900,
        "server_max_bytes": 8 * 1024**3,
    }


def test_channel_ring_loads_from_toml_and_env_wins(tmp_dir, monkeypatch):
    p = tmp_dir / "global_server.toml"
    p.write_text(
        '[server]\nbase_url = "https://g.example"\n'
        "[channel_ring]\nmax_bytes = 67108864\nmax_items = 32768\n"
        "durable_ttl_seconds = 43200\nephemeral_ttl_seconds = 600\n"
        "server_max_bytes = 1073741824\n"
    )
    r = GfsConfig.from_toml(p).channel_ring
    assert (r.max_bytes, r.max_items) == (64 * 1024**2, 32_768)
    assert (r.durable_ttl_seconds, r.ephemeral_ttl_seconds) == (43_200, 600)
    assert r.server_max_bytes == 1024**3
    monkeypatch.setenv("GFS_CHANNEL_RING_MAX_ITEMS", "4096")
    r = GfsConfig.load(p).channel_ring
    assert (r.max_items, r.max_bytes) == (4096, 64 * 1024**2)


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        ("max_bytes = 0", "max_bytes"),
        ("max_items = -5", "max_items"),
        ('max_items = "many"', "max_items"),
        ("durable_ttl_seconds = 172800", "durable_ttl_seconds"),
        ("ephemeral_ttl_seconds = 3600", "ephemeral_ttl_seconds"),
        (
            "durable_ttl_seconds = 1800\ndurable_ttl_seconds_x = 1",
            "unknown key",
        ),
        # 10k review, finding 10: a ring shorter than two heads pings.
        ("durable_ttl_seconds = 300", "durable_ttl_seconds"),
        ("max_bytes = 1048576", "max_bytes"),
        ("max_byte = 67108864", "unknown key"),
        (
            "max_bytes = 268435456\nserver_max_bytes = 1048576",
            "at least max_bytes",
        ),
    ],
)
def test_channel_ring_bad_values_refuse_to_start(tmp_dir, lines, match):
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "https://g.example"\n[channel_ring]\n{lines}\n')
    with pytest.raises(ValueError, match=match):
        GfsConfig.from_toml(p)


def test_channel_ring_env_refuses_a_bad_value(tmp_dir, monkeypatch):
    p = tmp_dir / "global_server.toml"
    p.write_text('[server]\nbase_url = "https://g.example"\n')
    monkeypatch.setenv("GFS_CHANNEL_RING_EPHEMERAL_TTL_SECONDS", "5")
    with pytest.raises(ValueError, match="channel_ring"):
        GfsConfig.load(p)


def test_the_example_config_carries_the_channel_ring_defaults(tmp_dir):
    p = tmp_dir / "example.toml"
    write_example_config(p)
    text = p.read_text()
    assert "[channel_ring]" in text
    p.write_text(text.replace('base_url = ""', 'base_url = "https://g.example"'))
    assert GfsConfig.from_toml(p).channel_ring == GfsConfig().channel_ring


# ── [http] — the HTTP server's own settings ─────────────────────────────


def _http_toml(tmp_dir, lines: str) -> Path:
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "https://g.example"\n[http]\n{lines}\n')
    return p


def test_http_defaults():
    """An absent ``[http]`` table: wirehawk's defaults, except 32 HTTP/2
    streams per connection (each may hold a body up to the 1 MiB cap) and a
    shutdown grace below Docker's 10 s."""
    h = GfsConfig().http
    assert h == HttpServerConfig()
    assert (h.max_connections, h.backlog) == (10_000, 1024)
    assert h.max_connections_per_client == 0  # off
    assert h.max_websockets == 0  # off
    assert (h.io_threads, h.file_threads) == (0, 4)
    assert (h.keepalive_timeout, h.request_header_timeout) == (75.0, 30.0)
    assert (h.body_read_timeout, h.write_timeout, h.shutdown_grace) == (
        60.0,
        60.0,
        5.0,
    )
    assert (h.http2, h.http2_max_concurrent_streams) == (True, 32)
    assert h.access_log is True


def test_an_absent_http_table_or_key_keeps_the_defaults(tmp_dir):
    p = tmp_dir / "global_server.toml"
    p.write_text('[server]\nbase_url = "https://g.example"\n')
    assert GfsConfig.from_toml(p).http == HttpServerConfig()
    p = _http_toml(tmp_dir, "max_connections = 500")
    h = GfsConfig.from_toml(p).http
    assert h.max_connections == 500
    assert h.backlog == HttpServerConfig().backlog


def test_every_http_key_loads_from_toml(tmp_dir):
    p = _http_toml(
        tmp_dir,
        "max_connections = 0\nbacklog = 4096\nio_threads = 2\nfile_threads = 8\n"
        "keepalive_timeout = 30\nrequest_header_timeout = 2.5\n"
        "body_read_timeout = 90\nwrite_timeout = 45.5\nshutdown_grace = 0\n"
        "http2 = false\nhttp2_max_concurrent_streams = 64\naccess_log = false\n"
        "max_connections_per_client = 200\nmax_websockets = 9000",
    )
    h = GfsConfig.from_toml(p).http
    assert h == HttpServerConfig(
        max_connections=0,
        backlog=4096,
        io_threads=2,
        file_threads=8,
        keepalive_timeout=30.0,
        request_header_timeout=2.5,
        body_read_timeout=90.0,
        write_timeout=45.5,
        shutdown_grace=0.0,
        http2=False,
        http2_max_concurrent_streams=64,
        access_log=False,
        max_connections_per_client=200,
        max_websockets=9000,
    )


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        ("max_connection = 10", r"\[http\] unknown key\(s\): max_connection"),
        ("workers = 4", r"\[http\] unknown key\(s\): workers"),
        ("max_body_size = 1", r"\[http\] unknown key\(s\): max_body_size"),
        ("max_connections = 10", r"\[http\] max_connections"),
        ("max_connections = 2000000", r"\[http\] max_connections"),
        ("max_connections = -1", r"\[http\] max_connections"),
        ("max_connections_per_client = 15", r"max_connections_per_client .*or 0, off"),
        ("max_connections_per_client = -1", r"\[http\] max_connections_per_client"),
        ("max_connections_per_client = 1000001", r"max_connections_per_client must"),
        ("max_connections_per_client = false", r"max_connections_per_client must"),
        ('max_connections_per_client = "200"', r"max_connections_per_client must"),
        ("max_connections_per_client = 200.0", r"max_connections_per_client must"),
        ("max_websockets = 63", r"\[http\] max_websockets .*or 0, off"),
        ("max_websockets = 1000001", r"\[http\] max_websockets"),
        ("backlog = 1", r"\[http\] backlog"),
        ("backlog = 100000", r"\[http\] backlog"),
        ("io_threads = 65", r"\[http\] io_threads"),
        ("file_threads = 0", r"\[http\] file_threads"),
        ("keepalive_timeout = 0", r"\[http\] keepalive_timeout"),
        ("request_header_timeout = 0", r"\[http\] request_header_timeout"),
        ("request_header_timeout = 301", r"\[http\] request_header_timeout"),
        ("body_read_timeout = 0", r"\[http\] body_read_timeout"),
        ("write_timeout = 0.0", r"\[http\] write_timeout"),
        ("shutdown_grace = -1", r"\[http\] shutdown_grace"),
        ("shutdown_grace = 3601", r"\[http\] shutdown_grace"),
        ("http2_max_concurrent_streams = 0", r"\[http\] http2_max_concurrent_streams"),
        # Wrong types: never coerced.
        ("max_connections = true", r"\[http\] max_connections"),
        ('max_connections = "100"', r"\[http\] max_connections"),
        ("max_connections = 100.0", r"\[http\] max_connections"),
        ("keepalive_timeout = true", r"\[http\] keepalive_timeout"),
        ('keepalive_timeout = "75"', r"\[http\] keepalive_timeout"),
        ("keepalive_timeout = nan", r"\[http\] keepalive_timeout"),
        ("keepalive_timeout = inf", r"\[http\] keepalive_timeout"),
        ("shutdown_grace = -inf", r"\[http\] shutdown_grace"),
        ('http2 = "yes"', r"\[http\] http2"),
        ("access_log = 1", r"\[http\] access_log"),
        # Too large for a float, and too long to echo whole.
        ("keepalive_timeout = " + "9" * 400, r"\[http\] keepalive_timeout .*\.\.\.$"),
        ("backlog = " + "9" * 400, r"\[http\] backlog .*\.\.\.$"),
        ("backlog = { a = 1 }", r"\[http\] backlog must be an integer"),
    ],
)
def test_a_bad_http_value_refuses_to_start(tmp_dir, lines, match):
    """A bad value stops startup, naming the section and key; it is never
    clamped into range."""
    with pytest.raises(ValueError, match=match):
        GfsConfig.from_toml(_http_toml(tmp_dir, lines))


@pytest.mark.parametrize(
    "text",
    [
        "http = 5\n",
        'http = "fast"\n',
        "[[http]]\nbacklog = 64\n",
        "tls = true\n",
        "[[tls]]\nhttp3 = true\n",
    ],
)
def test_an_http_or_tls_that_is_no_table_refuses_to_start(tmp_dir, text):
    """A scalar or an array of tables is a ValueError naming the section."""
    p = tmp_dir / "global_server.toml"
    p.write_text(f'{text}[server]\nbase_url = "https://g.example"\n')
    section = "tls" if "tls" in text else "http"
    with pytest.raises(ValueError, match=rf"\[{section}\] must be a table"):
        GfsConfig.from_toml(p)


@pytest.mark.parametrize("value", [0, 16, 1_000_000])
def test_the_ends_of_the_per_client_limit_load(tmp_dir, value):
    p = _http_toml(tmp_dir, f"max_connections_per_client = {value}")
    assert GfsConfig.from_toml(p).http.max_connections_per_client == value


def test_http_has_no_env_bindings(tmp_dir, monkeypatch):
    """The ``[http]`` table is file-owned: no ``GFS_HTTP_*`` env var."""
    p = _http_toml(tmp_dir, "max_connections = 500")
    monkeypatch.setenv("GFS_HTTP_MAX_CONNECTIONS", "900")
    assert GfsConfig.load(p).http.max_connections == 500


def test_the_example_config_carries_the_http_defaults(tmp_dir):
    """The example lists every ``[http]`` key, commented out, and loads to
    the defaults."""
    p = tmp_dir / "example.toml"
    write_example_config(p)
    text = p.read_text()
    assert "[http]" in text
    for key in HttpServerConfig.__dataclass_fields__:
        assert f"# {key} = " in text, key
    p.write_text(text.replace('base_url = ""', 'base_url = "https://g.example"'))
    assert GfsConfig.from_toml(p).http == HttpServerConfig()


# ── [tls] — serving HTTPS (and HTTP/3) without a reverse proxy ──────────


def _tls_toml(tmp_dir, tls_lines: str, *, server_lines: str = "") -> Path:
    p = tmp_dir / "global_server.toml"
    p.write_text(
        f'[server]\nbase_url = "https://g.example"\n{server_lines}\n[tls]\n{tls_lines}\n'
    )
    return p


def _files(tmp_dir) -> tuple[Path, Path, str]:
    cert, key = write_self_signed(tmp_dir)
    return cert, key, f'cert_file = "{cert}"\nkey_file = "{key}"'


def test_no_tls_table_serves_plain_http(tmp_dir):
    p = tmp_dir / "global_server.toml"
    p.write_text('[server]\nbase_url = "http://g.example"\n')
    cfg = GfsConfig.from_toml(p)
    assert cfg.tls is None
    assert cfg.trusted_proxies == DEFAULT_TRUSTED_PROXIES


def test_tls_loads_from_toml(tmp_dir):
    cert, key, lines = _files(tmp_dir)
    cfg = GfsConfig.from_toml(
        _tls_toml(tmp_dir, lines + '\nmin_version = "1.3"\nhttp3 = true')
    )
    assert cfg.tls == TlsConfig(
        cert_file=str(cert), key_file=str(key), min_version="1.3", http3=True
    )


@pytest.mark.parametrize("port", [1, 443, 65_535])
def test_alt_svc_port_loads_from_toml(tmp_dir, port):
    _cert, _key, lines = _files(tmp_dir)
    tls = GfsConfig.from_toml(
        _tls_toml(tmp_dir, f"{lines}\nhttp3 = true\nalt_svc_port = {port}")
    ).tls
    assert tls is not None
    assert tls.alt_svc_port == port


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        ("alt_svc_port = 443", r"\[tls\] alt_svc_port needs http3 = true"),
        ("http3 = false\nalt_svc_port = 443", r"alt_svc_port needs http3 = true"),
        ("http3 = true\nalt_svc_port = 0", r"\[tls\] alt_svc_port must be 1\.\.65535"),
        ("http3 = true\nalt_svc_port = 65536", r"alt_svc_port must be 1\.\.65535"),
        ("http3 = true\nalt_svc_port = -1", r"alt_svc_port must be 1\.\.65535"),
        ("http3 = true\nalt_svc_port = true", r"alt_svc_port must be an integer"),
        ('http3 = true\nalt_svc_port = "443"', r"alt_svc_port must be an integer"),
        ("http3 = true\nalt_svc_port = 443.0", r"alt_svc_port must be an integer"),
    ],
)
def test_a_bad_alt_svc_port_refuses_to_start(tmp_dir, lines, match):
    _cert, _key, files = _files(tmp_dir)
    with pytest.raises(ValueError, match=match):
        GfsConfig.from_toml(_tls_toml(tmp_dir, f"{files}\n{lines}"))


def test_tls_defaults(tmp_dir):
    _cert, _key, lines = _files(tmp_dir)
    tls = GfsConfig.from_toml(_tls_toml(tmp_dir, lines)).tls
    assert tls is not None
    assert (tls.min_version, tls.http3) == ("1.2", False)
    assert tls.alt_svc_port is None  # the listen port


def test_relative_tls_paths_are_taken_as_written(tmp_dir, monkeypatch):
    """Like ``data_dir``: a relative path is relative to the working
    directory the server starts in."""
    write_self_signed(tmp_dir)
    monkeypatch.chdir(tmp_dir)
    tls = GfsConfig.from_toml(
        _tls_toml(tmp_dir, 'cert_file = "gfs.crt"\nkey_file = "gfs.key"')
    ).tls
    assert tls is not None
    assert (tls.cert_file, tls.key_file) == ("gfs.crt", "gfs.key")


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        ("", r"\[tls\] cert_file"),
        ('cert_file = "{cert}"', r"\[tls\] key_file"),
        ('key_file = "{key}"', r"\[tls\] cert_file"),
        ("http3 = true", r"\[tls\] cert_file"),
        ('cert_file = "{cert}"\nkey_file = "{key}"\nciphers = "x"', "unknown key"),
        (
            'cert_file = "{cert}"\nkey_file = "{key}"\nmin_version = "1.1"',
            "min_version",
        ),
        ('cert_file = "{cert}"\nkey_file = "{key}"\nmin_version = 1.3', "min_version"),
        ('cert_file = "{cert}"\nkey_file = "{key}"\nhttp3 = "yes"', "http3"),
        ('cert_file = ""\nkey_file = "{key}"', r"\[tls\] cert_file"),
        ('cert_file = 5\nkey_file = "{key}"', r"\[tls\] cert_file"),
    ],
)
def test_a_bad_tls_table_refuses_to_start(tmp_dir, lines, match):
    cert, key = write_self_signed(tmp_dir)
    p = _tls_toml(tmp_dir, lines.format(cert=cert, key=key))
    with pytest.raises(ValueError, match=match):
        GfsConfig.from_toml(p)


def test_a_missing_certificate_file_refuses_to_start(tmp_dir):
    _cert, key = write_self_signed(tmp_dir)
    gone = tmp_dir / "missing.crt"
    p = _tls_toml(tmp_dir, f'cert_file = "{gone}"\nkey_file = "{key}"')
    with pytest.raises(ValueError, match=r"\[tls\] cert_file .*missing\.crt"):
        GfsConfig.from_toml(p)


def test_an_unreadable_key_file_refuses_to_start(tmp_dir):
    cert, key = write_self_signed(tmp_dir)
    key.chmod(0)
    try:
        if os.access(key, os.R_OK):
            pytest.skip("running as a user that reads any file")
        p = _tls_toml(tmp_dir, f'cert_file = "{cert}"\nkey_file = "{key}"')
        with pytest.raises(ValueError, match=r"\[tls\] key_file .*gfs\.key"):
            GfsConfig.from_toml(p)
    finally:
        key.chmod(0o600)


def test_a_file_that_is_no_certificate_refuses_to_start(tmp_dir):
    _cert, key = write_self_signed(tmp_dir)
    junk = tmp_dir / "junk.crt"
    junk.write_text("not a certificate\n")
    p = _tls_toml(tmp_dir, f'cert_file = "{junk}"\nkey_file = "{key}"')
    with pytest.raises(ValueError, match=r"\[tls\] cert_file .*junk\.crt"):
        GfsConfig.from_toml(p)


def test_a_file_that_is_no_key_refuses_to_start(tmp_dir):
    cert, _key = write_self_signed(tmp_dir)
    p = _tls_toml(tmp_dir, f'cert_file = "{cert}"\nkey_file = "{cert}"')
    with pytest.raises(ValueError, match=r"\[tls\] key_file .*gfs\.crt"):
        GfsConfig.from_toml(p)


def test_a_key_that_does_not_match_the_certificate_refuses_to_start(tmp_dir):
    cert, _key = write_self_signed(tmp_dir)
    other = write_other_key(tmp_dir)
    p = _tls_toml(tmp_dir, f'cert_file = "{cert}"\nkey_file = "{other}"')
    with pytest.raises(ValueError, match=r"does not match") as exc:
        GfsConfig.from_toml(p)
    assert "other.key" in str(exc.value)
    # Never key material in the message.
    assert "PRIVATE KEY" not in str(exc.value)
    assert other.read_text().splitlines()[1] not in str(exc.value)


def test_an_encrypted_key_refuses_to_start(tmp_dir):
    cert, _key = write_self_signed(tmp_dir)
    locked = write_encrypted_key(tmp_dir)
    p = _tls_toml(tmp_dir, f'cert_file = "{cert}"\nkey_file = "{locked}"')
    with pytest.raises(ValueError, match=r"\[tls\] key_file .*locked\.key.*encrypted"):
        GfsConfig.from_toml(p)


def test_tls_needs_an_https_base_url(tmp_dir, monkeypatch):
    monkeypatch.delenv("GFS_BASE_URL", raising=False)
    _cert, _key, lines = _files(tmp_dir)
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "http://g.example"\n[tls]\n{lines}\n')
    with pytest.raises(ValueError, match="base_url"):
        GfsConfig.load(p)


def test_an_env_https_base_url_wins_over_an_http_one_in_the_file(tmp_dir, monkeypatch):
    """The https check runs on the final config: ``GFS_BASE_URL`` wins."""
    _cert, _key, lines = _files(tmp_dir)
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "http://g.example"\n[tls]\n{lines}\n')
    monkeypatch.setenv("GFS_BASE_URL", "https://g.example")
    assert GfsConfig.load(p).base_url == "https://g.example"


@pytest.mark.parametrize(
    "base_url", ["https://g.example:99999", "https://g.example:http", "http://g:-1"]
)
def test_a_base_url_with_a_bad_port_refuses_to_start(tmp_dir, monkeypatch, base_url):
    monkeypatch.delenv("GFS_BASE_URL", raising=False)
    p = tmp_dir / "global_server.toml"
    p.write_text(f'[server]\nbase_url = "{base_url}"\n')
    with pytest.raises(ValueError, match=r"base_url .* invalid port"):
        GfsConfig.load(p)


def test_an_env_base_url_with_a_bad_port_refuses_to_start(tmp_dir, monkeypatch):
    p = tmp_dir / "global_server.toml"
    p.write_text('[server]\nbase_url = "https://g.example"\n')
    monkeypatch.setenv("GFS_BASE_URL", "https://g.example:70000")
    with pytest.raises(ValueError, match="invalid port"):
        GfsConfig.load(p)


def test_check_alt_svc_never_raises_on_a_bad_port(tmp_dir, caplog):
    cert, key = write_self_signed(tmp_dir)
    cfg = GfsConfig(
        base_url="https://g.example:99999",
        tls=TlsConfig(cert_file=str(cert), key_file=str(key), http3=True),
    )
    cfg.check_alt_svc()  # no exception


@pytest.mark.parametrize(
    ("proxies", "warned"),
    [
        (DEFAULT_TRUSTED_PROXIES, True),
        (("10.1.2.3",), True),
        (("::1",), True),
        (("0.0.0.0/0",), True),
        (("203.0.113.7", "198.51.100.0/24"), False),
        ((), False),
        (("not-a-network",), False),
    ],
)
def test_tls_warns_about_private_trusted_proxies(tmp_dir, caplog, proxies, warned):
    """With ``[tls]`` no proxy is in front: an explicit list naming private or
    loopback networks lets a visitor from there choose its address."""
    cert, key = write_self_signed(tmp_dir)
    cfg = GfsConfig(
        base_url="https://g.example",
        trusted_proxies=proxies,
        tls=TlsConfig(cert_file=str(cert), key_file=str(key)),
    )
    with caplog.at_level("WARNING", logger="socialhome.global_server.config"):
        cfg.check_tls_trusted_proxies()
    hits = [r for r in caplog.records if "trusted_proxies" in r.getMessage()]
    assert bool(hits) is warned
    assert all(r.levelname == "WARNING" for r in hits)


def test_no_tls_never_warns_about_trusted_proxies(caplog):
    with caplog.at_level("WARNING", logger="socialhome.global_server.config"):
        GfsConfig(trusted_proxies=DEFAULT_TRUSTED_PROXIES).check_tls_trusted_proxies()
    assert not caplog.records


def _enable_every_example_key(text: str, cert: Path, key: Path) -> str:
    """The example with every commented-out key (and ``# [tls]``) enabled."""
    out: list[str] = []
    in_list = False
    for line in text.splitlines():
        if in_list:
            out.append(line[2:])
            in_list = line != "# ]"
        elif line == "# [tls]":
            out.append("[tls]")
        elif re.match(r"^# [a-z_0-9]+ = ", line):
            out.append(line[2:])
            in_list = line.endswith("[")
        else:
            out.append(line)
    enabled = "\n".join(out) + "\n"
    enabled = enabled.replace('base_url = ""', 'base_url = "https://g.example"')
    enabled = re.sub(r'cert_file = "[^"]*"', f'cert_file = "{cert}"', enabled)
    return re.sub(r'key_file = "[^"]*"', f'key_file = "{key}"', enabled)


def test_the_example_with_every_commented_key_enabled_loads(tmp_dir, monkeypatch):
    """Every commented key in the example is valid as written, and shows the
    default: enabling them all changes nothing but [tls] itself — whose
    explicit private trusted_proxies then draw the startup warning."""
    for var in ("GFS_TRUSTED_PROXIES", "GFS_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    cert, key = write_self_signed(tmp_dir)
    p = tmp_dir / "example.toml"
    write_example_config(p)
    text = _enable_every_example_key(p.read_text(), cert, key)
    assert "\n# trusted_proxies" not in text
    assert "\n[tls]\n" in text
    p.write_text(text)
    cfg = GfsConfig.load(p)
    assert cfg.http == HttpServerConfig()
    assert cfg.trusted_proxies == DEFAULT_TRUSTED_PROXIES
    assert cfg.tls == TlsConfig(cert_file=str(cert), key_file=str(key))
    # The same file without [tls]: the commented list is the built-in default.
    plain = tmp_dir / "plain.toml"
    plain.write_text(text.split("\n[tls]\n")[0] + "\n")
    assert GfsConfig.load(plain).trusted_proxies == DEFAULT_TRUSTED_PROXIES


def test_the_example_leaves_trusted_proxies_to_the_default(tmp_dir, monkeypatch):
    """``--init`` must not pin the private ranges: with [tls] added later the
    safe empty default has to apply."""
    monkeypatch.delenv("GFS_TRUSTED_PROXIES", raising=False)
    cert, key = write_self_signed(tmp_dir)
    p = tmp_dir / "example.toml"
    write_example_config(p)
    text = p.read_text().replace('base_url = ""', 'base_url = "https://g.example"')
    p.write_text(f'{text}\n[tls]\ncert_file = "{cert}"\nkey_file = "{key}"\n')
    assert GfsConfig.load(p).trusted_proxies == ()


def test_an_env_base_url_over_http_is_refused_with_tls(tmp_dir, monkeypatch):
    _cert, _key, lines = _files(tmp_dir)
    p = _tls_toml(tmp_dir, lines)
    monkeypatch.setenv("GFS_BASE_URL", "http://g.example")
    with pytest.raises(ValueError, match="base_url"):
        GfsConfig.load(p)


def test_tls_without_trusted_proxies_believes_no_forwarded_for(tmp_dir, monkeypatch):
    """Direct TLS: a visitor can arrive from a private address (Docker NAT),
    so the private-network default would let it spoof X-Forwarded-For."""
    monkeypatch.delenv("GFS_TRUSTED_PROXIES", raising=False)
    _cert, _key, lines = _files(tmp_dir)
    p = _tls_toml(tmp_dir, lines)
    assert GfsConfig.from_toml(p).trusted_proxies == ()
    assert GfsConfig.load(p).trusted_proxies == ()


def test_tls_keeps_trusted_proxies_set_in_the_file(tmp_dir, monkeypatch):
    """TLS re-encrypted behind a proxy is valid: an explicit value wins."""
    monkeypatch.delenv("GFS_TRUSTED_PROXIES", raising=False)
    _cert, _key, lines = _files(tmp_dir)
    p = _tls_toml(tmp_dir, lines, server_lines='trusted_proxies = ["10.0.0.0/8"]')
    assert GfsConfig.load(p).trusted_proxies == ("10.0.0.0/8",)


def test_tls_keeps_trusted_proxies_set_by_env(tmp_dir, monkeypatch):
    _cert, _key, lines = _files(tmp_dir)
    p = _tls_toml(tmp_dir, lines)
    monkeypatch.setenv("GFS_TRUSTED_PROXIES", "192.168.0.0/16")
    assert GfsConfig.load(p).trusted_proxies == ("192.168.0.0/16",)


def test_tls_keeps_an_explicitly_empty_trusted_proxies(tmp_dir, monkeypatch):
    monkeypatch.delenv("GFS_TRUSTED_PROXIES", raising=False)
    _cert, _key, lines = _files(tmp_dir)
    p = _tls_toml(tmp_dir, lines, server_lines="trusted_proxies = []")
    assert GfsConfig.load(p).trusted_proxies == ()


def test_the_example_config_lists_tls_commented_out(tmp_dir):
    p = tmp_dir / "example.toml"
    write_example_config(p)
    text = p.read_text()
    assert "# [tls]" in text
    for key in ("cert_file", "key_file", "min_version", "http3"):
        assert f"# {key} = " in text, key
    # Indented: it is not a default, and is refused without http3 = true.
    assert "#   alt_svc_port = 443 " in text
    p.write_text(text.replace('base_url = ""', 'base_url = "https://g.example"'))
    assert GfsConfig.from_toml(p).tls is None
