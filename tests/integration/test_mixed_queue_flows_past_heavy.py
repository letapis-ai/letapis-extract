"""Light tasks must flow past a heavy read.

Synchronization is an input, not real time: the heavy stub blocks on an event
the probe sets once every light has ended — the fourth light sets it from its
own reader thread — and the order is asserted over the sequence the stubs
recorded. Under a batch barrier the lights past the first window end only
after the heavy read ends — the assertions below catch exactly that. The 60 s
caps on the two awaits are guards, not verdicts: they fire only on a broken
mechanism and turn its hang into a named failure.

No model: stub readers stand in, declared through real entry points so the
routing and the heavy/light classes are the service's own.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from letapis_extract.config import LimitsConfig, Settings, WorkerConfig
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TaskSpec

SYNC_MODULE = '''
import threading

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
        import syncmod
        task = Path(path).parent.name
        if "{name}" == "stub_heavy":
            syncmod.release_heavy.wait()
        with syncmod.lock:
            syncmod.order.append(task)
            if sum(1 for t in syncmod.order if t != "aheavy0001") >= 4:
                syncmod.lights_done.set()
        return ResultFolder(markdown="stub text")
'''


def _declare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
             name: str, ext: str, resource: str) -> None:
    group = "letapis_extract.readers"
    (tmp_path / "syncmod.py").write_text(SYNC_MODULE, encoding="utf-8")
    pkg = tmp_path / f"{name}_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reader.py").write_text(
        STUB_SOURCE.format(name=name, ext=ext, resource=resource),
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
async def test_light_tasks_flow_while_a_heavy_read_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from letapis_extract.tasks.executor import Executor

    _declare(tmp_path, monkeypatch, name="stub_heavy", ext=".png", resource="heavy_vlm")
    _declare(tmp_path, monkeypatch, name="stub_light", ext=".bin", resource="office")
    import syncmod  # on sys.path via the declaration above

    settings = Settings(
        limits=LimitsConfig(heavy_read_timeout_s=30),
        worker=WorkerConfig(concurrency=2),
    )
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(settings, spool)

    _post_task(spool, "aheavy0001", ".png", "docs/aheavy.png")
    lights = [f"blight000{i}" for i in range(1, 5)]
    for task_id in lights:
        _post_task(spool, task_id, ".bin", f"docs/{task_id}.bin")

    batch = asyncio.create_task(executor._take_and_run_batch())

    # Fires only when all four lights end — a barrier gates them behind the heavy read.
    try:
        await asyncio.wait_for(asyncio.to_thread(syncmod.lights_done.wait), timeout=60)
        assert "aheavy0001" not in syncmod.order, (
            f"the heavy read ended before the lights: {syncmod.order}"
        )

        syncmod.release_heavy.set()
        await asyncio.wait_for(batch, timeout=60)
    finally:
        # A fired cap must not leave threads or the batch pending over the closing loop.
        syncmod.lights_done.set()
        syncmod.release_heavy.set()
        batch.cancel()
        await asyncio.gather(batch, return_exceptions=True)

    # The sequence the stubs recorded: the heavy read ended last, after every light.
    assert syncmod.order[-1] == "aheavy0001", f"heavy did not end last: {syncmod.order}"
    assert set(syncmod.order[:-1]) == set(lights), f"lights incomplete: {syncmod.order}"

    # Every task reached done and left the spool the way done tasks do.
    for task_id in ["aheavy0001", *lights]:
        assert (spool.outbox / task_id / "result" / "index.md").is_file(), task_id
    assert not list(spool.processing.iterdir()), "processing/ still holds finished tasks"
    done_ids = {e.task_id for e in spool.read_events(after_id=0) if e.state == "done"}
    assert done_ids == {"aheavy0001", *lights}, f"done events: {sorted(done_ids)}"