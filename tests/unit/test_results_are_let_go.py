"""When a finished result leaves the outbox: names are the faults, ages are numbers."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest

from letapis_extract.spool import SpoolLayout

DAY = 24 * 3600.0
NOW = 1_800_000_000.0


def _result(spool: SpoolLayout, name: str, *, at: float, source: str = "", picture: str = "") -> Path:
    directory = spool.outbox / name
    (directory / "result").mkdir(parents=True)
    (directory / "result" / "index.md").write_text("text")
    if picture:
        (directory / "result" / "fig_1.png").write_bytes(b"png")
        (directory / "result" / "meta.yaml").write_text(json.dumps({"figures": {"1": picture}}))
    (directory / "spec.json").write_text(json.dumps({"source_ref": source or name, "sha256": name}))
    (directory / "status.json").write_text(json.dumps({"state": "done", "reason": ""}))
    for place in ("result", "spec.json", "status.json"):
        os.utime(directory / place, (at, at))
    return directory


@pytest.fixture
def spool(tmp_path: Path) -> SpoolLayout:
    made = SpoolLayout(tmp_path / "spool")
    made.ensure()
    return made


def test_a_result_nobody_needs_stays_for_good(spool: SpoolLayout) -> None:
    from letapis_extract.tasks.forgetting import forget_results

    _result(spool, "old", at=NOW - 8 * DAY)
    _result(spool, "young", at=NOW - 6 * DAY)
    forget_results(spool, NOW - 7 * DAY, keeps_pictures=False)
    assert os.listdir(spool.outbox) == ["young"]


@pytest.mark.parametrize("needed", ["status.json", "spec.json", "result.1"])
def test_a_result_needed_yesterday_is_taken_away(spool: SpoolLayout, needed: str) -> None:
    from letapis_extract.tasks.forgetting import forget_results

    directory = _result(spool, "old", at=NOW - 30 * DAY)
    if needed == "result.1":
        (directory / needed).mkdir()
    os.utime(directory / needed, (NOW - DAY, NOW - DAY))  # fetched, named to an engine, revised
    forget_results(spool, NOW - 7 * DAY, keeps_pictures=False)
    assert directory.is_dir()


def test_a_result_fetched_since_it_was_judged_is_taken_away(spool: SpoolLayout) -> None:
    from letapis_extract.tasks.forgetting import take_away

    directory = _result(spool, "old", at=NOW - 30 * DAY)
    os.utime(directory / "status.json", (NOW, NOW))  # the cleaning was at the thousand before it
    take_away(directory, NOW - 7 * DAY)
    assert directory.is_dir()


def test_a_worker_told_to_leave_cleans_to_the_end(spool: SpoolLayout) -> None:
    from letapis_extract.tasks.forgetting import forget_results

    _result(spool, "old", at=NOW - 30 * DAY)
    leaving = threading.Event()
    leaving.set()
    forget_results(spool, NOW - 7 * DAY, keeps_pictures=False, leaving=leaving)
    assert os.listdir(spool.outbox) == ["old"]


@pytest.mark.parametrize(("keeps_pictures", "left"), [(True, ["now"]), (False, [])])
def test_a_new_strong_model_finds_no_pictures_or_finds_them_twice(
    spool: SpoolLayout, keeps_pictures: bool, left: list[str]
) -> None:
    from letapis_extract.tasks.forgetting import forget_results

    _result(spool, "before", at=NOW - 40 * DAY, source="/d/a.docx", picture="unavailable")
    _result(spool, "now", at=NOW - 30 * DAY, source="/d/a.docx", picture="unavailable")
    _result(spool, "text", at=NOW - 30 * DAY)
    _result(spool, "icon", at=NOW - 30 * DAY, picture="skipped:small")  # no model is ever asked about it
    forget_results(spool, NOW - 7 * DAY, keeps_pictures=keeps_pictures)
    assert os.listdir(spool.outbox) == left


def test_a_moved_clock_takes_at_once_what_nobody_has_fetched() -> None:
    from letapis_extract.tasks.forgetting import Hour

    hour = Hour(NOW, lasts_s=3600.0, step_at_most_s=60.0)
    assert not hour.is_over(NOW + 50)
    month = NOW + 30 * DAY  # the clock was put forward, or the machine slept
    assert not hour.is_over(month)
    passed = [hour.is_over(month + at) for at in range(50, 3700, 50)]
    assert passed.index(True) == 3600 // 50 - 1, "the engine has an hour, and then it is over"
    assert not hour.is_over(NOW), "the clock was put back"


def test_the_worker_never_comes_to_the_cleaning(spool: SpoolLayout) -> None:
    from letapis_extract.tasks.forgetting import forget_every_hour

    _result(spool, "old", at=time.time() - 8 * DAY)

    async def an_hour_of_a_fifth_of_a_second() -> None:
        cleaning = asyncio.create_task(forget_every_hour(spool, keeps_pictures=False, hour_s=0.2, step_s=0.05))
        async with asyncio.timeout(20):
            while (spool.outbox / "old").exists():
                await asyncio.sleep(0.05)
        cleaning.cancel()

    asyncio.run(an_hour_of_a_fifth_of_a_second())
