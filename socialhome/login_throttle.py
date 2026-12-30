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

Counting is wirehawk's ``LoginProtection``. Each attempt is counted *before*
the password check and handed back only when the password was right
(:meth:`LoginThrottle.login`), so a burst of concurrent guesses can't all slip
past the limit while the first is still being checked, and a client that hangs
up has still spent its attempt. A success hands back one attempt on the
address (never the address's other failures — knowing one password must not
reset the guesses at the others) and clears the username's failures (from a
known device, below: only that device's).

A browser that signed a person in before is a *known device* of theirs, by a
signed cookie. Its attempts at that name have a budget of their own
(:data:`LOGIN_USER_MAX_FAILURES`; all known devices of the name together five
times that) and neither use nor need the address's. So whoever guesses behind
the family's one address, or at a person's name, can't lock out the devices
that person already uses. The cookie is no login. It outlives a sign-out and a
password change, until it expires (:data:`KNOWN_DEVICE_MAX_AGE_S`): somebody
who once knew the password can have several, so 25 more guesses per window, and
can use up the attempts of the name's other known devices with them. A reset
link gives those back.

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
full it drops a key still under its limit — never a locked-out one, so
forgetting a name's few failures takes a flood of :data:`MAX_KEYS` others.
With nothing it may drop, a new key is refused until a locked one frees
(``WhenFull.REFUSE``: fails closed, known devices included).

The client address is the socket peer (``request.client_network``: IPv6 by
/64). The household app has no trusted-proxy setting, so ``X-Forwarded-For`` is
never read here: behind a proxy every client shares the proxy's bucket — which
is why only failures count, and known devices not at all. In memory, per
process: a restart forgets the counts, not the known devices.
"""

from __future__ import annotations

import math
import time
import unicodedata
from collections.abc import Callable
from types import TracebackType
from typing import Self

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand
from wirehawk import web

__all__ = [
    "FAILURE_WINDOW_S",
    "KNOWN_DEVICE_MAX_AGE_S",
    "LOGIN_IP_MAX_FAILURES",
    "LOGIN_USER_MAX_FAILURES",
    "LOGIN_USER_MAX_SUCCESSES",
    "MAX_KEYS",
    "RESET_IP_MAX_FAILURES",
    "Login",
    "LoginThrottle",
    "TooManyAttemptsError",
    "derive_known_device_key",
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
#: How long a browser stays a known device after a login on it.
KNOWN_DEVICE_MAX_AGE_S = 90 * 86400
#: Most keys each of the four windows holds.
MAX_KEYS = 20_000


def normalize_username(username: str) -> str:
    """The form a username is throttled under: NFKC, trimmed, case-folded.

    Logins match the stored name exactly, so folding only ever merges
    spellings that can't both be right — it makes the limit stricter,
    never looser.
    """
    return unicodedata.normalize("NFKC", username).strip().casefold()


def derive_known_device_key(identity_seed: bytes) -> bytes:
    """The key that signs the known-device cookies: from the instance identity
    seed, so it survives a restart, and independent of the seed's other uses."""
    if not identity_seed:
        raise ValueError("identity_seed must be non-empty")
    hkdf = HKDFExpand(algorithm=hashes.SHA256(), length=32, info=b"sh-known-device-v1")
    return hkdf.derive(identity_seed)


class TooManyAttemptsError(Exception):
    """No attempt left. ``retry_after``: whole seconds until there is one."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"too many attempts, retry after {retry_after} s")
        self.retry_after = retry_after


class Login:
    """One password check, made by :meth:`LoginThrottle.login`.

    Entering the block counts the attempt, or raises
    :class:`TooManyAttemptsError` and counts nothing. It stays counted unless
    :meth:`succeeded` is called inside: also when the check raises or the
    client hangs up, or hanging up would buy unlimited checks.
    """

    __slots__ = ("_attempt", "_name", "_right", "_successes")

    def __init__(
        self, attempt: web.LoginAttempt, successes: web.RateLimiter, name: str
    ) -> None:
        self._attempt = attempt
        self._successes = successes
        self._name = name
        self._right = False

    def __enter__(self) -> Self:
        if wait := self._successes.retry_after(self._name):
            raise TooManyAttemptsError(math.ceil(wait))
        try:
            self._attempt.__enter__()
        except web.HTTPTooManyRequests as exc:
            raise TooManyAttemptsError(int(exc.headers["Retry-After"])) from None
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._right:
            self._attempt.failed()
        self._attempt.__exit__(exc_type, exc, tb)

    def succeeded(self) -> None:
        """The password was right: hand the attempt back, clear the failures
        before it and count the success."""
        self._attempt.succeeded()
        self._right = True
        # Past the cap too: logins already under way when it was reached must
        # count, or each burst of them would cost a single slot. Then hold the
        # key to the cap again, so a full table doesn't drop it.
        self._successes.hit(self._name, limit=_SUCCESSES_COUNTED)
        self._successes.retry_after(self._name)

    def remember(self, response: web.StreamResponse) -> None:
        """After :meth:`succeeded`: make the browser a known device."""
        self._attempt.remember(response)


class LoginThrottle:
    """The login and password-reset windows, one limiter per kind of key.

    *known_device_key* signs the known-device cookies
    (:func:`derive_known_device_key`).
    """

    __slots__ = ("_login_ok", "_protection", "_reset_ip")

    def __init__(
        self,
        *,
        known_device_key: bytes,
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

        self._protection = web.LoginProtection(
            networks=window(LOGIN_IP_MAX_FAILURES),
            accounts=window(LOGIN_USER_MAX_FAILURES),
            clear_account_on_success=True,
            known_devices=web.KnownDevices(
                known_device_key,
                max_age=KNOWN_DEVICE_MAX_AGE_S,
                cookie="sh_known_device",
                # A home server is reached over plain HTTP and over HTTPS.
                secure=None,
                network_limit=False,
            ),
        )
        self._login_ok = window(LOGIN_USER_MAX_SUCCESSES)
        self._reset_ip = window(RESET_IP_MAX_FAILURES)

    def login(self, request: web.AsyncRequest, username: str) -> Login:
        """One password check for *username*, as a context manager."""
        name = normalize_username(username)
        return Login(self._protection.attempt(request, name), self._login_ok, name)

    def begin_reset(self, request: web.AsyncRequest) -> None:
        """Start a reset-link redeem: it counts as a wrong link until
        :meth:`reset_succeeded`. Raises :class:`TooManyAttemptsError`."""
        if wait := self._reset_ip.hit(request.client_network):
            raise TooManyAttemptsError(math.ceil(wait))

    def reset_succeeded(self, request: web.AsyncRequest, username: str) -> None:
        """The link was good: hand back this attempt and lift the login
        lockout of the user whose password it just set."""
        self._reset_ip.refund(request.client_network)
        self._protection.clear_account(normalize_username(username))
