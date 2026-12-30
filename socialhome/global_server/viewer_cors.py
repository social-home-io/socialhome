"""CORS for the anonymous public-highlight viewer routes (§highlights_public).

A public highlight link — and, with ``public_viewer_base_url`` set, a
space page, an invite link or a person's profile — opens the PINNED viewer: a
static page on an origin no GFS runs (see ``socialhome/pinned_viewer.py``). Its
requests to this GFS are therefore cross-origin, and only these routes answer
them (:func:`~.routes.register_routes` registers each with
:data:`VIEWER_READ` or :data:`VIEWER_POST`):

* ``GET  /gfs/highlights/ice-servers``
* ``POST /gfs/highlight_rtc/offer``
* ``GET  /gfs/highlight_rtc/session/{session_id}``
* ``POST /gfs/highlight_rtc/ice/viewer``
* ``GET  /gfs/highlight_rtc/relay/{instance_id}/{highlight_id}``

and the JSON of the public pages it renders (:mod:`.routes.viewer_pages`):

* ``GET  /gfs/pages/spaces/{space_id}``
* ``POST /gfs/pages/invite``
* ``GET  /gfs/pages/people/{user_id}``

They are anonymous (the RTC ones token-gated) already: anyone could call them
from a script outside a browser. ``Access-Control-Allow-Origin: *`` only lets a
browser page read the answers too. Never credentials, never on a signed
author route, the GFS-served landing page, a household route or the admin
portal. The per-IP rate limits run as before; the header rides on their
``429`` too, so the page can tell the viewer to wait. The server answers the
preflight itself, before any middleware.

Every other route refuses a ``POST`` / ``PUT`` / ``DELETE`` that another site
made a browser send (:func:`cross_site_config`); households send neither
``Origin`` nor ``Sec-Fetch-Site`` and pass.
"""

from __future__ import annotations

from dataclasses import replace

from wirehawk import URL, InvalidURL, web

from .config import GfsConfig

#: Any origin; the JSON POSTs need ``content-type``. ``Retry-After`` is no
#: safelisted response header: without it the viewer could not read how long
#: a 429 asks it to wait.
VIEWER_READ = web.CORSConfig(
    allowed_origins=["*"],
    allowed_methods=["GET"],
    allowed_headers=["Content-Type"],
    expose_headers=["Retry-After"],
    max_age=600,
)
VIEWER_POST = replace(VIEWER_READ, allowed_methods=["POST"])


def cross_site_config(config: GfsConfig) -> web.CrossSiteConfig:
    """Whose pages may send this GFS a request that changes something: its
    own, by the address it is reached at or by its ``base_url`` (a proxy may
    hand on another ``Host``), and nobody else's."""
    try:
        base = URL.parse(config.base_url)
    except InvalidURL:
        return web.CrossSiteConfig()
    if base.scheme not in ("http", "https") or not base.host:
        return web.CrossSiteConfig()
    return web.CrossSiteConfig(
        trusted_origins=[f"{base.scheme}://{base.without_credentials().netloc}"]
    )
