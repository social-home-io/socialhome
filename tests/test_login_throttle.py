"""Unit tests for :mod:`socialhome.login_throttle` — failures-only login and
password-reset limits."""

from __future__ import annotations

import asyncio

import pytest
from wirehawk import web
from wirehawk.testing import make_mocked_async_request

from socialhome.login_throttle import (
    FAILURE_WINDOW_S,
    KNOWN_DEVICE_MAX_AGE_S,
    LOGIN_IP_MAX_FAILURES,
    LOGIN_USER_MAX_FAILURES,
    LOGIN_USER_MAX_SUCCESSES,
    RESET_IP_MAX_FAILURES,
    LoginThrottle,
    TooManyAttemptsError,
    derive_known_device_key,
    normalize_username,
)

_KEY = derive_known_device_key(b"s" * 32)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def throttle(clock: _Clock) -> LoginThrottle:
    return LoginThrottle(known_device_key=_KEY, clock=clock)


def _request(
    ip: str, cookies: dict[str, str] | None = None, *, scheme: str = "http"
) -> web.AsyncRequest:
    headers = {"Host": "home.example"}
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return make_mocked_async_request(
        "POST", "/api/auth/token", headers, remote=ip, scheme=scheme
    )


def _wrong(
    throttle: LoginThrottle, ip: str, user: str, cookies: dict[str, str] | None = None
) -> int:
    """A login with a wrong password: 0, or the seconds to wait."""
    try:
        with throttle.login(_request(ip, cookies), user):
            pass
    except TooManyAttemptsError as exc:
        return exc.retry_after
    return 0


def _right(
    throttle: LoginThrottle,
    ip: str,
    user: str,
    cookies: dict[str, str] | None = None,
    *,
    scheme: str = "http",
) -> web.Response:
    """A login with the right password: its response, with the cookie."""
    login = throttle.login(_request(ip, cookies, scheme=scheme), user)
    with login:
        login.succeeded()
    response = web.Response()
    login.remember(response)
    return response


def _device(response: web.Response) -> dict[str, str]:
    """The cookies the browser keeps from *response*."""
    return {name: morsel.value for name, morsel in response.cookies.items()}


def _begin_reset(throttle: LoginThrottle, ip: str) -> int:
    try:
        throttle.begin_reset(_request(ip))
    except TooManyAttemptsError as exc:
        return exc.retry_after
    return 0


def _fail_logins(throttle: LoginThrottle, n: int, *, ip: str, user: str) -> None:
    for _ in range(n):
        assert _wrong(throttle, ip, user) == 0


def test_limits_match_the_approved_budget():
    assert LOGIN_IP_MAX_FAILURES == 10
    assert LOGIN_USER_MAX_FAILURES == 5
    assert RESET_IP_MAX_FAILURES == 10
    assert FAILURE_WINDOW_S == 15 * 60


def test_successful_logins_do_not_count(throttle: LoginThrottle):
    # A family setting up many phones from one address: every login is right.
    for i in range(50):
        _right(throttle, "10.0.0.1", f"member{i % 6}")
    assert _wrong(throttle, "10.0.0.1", "member0") == 0


def test_ten_failures_per_ip_lock_that_ip(throttle: LoginThrottle, clock: _Clock):
    # Different usernames, so only the per-IP bucket fills.
    for i in range(LOGIN_IP_MAX_FAILURES):
        assert _wrong(throttle, "10.0.0.1", f"u{i}") == 0
    wait = _wrong(throttle, "10.0.0.1", "someone-else")
    assert 0 < wait <= FAILURE_WINDOW_S
    # Another client is unaffected.
    assert _wrong(throttle, "10.0.0.2", "someone-else") == 0


def test_five_failures_per_username_lock_that_name(throttle: LoginThrottle):
    # Five addresses, one name: the per-username bucket fills.
    for i in range(LOGIN_USER_MAX_FAILURES):
        assert _wrong(throttle, f"10.0.0.{i}", "anna") == 0
    assert _wrong(throttle, "10.0.9.9", "anna") > 0
    # Another name from the same fresh address is fine.
    assert _wrong(throttle, "10.0.9.9", "ben") == 0


def test_username_bucket_is_normalized(throttle: LoginThrottle):
    for i, spelling in enumerate(["Anna", "ANNA", " anna", "anna ", "Anna"]):
        assert _wrong(throttle, f"10.0.0.{i}", spelling) == 0
    assert _wrong(throttle, "10.0.9.9", "anna") > 0


def test_normalize_username_folds_case_width_and_space():
    assert normalize_username(" Anna ") == normalize_username("anna")
    # NFKC: a full-width spelling is the same name.
    assert normalize_username("ａｎｎａ") == normalize_username("anna")
    assert normalize_username("anna") != normalize_username("anne")


def test_success_clears_that_usernames_failures(throttle: LoginThrottle):
    _fail_logins(throttle, LOGIN_USER_MAX_FAILURES - 1, ip="10.0.0.1", user="anna")
    _right(throttle, "10.0.0.1", "anna")
    # The name's budget is whole again.
    for i in range(LOGIN_USER_MAX_FAILURES):
        assert _wrong(throttle, f"10.0.1.{i}", "anna") == 0


def test_success_refunds_only_its_own_attempt_on_the_ip(throttle: LoginThrottle):
    # Nine failures from the shared address, then one right password: the
    # address keeps its nine, so the tenth wrong one still locks it.
    for i in range(LOGIN_IP_MAX_FAILURES - 1):
        assert _wrong(throttle, "10.0.0.1", f"u{i}") == 0
    _right(throttle, "10.0.0.1", "anna")
    assert _wrong(throttle, "10.0.0.1", "zed") == 0
    assert _wrong(throttle, "10.0.0.1", "zed2") > 0


def test_locked_attempt_charges_nothing(throttle: LoginThrottle, clock: _Clock):
    _fail_logins(throttle, LOGIN_USER_MAX_FAILURES, ip="10.0.0.1", user="anna")
    for _ in range(20):
        assert _wrong(throttle, "10.0.0.1", "anna") > 0
    # The address spent five, not twenty-five: five more names fit.
    for i in range(LOGIN_IP_MAX_FAILURES - LOGIN_USER_MAX_FAILURES):
        assert _wrong(throttle, "10.0.0.1", f"x{i}") == 0


def test_retry_after_is_when_the_oldest_counted_failure_ages_out(
    throttle: LoginThrottle, clock: _Clock
):
    assert _wrong(throttle, "10.0.0.1", "anna") == 0
    clock.now += 100
    _fail_logins(throttle, LOGIN_USER_MAX_FAILURES - 1, ip="10.0.0.1", user="anna")
    assert _wrong(throttle, "10.0.0.1", "anna") == FAILURE_WINDOW_S - 100
    clock.now += FAILURE_WINDOW_S - 100
    # The first failure aged out: one try is free again.
    assert _wrong(throttle, "10.0.0.1", "anna") == 0
    assert _wrong(throttle, "10.0.0.1", "anna") > 0


def test_unknown_and_known_usernames_are_counted_alike(throttle: LoginThrottle):
    # The throttle never learns whether a name exists — it only sees the
    # name — so it cannot answer differently for one.
    for user in ("anna", "ghost"):
        for i in range(LOGIN_USER_MAX_FAILURES):
            assert _wrong(throttle, f"10.{i}.0.1", user) == 0
        assert _wrong(throttle, "10.9.9.9", user) > 0


def test_reset_failures_lock_the_ip(throttle: LoginThrottle):
    for _ in range(RESET_IP_MAX_FAILURES):
        assert _begin_reset(throttle, "10.0.0.1") == 0
    assert _begin_reset(throttle, "10.0.0.1") > 0
    assert _begin_reset(throttle, "10.0.0.2") == 0


def test_reset_and_login_budgets_are_separate(throttle: LoginThrottle):
    for _ in range(RESET_IP_MAX_FAILURES):
        assert _begin_reset(throttle, "10.0.0.1") == 0
    assert _wrong(throttle, "10.0.0.1", "anna") == 0


def test_reset_success_is_refunded_and_clears_the_login_lockout(
    throttle: LoginThrottle,
):
    # Anna locked herself out, an admin gave her a reset link.
    _fail_logins(throttle, LOGIN_USER_MAX_FAILURES, ip="10.0.0.1", user="anna")
    assert _wrong(throttle, "10.0.0.1", "anna") > 0
    for _ in range(RESET_IP_MAX_FAILURES - 1):
        assert _begin_reset(throttle, "10.0.0.1") == 0
    assert _begin_reset(throttle, "10.0.0.1") == 0
    throttle.reset_succeeded(_request("10.0.0.1"), "anna")
    # Her new password works at once.
    assert _wrong(throttle, "10.0.0.2", "anna") == 0
    # The successful redeem was refunded: one more reset fits.
    assert _begin_reset(throttle, "10.0.0.1") == 0
    assert _begin_reset(throttle, "10.0.0.1") > 0


def test_successes_per_username_are_capped(throttle: LoginThrottle):
    """One known password can't loop the endpoint for unlimited scrypt work
    and token rows: successes have a cap of their own, never handed back."""
    for i in range(LOGIN_USER_MAX_SUCCESSES):
        _right(throttle, f"10.0.0.{i}", "anna")
    assert _wrong(throttle, "10.0.9.9", "anna") > 0
    # Other people at the same address are unaffected.
    assert _wrong(throttle, "10.0.0.1", "ben") == 0


def test_parallel_successes_all_count_toward_the_cap(
    throttle: LoginThrottle, clock: _Clock
):
    """Logins that were already under way when the cap was reached count too,
    or bursts of them would each cost one slot."""
    for _ in range(LOGIN_USER_MAX_SUCCESSES - 1):
        _right(throttle, "10.0.0.1", "anna")
    clock.now += 100
    under_way = [
        throttle.login(_request(f"10.0.1.{i}"), "anna")
        for i in range(LOGIN_USER_MAX_FAILURES)
    ]
    for login in under_way:
        login.__enter__()
    for login in under_way:
        login.succeeded()
        login.__exit__(None, None, None)
    # 14 in the window. When the first nine age out, five still count.
    clock.now += FAILURE_WINDOW_S - 100
    for _ in range(LOGIN_USER_MAX_SUCCESSES - LOGIN_USER_MAX_FAILURES):
        _right(throttle, "10.0.0.1", "anna")
    assert _wrong(throttle, "10.0.0.1", "anna") > 0


def test_reset_does_not_lift_the_success_cap(throttle: LoginThrottle):
    for _ in range(LOGIN_USER_MAX_SUCCESSES):
        _right(throttle, "10.0.0.1", "anna")
    assert _begin_reset(throttle, "10.0.0.1") == 0
    throttle.reset_succeeded(_request("10.0.0.1"), "anna")
    assert _wrong(throttle, "10.0.0.1", "anna") > 0


@pytest.mark.security
def test_a_full_table_never_drops_a_locked_bucket(clock: _Clock):
    """Flooding the table with junk keys must not unlock a username."""
    throttle = LoginThrottle(known_device_key=_KEY, clock=clock, max_keys=40)
    for i in range(LOGIN_USER_MAX_FAILURES):
        assert _wrong(throttle, f"10.0.0.{i}", "admin") == 0
    assert _wrong(throttle, "10.0.9.9", "admin") > 0
    for i in range(500):
        _wrong(throttle, f"2001:db8:{i:x}::1", f"junk{i}")
        clock.now += 0.1
    assert _wrong(throttle, "10.0.9.9", "admin") > 0


@pytest.mark.security
def test_a_table_full_of_locked_buckets_fails_closed(clock: _Clock):
    throttle = LoginThrottle(known_device_key=_KEY, clock=clock, max_keys=2)
    for ip in ("10.0.0.1", "10.0.0.2"):
        for i in range(LOGIN_IP_MAX_FAILURES):
            assert _wrong(throttle, ip, f"{ip}-u{i}") == 0
        clock.now += 100
    # Both address keys are locked: a newcomer waits until the first of them
    # is free again rather than unlock anyone.
    assert _wrong(throttle, "10.0.0.3", "new") == FAILURE_WINDOW_S - 200
    assert _wrong(throttle, "10.0.0.1", "other") > 0
    assert _wrong(throttle, "10.0.0.2", "other") > 0
    clock.now += FAILURE_WINDOW_S - 200
    assert _wrong(throttle, "10.0.0.3", "new") == 0
    assert _wrong(throttle, "10.0.0.2", "other") > 0


# ── What counts ───────────────────────────────────────────────────────────


@pytest.mark.security
def test_an_attempt_counts_while_the_password_is_still_being_checked(
    throttle: LoginThrottle,
):
    """A burst of guesses can't all start before the first one is judged."""
    for i in range(LOGIN_USER_MAX_FAILURES):
        throttle.login(_request(f"10.0.0.{i}"), "anna").__enter__()
    assert _wrong(throttle, "10.0.9.9", "anna") > 0


@pytest.mark.security
async def test_hanging_up_or_an_error_spends_the_attempt(throttle: LoginThrottle):
    """The password check runs on when the client is gone: an attempt that
    came back then would buy unlimited checks."""

    async def attempt(ip: str) -> None:
        with throttle.login(_request(ip), "anna"):
            await asyncio.sleep(60)

    for i in range(LOGIN_USER_MAX_FAILURES - 1):
        task = asyncio.create_task(attempt(f"10.0.0.{i}"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(OSError), throttle.login(_request("10.0.1.1"), "anna"):
        raise OSError("disk")
    assert _wrong(throttle, "10.0.9.9", "anna") > 0


# ── Known devices ─────────────────────────────────────────────────────────


@pytest.mark.security
def test_a_known_device_gets_in_while_the_address_is_locked(throttle: LoginThrottle):
    """A child guessing on the family's one address doesn't lock out the
    phones the family already uses."""
    phone = _device(_right(throttle, "10.0.0.1", "anna"))
    for i in range(LOGIN_IP_MAX_FAILURES):
        assert _wrong(throttle, "10.0.0.1", f"u{i}") == 0
    _right(throttle, "10.0.0.1", "anna", phone)
    # A new device waits, and so does somebody else on Anna's phone.
    assert _wrong(throttle, "10.0.0.1", "anna") > 0
    assert _wrong(throttle, "10.0.0.1", "ben", phone) > 0


@pytest.mark.security
def test_a_known_device_gets_in_while_the_name_is_locked(throttle: LoginThrottle):
    phone = _device(_right(throttle, "10.0.0.1", "anna"))
    _fail_logins(throttle, LOGIN_USER_MAX_FAILURES, ip="203.0.113.1", user="anna")
    assert _wrong(throttle, "203.0.113.2", "anna") > 0
    _right(throttle, "10.0.0.1", " ANNA", phone)
    # That didn't give the stranger new guesses.
    assert _wrong(throttle, "203.0.113.2", "anna") > 0


@pytest.mark.security
def test_guesses_from_known_devices_are_limited(throttle: LoginThrottle):
    """Somebody who knew an old password can't use its cookies to guess the
    new one without end: five per device, 25 for all of the name's devices."""
    devices = [
        _device(_right(throttle, "10.0.0.1", "anna"))
        for _ in range(LOGIN_USER_MAX_SUCCESSES - 1)
    ]
    checked = 0
    for device in devices:
        for _ in range(LOGIN_USER_MAX_FAILURES):
            checked += _wrong(throttle, "10.0.0.1", "anna", device) == 0
        assert _wrong(throttle, "10.0.0.1", "anna", device) > 0
    assert checked == 5 * LOGIN_USER_MAX_FAILURES
    # None of them counted for the address or for other devices.
    assert _wrong(throttle, "10.0.0.1", "anna") == 0


def test_a_known_devices_success_clears_its_own_failures(throttle: LoginThrottle):
    phone = _device(_right(throttle, "10.0.0.1", "anna"))
    for _ in range(3):
        for _ in range(LOGIN_USER_MAX_FAILURES - 1):
            assert _wrong(throttle, "10.0.0.1", "anna", phone) == 0
        _right(throttle, "10.0.0.1", "anna", phone)


def test_a_known_device_stays_under_the_success_cap(throttle: LoginThrottle):
    phone = _device(_right(throttle, "10.0.0.1", "anna"))
    for _ in range(LOGIN_USER_MAX_SUCCESSES - 1):
        _right(throttle, "10.0.0.1", "anna", phone)
    assert _wrong(throttle, "10.0.0.1", "anna", phone) > 0


def test_reset_lifts_the_lockout_of_a_known_device(throttle: LoginThrottle):
    phone = _device(_right(throttle, "10.0.0.1", "anna"))
    for _ in range(LOGIN_USER_MAX_FAILURES):
        assert _wrong(throttle, "10.0.0.1", "anna", phone) == 0
    assert _wrong(throttle, "10.0.0.1", "anna", phone) > 0
    assert _begin_reset(throttle, "10.0.0.1") == 0
    throttle.reset_succeeded(_request("10.0.0.1"), "anna")
    assert _wrong(throttle, "10.0.0.1", "anna", phone) == 0


@pytest.mark.security
def test_forged_and_foreign_cookies_are_ignored(throttle: LoginThrottle, clock: _Clock):
    ours = _device(_right(throttle, "10.0.0.1", "anna"))
    ((name, value),) = ours.items()
    expires, device, signature = value.split(".")
    other_home = LoginThrottle(
        known_device_key=derive_known_device_key(b"t" * 32), clock=clock
    )
    theirs = _device(_right(other_home, "10.0.0.1", "anna"))
    _fail_logins(throttle, LOGIN_USER_MAX_FAILURES, ip="203.0.113.1", user="anna")
    for value in (
        f"{int(expires) + 1}.{device}.{signature}",
        f"{expires}.{'A' * 22}.{signature}",
        f"{expires}.{device}.{'A' * 43}",
        *theirs.values(),
        "",
    ):
        assert _wrong(throttle, "10.0.0.2", "anna", {name: value}) > 0, value
    assert _wrong(throttle, "10.0.0.2", "anna", ours) == 0


@pytest.mark.security
def test_the_cookie_is_hidden_from_scripts_and_names_nobody(throttle: LoginThrottle):
    ((name, plain),) = _right(throttle, "10.0.0.1", "anna").cookies.items()
    assert name.startswith("sh_known_device_")
    assert plain.http_only and not plain.secure
    assert plain.max_age == KNOWN_DEVICE_MAX_AGE_S
    assert "anna" not in name + plain.value
    ((name, tls),) = _right(
        throttle, "10.0.0.1", "anna", scheme="https"
    ).cookies.items()
    assert name.startswith("__Host-sh_known_device_")
    assert tls.http_only and tls.secure


def test_known_devices_survive_a_restart(throttle: LoginThrottle, clock: _Clock):
    phone = _device(_right(throttle, "10.0.0.1", "anna"))
    restarted = LoginThrottle(
        known_device_key=derive_known_device_key(b"s" * 32), clock=clock
    )
    _fail_logins(restarted, LOGIN_USER_MAX_FAILURES, ip="203.0.113.1", user="anna")
    _right(restarted, "10.0.0.1", "anna", phone)


def test_known_device_key_needs_a_seed_and_differs_from_it():
    assert len(_KEY) == 32
    assert _KEY != b"s" * 32
    assert _KEY != derive_known_device_key(b"t" * 32)
    with pytest.raises(ValueError):
        derive_known_device_key(b"")
