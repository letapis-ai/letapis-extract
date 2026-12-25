"""A heavy read that cannot start yet does not take a slot from the light tasks.

The take keeps two windows: the model server reads one heavy task at a time, and
a heavy task is taken only while that lane is free — because a heavy read that
waited inside a slot parked the light tasks behind it.

Synchronization is an input, not real time; the caps on the awaits are guards
that turn a hang into a named failure, not verdicts. No model: stub readers
declared through real entry points, so routing and resource classes are the
service's own.
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

from letapis_extract.config import LimitsConfig, Settings, WorkerConfig
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TaskSpec

GUARD_S = 30
# Far above the guards: the mechanism under test must finish on its own, and a
# read deadline firing first would hide which check failed.
READ_DEADLINE_S = 300
# Its own name: a sibling probe imports `syncmod` too, and the second import of
# one name in a session returns the first test's module.
SYNC_NAME = "waitmod13447"
# Own distribution names as well: a sibling probe declares `stub_heavy` and
# `stub_light` too, and the module its entry point loads is the one already in
# sys.modules — the events of the other test would be the ones set.
HEAVY = "wait13447heavy"
LIGHT = "wait13447light"

SYNC_MODULE = '''
import threading

# Two lights: the light window is worker.concurrency, and both of them must be
# read beside the heavy one — one light alone would also pass a take that lets
# the heavy read occupy a light slot.
LIGHT_COUNT = 2

heavy_started = threading.Event()
release_heavy = threading.Event()
lights_done = threading.Event()
lock = threading.Lock()
order: list[str] = []
'''

STUB_SOURCE = '''
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="{name}", extensions=["{ext}"], version=1,
        resource_class="{resource}", content_rule="any", protocol_version=1,
        requires=[], build=build,
    )


def build(**kwargs):
    return Stub()


class Stub:
    def read(self, path, workdir):
        import {sync}
        task = Path(path).parent.name
        if {blocks}:
            # The wait is outside the lock: the light task must be able to
            # record itself while this read is still in flight.
            {sync}.heavy_started.set()
            {sync}.release_heavy.wait()
        with {sync}.lock:
            {sync}.order.append(task)
            lights = sum(1 for recorded in {sync}.order if recorded.startswith("b"))
        if {records} and lights >= {sync}.LIGHT_COUNT:
            {sync}.lights_done.set()
        return ResultFolder(markdown="stub text")
'''


def _declare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
             name: str, ext: str, resource: str,
             blocks: bool = False, records: bool = False) -> None:
    group = "letapis_extract.readers"
    (tmp_path / f"{SYNC_NAME}.py").write_text(SYNC_MODULE, encoding="utf-8")
    pkg = tmp_path / f"{name}_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reader.py").write_text(
        STUB_SOURCE.format(
            name=name, ext=ext, resource=resource, sync=SYNC_NAME,
            blocks=repr(blocks), records=repr(records),
        ),
        encoding="utf-8",
    )
    info = tmp_path / f"{name}-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{group}]\n{name} = {name}_pkg.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


def _post_task(spool: SpoolLayout, task_id: str, ext: str, source_ref: str) -> None:
    directory = spool.inbox / task_id
    directory.mkdir(parents=True)
    (directory / f"file{ext}").write_bytes(b"stub bytes")
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref=source_ref, ext=ext,
        size_bytes=11, sha256="cd" * 32, reader="auto",
        target_path=f"docs/.letapis/{source_ref}",
    )
    (directory / "spec.json").write_text(
        spec.model_dump_json(by_alias=True), encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_a_waiting_heavy_read_does_not_hold_a_slot_from_the_light_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from letapis_extract.tasks.executor import Executor

    _declare(tmp_path, monkeypatch, name=HEAVY, ext=".png", resource="heavy_vlm",
             blocks=True)
    _declare(tmp_path, monkeypatch, name=LIGHT, ext=".bin", resource="office",
             records=True)
    sync = importlib.import_module(SYNC_NAME)  # on sys.path via the declaration

    settings = Settings(
        limits=LimitsConfig(heavy_read_timeout_s=READ_DEADLINE_S),
        worker=WorkerConfig(concurrency=2),
    )
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(settings, spool)

    # Named so the two heavies come first in the sorted listing — the shape of
    # a folder of scans, where both slots went to heavy reads. Two lights fill the
    # light window of `worker.concurrency`.
    _post_task(spool, "aheavy0001", ".png", "docs/aheavy1.png")
    _post_task(spool, "aheavy0002", ".png", "docs/aheavy2.png")
    _post_task(spool, "blight0001", ".bin", "docs/blight1.bin")
    _post_task(spool, "blight0002", ".bin", "docs/blight2.bin")

    batch = asyncio.create_task(executor._take_and_run_batch())
    try:
        await asyncio.wait_for(
            asyncio.to_thread(sync.heavy_started.wait), timeout=GUARD_S
        )

        # The first verdict: the second heavy never left the inbox while the
        # heavy lane was busy — no slot taken, no RUNNING mark of its own.
        assert (spool.inbox / "aheavy0002").is_dir(), (
            "the waiting heavy left the inbox while the heavy lane was busy"
        )
        assert not (spool.processing / "aheavy0002").exists(), (
            "the waiting heavy was taken into processing/"
        )
        assert not (spool.inbox / "aheavy0002" / "status.json").exists(), (
            "the waiting heavy carries a status of its own"
        )

        # The second: both lights of the window were read beside the heavy
        # read, not behind it and not one at a time.
        await asyncio.wait_for(
            asyncio.to_thread(sync.lights_done.wait), timeout=GUARD_S
        )
        with sync.lock:
            # The two lights run in parallel threads: their order among
            # themselves is the scheduler's, the mechanism's is that both ran.
            assert sorted(sync.order) == ["blight0001", "blight0002"], (
                f"the lights did not flow past the heavy read: {sync.order}"
            )

        sync.release_heavy.set()
        await asyncio.wait_for(batch, timeout=GUARD_S)
        # The waiting heavy is offered again by the next batch, as run() does —
        # a batch ends when its own tasks are done, not when the inbox is empty.
        for _ in range(4):
            if not any(d.is_dir() for d in spool.inbox.iterdir()):
                break
            await asyncio.wait_for(executor._take_and_run_batch(), timeout=GUARD_S)
    finally:
        # A fired cap must not leave threads or the batch pending over the closing loop.
        sync.heavy_started.set()
        sync.release_heavy.set()
        sync.lights_done.set()
        batch.cancel()
        await asyncio.gather(batch, return_exceptions=True)

    # Every task reached done and left the spool the way done tasks do.
    for task_id in ("aheavy0001", "aheavy0002", "blight0001", "blight0002"):
        assert (spool.outbox / task_id / "result" / "index.md").is_file(), task_id
    assert not list(spool.processing.iterdir()), "processing/ still holds finished tasks"
    assert not list(spool.inbox.iterdir()), "the inbox still holds finished tasks"
    done_ids = {e.task_id for e in spool.read_events(after_id=0) if e.state == "done"}
    assert done_ids == {"aheavy0001", "aheavy0002", "blight0001", "blight0002"}, (
        f"done events: {sorted(done_ids)}"
    )
    # Both lights ended first in whatever order their threads reached the lock,
    # then the read that held the lane, then the one that waited in the inbox.
    assert sync.order[:2] and sorted(sync.order[:2]) == ["blight0001", "blight0002"], (
        f"the lights did not end first: {sync.order}"
    )
    assert sync.order[2:] == ["aheavy0001", "aheavy0002"], (
        f"the heavies did not end last, reading first: {sync.order}"
    )