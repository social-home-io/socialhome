"""Tests for socialhome.routes.media (media serving + upload views)."""

from wirehawk import web

from socialhome.routes.media import MediaServeView, MediaUploadView


def test_media_views_are_importable():
    """MediaServeView and MediaUploadView can be imported and mounted."""
    app = web.Application()
    app.router.add_view("/api/media/{filename}", MediaServeView)
    app.router.add_view("/api/media/upload", MediaUploadView)
    routes = {route.path for route in app.router}
    assert "/api/media/{filename}" in routes
    assert "/api/media/upload" in routes
