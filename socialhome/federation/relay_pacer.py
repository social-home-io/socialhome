"""Pacing for the GFS relay leg of a direct exchange (Fable round 3, I4).

A GFS takes at most ``media_ip_bytes_per_minute`` of binary media frames
from one address (default 64 MiB a minute, per node) and answers a 429
past it. A holder sending pieces over the relay at its own uplink speed
would hit that within seconds and stop mid-piece. So the relay leg of a
direct exchange (``FederationService.send_media_direct``) reserves its
bytes here first: sends are spaced by their size at
:data:`DIRECT_RELAY_BYTES_PER_S`, a little under the GFS budget. A send
that would wait longer than its caller may wait is not reserved (the
caller stops and tells the reader, who asks the next holder or the cache).
A 429 that still comes (other relay traffic shares the budget) is waited
out in short steps by the caller.
"""

from __future__ import annotations

import time
from collections.abc import Callable

#: The relay leg's pace: 1 MiB/s = 60 MiB a minute, under the GFS's
#: default 64 MiB per address per minute.
DIRECT_RELAY_BYTES_PER_S: int = 1024 * 1024


class RelayPacer:
    """One send at a time, spaced by size — idle time is not banked."""

    __slots__ = ("_clock", "_free_at", "_rate")

    def __init__(
        self,
        *,
        bytes_per_s: int = DIRECT_RELAY_BYTES_PER_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = float(max(int(bytes_per_s), 1))
        self._clock = clock
        self._free_at = clock()

    def reserve(self, size: int, *, max_wait_s: float) -> float | None:
        """Reserve *size* bytes: the seconds to wait before sending them,
        or ``None`` (nothing reserved) when that would pass *max_wait_s*."""
        now = self._clock()
        start = max(now, self._free_at)
        wait = start - now
        if wait > max_wait_s:
            return None
        self._free_at = start + max(int(size), 0) / self._rate
        return wait


__all__ = ["DIRECT_RELAY_BYTES_PER_S", "RelayPacer"]
