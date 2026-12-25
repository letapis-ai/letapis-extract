"""A figure read that overruns its deadline is recorded.

The second pass (embedded pictures of a document, read by the pictures reader)
gets the same per-read deadline as a direct heavy task. When a figure read
overruns it, the worker is stopping: the figures the pass never reached are
not read — they say WHY they are skipped, and the hung figure is recorded
with its size in the task record (meta.yaml) and in the journal.

No model: the pictures reader is a stub declared through an entry point; the
office reader is a stub object passed as a reader override. The docx fixture
is drawn by the probe — never copied from real files.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import pytest
import yaml

from letapis_extract.config import LimitsConfig, Settings
from letapis_extract.readers.base import Figure, ResultFolder
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TaskSpec

SLOW_PNG_MODULE = '''
import time
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="slow_fig_png", extensions=[".png"], version=1,
        resource_class="heavy_vlm", content_rule="any", protocol_version=1,
        requires=[], build=build,
    )


def build(**kwargs):
    return SlowFigPng()


class SlowFigPng:
    def read(self, path, workdir):
        # Longer than the test deadline (0.5 s): the read overruns it.
        time.sleep(1.5)
        return ResultFolder(markdown="never")
'''


def _declare_slow_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    group = "letapis_extract.readers"
    pkg = tmp_path / "slow_fig_png_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reader.py").write_text(SLOW_PNG_MODULE, encoding="utf-8")
    info = tmp_path / "slow_fig_png-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: slow-fig-png\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{group}]\nslow_fig_png = slow_fig_png_pkg.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="PNG")
    return buf.getvalue()


class StubOffice:
    """Stands in for the office reader: hands over two embedded pictures."""

    def __init__(self, first: bytes, second: bytes) -> None:
        self._first = first
        self._second = second

    def read(self, path, workdir):
        return ResultFolder(
            markdown="DOC TEXT 999",
            figures=[
                Figure(index=1, png=self._first, md=""),
                Figure(index=2, png=self._second, md=""),
            ],
        )


@pytest.mark.asyncio
async def test_figure_read_timeout_records_the_picture_and_skips_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from letapis_extract.tasks.executor import Executor

    _declare_slow_reader(tmp_path, monkeypatch)
    first = _png(800, 240)
    second = _png(64, 64)
    settings = Settings(limits=LimitsConfig(heavy_read_timeout_s=0.5))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(
        settings, spool, reader_overrides={".docx": StubOffice(first, second)}
    )

    task_id = "figpass0001"
    directory = spool.processing / task_id
    directory.mkdir(parents=True)
    (directory / "file.docx").write_bytes(b"stub docx bytes")
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref="docs/report.docx", ext=".docx",
        size_bytes=16, sha256="0" * 64, reader="auto",
        target_path="docs/.letapis/report.docx",
    )

    await asyncio.wait_for(executor._run_task(directory, spec), timeout=10)

    result = spool.outbox / task_id / "result"
    meta = yaml.safe_load((result / "meta.yaml").read_text(encoding="utf-8"))

    # The document itself is published: its text was read, the figures say
    # what happened to each and the task stays done.
    assert (result / "index.md").read_text(encoding="utf-8") == "DOC TEXT 999"
    task_status = json.loads(
        (spool.outbox / task_id / "status.json").read_text(encoding="utf-8")
    )
    assert task_status["state"] == "done", task_status

    # The hung figure is recorded with its size; the figure the pass never
    # reached says why it is skipped.
    assert meta["figures"] == {"1": "timeout", "2": "skipped:read_timeout"}, meta
    assert meta["figure_timeout"] == {
        "index": 1, "bytes": len(first), "pixels": "800x240",
    }, meta.get("figure_timeout")
    assert (result / "fig_2.md").read_text(encoding="utf-8") == ""

    # The journal carries the same: which picture of which document hung.
    assert "report.docx" in caplog.text, caplog.text
    assert str(len(first)) in caplog.text, caplog.text


@pytest.mark.asyncio
async def test_figure_pass_not_started_after_a_timeout_skips_every_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document task whose worker already saw a read overrun: the pass is
    not started at all — every figure says it was skipped because of the
    timeout, and no picture is read.
    """
    from letapis_extract.tasks.executor import Executor

    _declare_slow_reader(tmp_path, monkeypatch)
    first = _png(800, 240)
    settings = Settings(limits=LimitsConfig(heavy_read_timeout_s=0.5))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(
        settings, spool, reader_overrides={".docx": StubOffice(first, b"")}
    )
    # The worker already saw a read overrun its deadline.
    executor._mark_read_timeout()

    task_id = "figpass0002"
    directory = spool.processing / task_id
    directory.mkdir(parents=True)
    (directory / "file.docx").write_bytes(b"stub docx bytes")
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref="docs/second.docx", ext=".docx",
        size_bytes=16, sha256="0" * 64, reader="auto",
        target_path="docs/.letapis/second.docx",
    )

    await asyncio.wait_for(executor._run_task(directory, spec), timeout=10)

    meta = yaml.safe_load(
        (spool.outbox / task_id / "result" / "meta.yaml").read_text(encoding="utf-8")
    )
    # Both figures of the stub office reader: none was read, each says why.
    assert meta["figures"] == {
        "1": "skipped:read_timeout", "2": "skipped:read_timeout",
    }, meta
    assert "figure_timeout" not in meta, meta