"""The GFS relay leg of a direct exchange is paced to the GFS's media byte
budget (Fable round 3, I4)."""

from __future__ import annotations

from socialhome.federation.relay_pacer import DIRECT_RELAY_BYTES_PER_S, RelayPacer

MIB = 1024 * 1024


def test_the_default_rate_stays_under_the_gfs_media_budget():
    """The GFS takes 64 MiB of media frames a minute from one address
    (per node, ``EnvelopeMediaConfig.media_ip_bytes_per_minute``)."""
    assert DIRECT_RELAY_BYTES_PER_S * 60 <= 64 * MIB


def test_sends_are_spaced_by_their_size():
    now = [100.0]
    pacer = RelayPacer(bytes_per_s=MIB, clock=lambda: now[0])
    assert pacer.reserve(MIB // 2, max_wait_s=10.0) == 0.0
    assert pacer.reserve(MIB // 2, max_wait_s=10.0) == 0.5
    assert pacer.reserve(MIB, max_wait_s=10.0) == 1.0
    now[0] += 5.0  # idle time is not banked
    assert pacer.reserve(MIB, max_wait_s=10.0) == 0.0


def test_a_send_that_would_wait_too_long_is_not_reserved():
    now = [0.0]
    pacer = RelayPacer(bytes_per_s=MIB, clock=lambda: now[0])
    assert pacer.reserve(4 * MIB, max_wait_s=1.0) == 0.0
    assert pacer.reserve(MIB, max_wait_s=1.0) is None
    # Nothing was reserved: the next one waits as long as before.
    assert pacer.reserve(MIB, max_wait_s=5.0) == 4.0
