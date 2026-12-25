"""A task posted while a heavy read is in flight is taken, not held to the batch's end.

Because the scan of the inbox gave up when its snapshot came back empty, a light
task posted during a read waited for the whole read although the light window was
free.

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

GUARD_S = 20
# Far above the guards: a read deadline firing first would hide which check failed.
READ_DEADLINE_S = 300
# Own names: a sibling probe declares `stub_heavy`/`stub_light` and imports
# `syncmod`, and the second import of one name in a session returns the first
# test's module.
SYNC_NAME = "midreadmod13447"
HEAVY = "midread13447heavy"
LIGHT = "midread13447light"

SYNC_MODULE = '''
import threading

heavy_started = threading.Event()
release_heavy = threading.Event()
light_read = threading.Event()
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
        if {records}:
            {sync}.light_read.set()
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


async def _wait_for(event, guard_s: float, what: str) -> None:
    """Wait on a stub's event; the guard turns a mechanism that never fires into a name."""
    try:
        await asyncio.wait_for(asyncio.to_thread(event.wait), timeout=guard_s)
    except TimeoutError:
        pytest.fail(f"{what} — it did not happen within {guard_s:g}s")


@pytest.mark.asyncio
async def test_a_task_posted_during_a_heavy_read_is_taken_before_the_read_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from letapis_extract.tasks.executor import Executor

    _declare(tmp_path, monkeypatch, name=HEAVY, ext=".png", resource="heavy_vlm",
             blocks=True)
    _declare(tmp_path, monkeypatch, name=LIGHT, ext=".bin", resource="office",
             records=True)
    sync = importlib.import_module(SYNC_NAME)  # on sys.path via the declaration

    # One slot: the heavy read holds it alone, and the light window is free
    # beside it — the shape of a folder of scans with a few letters among them.
    settings = Settings(
        limits=LimitsConfig(heavy_read_timeout_s=READ_DEADLINE_S),
        worker=WorkerConfig(concurrency=1),
    )
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(settings, spool)

    _post_task(spool, "aheavy0001", ".png", "docs/aheavy.png")
    batch = asyncio.create_task(executor._take_and_run_batch())
    try:
        await asyncio.wait_for(
            asyncio.to_thread(sync.heavy_started.wait), timeout=GUARD_S
        )
        # The heavy read is in flight and the inbox stands empty.
        assert not list(spool.inbox.iterdir()), "the inbox still holds the heavy task"

        # Posted now, while the read is in flight and the light window is free.
        _post_task(spool, "blight0001", ".bin", "docs/blight.bin")

        await _wait_for(
            sync.light_read, GUARD_S,
            "the light task posted during the heavy read was never read",
        )

        index = spool.outbox / "blight0001" / "result" / "index.md"
        async with asyncio.timeout(GUARD_S):
            while not index.is_file():
                await asyncio.sleep(0.02)
        # The verdict: the light was read to the end while the heavy read still
        # held the lane — the probe has not released it yet.
        assert not sync.release_heavy.is_set(), "the probe released the lane too early"
        assert (spool.processing / "aheavy0001").is_dir(), (
            "the heavy read ended before the light was read"
        )
        with sync.lock:
            assert sync.order == ["blight0001"], (
                f"the light did not flow past the heavy read: {sync.order}"
            )

        sync.release_heavy.set()
        await asyncio.wait_for(batch, timeout=GUARD_S)
    finally:
        # A fired cap must not leave threads or the batch pending over the closing loop.
        sync.heavy_started.set()
        sync.release_heavy.set()
        sync.light_read.set()
        batch.cancel()
        await asyncio.gather(batch, return_exceptions=True)

    assert (spool.outbox / "aheavy0001" / "result" / "index.md").is_file(), "heavy not done"
    assert (spool.outbox / "blight0001" / "result" / "index.md").is_file(), "light not done"
    assert not list(spool.processing.iterdir()), "processing/ still holds finished tasks"
    done_ids = {e.task_id for e in spool.read_events(after_id=0) if e.state == "done"}
    assert done_ids == {"aheavy0001", "blight0001"}, f"done events: {sorted(done_ids)}"