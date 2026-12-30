"""The space seat gate — no ``/api/spaces/{id}/…`` route is an existence
oracle (owner decision 11).

Before this gate every space route checked access its own way, and most
of them looked the space up *first*: an unknown id answered ``404``
while a real space the caller had no seat in answered ``403`` ("admin or
owner required", "not a member of this space", …) — so any local user
could probe which space ids exist, and through the 403's wording learn
something about them.

The gate is a permission (:data:`SPACE_SEAT`) of every route below one space.
It runs after the sign-in and the rate limit and refuses a caller with **no seat** in the
path space — any ``space_members`` role, a follower included — with the
read gate's own answer, ``403 {"error": {"code": "FORBIDDEN", "detail":
"Not a space member."}}``, before the route runs. An unknown id has no
seats, so it gets exactly the same answer. The route's own checks (admin
only, member not follower, …) still run for a caller who has a seat.

Who passes without a seat:

* a **household admin** — the operator, who already lists every space
  (``GET /api/admin/spaces``) and may take a global space off a GFS;
* a **signed media URL** (``?exp=&sig=``) — a capability URL, the
  signature is the authorization (covers, icons, member pictures);
* the routes whose whole point is reaching a space you aren't in yet,
  each with its own uniform gate: the landing page (``GET
  /api/spaces/{id}``), asking to join (``POST …/join-requests``) and
  following (``POST`` / ``DELETE …/subscribe``).

A public route (the token-authorized calendar ``export.ics``) is not in the
group.
"""

from __future__ import annotations

import re

from wirehawk import web

from ..app_keys import space_repo_key
from ..auth import AuthContext, json_refusal
from ..domain.space import SpacePermissionError
from ..http_server import routed_path
from ..services.space_member_guard import NOT_A_SPACE_MEMBER, require_seat

#: ``(method, route)`` pairs a caller with no seat may reach — each runs
#: its own gate that answers an unknown id the same as a hidden space.
SEATLESS_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/spaces/{id}"),
        ("POST", "/api/spaces/{id}/join-requests"),
        ("POST", "/api/spaces/{id}/subscribe"),
        ("DELETE", "/api/spaces/{id}/subscribe"),
    }
)

#: The permission of every route below one space (the ``spaces`` table of
#: :func:`socialhome.routes.setup_routes`).
SPACE_SEAT = "space:seat"

_SPACE_SEGMENT = re.compile(r"/api/spaces/\{(id|space_id)\}(?:/|$)")


async def authorize(
    request: web.AsyncRequest, ctx: AuthContext, permissions: frozenset[str]
) -> bool:
    """The permissions of the household API's routes: only :data:`SPACE_SEAT`.
    403 ``Not a space member.`` for a caller with no seat in the space of the
    path (see the module docstring)."""
    if permissions != {SPACE_SEAT}:
        return False  # a permission nobody checks opens nothing
    if ctx.is_admin or ctx.auth_method == "signed_url":
        return True
    route = routed_path(request) or ""
    if (request.method, route) in SEATLESS_ROUTES:
        return True
    # By its place in the path: below ``{space_id}``, ``{id}`` is something
    # else (a timetable, …).
    below_a_space = _SPACE_SEGMENT.match(route)
    space_id = below_a_space and request.match_info.get(below_a_space[1])
    if not space_id:
        return False
    try:
        # The read gate's own check — a banned user's leftover seat
        # counts as none.
        await require_seat(request.app[space_repo_key], space_id, ctx.user_id)
    except SpacePermissionError:
        raise json_refusal(web.HTTPForbidden, "FORBIDDEN", NOT_A_SPACE_MEMBER) from None
    return True
