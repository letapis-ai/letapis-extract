"""What the keeper of the worker decides from one look at it. Time is an argument."""

from __future__ import annotations

import pytest


def _keeper(beat_limit_s: float = 30.0):
    from letapis_extract.keeper import Keeper

    keeper = Keeper(beat_limit_s=beat_limit_s)
    keeper.started(0.0)
    return keeper


def _look_every_second(keeper, first: int, last: int, gone=None, beat=None) -> list[str]:
    return [keeper.look(float(now), gone=gone, beat=beat) for now in range(first, last + 1)]


def test_a_worker_whose_beat_stopped_is_left_hanging():
    keeper = _keeper()
    assert _look_every_second(keeper, 1, 31, beat="a") == ["wait"] * 31
    assert keeper.look(32.0, gone=None, beat="a") == "kill"


def test_a_worker_that_slept_with_the_machine_is_killed():
    keeper = _keeper()
    _look_every_second(keeper, 1, 20, beat="a")
    assert keeper.look(4000.0, gone=None, beat="a") == "wait"
    # Awake, it gets the whole limit again, and a beat that never comes is still seen.
    after = _look_every_second(keeper, 4001, 4031, beat="a")
    assert after[:-1] == ["wait"] * 30 and after[-1] == "kill"


def test_a_worker_still_loading_its_readers_is_killed_for_having_no_beat():
    keeper = _keeper()
    assert set(_look_every_second(keeper, 1, 90)) == {"wait"}


def test_a_worker_that_falls_at_once_is_started_without_a_growing_pause():
    keeper = _keeper()
    now, pauses = 1.0, []
    for _ in range(9):
        died = now
        while keeper.look(now, gone="exit code 1", beat=None) != "start":
            now += 1.0
        pauses.append(now - died)
        keeper.started(now)
        now += 1.0
    assert pauses == [1, 2, 4, 8, 16, 32, 60, 60, 60]


def test_a_worker_that_leaves_after_long_work_waits_as_if_it_had_fallen():
    keeper = _keeper()
    _look_every_second(keeper, 1, 100, beat="a")
    assert keeper.look(101.0, gone="left by itself", beat=None) == "start"


def test_a_falling_worker_does_not_say_why():
    keeper = _keeper()
    keeper.look(1.0, gone="exit code 1: no space", beat=None)
    keeper.started(2.0)
    keeper.look(3.0, gone="exit code 1: no space", beat=None)
    state = keeper.state(3.5)
    assert state == {
        "running": False, "falls_in_a_row": 2, "last_exit": "exit code 1: no space", "starts_in_s": 1.5,
    }


def test_a_worker_whose_beat_cannot_be_read_any_more_passes_for_a_living_one():
    keeper = _keeper()
    _look_every_second(keeper, 1, 20, beat="a")
    assert "kill" in _look_every_second(keeper, 21, 60, beat=None)


def test_a_worker_is_killed_for_a_beat_the_full_disk_did_not_take():
    keeper = _keeper()
    keeper.look(1.0, gone=None, beat="a")
    steps = [keeper.look(float(now), gone=None, beat="a", beat_can_land=False) for now in range(2, 100)]
    assert set(steps) == {"wait"}
    assert keeper.look(100.0, gone=None, beat="a") == "wait"


def test_a_killed_worker_is_said_to_have_died_of_its_last_log_line():
    from letapis_extract.keeper import how_it_ended

    assert how_it_ended(-9, "a warning of an hour ago") == "ended by SIGKILL"
    assert how_it_ended(1, "OSError: no space") == "exit code 1: OSError: no space"
    assert how_it_ended(0, "worker leaves: it holds 3000 MB") == "left by itself: worker leaves: it holds 3000 MB"


@pytest.mark.parametrize(("platform", "group", "ends"), [
    ("win32", None, False),  # it has no groups, and asking for one kept the worker alive
    ("linux", 7, True), ("darwin", 7, True),
    ("linux", 1, False),  # the group is somebody else's: a container, a shell
])
def test_a_leaving_worker_ends_a_group_it_has_not(platform: str, group: int | None, ends: bool) -> None:
    from letapis_extract.keeper import ends_its_group

    assert ends_its_group(platform, pid=7, group=group) is ends
