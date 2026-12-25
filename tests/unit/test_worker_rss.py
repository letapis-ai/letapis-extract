"""The worker memory watchdog must see the worker rss where `ps` does not exist (the service image)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from letapis_extract.tasks.executor import current_rss_mb


def test_rss_is_read_from_the_process_status_file(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmPeak:\t 3000000 kB\nVmRSS:\t 2097152 kB\nThreads:\t4\n")

    assert current_rss_mb(status_path=status) == 2048.0


@pytest.mark.skipif(shutil.which("ps") is None, reason="needs ps, the macOS path")
def test_without_a_status_file_rss_is_still_measured(tmp_path: Path) -> None:
    # macOS has no /proc: the watchdog and the panel heartbeat must keep working there.
    assert current_rss_mb(status_path=tmp_path / "no_such_status") > 0.0


def test_a_byte_that_is_not_text_in_the_status_file_does_not_blind_the_watchdog(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_bytes(b"Name:\t\xff\xfe\nVmRSS:\t 2097152 kB\n")

    assert current_rss_mb(status_path=status) == 2048.0


def test_the_peak_is_the_kernel_high_water_mark_not_the_current_rss(tmp_path: Path) -> None:
    from letapis_extract.tasks.executor import peak_rss_mb

    status = tmp_path / "status"
    status.write_text("VmPeak:\t 9000000 kB\nVmHWM:\t 3145728 kB\nVmRSS:\t 2097152 kB\n")

    assert peak_rss_mb(status_path=status) == 3072.0


def test_without_a_status_file_the_peak_is_still_measured(tmp_path: Path) -> None:
    from letapis_extract.tasks.executor import peak_rss_mb

    # A test process peaks at tens of MiB to a few GiB: a factor of 1024 either way leaves this range.
    assert 10.0 < peak_rss_mb(status_path=tmp_path / "no_such_status") < 10_000.0
