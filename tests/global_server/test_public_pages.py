"""Tests for the public SSR pages (§24.7 / §24.8)."""

from __future__ import annotations

import base64
import hashlib
import io
import re
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PIL import Image
from wirehawk.http.headers import Headers

from socialhome.crypto import derive_instance_id, ed25519_public_key
from socialhome.global_server import public
from socialhome.global_server.app_keys import (
    gfs_admin_repo_key,
    gfs_fed_repo_key,
)
from socialhome.global_server.channels import (
    CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP as PUBLISH_MAX_PER_MINUTE,
)
from socialhome.global_server.cluster import ClusterService
from socialhome.global_server.config import DEFAULT_TRUSTED_PROXIES, GfsConfig
from socialhome.global_server.domain import ClientInstance, GlobalSpace
from socialhome.global_server.public import (
    LISTING_MAX_PER_MINUTE,
    RATE_LIMIT_MAX_TRACKED_IPS,
    ClientIpResolver,
    SlidingWindowCounter,
    node_share,
)
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient, mime

from .conftest import assert_strict_public_page


def _register_body(token: str, label: str) -> dict:
    """A registration for a household whose key derives from *label*."""
    pk = ed25519_public_key(hashlib.sha256(label.encode()).digest())
    return {
        "token": token,
        "instance_id": derive_instance_id(pk),
        "public_key": pk.hex(),
        "display_name": "Home",
    }


def _config(tmp_dir):
    return GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-test",
    )


@pytest.fixture
async def client(tmp_dir):
    app = create_gfs_app(_config(tmp_dir))
    async with AsyncTestClient(app) as tc:
        tc._app = app
        yield tc


# ─── Landing page ────────────────────────────────────────────────────


async def test_landing_renders_server_name(client):
    resp = await client.get("/")
    assert resp.status_code == 200
    text = resp.text
    assert "My Global Server" in text
    # QR img tag in Connect section.
    assert 'src="data:image/png;base64,' in text


async def test_landing_loads_self_hosted_fonts(client):
    """Manrope + Fraunces come from the GFS's own /static/fonts/, never
    Google Fonts — an anonymous visitor's browser reaches no third party."""
    resp = await client.get("/")
    text = resp.text
    assert '<link rel="stylesheet" href="/static/fonts/fonts.css" />' in text
    assert "fonts.googleapis.com" not in text
    assert "fonts.gstatic.com" not in text
    assert_strict_public_page(resp, text)


async def test_static_fonts_are_served_with_font_types(client):
    css_resp = await client.get("/static/fonts/fonts.css")
    assert css_resp.status_code == 200
    assert mime(css_resp) == "text/css"
    css = css_resp.text
    urls = re.findall(r"url\('([^']+)'\)", css)
    assert any(u.startswith("manrope-latin-") for u in urls)
    assert any(u.startswith("fraunces-latin-") for u in urls)
    for url in urls:
        # Relative to the stylesheet — no absolute path, no other origin.
        assert re.fullmatch(r"[a-z0-9-]+\.woff2", url), url
        resp = await client.get(f"/static/fonts/{url}")
        assert resp.status_code == 200, url
        assert mime(resp) == "font/woff2", url
    for licence in ("Manrope-OFL.txt", "Fraunces-OFL.txt"):
        resp = await client.get(f"/static/fonts/{licence}")
        assert resp.status_code == 200
        assert "SIL Open Font License" in resp.text


async def test_landing_renders_updated_server_name_from_db(client):
    app = client._app
    await app[gfs_admin_repo_key].set_config(
        "server_name",
        "Pascal's GFS",
    )
    resp = await client.get("/")
    text = resp.text
    assert "Pascal&#x27;s GFS" in text or "Pascal's GFS" in text


async def test_landing_lists_active_spaces_only(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-active",
            owning_instance="o.home",
            name="Active Space",
            description="hello",
            accent_color="#ff0000",
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-pending",
            owning_instance="o.home",
            name="Pending Space",
            status="pending",
        )
    )
    resp = await client.get("/")
    text = resp.text
    assert "Active Space" in text
    assert "Pending Space" not in text


async def test_landing_hides_the_space_list_when_turned_off(tmp_dir):
    cfg = replace(_config(tmp_dir), landing_space_list=False)
    app = create_gfs_app(cfg)
    async with AsyncTestClient(app) as tc:
        fed_repo = app[gfs_fed_repo_key]
        await fed_repo.upsert_instance(
            ClientInstance(
                instance_id="o.home",
                display_name="O",
                public_key="aa" * 32,
                status="active",
            )
        )
        await fed_repo.upsert_space(
            GlobalSpace(
                space_id="sp-active",
                owning_instance="o.home",
                name="Active Space",
                status="active",
            )
        )
        resp = await tc.get("/?search=Active")
        assert resp.status_code == 200
        text = resp.text
        # The pairing section stays; the directory is gone entirely.
        assert 'src="data:image/png;base64,' in text
        assert "Active Space" not in text
        assert "Search spaces" not in text
        assert "<h2>Spaces</h2>" not in text
        assert 'href="/?category=' not in text
        # The space's own page still answers.
        page = await tc.get("/spaces/sp-active")
        assert page.status_code == 200


async def test_landing_search_filters(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-makers",
            owning_instance="o.home",
            name="Makers Space",
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-garden",
            owning_instance="o.home",
            name="Garden Club",
            status="active",
        )
    )
    resp = await client.get("/?search=makers")
    text = resp.text
    assert "Makers Space" in text
    assert "Garden Club" not in text


async def test_landing_category_filter(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="gaming-sp",
            owning_instance="o.home",
            name="Gaming Guild",
            status="active",
            category="gaming",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="tech-sp",
            owning_instance="o.home",
            name="Tech Talk",
            status="active",
            category="tech",
        )
    )
    # ?category=gaming keeps only the gaming space.
    resp = await client.get("/?category=gaming")
    text = resp.text
    assert "Gaming Guild" in text
    assert "Tech Talk" not in text


async def test_landing_shows_category_label(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="outdoors-sp",
            owning_instance="o.home",
            name="Trail Crew",
            status="active",
            category="sports_outdoors",
        )
    )
    resp = await client.get("/")
    text = resp.text
    assert "Sports &amp; outdoors" in text or "Sports & outdoors" in text


async def test_landing_no_filter_shows_all_active(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="gaming-sp",
            owning_instance="o.home",
            name="Gaming Guild",
            status="active",
            category="gaming",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="tech-sp",
            owning_instance="o.home",
            name="Tech Talk",
            status="active",
            category="tech",
        )
    )
    resp = await client.get("/")
    text = resp.text
    assert "Gaming Guild" in text
    assert "Tech Talk" in text


async def test_landing_renders_category_tabs(client):
    """The filter row renders an All tab + a tab per category that has an
    active space, and wraps (``flex-wrap``) on narrow screens."""
    fed_repo = client._app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    for sid, cat, status in (
        ("sp-g", "gaming", "active"),
        ("sp-h", "hobby_crafts", "active"),
        ("sp-n", "non_profit", "active"),
        ("sp-p", "travel", "pending"),
    ):
        await fed_repo.upsert_space(
            GlobalSpace(
                space_id=sid,
                owning_instance="o.home",
                name=f"Space {sid}",
                status=status,
                category=cat,
            )
        )
    resp = await client.get("/")
    text = resp.text
    assert 'href="/?category=gaming"' in text
    assert 'href="/?category=non_profit"' in text
    # Assert a tab *label* that isn't also a plausible space name — the
    # HTML-escaped "Hobby & crafts" only appears as a filter tab.
    assert "Hobby &amp; crafts" in text
    assert "flex-wrap" in text
    # No chip for a category without an active space (pending doesn't count).
    assert 'href="/?category=travel"' not in text
    assert 'href="/?category=tech"' not in text


async def test_landing_keeps_the_selected_category_tab_without_spaces(client):
    resp = await client.get("/?category=community")
    text = resp.text
    assert '<a href="/?category=community" class="active">Community</a>' in text
    assert 'href="/?category=gaming"' not in text


async def test_landing_shows_new_category_labels(client):
    fed_repo = client._app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-c",
            owning_instance="o.home",
            name="Repair Café",
            status="active",
            category="community",
        )
    )
    resp = await client.get("/?category=community")
    text = resp.text
    assert "Repair Café" in text
    assert "· Community</div>" in text


async def test_landing_unknown_category_shows_all_with_all_tab_active(client):
    """An unknown ``?category=`` value falls back to All: 200, every active
    space shown, and the All tab carries ``active`` (not a category tab)."""
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-game",
            owning_instance="o.home",
            name="Gaming Guild",
            status="active",
            category="gaming",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-tech",
            owning_instance="o.home",
            name="Tech Talk",
            status="active",
            category="tech",
        )
    )
    resp = await client.get("/?category=bogus")
    assert resp.status_code == 200
    text = resp.text
    # All spaces remain visible regardless of the bogus filter value.
    assert "Gaming Guild" in text
    assert "Tech Talk" in text
    # The All tab is active; no category tab matched the unknown value.
    assert '<a href="/" class="active">All</a>' in text


async def test_landing_listing_rate_limit(client):
    """120 page views/min/IP on the public pages, then a readable busy
    page — a room of phones on one Wi-Fi opening a projected invite link
    must all get in."""
    assert LISTING_MAX_PER_MINUTE == 120
    paths = ["/", "/spaces/sp-none", "/join/tok-none"]
    statuses = [
        (await client.get(paths[i % 3])).status_code
        for i in range(LISTING_MAX_PER_MINUTE)
    ]
    assert 429 not in statuses
    resp = await client.get("/join/tok-none")
    assert resp.status_code == 429
    assert mime(resp) == "text/html"
    retry = int(resp.headers["Retry-After"])
    assert 1 <= retry <= 60
    text = resp.text
    assert "Busy right now" in text
    assert f"try again in {retry} seconds" in text
    # A plain reload link — no script, works on any phone.
    assert 'href=""' in text
    assert_strict_public_page(resp, text)


async def test_the_viewer_json_is_not_a_second_hit(client):
    """A page opened through the viewer is the page plus its JSON: the
    JSON has its own equal window, so the visitor costs one hit of each
    and 120 visitors behind one address all get in."""
    for _ in range(LISTING_MAX_PER_MINUTE):
        assert (await client.get("/join/tok-none")).status_code != 429
        resp = await client.post("/gfs/pages/invite", json={"token": "tok-none"})
        assert resp.status_code != 429
    # The JSON's own window is spent now — and it stays JSON for the viewer.
    resp = await client.post("/gfs/pages/invite", json={"token": "tok-none"})
    assert resp.status_code == 429
    assert resp.json() == {"error": "rate_limited"}
    assert 1 <= int(resp.headers["Retry-After"]) <= 60


def test_retry_after_is_when_the_oldest_hit_leaves_the_window():
    counter = SlidingWindowCounter(limit=2)
    assert counter.allow("a", now=1000.0)
    assert counter.allow("a", now=1010.0)
    assert not counter.allow("a", now=1020.0)
    assert counter.retry_after("a", now=1020.0) == 40
    assert counter.retry_after("a", now=1059.5) == 1
    # A per-call (cluster share) limit counts from that many hits back.
    assert counter.retry_after("a", now=1020.0, limit=1) == 50
    assert counter.retry_after("unknown", now=1020.0) == 1


# ─── Space page ───────────────────────────────────────────────────────


async def test_space_page_renders_connect_cta(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-deep",
            owning_instance="o.home",
            name="Deep Link Space",
            description="about",
            accent_color="#112233",
            status="active",
        )
    )
    resp = await client.get("/spaces/sp-deep")
    assert resp.status_code == 200
    text = resp.text
    # The CTA sends a visitor to this server's landing page, where the
    # pairing code lives. It used to be an ``sh://join-space/…`` URL — a
    # scheme no client has ever registered, so the button did nothing
    # anywhere. A space page has no invite code to hand over; an
    # owner-minted ``/join/{token}`` link is the surface that does.
    assert "sh://" not in text
    assert '<a class="cta" href="/">Connect your Social Home</a>' in text
    assert 'property="og:title"' in text


async def test_space_page_renders_icon_and_brand_colors(client):
    """The per-space page renders the icon avatar + the space's real theme
    colours (primary), so the GFS page reflects the space's brand."""
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o2.home",
            display_name="O2",
            public_key="bb" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-brand",
            owning_instance="o2.home",
            name="Branded",
            description="about",
            cover_url="data:image/webp;base64,Y292ZXI=",
            icon_url="data:image/webp;base64,aWNvbg==",
            accent_color="#445566",
            primary_color="#112233",
            status="active",
        )
    )
    resp = await client.get("/spaces/sp-brand")
    assert resp.status_code == 200
    text = resp.text
    assert 'class="space-avatar"' in text
    assert "data:image/webp;base64,aWNvbg==" in text  # icon
    assert "data:image/webp;base64,Y292ZXI=" in text  # cover
    assert "#112233" in text  # primary colour applied to --primary


async def test_space_page_404_for_pending_or_banned(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="sp-pending",
            owning_instance="o.home",
            name="Pending",
            status="pending",
        )
    )
    resp = await client.get("/spaces/sp-pending")
    assert resp.status_code == 404


# ─── Invite page ──────────────────────────────────────────────────────


async def test_invite_page_known_token(client):
    app = client._app
    fed_repo = app[gfs_fed_repo_key]
    admin_repo = app[gfs_admin_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(
            space_id="inv-sp",
            owning_instance="o.home",
            name="Invite Me",
            accent_color="#aabbcc",
            status="active",
        )
    )
    # Seed a valid invite-token row.
    await admin_repo._db.enqueue(
        "INSERT INTO gfs_invite_tokens(gfs_token, space_id, "
        "source_instance_id, blob, expires_at) VALUES(?, ?, ?, ?, ?)",
        (
            "invtok-1",
            "inv-sp",
            "o.home",
            "eyJ0b2tlbiI6ICJ4In0",
            int(time.time()) + 3600,
        ),
    )
    resp = await client.get("/join/invtok-1")
    assert resp.status_code == 200
    text = resp.text
    assert "Invite Me" in text
    # The page hands over the opaque blob as the code the SPA decodes. The
    # ``sh://gfs-invite/…`` URL it used to render was a dead scheme. Full
    # coverage of the mint/serve/revoke flow is in ``test_invites.py``.
    assert "socialhome://invite#eyJ0b2tlbiI6ICJ4In0" in text
    assert "sh://" not in text


#: A §D2b invite blob of realistic size (~860 base64url characters: token,
#: space id + name, issuer id, two public keys, a signature, the GFS url,
#: expiry). Its full code made a version-24 QR nobody could scan.
_REAL_SIZE_BLOB = "eyJ0b2tlbiI6" + "A" * 850


def _qr_version(data_uri: str) -> int:
    """The QR version of a ``public._render_qr_png_data_uri`` PNG, read off
    the image: ``box_size=8``, ``border=2`` → ``(modules + 4) * 8`` px."""
    png = base64.b64decode(data_uri.split(",", 1)[1])
    width, height = Image.open(io.BytesIO(png)).size
    assert width == height
    modules = width // 8 - 4
    return (modules - 17) // 4


async def test_invite_page_qr_is_the_short_link_not_the_code(client, monkeypatch):
    """Regression: the QR carried the whole ``socialhome://invite#…`` code
    (version 24, 113 × 113 modules at 180 px — unreadable from a screen, and
    a scheme a phone camera can't open). It carries ``{base_url}/join/{token}``
    now; the code stays on the page as copyable text."""
    app = client._app
    await app[gfs_fed_repo_key].upsert_instance(
        ClientInstance(
            instance_id="o.home",
            display_name="O",
            public_key="aa" * 32,
            status="active",
        )
    )
    await app[gfs_fed_repo_key].upsert_space(
        GlobalSpace(
            space_id="inv-sp", owning_instance="o.home", name="Q", status="active"
        )
    )
    await app[gfs_admin_repo_key]._db.enqueue(
        "INSERT INTO gfs_invite_tokens(gfs_token, space_id, "
        "source_instance_id, blob, expires_at) VALUES(?, ?, ?, ?, ?)",
        ("invtok-qr", "inv-sp", "o.home", _REAL_SIZE_BLOB, int(time.time()) + 3600),
    )
    seen: list[str] = []
    real = public._render_qr_png_data_uri

    async def spy(payload: str) -> str:
        seen.append(payload)
        return await real(payload)

    monkeypatch.setattr(public, "_render_qr_png_data_uri", spy)
    resp = await client.get("/join/invtok-qr")
    assert resp.status_code == 200
    text = resp.text
    assert seen == ["http://gfs.test/join/invtok-qr"]
    assert f"socialhome://invite#{_REAL_SIZE_BLOB}" in text
    qr = re.search(r'<img class="qr" src="(data:image/png;base64,[^"]+)"', text)
    assert qr is not None
    assert _qr_version(qr.group(1)) <= 6


async def test_invite_page_unknown_token_404(client):
    resp = await client.get("/join/no-such-token")
    assert resp.status_code == 404


# ─── Pairing tokens: one fresh code per view (spec §24.7.4) ────────────

_PAIR_TOKEN_RE = re.compile(r'data-pair-token="([^"]+)"')


def _pair_token(text: str) -> str | None:
    m = _PAIR_TOKEN_RE.search(text)
    return m.group(1) if m else None


async def test_every_landing_view_from_one_address_gets_its_own_code(client):
    """Regression (community event): one token per address per 30 s left
    everyone else behind the same NAT — and anyone who reloaded or opened a
    category tab — with the literal token ``please-wait``, which the GFS
    then refused at ``/gfs/register``. Every view now mints a real,
    single-use code of its own."""
    tokens = []
    for _ in range(10):
        resp = await client.get("/")
        assert resp.status_code == 200
        text = resp.text
        assert "please-wait" not in text
        tokens.append(_pair_token(text))
    assert None not in tokens
    assert len(set(tokens)) == 10
    # Each one is a real token the GFS will accept (two neighbours on the
    # same network, each with their own code).
    for i, token in enumerate(tokens[:2]):
        reg = await client.post("/gfs/register", json=_register_body(token, f"n{i}"))
        assert reg.status_code == 200, reg.text


async def test_landing_says_so_when_the_address_has_too_many_live_codes(
    client, monkeypatch
):
    """At the per-address cap of LIVE codes the page says so honestly — no
    QR, no code, and never a fake token."""
    monkeypatch.setattr(public, "PAIR_TOKEN_MAX_LIVE_PER_CLIENT", 3)
    for _ in range(3):
        assert _pair_token((await client.get("/")).text) is not None
    resp = await client.get("/")
    assert resp.status_code == 200
    text = resp.text
    assert _pair_token(text) is None
    assert "please-wait" not in text
    assert "socialhome://gfs-pair/" not in text
    assert "Pairing QR" not in text
    assert "Too many pairing codes from your network right now" in text
    # The rest of the page still renders.
    assert "Connect your Social Home" in text
    # Another address is unaffected.
    other = await client.get("/", headers={"X-Forwarded-For": "198.51.100.77"})
    assert _pair_token(other.text) is not None


async def test_a_used_code_frees_its_slot(client, monkeypatch):
    """The cap counts LIVE codes: one registered with frees its place."""
    monkeypatch.setattr(public, "PAIR_TOKEN_MAX_LIVE_PER_CLIENT", 1)
    token = _pair_token((await client.get("/")).text)
    assert _pair_token((await client.get("/")).text) is None
    reg = await client.post("/gfs/register", json=_register_body(token, "used"))
    assert reg.status_code == 200
    assert _pair_token((await client.get("/")).text) is not None


async def test_landing_says_so_when_the_server_has_too_many_live_codes(
    client, monkeypatch
):
    """Past its guaranteed few, an address is held to the server-wide cap —
    and the page then blames this GFS, not the visitor's network."""
    monkeypatch.setattr(public, "PAIR_TOKEN_MAX_LIVE_TOTAL", 2)
    monkeypatch.setattr(public, "PAIR_TOKEN_GUARANTEED_PER_CLIENT", 1)
    for n in (1, 2):
        resp = await client.get("/", headers={"X-Forwarded-For": f"198.51.100.{n}"})
        assert _pair_token(resp.text) is not None
    # 198.51.100.1 already holds its guaranteed one: the full server says no.
    resp = await client.get("/", headers={"X-Forwarded-For": "198.51.100.1"})
    text = resp.text
    assert _pair_token(text) is None
    assert "please-wait" not in text
    assert "This GFS is handing out too many pairing codes right now" in text
    assert "from your network" not in text


async def test_a_full_server_still_gives_a_fresh_address_a_code(client, monkeypatch):
    """A few heavy sources filling the server-wide cap must not deny every
    other visitor a code: an address holding fewer than its guaranteed few
    always gets one."""
    monkeypatch.setattr(public, "PAIR_TOKEN_MAX_LIVE_TOTAL", 3)
    for _ in range(5):
        await client.get("/", headers={"X-Forwarded-For": "203.0.113.66"})
    for n in range(1, 4):
        resp = await client.get("/", headers={"X-Forwarded-For": f"198.51.100.{n}"})
        assert _pair_token(resp.text) is not None


# ─── Pairing-code copy/paste fallback (socialhome:// scheme) ──────────


async def test_landing_renders_socialhome_pair_code(client):
    """The landing page renders a ``socialhome://gfs-pair/{base_url}
    ?token={token}`` pairing code in a ``<code>`` element next to the
    QR, plus a Copy-code button. Replaces the old ``sh://`` scheme
    that the SPA doesn't recognise."""
    resp = await client.get("/")
    assert resp.status_code == 200
    text = resp.text
    # New scheme present in the rendered HTML.
    assert "socialhome://gfs-pair/http://gfs.test?token=" in text
    # Old scheme is gone — operators who script against the landing
    # shouldn't get away with two parallel formats.
    assert "sh://gfs-pair" not in text
    # Copy button + the code id the inline JS shim wires to.
    assert 'id="pair-code"' in text
    assert 'id="copy-pair-btn"' in text


async def test_landing_pair_code_carries_token_in_data_attr(client):
    """The code element carries ``data-pair-token`` for tests + the
    inline JS shim — so screen-scraper tooling can extract the raw
    token without parsing the full URL."""
    resp = await client.get("/")
    text = resp.text
    assert "data-pair-token=" in text


# ─── Client-IP resolution / trusted proxies ──────────────────────────


def _fake_request(peer: str, xff: str | None | list[str] = None):
    """Minimal stand-in for ``web.Request`` — headers + peer address.

    *xff* as a list sends one ``X-Forwarded-For`` line per entry.
    """
    lines = [] if xff is None else [xff] if isinstance(xff, str) else xff
    headers = Headers([("X-Forwarded-For", line) for line in lines])
    return SimpleNamespace(
        headers=headers, remote_address=SimpleNamespace(host=peer, port=40000)
    )


def test_client_ip_ignores_forwarded_for_from_untrusted_peer():
    """A direct internet peer can rotate ``X-Forwarded-For`` freely — believing
    it would let one attacker mint an unlimited number of rate-limit buckets."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    assert resolve(_fake_request("203.0.113.9", "1.2.3.4")) == "203.0.113.9"


def test_client_ip_uses_the_last_entry_across_forwarded_for_lines():
    """Two ``X-Forwarded-For`` lines: the proxy appends to the last one, so
    a client-sent second line must not choose the address."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    req = _fake_request("127.0.0.1", ["9.9.9.9", "198.51.100.7"])
    assert resolve(req) == "198.51.100.7"
    req = _fake_request("127.0.0.1", ["9.9.9.9, 1.1.1.1", "198.51.100.8, 203.0.113.4"])
    assert resolve(req) == "203.0.113.4"


def test_client_ip_uses_last_forwarded_entry_from_trusted_peer():
    """Behind a trusted proxy the LAST entry is the one that proxy appended —
    every entry to its left was supplied by the client and is forgeable."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    req = _fake_request("127.0.0.1", "9.9.9.9, 198.51.100.7")
    assert resolve(req) == "198.51.100.7"


def test_client_ip_ignores_client_supplied_forwarded_prefix():
    """A client that pre-seeds its own ``X-Forwarded-For`` before hitting a
    trusted proxy gains nothing: the proxy appends the real peer, and the last
    entry wins."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    a = resolve(_fake_request("127.0.0.1", "evil, 198.51.100.7"))
    b = resolve(_fake_request("127.0.0.1", "other, other2, 198.51.100.7"))
    assert a == b == "198.51.100.7"


def test_client_ip_default_trusts_private_and_loopback_peers():
    """Docker / reverse-proxy deployments (proxy on the same host or private
    network) keep per-client limiting with no configuration."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    for peer in ("127.0.0.1", "10.1.2.3", "172.16.4.5", "192.168.1.1", "::1"):
        assert resolve(_fake_request(peer, "1.2.3.4")) == "1.2.3.4", peer
    assert resolve(_fake_request("fd00::1", "1.2.3.4")) == "1.2.3.4"


def test_client_ip_empty_trusted_list_never_honours_forwarded_for():
    """``trusted_proxies = []`` is the internet-facing posture."""
    resolve = ClientIpResolver(())
    assert resolve(_fake_request("127.0.0.1", "1.2.3.4")) == "127.0.0.1"


def test_client_ip_honours_an_explicitly_configured_proxy():
    resolve = ClientIpResolver(("198.51.100.0/24",))
    assert resolve(_fake_request("198.51.100.1", "1.2.3.4")) == "1.2.3.4"
    assert resolve(_fake_request("203.0.113.1", "1.2.3.4")) == "203.0.113.1"


def test_client_ip_falls_back_to_peer_on_garbage_forwarded_for():
    """A malformed last entry is not an IP — fall back to the real peer rather
    than tracking an attacker-chosen string."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    assert resolve(_fake_request("127.0.0.1", "not-an-ip")) == "127.0.0.1"
    assert resolve(_fake_request("127.0.0.1", "")) == "127.0.0.1"


def test_client_ip_without_a_peer_address_is_unknown():
    req = SimpleNamespace(headers={}, remote_address=SimpleNamespace(host="", port=0))
    assert ClientIpResolver(DEFAULT_TRUSTED_PROXIES)(req) == "unknown"


def test_client_ip_unmaps_ipv4_mapped_loopback_peer():
    """A dual-stack listener reports a local proxy as ``::ffff:127.0.0.1``.
    Without unmapping that is an unrecognised IPv6 address, the proxy is not
    trusted, ``X-Forwarded-For`` is ignored — and EVERY client behind that
    proxy shares one bucket, so the whole deployment 429s after one client's
    quota."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    assert resolve(_fake_request("::ffff:127.0.0.1", "1.2.3.4")) == "1.2.3.4"
    assert resolve(_fake_request("::ffff:10.0.0.5", "1.2.3.4")) == "1.2.3.4"


def test_client_ip_unmaps_ipv4_mapped_untrusted_peer_to_one_bucket():
    """``::ffff:203.0.113.9`` and ``203.0.113.9`` are the SAME host — they must
    share a rate-limit bucket, or an attacker doubles its quota by switching
    address family."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    assert resolve(_fake_request("::ffff:203.0.113.9")) == "203.0.113.9"
    assert resolve(_fake_request("203.0.113.9")) == "203.0.113.9"


def test_client_ip_unmaps_ipv4_mapped_forwarded_entry():
    """A proxy that appends ``::ffff:198.51.100.7`` keys the same bucket as one
    that appends the dotted-quad form."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    mapped = resolve(_fake_request("127.0.0.1", "::ffff:198.51.100.7"))
    plain = resolve(_fake_request("127.0.0.1", "198.51.100.7"))
    assert mapped == plain == "198.51.100.7"


def test_client_ip_strips_an_ipv6_zone_from_a_forwarded_entry():
    """``2001:db8::1%eth0`` is the same host as ``2001:db8::1`` — the zone is a
    local interface label, not part of the address. ``_peer_ip`` already
    stripped it; the forwarded branch did not, so every zone spelling minted a
    fresh rate-limit bucket for one source."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    plain = resolve(_fake_request("127.0.0.1", "2001:db8::1"))
    assert plain == "2001:db8::1"
    for zone in ("eth0", "1", "A" * 4096):
        assert resolve(_fake_request("127.0.0.1", f"2001:db8::1%{zone}")) == plain


def test_client_ip_key_length_is_bounded_by_the_address_not_the_zone():
    """An unbounded zone string must not grow the bucket KEY — otherwise one
    source both multiplies buckets and inflates each one's memory cost."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    key = resolve(_fake_request("127.0.0.1", "2001:db8::1%" + "z" * 10_000))
    assert len(key) < 64


def test_client_ip_resolver_parses_cidrs_once():
    """The middleware must not re-parse CIDRs per request."""
    resolve = ClientIpResolver(("10.0.0.0/8", "bogus-entry"))
    # The bogus entry is dropped at construction, not re-evaluated per call.
    assert resolve(_fake_request("10.0.0.5", "1.2.3.4")) == "1.2.3.4"
    assert resolve(_fake_request("203.0.113.5", "1.2.3.4")) == "203.0.113.5"


# ─── Rate-limit counter bounds ───────────────────────────────────────


def test_rate_limit_counter_is_bounded():
    """The counter key is attacker-influenced (one bucket per source IP), so
    an unbounded dict is a slow memory exhaustion."""
    counter = SlidingWindowCounter(limit=5)
    for i in range(20_000):
        counter.allow(f"198.51.{i // 256 % 256}.{i % 256}:{i}")
    assert len(counter) <= RATE_LIMIT_MAX_TRACKED_IPS


def test_rate_limit_counter_reports_its_limit():
    """``limit`` is the constructor's, whatever a call overrides it with."""
    counter = SlidingWindowCounter(limit=7)
    assert counter.limit == 7
    assert counter.allow("a", limit=1)
    assert not counter.allow("a", limit=1)
    assert counter.limit == 7


def test_rate_limit_counter_drops_expired_hits():
    """A key whose window has rolled over starts fresh rather than growing."""
    counter = SlidingWindowCounter(limit=2)
    assert counter.allow("a", now=1000.0)
    assert counter.allow("a", now=1000.1)
    assert not counter.allow("a", now=1000.2)
    # 61 s later the window has rolled over.
    assert counter.allow("a", now=1061.0)


def test_rate_limit_counter_takes_a_longer_window():
    """A budget counted over an hour (the GFS's queued-reaction budget,
    v_68) keeps its hits for that long."""
    counter = SlidingWindowCounter(limit=1, window_s=3600.0)
    assert counter.allow("a", now=1000.0)
    assert not counter.allow("a", now=1061.0)
    assert counter.exhausted("a", now=4599.0)
    assert counter.allow("a", now=4601.0)


def test_rate_limit_counter_exhausted_is_a_read_only_peek():
    """``exhausted`` answers "would the next hit be refused?" without
    recording a hit or refreshing the key's recency."""
    counter = SlidingWindowCounter(limit=2, max_keys=2)
    assert not counter.exhausted("a", now=1000.0)
    assert "a" not in counter
    counter.allow("a", now=1000.0)
    assert not counter.exhausted("a", now=1000.1)
    counter.allow("a", now=1000.2)
    assert counter.exhausted("a", now=1000.3)
    # Peeking repeatedly never adds hits — the window still rolls over.
    for _ in range(10):
        counter.exhausted("a", now=1030.0)
    assert not counter.exhausted("a", now=1061.0)
    # And never refreshes recency: "a" is still the oldest, evicted first.
    counter.allow("b", now=1001.0)
    counter.exhausted("a", now=1002.0)
    counter.allow("c", now=1003.0)
    assert "a" not in counter


def test_rate_limit_counter_evicts_least_recent_first():
    counter = SlidingWindowCounter(limit=5, max_keys=3)
    for key in ("a", "b", "c"):
        counter.allow(key, now=1000.0)
    counter.allow("a", now=1000.5)  # refresh recency of "a"
    counter.allow("d", now=1001.0)
    assert len(counter) == 3
    assert "b" not in counter


async def test_publish_limiter_cannot_be_bypassed_by_spoofed_forwarded_for(
    tmp_dir,
):
    """The end-to-end bypass: an internet-facing GFS (no trusted proxies) must
    shed a flood even when every request carries a fresh ``X-Forwarded-For``."""
    cfg = replace(_config(tmp_dir), trusted_proxies=())
    app = create_gfs_app(cfg)
    async with AsyncTestClient(app) as tc:
        body = {
            "channel_id": "0f" * 16,
            "payload": "x",
        }
        statuses = []
        for i in range(PUBLISH_MAX_PER_MINUTE + 5):
            resp = await tc.post(
                "/gfs/channels/publish-anon",
                json=body,
                headers={"X-Forwarded-For": f"10.9.{i // 256}.{i % 256}"},
            )
            statuses.append(resp.status_code)
        assert 429 in statuses
        assert statuses[-1] == 429


async def test_publish_limiter_buckets_per_client_behind_a_trusted_proxy(
    tmp_dir,
):
    """With the loopback AsyncTestServer peer trusted, each distinct LAST entry is
    its own bucket — a real reverse-proxy deployment keeps per-client limits."""
    app = create_gfs_app(_config(tmp_dir))
    async with AsyncTestClient(app) as tc:
        body = {
            "channel_id": "0f" * 16,
            "payload": "x",
        }
        for _ in range(PUBLISH_MAX_PER_MINUTE):
            resp = await tc.post(
                "/gfs/channels/publish-anon",
                json=body,
                headers={"X-Forwarded-For": "198.51.100.1"},
            )
            assert resp.status_code != 429
        # Same client → shed.
        resp = await tc.post(
            "/gfs/channels/publish-anon",
            json=body,
            headers={"X-Forwarded-For": "198.51.100.1"},
        )
        assert resp.status_code == 429
        # A DIFFERENT client behind the same proxy is unaffected.
        resp = await tc.post(
            "/gfs/channels/publish-anon",
            json=body,
            headers={"X-Forwarded-For": "198.51.100.2"},
        )
        assert resp.status_code != 429
        # A client-supplied prefix does not buy a fresh bucket — the proxy's
        # appended last entry is what counts.
        resp = await tc.post(
            "/gfs/channels/publish-anon",
            json=body,
            headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.1"},
        )
        assert resp.status_code == 429


def test_resolver_bucket_collapses_ipv6_to_its_64():
    """The rate-limit key for an IPv6 client is its /64 — one subscriber
    holds the whole prefix and could otherwise rotate past every limit."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    a = resolve.bucket(_fake_request("127.0.0.1", "2001:db8:5:6::1"))
    b = resolve.bucket(_fake_request("127.0.0.1", "2001:db8:5:6:dead:beef::9"))
    c = resolve.bucket(_fake_request("127.0.0.1", "2001:db8:5:7::1"))
    assert a == b == "2001:db8:5:6::/64"
    assert c != a


def test_resolver_bucket_leaves_ipv4_and_unmaps_mapped():
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    assert resolve.bucket(_fake_request("203.0.113.9", None)) == "203.0.113.9"
    assert (
        resolve.bucket(_fake_request("127.0.0.1", "::ffff:198.51.100.7"))
        == "198.51.100.7"
    )


def test_resolver_call_still_returns_the_full_address():
    """The audit trail (``admin_ip``) keeps the exact client address — only
    the rate-limit key is coarsened."""
    resolve = ClientIpResolver(DEFAULT_TRUSTED_PROXIES)
    assert resolve(_fake_request("127.0.0.1", "2001:db8:5:6::1")) == "2001:db8:5:6::1"


@pytest.mark.security
async def test_publish_limiter_buckets_ipv6_clients_by_64(tmp_dir):
    """Rotating through a /64 behind a trusted proxy hits ONE bucket; a
    different /64 keeps its own budget."""
    app = create_gfs_app(_config(tmp_dir))
    async with AsyncTestClient(app) as tc:
        body = {
            "channel_id": "0f" * 16,
            "payload": "x",
        }
        statuses = []
        for i in range(PUBLISH_MAX_PER_MINUTE + 1):
            resp = await tc.post(
                "/gfs/channels/publish-anon",
                json=body,
                headers={"X-Forwarded-For": f"2001:db8:9:9::{i + 1:x}"},
            )
            statuses.append(resp.status_code)
        assert 429 not in statuses[:-1]
        assert statuses[-1] == 429
        resp = await tc.post(
            "/gfs/channels/publish-anon",
            json=body,
            headers={"X-Forwarded-For": "2001:db8:9:a::1"},
        )
        assert resp.status_code != 429


# ─── Strict CSP on every public page ──────────────────────────────────


async def _seed_listed_space(app, **space) -> None:
    fed_repo = app[gfs_fed_repo_key]
    await fed_repo.upsert_instance(
        ClientInstance(
            instance_id="csp.home",
            display_name="CSP",
            public_key="cc" * 32,
            status="active",
        )
    )
    await fed_repo.upsert_space(
        GlobalSpace(owning_instance="csp.home", status="active", **space)
    )


async def test_landing_has_strict_csp(client):
    await _seed_listed_space(
        client._app, space_id="sp-csp", name="CSP", accent_color="#123456"
    )
    resp = await client.get("/")
    text = resp.text
    assert resp.status_code == 200
    assert "sp-csp" in text
    assert_strict_public_page(resp, text)


async def test_landing_space_accent_survives_without_style_attribute(client):
    """The per-card accent moved from ``style=`` into the hashed ``<style>``."""
    await _seed_listed_space(
        client._app, space_id="sp-acc", name="Acc", accent_color="#a1b2c3"
    )
    text = (await client.get("/")).text
    assert "border-left: 6px solid #a1b2c3" in text


async def test_space_page_has_strict_csp(client):
    await _seed_listed_space(
        client._app,
        space_id="sp-csp2",
        name="CSP2",
        about_markdown="# Hi\n\n**bold** <script>alert(1)</script>",
        cover_url="data:image/webp;base64,Y292ZXI=",
        icon_url="data:image/webp;base64,aWNvbg==",
        primary_color="#112233",
    )
    resp = await client.get("/spaces/sp-csp2")
    text = resp.text
    assert resp.status_code == 200
    assert_strict_public_page(resp, text)


@pytest.mark.parametrize(
    "evil",
    [
        "red;} body{background:url(https://evil.example/t)} a{",
        "#123456</style><script>alert(1)</script>",
        "expression(alert(1))",
    ],
)
async def test_space_colours_must_be_hex(client, evil):
    """Owner-supplied colours land inside a hashed ``<style>``; anything that
    is not a plain hex colour falls back to the default, so it can't smuggle
    CSS (a tracking ``url()``) in under the hash."""
    await _seed_listed_space(
        client._app,
        space_id="sp-evil",
        name="Evil",
        accent_color=evil,
        primary_color=evil,
    )
    for path in ("/", "/spaces/sp-evil"):
        resp = await client.get(path)
        text = resp.text
        assert "evil.example" not in text
        assert "expression(" not in text
        assert "alert(1)" not in text
        assert_strict_public_page(resp, text)


async def _seed_invite(app, token: str = "invtok-csp") -> None:
    await _seed_listed_space(
        app, space_id="inv-csp", name="Inv", accent_color="#aabbcc"
    )
    await app[gfs_admin_repo_key]._db.enqueue(
        "INSERT INTO gfs_invite_tokens(gfs_token, space_id, "
        "source_instance_id, blob, expires_at) VALUES(?, ?, ?, ?, ?)",
        (token, "inv-csp", "csp.home", "eyJ0IjoieCJ9", int(time.time()) + 3600),
    )


async def test_invite_page_has_strict_csp(client):
    await _seed_invite(client._app)
    resp = await client.get("/join/invtok-csp")
    text = resp.text
    assert resp.status_code == 200
    assert_strict_public_page(resp, text)


async def test_dead_invite_page_has_strict_csp(client):
    resp = await client.get("/join/no-such-token")
    text = resp.text
    assert resp.status_code == 404
    assert_strict_public_page(resp, text)


async def test_copy_buttons_load_the_static_script(client):
    """The copy button is wired by ``/static/copy_button.js`` (``script-src
    'self'``), not an inline script — on the landing and the invite page."""
    await _seed_invite(client._app)
    for path in ("/", "/join/invtok-csp"):
        text = (await client.get(path)).text
        assert 'src="/static/copy_button.js"' in text
        assert "data-copy-target=" in text
    js = await client.get("/static/copy_button.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["Content-Type"]
    body = js.text
    assert "data-copy-target" in body
    assert "clipboard" in body


async def test_landing_header_image_is_same_origin(client):
    """``img-src 'self'`` must cover the operator's header image whatever
    ``base_url`` says (a proxy may serve the page under another host), so
    the src is root-relative."""
    await client._app[gfs_admin_repo_key].set_config("header_image_file", "hero.webp")
    resp = await client.get("/")
    text = resp.text
    assert 'src="/media/hero.webp"' in text
    assert "http://gfs.test/media/" not in text
    assert_strict_public_page(resp, text)


# ─── Cluster share of the public limits (#1107 residual) ─────────────


def test_rate_limit_counter_takes_a_per_call_limit():
    counter = SlidingWindowCounter(limit=10)
    assert counter.allow("a", now=1000.0, limit=2)
    assert counter.allow("a", now=1000.1, limit=2)
    assert not counter.allow("a", now=1000.2, limit=2)
    assert counter.allow("a", now=1000.3)  # the constructor's 10


@pytest.mark.parametrize(
    ("limit", "nodes", "share"),
    [(30, 1, 30), (30, 4, 8), (20, 4, 5), (30, 0, 30), (1, 4, 1), (20, 3, 7)],
)
def test_node_share_splits_a_cluster_wide_budget(limit, nodes, share):
    """Round-robin spreads a client's requests over the live nodes, so each
    node allows its share: the cluster-wide budget stays ~*limit*."""
    assert node_share(limit, nodes) == share


async def test_the_listing_limit_is_shared_across_live_nodes(tmp_dir, monkeypatch):
    """With four live nodes a client gets a quarter of the budget here."""
    monkeypatch.setattr(ClusterService, "live_node_count", lambda self: 4)
    app = create_gfs_app(
        GfsConfig(host="127.0.0.1", port=0, base_url="", data_dir=str(tmp_dir))
    )
    tc = AsyncTestClient(app)
    await tc.start()
    try:
        share = node_share(LISTING_MAX_PER_MINUTE, 4)
        statuses = [
            (await tc.get("/gfs/pages/spaces/nope")).status_code
            for _ in range(share + 1)
        ]
        assert statuses[:share] == [404] * share
        assert statuses[share] == 429
    finally:
        await tc.close()
