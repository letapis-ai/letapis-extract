"""The keeper of the worker over real processes: commands of the probe's own, which do what an argument says."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from letapis_extract.config import Settings
from letapis_extract.spool import SpoolLayout

SLEEPS = [sys.executable, "-c", "import time; time.sleep(30)"]


def _worker(tmp_path: Path, command: list[str], **kwargs):
    from letapis_extract.keeper import WorkerProcess

    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    return WorkerProcess(command, spool, Settings(), leaving=lambda: False, **kwargs), spool


async def _kept(worker, until, seconds: float = 15) -> None:
    keeping = asyncio.create_task(worker.keep())
    try:
        async with asyncio.timeout(seconds):
            while not until():
                assert not keeping.done(), "nobody looks after the worker any more"
                await asyncio.sleep(0.05)
    finally:
        keeping.cancel()
        await asyncio.gather(keeping, return_exceptions=True)
        await worker.stop()


async def test_a_worker_that_could_not_be_started_is_never_tried_again(tmp_path: Path) -> None:
    program = tmp_path / "not_there_yet"
    worker, _ = _worker(tmp_path, [str(program)])

    def comes_up() -> bool:
        state = worker.state()
        if state["falls_in_a_row"] and not program.exists():
            assert (state["running"], "not_there_yet" in state["last_exit"]) == (False, True), state
            program.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'import time; time.sleep(30)'\n")
            program.chmod(0o755)
        return program.exists() and state["running"]

    await _kept(worker, comes_up)


class FullDisk(io.RawIOBase):
    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")


async def test_a_log_that_takes_no_line_stops_the_worker_at_a_full_pipe(tmp_path: Path) -> None:
    talks = "import sys\nfor n in range(4000): print('w' * 100, file=sys.stderr)\nprint('the last word', file=sys.stderr)"
    worker, _ = _worker(tmp_path, [sys.executable, "-c", talks], log=FullDisk())
    await _kept(worker, lambda: "the last word" in worker.state().get("last_exit", ""))


async def test_the_beat_of_a_former_worker_with_the_same_number_passes_for_the_new_one(tmp_path: Path) -> None:
    from letapis_extract.api.health import health_payload

    worker, spool = _worker(tmp_path, SLEEPS)
    keeping = asyncio.create_task(worker.keep())
    try:
        while worker.pid is None:
            await asyncio.sleep(0.01)
        spool.heartbeat_file.write_text(json.dumps({
            "pid": worker.pid, "mark": "the former", "ts": datetime.now(timezone.utc).isoformat(), "rss_mb": 1,
        }))
        assert health_payload(Settings(), spool, worker=worker)["state"] == "unhealthy"
        assert worker._beat() is None
    finally:
        keeping.cancel()
        await asyncio.gather(keeping, return_exceptions=True)
        await worker.stop()


def test_a_folder_of_the_queue_that_is_gone_stops_the_keeper(tmp_path: Path) -> None:
    assert SpoolLayout(tmp_path / "gone" / "spool").shortage(0) is None


def test_two_copies_hold_one_queue(tmp_path: Path) -> None:
    from letapis_extract.lock import Held, hold

    first = hold(tmp_path / "a.lock", wait_s=0)
    began = time.monotonic()
    try:
        hold(tmp_path / "a.lock", wait_s=0.3)
    except Held as exc:
        import os

        assert exc.process == str(os.getpid()) and time.monotonic() - began >= 0.3
    else:
        raise AssertionError("the second copy got the queue as well")
    first.close()
    hold(tmp_path / "a.lock", wait_s=5).close()  # a process started this moment lets go of it a little later
