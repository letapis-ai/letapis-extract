"""queue_depth counts tasks awaiting a verdict, not dead ones.

A failed(crash) directory stays in processing/ forever — a finished task's
status answers long after its end — and the old glob counted every spec.json
as queue, so an idle worker read as a deep backlog beside dead directories.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from letapis_extract.api.health import queue_depth
from letapis_extract.spool import SpoolLayout


def _spec(spool: SpoolLayout, folder: str, task_id: str) -> Path:
    directory = getattr(spool, folder) / task_id
    directory.mkdir(parents=True)
    (directory / "spec.json").write_text(
        json.dumps({"task_id": task_id, "source_ref": f"docs/{task_id}.bin",
                    "ext": ".bin", "sha256": "0" * 64}),
        encoding="utf-8",
    )
    return directory


def test_dead_tasks_are_not_the_queue(tmp_path: Path) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _spec(spool, "processing", "dead0001")
    (directory / "status.json").write_text(
        json.dumps({"state": "failed", "reason": "crash"}), encoding="utf-8"
    )
    assert queue_depth(spool) == 0


def test_a_live_task_beside_dead_ones_still_counts(tmp_path: Path) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _spec(spool, "processing", "dead0002")
    (directory / "status.json").write_text(
        json.dumps({"state": "failed", "reason": "crash"}), encoding="utf-8"
    )
    _spec(spool, "inbox", "live0001")
    assert queue_depth(spool) == 1


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root bypasses chmod: the unreadable-status branch is unreachable",
)
def test_an_unreadable_status_counts_as_live_not_an_error(tmp_path: Path) -> None:
    # The race /health lives in: the worker removes a published task's directory
    # between the glob and the read. An unreadable status.json stands in for a
    # vanished one — the count must call the task live, not raise into a 500.
    # A vanished DIRECTORY lands on the is_file()→ACCEPTED branch (safe at any
    # uid), so the chmod variant is the only input reaching the fixed OSError
    # branch; under root it is skipped rather than falsely red.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _spec(spool, "processing", "flaky0001")
    status = directory / "status.json"
    status.write_text(json.dumps({"state": "failed", "reason": "crash"}), encoding="utf-8")
    status.chmod(0o000)
    try:
        assert queue_depth(spool) == 1
    finally:
        status.chmod(0o644)