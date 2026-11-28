"""Which files of a space row this household ships, and how many (v_86, v_92)."""

from __future__ import annotations

from socialhome.config import MIN_DIRECT_UPLOAD_BYTES_PER_S
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.space import SpaceMember
from socialhome.federation.sync.space import file_gate as gate_mod
from socialhome.federation.sync.space.file_gate import (
    BUDGET_MAX_FILES,
    BUDGET_WINDOW_S,
    DEFAULT_DIRECT_UPLOAD_BYTES_PER_S,
    MAX_ASKED_FILE_BYTES,
    CatchUpFileGates,
    DirectUploadBudget,
    fits_on_request,
    local_file_size,
)
from socialhome.services.space_media_sync_service import MAX_INFLIGHT_FILE_BYTES

SP = "sp-g"
SC = f"api/media/{space_content_media_name(SP, 'a' * 64, 'x.webp')}"
LEGACY = "api/media/sd-0123456789abcdef.webp"


class _Spaces:
    def __init__(self, members: list[SpaceMember], local: list[str]) -> None:
        self._members = members
        self._local = local

    async def list_members(self, space_id: str) -> list[SpaceMember]:
        return list(self._members) if space_id == SP else []

    async def list_local_member_user_ids(self, space_id: str) -> list[str]:
        return list(self._local) if space_id == SP else []


def _member(user_id: str, role: str) -> SpaceMember:
    return SpaceMember(space_id=SP, user_id=user_id, role=role, joined_at="")


def _gates(*, host: bool = False, role: str = "member") -> CatchUpFileGates:
    async def _authority(space_id: str) -> bool:
        return host

    return CatchUpFileGates(
        space_repo=_Spaces([_member("u-me", role), _member("u-x", "member")], ["u-me"]),
        roster_authority=_authority,
    )


async def test_the_host_ships_every_file_of_every_row():
    for fills in (False, True):
        gate = await _gates(host=True).for_space(SP, fills=fills)
        assert gate.ship("u-x", [SC, LEGACY]) == [SC, LEGACY]
        assert gate.ship(None, [LEGACY]) == [LEGACY]


async def test_a_catch_up_ships_only_our_own_peoples_files():
    """A full catch-up (no fills) is the host's job for other people's
    files: even a moderator household ships only its own people's."""
    for role in ("member", "moderator", "admin"):
        gate = await _gates(role=role).for_space(SP)
        assert gate.ship("u-me", [SC, LEGACY]) == [SC, LEGACY]
        assert gate.ship("u-x", [SC, LEGACY]) == []
        assert gate.ship(None, [SC]) == []


async def test_a_trusted_household_fills_other_peoples_files_on_request():
    """``fills`` (a SPACE_MEDIA_WANTED match that proved the bytes' content
    name) lets an admin / moderator household ship another person's file —
    a plain member household never."""
    for role in ("moderator", "admin"):
        gate = await _gates(role=role).for_space(SP, fills=True)
        assert gate.ship("u-x", [LEGACY]) == [LEGACY]
    plain = await _gates(role="member").for_space(SP, fills=True)
    assert plain.ship("u-x", [SC]) == []
    assert plain.ship("u-me", [SC]) == [SC]


async def test_local_file_size_reads_the_media_dir_only(tmp_path):
    (tmp_path / "a.webp").write_bytes(b"12345")
    assert await local_file_size(tmp_path, "api/media/a.webp") == 5
    assert await local_file_size(tmp_path, "api/media/missing.webp") is None
    assert await local_file_size(tmp_path, "api/media/..") is None


# ── The direct upload budget (owner 2026-11-28, decision A) ──────────────


MIB = 1024 * 1024


def test_the_budget_is_sized_to_the_holders_uplink():
    """Bytes per window from the holder's rate (``[federation]
    direct_upload_bytes_per_s``, default 6 MiB/s): one requester takes at
    most half of it, so a second always has room."""
    assert (BUDGET_WINDOW_S, BUDGET_MAX_FILES) == (600.0, 3000)
    budget = DirectUploadBudget(bytes_per_s=6 * MIB, clock=lambda: 0.0)
    assert budget.holder_bytes == 6 * MIB * 600
    assert budget.requester_bytes == 3 * MIB * 600
    default = DirectUploadBudget(clock=lambda: 0.0)
    assert default.holder_bytes == DEFAULT_DIRECT_UPLOAD_BYTES_PER_S * 600


def test_a_200_mib_file_and_a_2_gib_gallery_take_minutes_not_hours():
    """The owner's numbers: 200 MiB (25 pieces) fits one requester's window
    at once; a 2 GiB gallery takes two windows (≈ 10–20 min) at the default
    rate, never the old 32 MiB / 30 min (≈ 32 h)."""
    now = [0.0]
    budget = DirectUploadBudget(clock=lambda: now[0])
    assert all(budget.take("req", 8 * MIB) for _ in range(25))
    sent, windows = 0, 0
    while sent < 2048 * MIB:
        while sent < 2048 * MIB and budget.take("newcomer", 4 * MIB):
            sent += 4 * MIB
        windows += 1
        now[0] += BUDGET_WINDOW_S
    assert windows <= 2


def test_one_requester_never_takes_the_whole_holder():
    budget = DirectUploadBudget(bytes_per_s=2 * MIB, clock=lambda: 0.0)
    share = budget.requester_bytes
    assert budget.take("a", share)
    assert not budget.take("a", 1)
    assert budget.exhausted("a")
    assert not budget.exhausted("b")
    # A second heavy one gets the shared part left (I8: a quarter of the
    # window stays for light requesters).
    assert not budget.take("b", share)
    assert budget.take("b", share - budget.reserved_bytes)
    assert budget.exhausted("b")
    # A light requester still gets its light share from the reserve …
    assert not budget.exhausted("c")
    assert budget.take("c", budget.light_bytes)
    # … and once the whole window is spent, everyone waits.
    assert budget.take("d", budget.light_bytes)
    assert budget.take("e", budget.light_bytes)
    assert budget.take("f", budget.light_bytes)
    assert budget.exhausted("g")
    assert not budget.take("g", 1)


def test_files_per_window_bound_the_requests_too():
    budget = DirectUploadBudget(clock=lambda: 0.0)
    assert all(budget.take("req", 1) for _ in range(BUDGET_MAX_FILES))
    assert not budget.take("req", 1)
    assert budget.exhausted("req")


def test_the_window_turns_over():
    now = [1000.0]
    budget = DirectUploadBudget(bytes_per_s=1 * MIB, clock=lambda: now[0])
    assert budget.take("req", budget.requester_bytes)
    assert budget.exhausted("req")
    now[0] += BUDGET_WINDOW_S
    assert not budget.exhausted("req")
    assert budget.take("req", 1)


def test_a_file_that_would_pass_the_bytes_is_refused_without_a_charge():
    budget = DirectUploadBudget(clock=lambda: 0.0)
    assert budget.take("req", budget.requester_bytes - 10)
    assert not budget.take("req", 11)
    assert budget.take("req", 10)
    assert budget.exhausted("req")


def test_the_rate_never_drops_below_the_floor():
    budget = DirectUploadBudget(bytes_per_s=1, clock=lambda: 0.0)
    assert budget.holder_bytes == MIN_DIRECT_UPLOAD_BYTES_PER_S * 600


def test_the_budget_remembers_a_bounded_number_of_windows(monkeypatch):
    monkeypatch.setattr(gate_mod, "BUDGET_TRACKED", 2)
    monkeypatch.setattr(gate_mod, "BUDGET_MAX_FILES", 1)
    budget = DirectUploadBudget(clock=lambda: 0.0)
    for requester in ("a", "b", "c"):
        assert budget.take(requester, 1)
    # "a" was dropped (oldest): a fresh window.
    assert not budget.exhausted("a")
    assert budget.exhausted("c")


async def test_own_only_ships_this_households_people_even_for_the_authority():
    """``own_only`` (sender-bound files): only our own people's rows, also
    when we hold the roster authority (which ships every file otherwise)."""

    class _Spaces:
        async def list_local_member_user_ids(self, space_id):
            return ["u-me"]

        async def list_members(self, space_id):
            return []

    async def _authority(space_id):
        return True

    gate = await CatchUpFileGates(
        space_repo=_Spaces(), roster_authority=_authority
    ).for_space("sp", fills=True)
    assert gate.ship("u-other", ["a"]) == ["a"]
    assert gate.own_only("u-other", ["a"]) == []
    assert gate.own_only("u-me", ["a"]) == ["a"]


def test_a_file_shipped_whole_on_request_fits_the_outbox_in_flight_bound():
    """Fable round 3, I2: the outbox reads a file whole before it sends it,
    and its in-flight bound holds only for files up to that bound — a
    larger file asked for whole (a request, a resume) is never shipped; a
    big file comes in pieces (v_97) or from the cache."""
    assert MAX_ASKED_FILE_BYTES <= MAX_INFLIGHT_FILE_BYTES
    assert fits_on_request(0)
    assert fits_on_request(MAX_ASKED_FILE_BYTES)
    assert not fits_on_request(MAX_ASKED_FILE_BYTES + 1)
    assert not fits_on_request(200 * MIB)
    assert not fits_on_request(None)


def _spend(budget, requester, total, step=32 * MIB):
    """Charge *requester* up to *total* bytes in files of *step*."""
    sent = 0
    while sent + step <= total and budget.take(requester, step):
        sent += step
    return sent


def test_two_heavy_requesters_never_starve_a_light_one():
    """Fable round 3, I8: two fast requesters used to spend the whole
    holder window (half each) and every other requester waited 10 minutes.
    A slice of the window is kept for requesters that took little so far."""
    budget = DirectUploadBudget(clock=lambda: 0.0)
    heavy = _spend(budget, "heavy-1", budget.requester_bytes)
    heavy += _spend(budget, "heavy-2", budget.requester_bytes)
    assert heavy <= budget.holder_bytes - budget.reserved_bytes
    assert not budget.take("heavy-1", 32 * MIB)
    assert not budget.take("heavy-2", 32 * MIB)
    # A third heavy one finds the shared part spent …
    third = _spend(budget, "heavy-3", budget.requester_bytes)
    assert third <= budget.light_bytes
    # … a newcomer asking for a few files still gets them.
    assert not budget.exhausted("light")
    assert budget.take("light", 8 * MIB)
    # The reserve is for light requesters only: past its light share a
    # requester waits for the next window.
    assert _spend(budget, "light", budget.requester_bytes) < budget.light_bytes
    assert not budget.take("light", 32 * MIB)


def test_the_reserve_is_a_slice_of_the_window():
    budget = DirectUploadBudget(clock=lambda: 0.0)
    assert 0 < budget.reserved_bytes < budget.requester_bytes
    assert budget.light_bytes <= budget.reserved_bytes
    # One requester alone still gets its full share at once.
    assert _spend(budget, "only", budget.requester_bytes) > (
        budget.requester_bytes - 32 * MIB
    )
