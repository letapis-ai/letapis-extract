"""A crash costs at most the take window, not the whole inbox.

The worker renamed the entire inbox into processing/ in one pass, so a death of
the process abandoned every taken task in processing/. The take keeps a window
of its own per task class: at most `worker.concurrency` light tasks and one
heavy read, so a crash costs that much and no more.

Crash stand-in: a reader raising a BaseException subclass. `except Exception`
in _run_task does not catch it, so the task stays in processing/ carrying only
its RUNNING status — no terminal verdict, the wreckage a process death leaves,
without killing anything.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.config import Settings, WorkerConfig
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor
from letapis_extract.tasks.models import TaskSpec


class ReaderCrash(BaseException):
    """Escapes `except Exception`: the task dies without a verdict."""


class CrashingReader:
    def read(self, path, workdir):
        raise ReaderCrash("simulated worker crash")


def _post_task(spool: SpoolLayout, task_id: str) -> None:
    directory = spool.inbox / task_id
    directory.mkdir(parents=True)
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref=f"docs/{task_id}.bin",
        ext=".bin", size_bytes=1, sha256="0" * 64, reader="auto",
        target_path=f"docs/.letapis/{task_id}.bin",
    )
    # by_alias: the wire name of the schema field is `schema`.
    (directory / "spec.json").write_text(
        spec.model_dump_json(by_alias=True), encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_a_crash_with_five_tasks_in_the_inbox_costs_at_most_the_window(
    tmp_path: Path,
) -> None:
    settings = Settings(worker=WorkerConfig(concurrency=2))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(settings, spool, reader_overrides={".bin": CrashingReader()})
    for i in range(5):
        _post_task(spool, f"win{i:04d}")

    # Children are fully drained before the raise — the wreckage is final here.
    with pytest.raises(ReaderCrash):
        await executor._take_and_run_batch()

    wreckage = sorted(d.name for d in spool.processing.iterdir())
    assert len(wreckage) <= settings.worker.concurrency, (
        f"a crash cost {len(wreckage)} tasks, the window is "
        f"{settings.worker.concurrency}: {wreckage}"
    )
    # The window is fully used — a narrower take would serialize light reads
    # that overlap under Semaphore(concurrency) today.
    assert len(wreckage) == settings.worker.concurrency, wreckage
    untouched = sorted(d.name for d in spool.inbox.iterdir())
    assert len(untouched) == 5 - settings.worker.concurrency, untouched