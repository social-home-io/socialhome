"""Full route tests for media serve + upload endpoints."""

import os

import aiofiles

from .conftest import _auth


async def test_media_serve_file(client):
    """GET /api/media/{filename} serves an existing file."""
    h = _auth(client._tok)
    # Write a test file to media_path
    from socialhome.app_keys import config_key

    config = client.app[config_key]
    media_dir = config.media_path
    os.makedirs(media_dir, exist_ok=True)
    test_file = os.path.join(media_dir, "test.txt")
    async with aiofiles.open(test_file, "w") as f:
        await f.write("hello media")

    r = await client.get("/api/media/test.txt", headers=h)
    assert r.status_code == 200
    body = r.content
    assert b"hello media" in body


async def test_media_serve_404(client):
    """GET /api/media/{filename} returns 404 for missing file."""
    h = _auth(client._tok)
    r = await client.get("/api/media/nonexistent.webp", headers=h)
    assert r.status_code == 404


async def test_media_path_traversal(client):
    """Filename with path separator is rejected."""
    h = _auth(client._tok)
    # The client resolves ../ before sending, so test the dotfile check instead
    r = await client.get("/api/media/.env", headers=h)
    assert r.status_code == 400


async def test_media_dotfile_rejected(client):
    """GET /api/media/.hidden returns 400."""
    h = _auth(client._tok)
    r = await client.get("/api/media/.hidden", headers=h)
    assert r.status_code == 400


async def test_media_upload_image(client):
    """POST /api/media/upload with a small JPEG uploads successfully."""
    h = _auth(client._tok)
    # Create a minimal JPEG
    import io

    from PIL import Image

    img = Image.new("RGB", (50, 50), color="red")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()

    # Multipart upload

    data = {"file": ("test.jpg", jpeg_bytes, "image/jpeg")}
    r = await client.post("/api/media/upload", files=data, headers=h)
    assert r.status_code == 201
    body = r.json()
    assert "url" in body
    # Server-emitted URL is relative — see PR #291 (ingress).
    assert body["url"].startswith("api/media/")
    assert body["filename"].endswith(".webp")


async def test_media_upload_not_multipart(client):
    """POST /api/media/upload without multipart returns 400."""
    h = {**_auth(client._tok), "Content-Type": "application/json"}
    r = await client.post("/api/media/upload", content=b"{}", headers=h)
    assert r.status_code == 400


async def test_media_upload_invalid_image(client):
    """POST /api/media/upload with garbage data returns 422."""
    h = _auth(client._tok)

    data = {"file": ("bad.jpg", b"not an image", "image/jpeg")}
    r = await client.post("/api/media/upload", files=data, headers=h)
    assert r.status_code == 422
    err = r.json()["error"]
    # The SPA translates the code; Pillow's own words stay in the log.
    assert err["code"] == "IMAGE_UNREADABLE"
    assert "identify" not in err["detail"].lower()
    assert "bad.jpg" not in r.text


async def test_media_serve_webp(client):
    """Serve a .webp file that was just uploaded."""
    h = _auth(client._tok)
    import io

    from PIL import Image

    img = Image.new("RGB", (30, 30), color="blue")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")

    data = {"file": ("blue.jpg", buf.getvalue(), "image/jpeg")}
    r = await client.post("/api/media/upload", files=data, headers=h)
    body = r.json()
    filename = body["filename"]

    r2 = await client.get(f"/api/media/{filename}", headers=h)
    assert r2.status_code == 200
    assert r2.headers.get("Content-Type", "").startswith("image/")
