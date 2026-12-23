"""Swap test doubles into an app before it serves its first request.

``on_startup`` handlers run in order, so an override appended after the app
factory registered its own hooks replaces the real service after the real
startup wiring and before the first request.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from wirehawk import web

#: Override value that removes the key from the app instead of replacing it.
REMOVE: Any = object()

#: What a test swaps into the app: ``{app_key: value}``, or a callable that
#: receives the started-up app and returns that mapping (for a stub built
#: from something startup created, e.g. a repo).
AppOverrides = (
    Mapping[web.AppKey[Any], Any]
    | Callable[[web.Application], Mapping[web.AppKey[Any], Any]]
)


def override_app_on_startup(app: web.Application, overrides: AppOverrides) -> None:
    """Swap test doubles into ``app`` as its LAST startup step (see the
    module docstring)."""

    async def _apply(started: web.Application) -> None:
        items = overrides(started) if callable(overrides) else overrides
        for key, value in items.items():
            if value is REMOVE:
                del started[key]
            else:
                started[key] = value

    app.on_startup.append(_apply)
