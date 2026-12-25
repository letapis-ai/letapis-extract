"""The executor's heavy read takes its deadline from the reader when the
reader reports one, and from the setting otherwise. The core knows nothing of PDF.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from letapis_extract.config import LimitsConfig, Settings
from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.spool import SpoolLayout


class Reader:
    def __init__(self, sleep_s: float, deadline=None, raises: bool = False) -> None:
        self.sleep_s = sleep_s
        self._deadline = deadline
        self._raises = raises

    def read(self, path, workdir):
        time.sleep(self.sleep_s)
        return ResultFolder(markdown="done")


class Reporting(Reader):
    def deadline_s(self, path):
        if self._raises:
            raise RuntimeError("cannot count pages")
        return self._deadline


def _executor(tmp_path: Path, timeout_s: float):
    from letapis_extract.tasks.executor import Executor

    settings = Settings(limits=LimitsConfig(heavy_read_timeout_s=timeout_s))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    return Executor(settings, spool)


async def _read(executor, reader, tmp_path: Path):
    source = tmp_path / "file.bin"
    source.write_bytes(b"x")
    from letapis_extract.tasks.executor import _READ_POOL

    return await executor._read_within_deadline(
        _READ_POOL, reader, source, tmp_path, "doc.bin", executor.settings.limits.heavy_read_timeout_s,
    )


async def test_the_reader_deadline_lets_a_long_read_finish(tmp_path: Path) -> None:
    executor = _executor(tmp_path, timeout_s=0.2)
    outcome = await _read(executor, Reporting(sleep_s=0.6, deadline=5.0), tmp_path)
    assert isinstance(outcome, ResultFolder), outcome
    assert executor._stopping is False


async def test_the_reader_deadline_can_be_shorter_than_the_setting(tmp_path: Path) -> None:
    executor = _executor(tmp_path, timeout_s=5.0)
    outcome = await _read(executor, Reporting(sleep_s=1.2, deadline=0.2), tmp_path)
    assert isinstance(outcome, Refusal) and outcome.code == "timeout"
    assert executor._stopping is True


async def test_a_reader_without_a_deadline_gets_the_setting(tmp_path: Path) -> None:
    executor = _executor(tmp_path, timeout_s=0.2)
    outcome = await _read(executor, Reader(sleep_s=1.0), tmp_path)
    assert isinstance(outcome, Refusal) and outcome.code == "timeout"


@pytest.mark.parametrize("raises,deadline", [(True, None), (False, None)])
async def test_a_reader_that_cannot_report_falls_back_to_the_setting(
    tmp_path: Path, raises: bool, deadline
) -> None:
    executor = _executor(tmp_path, timeout_s=0.2)
    outcome = await _read(
        executor, Reporting(sleep_s=1.0, deadline=deadline, raises=raises), tmp_path
    )
    assert isinstance(outcome, Refusal) and outcome.code == "timeout"


# A deadline is a finite positive number that is not a bool; anything else the reader
# answers is not a deadline, and the setting rules (with a line in the log).


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), 0, -1, "5", [3.0]])
async def test_an_unusable_deadline_gives_the_setting_and_a_log_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad
) -> None:
    executor = _executor(tmp_path, timeout_s=0.3)
    with caplog.at_level("WARNING"):
        outcome = await _read(executor, Reporting(sleep_s=1.2, deadline=bad), tmp_path)
    assert isinstance(outcome, Refusal) and outcome.code == "timeout", outcome
    assert any("deadline" in record.getMessage() for record in caplog.records), caplog.text


async def test_a_bool_deadline_is_not_one_second(tmp_path: Path) -> None:
    executor = _executor(tmp_path, timeout_s=5.0)
    outcome = await _read(executor, Reporting(sleep_s=1.5, deadline=True), tmp_path)
    assert isinstance(outcome, ResultFolder), outcome


async def test_a_large_finite_deadline_is_taken_as_it_is(tmp_path: Path) -> None:
    executor = _executor(tmp_path, timeout_s=0.2)
    outcome = await _read(executor, Reporting(sleep_s=0.6, deadline=300), tmp_path)
    assert isinstance(outcome, ResultFolder), outcome
