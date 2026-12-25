"""The figure pass runs off the event loop.

The second pass (office reader hands over figures, the pictures reader reads each)
must not block the event loop — a document with many pictures would otherwise freeze
the heartbeat and every other task for minutes. The pass runs in a worker thread under
the heavy semaphore, so the loop keeps turning.

No model: a stub .png reader that sleeps stands in for the pictures reader. The
event loop is probed by a ticker coroutine that must keep advancing DURING the pass.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest


def _png_bytes(side: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (side, side), "white").save(buf, format="PNG")
    return buf.getvalue()


# A stub pictures reader for .png: each read sleeps, so the pass is slow enough to
# observe the event loop either turning (fixed) or frozen (broken).
STUB_PNG_MODULE = '''
import time
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="stub_png", extensions=[".png"], version=1,
        resource_class="heavy_vlm", content_rule="any", protocol_version=1,
        requires=[], build=build,
    )


def build(**kwargs):
    return StubPng()


class StubPng:
    def read(self, path, workdir):
        time.sleep(0.3)
        return ResultFolder(markdown="stub text")
'''


def _declare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.metadata import EntryPoint

    group = "letapis_extract.readers"
    pkg = tmp_path / "stub_png_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reader.py").write_text(STUB_PNG_MODULE, encoding="utf-8")
    info = tmp_path / "stub_png-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: stub-png\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{group}]\nstub_png = stub_png_pkg.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


@pytest.mark.asyncio
async def test_second_pass_keeps_the_event_loop_turning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from letapis_extract.config import Settings
    from letapis_extract.readers.base import Figure, ResultFolder
    from letapis_extract.spool import SpoolLayout
    from letapis_extract.tasks.executor import Executor

    _declare(tmp_path, monkeypatch)
    executor = Executor(Settings(), SpoolLayout(tmp_path / "spool"))

    # Five distinct figures; the stub reader sleeps 0.3 s each -> a ~1.5 s pass.
    outcome = ResultFolder(
        markdown="doc",
        figures=[Figure(index=i, png=_png_bytes(64 + 2 * i), md="") for i in range(1, 6)],
    )
    work = tmp_path / "work"
    work.mkdir()

    ticks = 0
    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    before = ticks
    await executor._fill_figure_text(outcome, work, "docs/pictures.docx")
    after = ticks
    tick_task.cancel()

    # The pass runs ~1.5 s in a worker thread; the event loop must keep turning
    # through it. A synchronous pass blocks the loop for the whole pass, so the
    # ticker would not advance at all — "at least one tick during the pass" is
    # the freeze discriminator, and it does not ride a tick rate that load moves.
    assert after - before > 0, (
        f"event loop was frozen during the figure pass "
        f"(ticked {after - before} times over ~1.5 s)"
    )