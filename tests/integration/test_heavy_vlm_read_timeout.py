"""A hung heavy read stops the worker, it does not hold it.

An MLX call cannot be interrupted and its thread cannot be killed, so a read that
overruns its deadline must not hold the worker (semaphore and task) forever: the
read runs in a daemon thread with a deadline — the task completes within the
deadline with outcome `timeout`, the worker is marked to stop, and the semaphore
is free.

The probe observes the stop by the flag/record (`_stopping`, `_stop_reason`), the task
outcome in the spool, and the heartbeat carrying the reason — it does not kill or
substitute os._exit (the exit is in run()'s tail, which this probe does not enter).
No model: a stub reader stands in.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path

import pytest

from letapis_extract.config import LimitsConfig, Settings
from letapis_extract.readers.base import Refusal
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TaskSpec


def _png_bytes(side: int = 64) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (side, side), "white").save(buf, format="PNG")
    return buf.getvalue()


# A heavy_vlm reader whose read sleeps far longer than the deadline. Declared via a
# real distribution (entry point) so discovery routes .png to it and _is_heavy sees
# resource_class heavy_vlm.
SLEEPY_MODULE = '''
import time
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="sleepy_png", extensions=[".png"], version=1,
        resource_class="heavy_vlm", content_rule="any", protocol_version=1,
        requires=[], build=build,
    )


def build(**kwargs):
    return SleepyPng()


class SleepyPng:
    def read(self, path, workdir):
        # Longer than the test deadline (0.5 s) so the read overruns it; short
        # enough that the abandoned daemon thread frees the pool worker quickly
        # for the rest of the pytest session (in production the worker exits via
        # os._exit after the timeout, so the held worker does not matter).
        time.sleep(1.5)
        return ResultFolder(markdown="never")
'''


def _declare_sleepy_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.metadata import EntryPoint  # noqa: F401  (group below)

    group = "letapis_extract.readers"
    pkg = tmp_path / "sleepy_png_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reader.py").write_text(SLEEPY_MODULE, encoding="utf-8")
    info = tmp_path / "sleepy_png-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: sleepy-png\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{group}]\nsleepy_png = sleepy_png_pkg.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


@pytest.mark.asyncio
async def test_hung_heavy_read_times_out_and_marks_the_worker_to_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from letapis_extract.tasks.executor import Executor

    _declare_sleepy_reader(tmp_path, monkeypatch)
    settings = Settings(limits=LimitsConfig(heavy_read_timeout_s=0.5))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(settings, spool)

    # The .png task: routed to the sleepy heavy reader.
    task_id = "timeouttest0001"
    directory = spool.processing / task_id
    directory.mkdir(parents=True)
    (directory / "file.png").write_bytes(_png_bytes(64))
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref="doc.png", ext=".png",
        size_bytes=64, sha256="0" * 64, reader="auto",
        target_path="docs/.letapis/doc.png",
    )

    # The task must complete within the deadline, not hang on the 30 s read:
    # the outer guard turns a hang into a clean failure, and the outcome below
    # (rejected/timeout, the stop flag, the free semaphore) is what the deadline
    # earns.
    await asyncio.wait_for(executor._run_task(directory, spec), timeout=10)

    # The task outcome is a timeout, recorded in the spool (rejected/timeout).
    status_file = spool.rejected / task_id / "status.json"
    assert status_file.is_file(), "the timed-out task was not recorded as rejected"
    status = json.loads(status_file.read_text(encoding="utf-8"))
    assert status["state"] == "rejected", status
    assert status["reason"] == "timeout", status

    # The record of the hung file names it and gives its size — what a person
    # needs to analyse the hang later.
    message = (spool.rejected / task_id / "message.txt").read_text(encoding="utf-8")
    size = len(_png_bytes(64))
    assert "doc.png" in message, f"the record does not name the file: {message!r}"
    assert str(size) in message, f"the record does not give the size: {message!r}"

    # The worker is marked to stop (the flag/record the probe observes instead of
    # the os._exit, which lives in run()'s tail).
    assert executor._stopping is True, "the worker was not marked to stop"
    assert executor._stop_reason, "the stop reason was not recorded"

    # The recorded reason rides the heartbeat — the carrier the engine and
    # /health read (the worker's tail writes it the same way).
    executor._write_heartbeat(executor._stop_reason)
    beat = json.loads(spool.heartbeat_file.read_text(encoding="utf-8"))
    assert beat.get("stop_reason") == executor._stop_reason, (
        f"the stop reason did not reach the heartbeat: {beat!r}"
    )

    # The heavy semaphore is free (the hung read did not hold it).
    assert not executor._heavy_semaphore.locked(), "the heavy semaphore is held"


def _make_inbox_png_task(spool: SpoolLayout, task_id: str, source_ref: str):
    """One .png task posted to the inbox, as the engine posts it."""
    directory = spool.inbox / task_id
    directory.mkdir(parents=True)
    png = _png_bytes(64)
    (directory / "file.png").write_bytes(png)
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref=source_ref, ext=".png",
        size_bytes=len(png), sha256="0" * 64, reader="auto",
        target_path=f"docs/.letapis/{source_ref}",
    )
    # by_alias: the wire name of the schema field is `schema`, and
    # the validator only accepts the alias.
    (directory / "spec.json").write_text(
        spec.model_dump_json(by_alias=True), encoding="utf-8"
    )
    return len(png)


@pytest.mark.asyncio
async def test_batch_after_first_timeout_returns_untouched_tasks_to_the_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A batch must not spend a deadline per task.

    Three heavy tasks in one batch; the first sleeps past the deadline. The
    second and third were never read: they go back to the inbox for a fresh
    worker instead of each waiting a full deadline behind the hung read, and
    the batch is over around ONE deadline — the worker leaves right after its
    own record.
    """
    from letapis_extract.tasks.executor import Executor

    _declare_sleepy_reader(tmp_path, monkeypatch)
    settings = Settings(limits=LimitsConfig(heavy_read_timeout_s=0.5))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(settings, spool)

    sizes = {
        task_id: _make_inbox_png_task(spool, task_id, f"docs/scan_{task_id[-1]}.png")
        for task_id in ("batch0001", "batch0002", "batch0003")
    }

    with caplog.at_level(logging.WARNING, logger="letapis_extract.tasks.executor"):
        # The outer guard turns a hang into a clean failure. The batch
        # not spending a deadline per task is proven by the outcome below: the
        # untouched tasks come back to the inbox without a status of their own.
        await asyncio.wait_for(executor._take_and_run_batch(), timeout=10)

    # The first task: rejected/timeout, and the record names the file and its
    # size; the journal carries the same.
    rejected = spool.rejected / "batch0001"
    status = json.loads((rejected / "status.json").read_text(encoding="utf-8"))
    assert (status["state"], status["reason"]) == ("rejected", "timeout"), status
    message = (rejected / "message.txt").read_text(encoding="utf-8")
    assert "scan_1.png" in message, f"the record does not name the file: {message!r}"
    assert str(sizes["batch0001"]) in message, (
        f"the record does not give the size: {message!r}"
    )
    assert "scan_1.png" in caplog.text, "the hung file was not written to the journal"

    # The second and third: back in the inbox, untouched — a fresh worker
    # finds them as they were posted, with no marks of the worker that left.
    for task_id in ("batch0002", "batch0003"):
        back = spool.inbox / task_id
        assert back.is_dir(), f"{task_id} was not returned to the inbox"
        assert (back / "spec.json").is_file(), f"{task_id} lost its spec"
        assert (back / "file.png").is_file(), f"{task_id} lost its file"
        assert not (back / "status.json").exists(), f"{task_id} carries a stale status"
        assert not (back / "work").exists(), f"{task_id} carries a stale workdir"

    # The worker is marked to stop; the run() tail exits after this batch.
    assert executor._stopping is True, "the worker was not marked to stop"
    assert executor._stop_reason, "the stop reason was not recorded"