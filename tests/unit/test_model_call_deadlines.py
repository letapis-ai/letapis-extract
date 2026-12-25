"""A model call with its overhead fits the budget of the task that waits for it, on every path."""

from __future__ import annotations

import time
from pathlib import Path

from letapis_extract.config import LimitsConfig, Settings
from letapis_extract.readers import pictures
from letapis_extract.readers.base import Figure, ResultFolder
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor

# The call, the port probe before it, and room to encode the picture and export the answer.
NEEDED_S = pictures.VLM_CALL_TIMEOUT_S + pictures.PROBE_TIMEOUT_S + 30


def test_a_picture_task_is_given_time_for_its_call(tmp_path: Path) -> None:
    reader = pictures.build_reader(max_file_bytes=10_000_000, model_url="http://127.0.0.1:1/v1")

    assert reader.deadline_s(tmp_path / "scan.png") >= NEEDED_S


def test_a_figure_read_waits_as_long_as_the_picture_reader_asks(tmp_path: Path) -> None:
    class SlowReader:
        def deadline_s(self, path):
            return 30.0

        def read(self, path, workdir):
            time.sleep(0.5)
            return ResultFolder(markdown="words")

    executor = Executor(Settings(limits=LimitsConfig(heavy_read_timeout_s=0.1, min_figure_side=1)),
                        SpoolLayout(tmp_path / "spool"))
    outcome = ResultFolder(markdown="doc", figures=[Figure(index=1, png=b"picture", md="")])

    outcomes, _ = executor._fill_figures(outcome, tmp_path, SlowReader(), "doc.pdf")

    assert outcomes == {1: "text"}


def test_a_scan_page_has_time_for_both_calls_and_the_port_checks() -> None:
    from letapis_extract.readers.pdf import pdf_deadline_s

    per_page = 2 * (pictures.VLM_CALL_TIMEOUT_S + pictures.PROBE_TIMEOUT_S) + pictures.PROBE_TIMEOUT_S

    assert pdf_deadline_s(layer_pages=0, scan_pages=10) >= 10 * (per_page + 10)
