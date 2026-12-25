"""The take phase is proven as a pure step over the supplied listing —
no threads, no wall clock, no join with a bound.

An interrupted upload leaves `inbox/.tmp-<id>` behind and nothing sweeps it.
The scan must never offer such an entry, and the phase must end after a
finite number of steps; a generator that keeps cycling the stale entry never
ends, and this probe turns that into a failure instead of a hang.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.config import Settings
from letapis_extract.readers.base import ResultFolder
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor
from letapis_extract.tasks.models import TaskSpec


class InstantReader:
    def read(self, path, workdir):
        return ResultFolder(markdown="ok")


def _setup(tmp_path: Path) -> tuple[Executor, SpoolLayout]:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(Settings(), spool, reader_overrides={".bin": InstantReader()})

    directory = spool.inbox / "real0001"
    directory.mkdir(parents=True)
    (directory / "file.bin").write_bytes(b"x")
    spec = TaskSpec(
        schema=1, task_id="real0001", source_ref="docs/real.bin", ext=".bin",
        size_bytes=1, sha256="0" * 64, reader="auto",
        target_path="docs/.letapis/real.bin",
    )
    (directory / "spec.json").write_text(
        spec.model_dump_json(by_alias=True), encoding="utf-8"
    )

    # The wreckage an interrupted upload leaves: a staging dir with no spec.
    (spool.inbox / ".tmp-dead0001").mkdir()
    return executor, spool


def test_a_stale_entry_is_never_offered_and_the_take_phase_ends(tmp_path: Path) -> None:
    executor, spool = _setup(tmp_path)
    sentinel = object()
    offered: list[str] = []

    slots = executor._inbox_slots()
    for _ in range(1000):
        item = next(slots, sentinel)
        if item is sentinel:
            break
        offered.append(item.name)
    else:
        pytest.fail(
            "the take phase did not end in 1000 steps — a stale entry spins it"
        )

    # The stale entry is never offered; the live task is, and takes.
    assert offered == ["real0001"], f"offered: {offered}"
    taken = executor._take(spool.inbox / "real0001")
    assert taken is not None, "the live task was not takeable"
    assert (spool.processing / "real0001" / "spec.json").is_file()