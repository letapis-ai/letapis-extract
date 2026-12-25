"""A heartbeat that cannot be read means "no worker", never an exception out of /health."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from letapis_extract.api.health import read_heartbeat, worker_picture
from letapis_extract.spool import SpoolLayout


def beat(tmp_path: Path, text: str) -> SpoolLayout:
    spool = SpoolLayout(tmp_path)
    spool.heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
    spool.heartbeat_file.write_text(text, encoding="utf-8")
    return spool


def assert_no_worker(spool: SpoolLayout) -> None:
    assert read_heartbeat(spool) == (None, None, {})
    assert worker_picture(spool) is None


@pytest.mark.parametrize("text", ["[1, 2]", '{"ts": 5}', '{"ts": "2026-12-22T10:00:00"}'],
                         ids=["not_an_object", "time_not_a_string", "time_without_zone"])
def test_a_beat_of_the_wrong_shape_does_not_break_health(tmp_path: Path, text: str) -> None:
    assert_no_worker(beat(tmp_path, text))


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any file")
def test_a_beat_that_cannot_be_opened_does_not_break_health(tmp_path: Path) -> None:
    spool = beat(tmp_path, "{}")
    spool.heartbeat_file.chmod(0)

    assert_no_worker(spool)


def test_a_beat_that_cannot_be_written_fills_the_log_with_one_line(tmp_path, caplog) -> None:
    from letapis_extract.config import Settings
    from letapis_extract.spool import SpoolLayout
    from letapis_extract.tasks.executor import Executor

    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(Settings(), spool, warm_readers=False)
    in_the_way = spool.heartbeat_file.with_suffix(".tmp")
    in_the_way.mkdir()  # the beat is written here first
    said = lambda: sum("beat" in line for line in caplog.messages)  # noqa: E731
    assert [executor._beat_lands() for _ in range(3)] == [False] * 3 and said() == 1
    in_the_way.rmdir()
    assert executor._beat_lands()
    in_the_way.mkdir()
    assert not executor._beat_lands() and said() == 2, "a new trouble is kept silent"
