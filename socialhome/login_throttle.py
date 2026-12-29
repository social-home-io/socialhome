"""Failures-only throttle for ``/api/auth/token`` and password reset (§25.7).

Only a wrong password (or a wrong reset link) counts. A household behind one
reverse proxy, tunnel or HA shares one client address, so a throttle that
counted every login locked the family's sixth phone out for 15 minutes.

Login: :data:`LOGIN_IP_MAX_FAILURES` failures per client address and
:data:`LOGIN_USER_MAX_FAILURES` per username in a rolling
:data:`FAILURE_WINDOW_S` — the shape of the household dashboard's
``DashboardAuth`` throttle. The username bucket keys on the normalized name
(:func:`normalize_username`) whether or not such a user exists: the throttle
never learns which names are real, so its answers can't tell them apart.

Each attempt is counted *before* the password check and handed back on
success (:meth:`LoginThrottle.login_succeeded`), so a burst of concurrent
guesses can't all slip past the limit while the first is still being
checked. A success hands back one attempt on the address (never the
address's other failures — knowing one password must not reset the guesses
at the others) and clears the username's failures.

Successes have a generous cap of their own, never handed back:
:data:`LOGIN_USER_MAX_SUCCESSES` per username per window. A person signs in
once per device; without it, one known password could loop the endpoint for
unlimited scrypt work and token rows.

Password reset: the link is a single-use 256-bit token, so the token itself
is not something to throttle per target, and the request names no user.
Wrong links count per client address (:data:`RESET_IP_MAX_FAILURES`), in a
bucket apart from the login one. A redeemed link is handed back and clears
the login failures of the user it reset, so someone who locked themselves
out signs in with the new password at once.

Each window is a wirehawk ``RateLimiter`` bounded at :data:`MAX_KEYS`. When
full it drops a key still under its limit (a guesser gains nothing from that
a fresh address wouldn't give) — never a locked-out one. With nothing it may
drop, a new key is refused until a locked one frees (``WhenFull.REFUSE``:
fails closed).

The client address is the socket peer, bucketed by
:func:`socialhome.rate_limiter.client_bucket` (IPv6 by /64). The household
app has no trusted-proxy setting, so ``X-Forwarded-For`` is never read here:
behind a proxy every client shares the proxy's bucket — which is why only
failures count. In memory, per process: a restart forgets it.
"""

from __future__ import annotations

import hashlib
import math
import time
import unicodedata
from collections.abc import Callable

from wirehawk import web

__all__ = [
    "FAILURE_WINDOW_S",
    "LOGIN_IP_MAX_FAILURES",
    "LOGIN_USER_MAX_FAILURES",
    "LOGIN_USER_MAX_SUCCESSES",
    "MAX_KEYS",
    "RESET_IP_MAX_FAILURES",
    "LoginThrottle",
    "normalize_username",
]

#: Wrong passwords one client address may send per window.
LOGIN_IP_MAX_FAILURES = 10
#: Wrong passwords for one username (from any address) per window.
LOGIN_USER_MAX_FAILURES = 5
#: Right passwords for one username per window — never handed back.
LOGIN_USER_MAX_SUCCESSES = 10
#: Most successes recorded per username: far more than can be under way at
#: once, so in practice every one counts.
_SUCCESSES_COUNTED = 100
#: Wrong password-reset links one client address may send per window.
RESET_IP_MAX_FAILURES = 10
FAILURE_WINDOW_S = 15 * 60
#: Most keys each of the four windows holds.
MAX_KEYS = 20_000


def normalize_username(username: str) -> str:
    """The form a username is throttled under: NFKC, trimmed, case-folded.

    Logins match the stored name exactly, so folding only ever merges
    spellings that can't both be right — it makes the limit stricter,
    never looser.
    """
    return unicodedata.normalize("NFKC", username).strip().casefold()


def _name_digest(username: str) -> str:
    # A digest: fixed size whatever the body sent, and no raw names in memory.
    return hashlib.sha256(normalize_username(username).encode("utf-8")).hexdigest()


class LoginThrottle:
    """The login and password-reset windows, one limiter per kind of key."""

    __slots__ = ("_login_ip", "_login_ok", "_login_user", "_reset_ip")

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_KEYS,
    ) -> None:
        def window(limit: int) -> web.RateLimiter:
            return web.RateLimiter(
                limit,
                FAILURE_WINDOW_S,
                max_keys=max_keys,
                when_full=web.WhenFull.REFUSE,
                clock=clock,
            )

        self._login_ip = window(LOGIN_IP_MAX_FAILURES)
        self._login_user = window(LOGIN_USER_MAX_FAILURES)
        self._login_ok = window(LOGIN_USER_MAX_SUCCESSES)
        self._reset_ip = window(RESET_IP_MAX_FAILURES)

    # ── Login ──────────────────────────────────────────────────────────

    def begin_login(self, client: str, username: str) -> int:
        """Start a login attempt: ``0`` and the attempt counts as a failure
        until :meth:`login_succeeded`, else the seconds to wait (nothing
        counted)."""
        name = _name_digest(username)
        # All three are asked before any counts, and nothing runs in between:
        # the two hits below can't be refused.
        wait = max(
            self._login_ip.retry_after(client),
            self._login_user.retry_after(name),
            self._login_ok.retry_after(name),
        )
        if not wait:
            self._login_ip.hit(client)
            self._login_user.hit(name)
        return math.ceil(wait)

    def login_succeeded(self, client: str, username: str) -> None:
        """The password was right: hand back one attempt on the address,
        clear the username's failures and count the success."""
        name = _name_digest(username)
        self._login_ip.refund(client)
        self._login_user.reset(name)
        # Past the cap too: logins already under way when it was reached must
        # count, or each burst of them would cost a single slot. Then hold the
        # key to the cap again, so a full table doesn't drop it.
        self._login_ok.hit(name, limit=_SUCCESSES_COUNTED)
        self._login_ok.retry_after(name)

    # ── Password reset ─────────────────────────────────────────────────

    def begin_reset(self, client: str) -> int:
        """Start a reset-link redeem; same contract as :meth:`begin_login`."""
        return math.ceil(self._reset_ip.hit(client))

    def reset_succeeded(self, client: str, username: str) -> None:
        """The link was good: hand back this attempt and lift the login
        lockout of the user whose password it just set."""
        self._reset_ip.refund(client)
        self._login_user.reset(_name_digest(username))
