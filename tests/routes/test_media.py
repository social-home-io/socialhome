"""Tests for socialhome.routes.media — including signed-URL auth."""

import io
import pathlib
from types import SimpleNamespace

import pytest
from PIL import Image

# Registers the HEIF opener, so ``_picture("HEIF")`` can write one.
import socialhome.media.image_processor  # noqa: F401
from socialhome.app_keys import (
    config_key,
    db_key,
    gallery_service_key,
    media_signer_key,
    profile_picture_repo_key,
    space_crypto_service_key,
    space_media_gfs_fetcher_key,
    space_media_wanted_key,
)
from socialhome.csp import MEDIA_CSP, PLAYABLE_MEDIA_CSP
from socialhome.domain.gfs_space_media import space_media_address
from socialhome.http_server import PAUSED_WRITE_TIMEOUT_S
from socialhome.routes.media import MediaServeView
from socialhome.services.inbound_media_store import gfs_space_media_name
from socialhome.services.space_media_gfs_fetcher import SpaceMediaGfsFetcher
from socialhome.space_media_seal import (
    SPACE_MEDIA_SUITE_AESGCM256_PADDED,
    seal_space_media,
)

from .conftest import _auth


@pytest.fixture
async def media_file(client):
    """Drop a tiny WebP-shaped blob into the media dir under a known
    filename so ``GET /api/media/<name>`` can stream it back.

    Returns the canonical (unsigned) URL.
    """
    cfg = client.app[config_key]
    media_dir = pathlib.Path(cfg.media_path)
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "abc.webp").write_bytes(b"\x52\x49\x46\x46\x00\x00\x00\x00WEBPVP8 ")
    return "/api/media/abc.webp"


async def test_get_nonexistent_media_404(client):
    """GET /api/media/nonexistent returns 404 when authed."""
    r = await client.get("/api/media/nonexistent.webp", headers=_auth(client._tok))
    assert r.status_code == 404


async def test_get_with_bearer_token_succeeds(write_timeouts, client, media_file):
    """Bearer auth still works for media — fetch() callers rely on it."""
    r = await client.get(media_file, headers=_auth(client._tok))
    assert r.status_code == 200
    body = r.content
    assert body.startswith(b"\x52\x49\x46\x46")  # "RIFF"
    assert PAUSED_WRITE_TIMEOUT_S in write_timeouts


async def test_get_with_valid_signature_succeeds(client, media_file):
    """Signed URL authenticates without any Authorization header — this
    is the path browsers use for ``<img src>`` etc."""
    signer = client.app[media_signer_key]
    signed = signer.sign(media_file)
    r = await client.get(signed)  # no Authorization header
    assert r.status_code == 200


async def test_get_with_tampered_signature_401(client, media_file):
    """Flipping a single character of the sig causes auth to fail."""
    signer = client.app[media_signer_key]
    signed = signer.sign(media_file)
    # Mutate the last char of the sig so HMAC compare fails.
    if signed.endswith("A"):
        tampered = signed[:-1] + "B"
    else:
        tampered = signed[:-1] + "A"
    r = await client.get(tampered)
    assert r.status_code == 401


async def test_get_with_expired_signature_401(client, media_file):
    """A URL whose ``exp`` is in the past returns 401."""
    signer = client.app[media_signer_key]
    # Sign with a 1-second TTL using ``now`` far in the past.
    signed = signer.sign(media_file, ttl=1, now=1)
    r = await client.get(signed)
    assert r.status_code == 401


async def test_get_without_any_auth_401(client, media_file):
    """Plain canonical URL with no auth headers and no sig → 401."""
    r = await client.get(media_file)
    assert r.status_code == 401


async def _upload_file(
    client,
    *,
    filename: str,
    body: bytes,
    content_type: str = "application/octet-stream",
):
    """Issue a multipart POST to ``/api/media/upload``.

    Tiny stdlib-shaped multipart so the upload tests don't pull in
    extra deps. Returns the raw response.
    """
    boundary = "----test-boundary"
    parts = [
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"'.encode(),
        f"Content-Type: {content_type}".encode(),
        b"",
        body,
        f"--{boundary}--".encode(),
        b"",
    ]
    payload = b"\r\n".join(parts)
    return await client.post(
        "/api/media/upload",
        content=payload,
        headers={
            **_auth(client._tok),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )


async def test_upload_file_passthrough_pdf(client):
    """A PDF takes the file-passthrough branch and lands under media."""
    pdf_bytes = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n" + b"x" * 200
    r = await _upload_file(
        client,
        filename="invoice.pdf",
        body=pdf_bytes,
        content_type="application/pdf",
    )
    assert r.status_code == 201
    body = r.json()
    # ``url`` shape is ``api/media/<hex>.pdf`` — verify extension
    # preservation + sanitised hex filename.
    assert body["url"].startswith("api/media/")
    assert body["filename"].endswith(".pdf")
    # The bytes round-trip verbatim — no transcoding for files.
    cfg = client.app[config_key]
    stored = pathlib.Path(cfg.media_path) / body["filename"]
    assert stored.read_bytes() == pdf_bytes


async def test_upload_file_rejects_executable_ext(client):
    """``.exe`` (and other native-execute extensions) get a 422."""
    r = await _upload_file(
        client,
        filename="malware.exe",
        body=b"MZ\x90" + b"\x00" * 50,
        content_type="application/x-msdownload",
    )
    assert r.status_code == 422


async def test_upload_file_rejects_too_large(client):
    """Bytes above ``FILE_MAX_UPLOAD_BYTES`` return 413."""
    from socialhome.domain.media_constraints import FILE_MAX_UPLOAD_BYTES

    too_big = b"x" * (FILE_MAX_UPLOAD_BYTES + 1)
    r = await _upload_file(
        client,
        filename="huge.bin",
        body=too_big,
        content_type="application/octet-stream",
    )
    assert r.status_code == 413


async def test_upload_image_still_transcodes(client):
    """Sanity: the image path still runs through ImageProcessor.

    A real WebP from Pillow round-trips to a UUID ``.webp`` name
    so the image branch isn't accidentally diverted to the file
    passthrough.
    """
    import io

    from PIL import Image

    img = Image.new("RGB", (16, 16), color=(80, 200, 120))
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=82)
    r = await _upload_file(
        client,
        filename="hello.webp",
        body=buf.getvalue(),
        content_type="image/webp",
    )
    assert r.status_code == 201
    body = r.json()
    assert body["filename"].endswith(".webp")


def _picture(fmt: str, size: tuple[int, int] = (40, 80)) -> bytes:
    """A real ``fmt`` picture (portrait), as a phone would send it."""
    buf = io.BytesIO()
    Image.new("RGB", size, color=(200, 120, 40)).save(buf, format=fmt)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("filename", "content_type", "fmt"),
    [
        # A phone picker hands over a content URI: no extension, a
        # generic type. The picture is still a picture.
        ("1000012345", "application/octet-stream", "JPEG"),
        ("IMG_0001", "", "PNG"),
        # HEIF under its other name (Android saves ``.heif``).
        ("photo.heif", "image/heif", "HEIF"),
        ("photo.heif", "application/octet-stream", "HEIF"),
        ("photo", "application/octet-stream", "HEIF"),
    ],
)
async def test_upload_picture_with_unknown_type_is_converted(
    client, filename, content_type, fmt
):
    """A picture is converted to WebP whatever type or name the browser
    gave it — never stored as the original (full size, a format such as
    HEIF a browser can't show). Found on calendar covers, which upload
    through this route."""
    r = await _upload_file(
        client, filename=filename, body=_picture(fmt), content_type=content_type
    )
    assert r.status_code == 201
    body = r.json()
    assert body["filename"].endswith(".webp")
    stored = pathlib.Path(client.app[config_key].media_path) / body["filename"]
    with Image.open(stored) as img:
        assert img.format == "WEBP"
        assert img.size == (40, 80)


async def test_upload_unknown_iso_media_file_is_not_taken_for_a_picture(client):
    """An MP4-style ``ftyp`` box that isn't a HEIF brand stays a file."""
    body = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
    r = await _upload_file(
        client, filename="clip", body=body, content_type="application/octet-stream"
    )
    assert r.status_code == 201
    assert not r.json()["filename"].endswith(".webp")


async def test_upload_file_extension_sanitised(client):
    """An odd-case extension lands as a sanitised UUID name."""
    r = await _upload_file(
        client,
        filename="weird name.TAR.GZ",
        body=b"\x1f\x8b\x08" + b"\x00" * 100,
        content_type="application/gzip",
    )
    assert r.status_code == 201
    body = r.json()
    # Extension picked from the original (lowercased, alnum-only)
    # — ``.gz`` is what ``_sanitise_file_ext`` returns from
    # ``Path('...').suffix``.
    assert body["filename"].endswith(".gz")


async def test_upload_file_no_extension(client):
    """Extensionless filenames get a UUID name with no suffix."""
    r = await _upload_file(
        client,
        filename="dump",
        body=b"hello world",
        content_type="application/octet-stream",
    )
    assert r.status_code == 201
    body = r.json()
    # No extension — pure hex.
    assert "." not in body["filename"]


async def test_upload_missing_file_field_400(client):
    """An empty multipart body returns 400 with a clear error."""
    boundary = "----empty"
    payload = f"--{boundary}--\r\n".encode()
    r = await client.post(
        "/api/media/upload",
        content=payload,
        headers={
            **_auth(client._tok),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    assert r.status_code == 400


async def test_upload_non_multipart_400(client):
    """JSON body rejected with 400."""
    r = await client.post(
        "/api/media/upload",
        json={"foo": "bar"},
        headers=_auth(client._tok),
    )
    assert r.status_code == 400


async def test_get_media_path_traversal_400(client):
    """``..`` and slashes get a 400 before the file lookup."""
    r = await client.get(
        "/api/media/..%2Fpasswd",
        headers=_auth(client._tok),
    )
    # 400 or 404 both prove the route didn't read outside media_dir;
    # the path-traversal guard rejects anything with ``/`` or
    # leading ``.``.
    assert r.status_code in (400, 404)


async def test_upload_video_is_async(client):
    """A video upload returns 201 with ``media_status='processing'`` and
    a ``.webm`` URL, enqueues exactly one transcode job, and does NOT
    write the output file inline (it's still queued)."""
    from socialhome.app_keys import (
        media_transcode_repo_key,
        media_transcode_service_key,
    )

    # Stop the background loop so it can't drain (or reschedule, failing
    # the real transcode on these fake bytes) the row before we assert
    # it's queued.
    await client.app[media_transcode_service_key].stop()

    r = await _upload_file(
        client,
        filename="clip.mp4",
        body=b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 200,
        content_type="video/mp4",
    )
    assert r.status_code == 201
    body = r.json()
    assert body["media_status"] == "processing"
    assert body["url"].startswith("api/media/")
    assert body["url"].endswith(".webm")
    assert body["thumbnail_url"].endswith(".webp")
    out_name = body["filename"]
    assert out_name.endswith(".webm")

    # The ``.webm`` output + ``.webp`` poster share one UUID stem so the
    # poster path is derivable from the media URL server-side (no
    # thumbnail column on feed/DM/moment rows).
    stem = body["url"][len("api/media/") : -len(".webm")]
    assert body["thumbnail_url"] == f"api/media/{stem}.webp"

    # Exactly one job enqueued, keyed by the returned output filename.
    repo = client.app[media_transcode_repo_key]
    due = await repo.list_due()
    assert len(due) == 1
    assert due[0].output_filename == out_name

    # The .webm doesn't exist yet — it's still queued, not transcoded.
    cfg = client.app[config_key]
    assert not (pathlib.Path(cfg.media_path) / out_name).exists()


async def test_upload_video_flush_produces_file(client, monkeypatch):
    """Driving ``flush_once`` with a stub processor writes the output +
    poster and clears the job (readiness == absent row)."""
    from socialhome.app_keys import (
        media_transcode_repo_key,
        media_transcode_service_key,
    )

    svc = client.app[media_transcode_service_key]
    # Stop the background loop first so it can't race ``flush_once`` (the
    # real VideoProcessor would fail on the fake bytes + reschedule the
    # row past its next-attempt window). With the loop stopped + a stub
    # processor wired, the flush below is deterministic.
    await svc.stop()

    class _StubProcessor:
        async def transcode_file(self, src, dst, *, max_duration_s, on_progress=None):
            # A feed upload carries no checked length: the protocol's 60 s.
            assert max_duration_s == 60.0
            dst.write_bytes(b"WEBMDATA")

        async def thumbnail_file(self, src):
            return b"WEBPDATA"

    monkeypatch.setattr(svc, "_processor", _StubProcessor())

    r = await _upload_file(
        client,
        filename="clip.mp4",
        body=b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 200,
        content_type="video/mp4",
    )
    assert r.status_code == 201
    body = r.json()
    out_name = body["filename"]
    thumb_name = body["thumbnail_url"].rsplit("/", 1)[-1]

    done = await svc.flush_once()
    assert done == 1

    cfg = client.app[config_key]
    media_dir = pathlib.Path(cfg.media_path)
    assert (media_dir / out_name).read_bytes() == b"WEBMDATA"
    assert (media_dir / thumb_name).read_bytes() == b"WEBPDATA"

    # Completed job is deleted — nothing left due.
    repo = client.app[media_transcode_repo_key]
    assert await repo.list_due() == []


async def test_signed_url_for_user_picture(client):
    """Same scheme works against ``/api/users/{id}/picture`` —
    avatars rely on it. We don't need a real picture row; the
    auth-strategy decision happens before the route handler runs.
    Without a stored picture the route returns 404, so we just assert
    that the response is *not* 401 (i.e. signed-URL auth succeeded)."""
    signer = client.app[media_signer_key]
    canonical = f"/api/users/{client._uid}/picture"
    signed = signer.sign(canonical)
    r = await client.get(signed)
    # 404 (no picture set) or 200 (rare) both prove auth passed.
    assert r.status_code != 401


async def test_a_cover_signature_does_not_open_a_space(client):
    """Regression: ``/api/spaces/s1%2Fcover`` read as the cover of ``s1`` for
    the signature, but reached the handler of the space ``s1/cover``."""
    signed = client.app[media_signer_key].sign("/api/spaces/s1/cover")
    r = await client.get(signed)
    assert r.status_code == 404  # signed in, no such cover
    r = await client.get(signed.replace("s1/cover", "s1%2Fcover"))
    assert r.status_code == 401


async def test_a_signed_url_may_carry_an_escaped_character(client):
    """A browser or a proxy may escape an id; the signature still counts."""
    signed = client.app[media_signer_key].sign("/api/users/@ann lee/picture")
    r = await client.get(signed.replace("@ann lee", "%40ann%20lee"))
    assert r.status_code == 404  # signed in, no such picture


# ── Sandboxed media responses ────────────────────────────────────────────

_SVG_WITH_SCRIPT = (
    b'<svg xmlns="http://www.w3.org/2000/svg">'
    b"<script>localStorage.getItem('sh_token')</script></svg>"
)


def _store(client, name: str, data: bytes) -> str:
    media_dir = pathlib.Path(client.app[config_key].media_path)
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / name).write_bytes(data)
    return f"/api/media/{name}"


async def test_media_response_carries_sandbox_csp(client, media_file):
    r = await client.get(media_file, headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP
    assert "sandbox" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"


async def test_jpeg_still_served_inline_as_image(client):
    url = _store(client, "photo.jpg", b"\xff\xd8\xff\xe0fakejpeg")
    r = await client.get(url, headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "image/jpeg"
    assert r.headers["Content-Disposition"] == 'inline; filename="photo.jpg"'
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("x.svg", _SVG_WITH_SCRIPT),
        ("x.html", b"<script>alert(document.domain)</script>"),
        ("x.xml", b"<?xml version='1.0'?><a/>"),
        ("x.js", b"alert(1)"),
        ("x.unknownext", b"??"),
    ],
)
async def test_script_capable_files_download_as_octet_stream(client, name, data):
    """A stored ``.svg`` / ``.html`` / … opened directly must never
    render on the app origin (the bearer token is in localStorage)."""
    url = _store(client, name, data)
    r = await client.get(url, headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/octet-stream"
    assert r.headers["Content-Disposition"] == f'attachment; filename="{name}"'
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP
    assert r.content == data


async def test_video_is_inline_without_sandbox_so_it_plays(client):
    url = _store(client, "clip.webm", b"\x1a\x45\xdf\xa3")
    r = await client.get(url, headers=_auth(client._tok))
    assert r.headers["Content-Type"] == "video/webm"
    assert r.headers["Content-Disposition"].startswith("inline;")
    assert r.headers["Content-Security-Policy"] == PLAYABLE_MEDIA_CSP


@pytest.mark.parametrize(
    ("name", "data", "mime"),
    [
        # Voice notes — ``AudioProcessor`` keeps the container extension.
        ("0a1b.ogg", b"OggS\x00\x02", "audio/ogg"),  # Firefox
        ("0a1c.webm", b"\x1a\x45\xdf\xa3", "video/webm"),  # Chromium
        ("0a1d.m4a", b"\x00\x00\x00\x20ftypM4A ", "audio/mp4"),  # Safari
        # Video post — ``MediaTranscodeService`` writes ``<stem>.webm``.
        ("0b2c.webm", b"\x1a\x45\xdf\xa3", "video/webm"),
        # DM video / voice note received over federation —
        # ``<message_id><ext>`` from ``_mime_to_ext``.
        ("msg-123.webm", b"\x1a\x45\xdf\xa3", "video/webm"),
        ("msg-124.ogg", b"OggS\x00\x02", "audio/ogg"),
        ("msg-125.m4a", b"\x00\x00\x00\x20ftypM4A ", "audio/mp4"),
    ],
)
async def test_server_written_audio_and_video_play_inline(client, name, data, mime):
    url = _store(client, name, data)
    r = await client.get(url, headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.headers["Content-Type"] == mime
    assert r.headers["Content-Disposition"] == f'inline; filename="{name}"'
    assert r.headers["Content-Security-Policy"] == PLAYABLE_MEDIA_CSP
    assert "form-action 'none'" in r.headers["Content-Security-Policy"]
    assert r.content == data


@pytest.mark.parametrize(
    "name",
    ["song.mp3", "clip.mov", "clip.mp4", "list.m3u8", "list.m3u", "a.flac"],
)
async def test_foreign_audio_and_video_download_sandboxed(client, name):
    """The file passthrough can store any extension; only the types
    the server itself writes play unsandboxed."""
    url = _store(client, name, b"\x00\x01")
    r = await client.get(url, headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/octet-stream"
    assert r.headers["Content-Disposition"] == f'attachment; filename="{name}"'
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP


async def test_pdf_and_text_are_inline(client):
    for name, mime in (("doc.pdf", "application/pdf"), ("notes.txt", "text/plain")):
        url = _store(client, name, b"%PDF-1.4" if name.endswith("pdf") else b"hi")
        r = await client.get(url, headers=_auth(client._tok))
        assert r.headers["Content-Type"] == mime
        assert r.headers["Content-Disposition"].startswith("inline;")
        assert r.headers["Content-Security-Policy"] == MEDIA_CSP


async def test_user_picture_carries_sandbox_csp(client):
    repo = client.app[profile_picture_repo_key]
    await repo.set_user_picture(
        client._uid, bytes_webp=b"RIFF....WEBP", hash="h1", width=1, height=1
    )
    r = await client.get(
        f"/api/users/{client._uid}/picture", headers=_auth(client._tok)
    )
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "image/webp"
    assert r.headers["Content-Security-Policy"] == MEDIA_CSP


# ── v_80 — a space file held only in a GFS media cache ──────────────────


class _OneBlobGfs:
    """Serves one sealed blob for any GFS (the fetch is anonymous)."""

    def __init__(self, blob: bytes):
        self.blob = blob
        self.fetches = 0

    async def fetch_space_media(self, conn, blob_id, *, max_bytes, timeout_s):
        self.fetches += 1
        return self.blob


async def _gfs_held_picture(client, monkeypatch, *, name: str, data: bytes):
    app = client.app
    db = app[db_key]
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key, space_type) VALUES('sp-gfs', 'S', 'host', 'h',"
        " ?, 'global')",
        ("ab" * 32,),
    )
    # Since v_96 a GFS keeps space media only under the space's channel.
    await db.enqueue(
        "UPDATE spaces SET gfs_channel_id=?, gfs_channel_pk='pk' WHERE id='sp-gfs'",
        ("c" * 32,),
    )
    crypto = app[space_crypto_service_key]
    await crypto.initialise_for_space("sp-gfs")
    epoch, key = await crypto.media_key("sp-gfs")
    blob = seal_space_media(
        media_key=key,
        space_id="sp-gfs",
        epoch=epoch,
        item_id="post-gfs",
        origin="host",
        filename=name,
        data=data,
    )
    fetcher = app[space_media_gfs_fetcher_key]
    loc = await fetcher.localize(
        "sp-gfs",
        {
            name: {
                "blob_id": space_media_address("channel", "c" * 32, blob),
                "suite": SPACE_MEDIA_SUITE_AESGCM256_PADDED,
                "epoch": epoch,
                "size": len(blob),
                "scope": "channel",
                "addr_suite": "sm1",
            }
        },
        [f"api/media/{name}"],
        item_id="post-gfs",
        origin="host",
    )
    await fetcher.keep(loc, prefetch=False)
    gfs = _OneBlobGfs(blob)

    async def _sources(self, space_id):
        return [SimpleNamespace(id="g", inbox_url="https://gfs.example")]

    monkeypatch.setattr(SpaceMediaGfsFetcher, "_sources", _sources)
    monkeypatch.setattr(fetcher, "_gfs", gfs, raising=False)
    # This household's own name for the file (what the stored item shows).
    return gfs, gfs_space_media_name("sp-gfs", "host", "post-gfs", name)


async def test_a_missing_space_file_is_fetched_from_the_gfs_on_view(
    client, monkeypatch
):
    data = b"a picture only the GFS cache holds" * 10
    gfs, local = await _gfs_held_picture(
        client, monkeypatch, name="gfs1.webp", data=data
    )
    r = await client.get(f"/api/media/{local}", headers=_auth(client._tok))
    assert r.status_code == 200
    assert r.content == data
    media_dir = pathlib.Path(client.app[config_key].media_path)
    assert (media_dir / local).read_bytes() == data
    assert not (media_dir / "gfs1.webp").exists()
    # The author's name is never served from the GFS.
    r = await client.get("/api/media/gfs1.webp", headers=_auth(client._tok))
    assert r.status_code == 404
    # Served from disk from now on.
    r = await client.get(f"/api/media/{local}", headers=_auth(client._tok))
    assert r.status_code == 200
    assert gfs.fetches == 1


async def test_a_missing_file_without_a_ref_stays_404(client):
    r = await client.get("/api/media/nobody.webp", headers=_auth(client._tok))
    assert r.status_code == 404


async def test_a_file_the_viewer_may_not_open_is_never_fetched(client, monkeypatch):
    """#1309 review H: the access check runs before a fetch-on-view — a
    viewer who may not open the file never makes the household fetch it."""
    gfs, local = await _gfs_held_picture(
        client, monkeypatch, name="gfs-hidden.webp", data=b"hidden picture"
    )
    gallery = client.app[gallery_service_key]

    async def _deny(self, filename, *, user_id):
        return False

    monkeypatch.setattr(type(gallery), "may_open_file", _deny)
    r = await client.get(f"/api/media/{local}", headers=_auth(client._tok))
    assert r.status_code == 404
    assert gfs.fetches == 0


async def test_a_percent_encoded_media_name_is_never_served(client):
    """Final review finding 4 (security, haos): ``api/media/%64m-x.webp``
    is no link the server matches (it is neither renamed nor signed), but
    the router decodes it to ``dm-x.webp`` — a name must be plain in the raw
    path, or it is the unknown file's 404."""
    media_dir = pathlib.Path(client.app[config_key].media_path)
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "dm-x.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    (media_dir / "abc.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    for raw in ("/api/media/%64m-x.webp", "/api/media/ab%63.webp"):
        # Sent exactly as written (a browser keeps the escape too).
        r = await client.get(raw, headers=_auth(client._tok))
        assert r.status_code == 404, raw
    # The plain name still works.
    r = await client.get("/api/media/abc.webp", headers=_auth(client._tok))
    assert r.status_code == 200


async def test_a_dm_attachment_opens_only_for_someone_in_the_conversation(client):
    """A bearer / ingress viewer (no signed URL) opens a received DM
    attachment only through a conversation they are in — never because a
    page or a post names it."""
    media_dir = pathlib.Path(client.app[config_key].media_path)
    media_dir.mkdir(parents=True, exist_ok=True)
    name = "dm-" + "0" * 40 + ".webp"
    (media_dir / name).write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    db = client.app[db_key]
    await db.enqueue("INSERT INTO conversations(id, type) VALUES('c-x', 'dm')")
    await db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, media_url) VALUES('m-x', 'c-x', 'u-other', '', ?)",
        (f"api/media/{name}",),
    )
    r = await client.get(f"/api/media/{name}", headers=_auth(client._tok))
    assert r.status_code == 404


async def test_a_missing_content_file_is_asked_for(client, monkeypatch):
    """v_92: a content-addressed space file this household may open but does
    not hold schedules a ``SPACE_MEDIA_WANTED`` request; the view itself
    still answers 404 at once."""

    async def _may(self, filename):
        return True

    monkeypatch.setattr(MediaServeView, "_may_open", _may)
    asked: list[str] = []
    wanted = client.app[space_media_wanted_key]
    monkeypatch.setattr(type(wanted), "schedule", lambda self, name: asked.append(name))
    name = "sc-" + "a" * 40 + ".webp"
    r = await client.get(f"/api/media/{name}", headers=_auth(client._tok))
    assert r.status_code == 404
    assert asked == [name]


async def test_a_viewed_space_file_is_stamped_for_the_sync_budget(client, monkeypatch):
    """Owner 2026-11-28 — a GFS space's file a person opens is stamped
    (``space_media_refs.viewed_at``, migration 0159): the synced-files
    budget never evicts one viewed within 30 days."""
    _gfs, local = await _gfs_held_picture(
        client, monkeypatch, name="gfs-viewed.webp", data=b"viewed picture"
    )
    fetcher = client.app[space_media_gfs_fetcher_key]
    assert (await fetcher._refs.get(local)).viewed_at is None
    r = await client.get(f"/api/media/{local}", headers=_auth(client._tok))
    assert r.status_code == 200
    assert (await fetcher._refs.get(local)).viewed_at is not None


# ─── Parts of a file, and copies a browser already has ───────────────────


async def test_a_video_is_sent_in_parts(write_timeouts, client):
    """Seeking: a player asks for a range of the clip, on its signed URL,
    and gets that part with the headers every media file has."""
    clip = bytes(range(256)) * 4
    path = pathlib.Path(client.app[config_key].media_path) / "clip.webm"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(clip)
    signed = client.app[media_signer_key].sign("/api/media/clip.webm")

    whole = await client.get(signed)
    assert whole.status_code == 200
    assert whole.content == clip
    assert whole.headers["Accept-Ranges"] == "bytes"

    part = await client.get(signed, headers={"Range": "bytes=100-299"})
    assert part.status_code == 206
    assert part.content == clip[100:300]
    assert part.headers["Content-Range"] == f"bytes 100-299/{len(clip)}"
    for r in (whole, part):
        assert r.headers["Content-Type"] == "video/webm"
        assert r.headers["Content-Security-Policy"] == PLAYABLE_MEDIA_CSP
        assert r.headers["Cache-Control"] == "private, max-age=86400"
    assert write_timeouts.count(PAUSED_WRITE_TIMEOUT_S) == 2

    past = await client.get(signed, headers={"Range": "bytes=5000-"})
    assert past.status_code == 416


async def test_a_copy_the_browser_has_is_not_sent_again(client, media_file):
    first = await client.get(media_file, headers=_auth(client._tok))
    again = await client.get(
        media_file,
        headers={**_auth(client._tok), "If-None-Match": first.headers["ETag"]},
    )
    assert again.status_code == 304
    assert again.content == b""
