"""One file whose reader hangs or fails, and what it costs the files beside it.

The readers are declared by a real entry point and do what the file says; the deadlines come
from the settings.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path

import pytest
import yaml

from letapis_extract.config import Settings
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor
from tests.integration.test_a_text_pdf_through_the_service import _post
from tests.integration.test_reader_plug_in import declare_reader

GUARD_S = 30
READERS = '''
import threading
from letapis_extract.readers.base import Figure, ReaderManifest, ResultFolder

release = threading.Event()   # what hangs or is slow goes on when the probe is over


def light():
    return ReaderManifest(name="light", extensions=[".light"], version=1, resource_class="light",
                          build=lambda **kwargs: Light())


class Light:
    def read(self, path, workdir):
        said = path.read_text()
        if said == "hang":
            release.wait()
        if said == "timeout":
            raise TimeoutError("the reader's own network is slow")
        figures = [Figure(index=n, png=b"picture %d" % n, md="") for n in range(1, 5)] if said == "pictures" else []
        return ResultFolder(markdown=said, figures=figures)


def heavy():
    return ReaderManifest(name="heavy", extensions=[".heavy", ".png"], version=1, resource_class="heavy_vlm",
                          build=lambda **kwargs: Heavy())


class Heavy:
    def read(self, path, workdir):
        if path.suffix == ".heavy":
            release.wait()
        elif path.read_bytes() == b"picture 2" and (path.parent.parent / "breaks").exists():
            raise TimeoutError("the model's own network is slow")
        else:
            release.wait(0.4)
        return ResultFolder(markdown="seen")
'''


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    package = f"{tmp_path.name}_beside"
    declare_reader(tmp_path, monkeypatch, dist="beside", pkg=package, entry_name="beside_light", module_body=READERS)
    points = tmp_path / "beside-0.1.0.dist-info" / "entry_points.txt"
    points.write_text(f"[letapis_extract.readers]\nlight = {package}.reader:light\nheavy = {package}.reader:heavy\n")
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(Settings.model_validate({"limits": {"light_read_timeout_s": 0.5}}), spool)
    yield executor, spool
    importlib.import_module(f"{package}.reader").release.set()


def _file(tmp_path: Path, spool: SpoolLayout, task_id: str, name: str, says: str) -> str:
    (tmp_path / name).write_text(says)
    _post(spool, task_id, tmp_path / name)
    return task_id


async def _until(executor: Executor, true) -> asyncio.Task:
    batch = asyncio.create_task(executor._take_and_run_batch())
    async with asyncio.timeout(GUARD_S):
        while not true() and not batch.done():
            await asyncio.sleep(0.02)
    return batch


async def test_a_hung_file_costs_its_neighbour_the_words_of_its_pictures(service, tmp_path: Path) -> None:
    executor, spool = service
    _file(tmp_path, spool, "a", "a.light", "hang")
    _file(tmp_path, spool, "b", "b.light", "pictures")
    await asyncio.wait_for(executor._take_and_run_batch(), GUARD_S)
    meta = yaml.safe_load((spool.outbox / "b" / "result" / "meta.yaml").read_text())
    assert meta["figures"] == {str(n): "text" for n in range(1, 5)}
    assert json.loads((spool.rejected / "a" / "status.json").read_text())["reason"] == "timeout"


async def test_a_hung_file_stops_the_queue_until_the_long_reading_is_over(service, tmp_path: Path) -> None:
    executor, spool = service
    _file(tmp_path, spool, "a", "a.heavy", "an hour")
    _file(tmp_path, spool, "b", "b.light", "hang")
    batch = await _until(executor, (spool.rejected / "b").is_dir)
    for n in range(3):
        _file(tmp_path, spool, f"c{n}", f"c{n}.light", "quick")
    done = [spool.outbox / f"c{n}" for n in range(3)]
    async with asyncio.timeout(5):
        while not all(folder.is_dir() for folder in done):
            await asyncio.sleep(0.02)
    assert (spool.processing / "a").is_dir() and not batch.done()
    batch.cancel()
    await asyncio.gather(batch, return_exceptions=True)


async def test_a_worker_with_a_hung_reader_never_leaves(service, tmp_path: Path) -> None:
    executor, spool = service
    _file(tmp_path, spool, "a", "a.light", "hang")
    await asyncio.wait_for(executor._take_and_run_batch(), GUARD_S)
    assert executor._stopping, "its thread is lost, and only a fresh worker gets it back"


async def test_a_reader_with_a_slow_network_of_its_own_passes_for_a_hung_one(service, tmp_path: Path) -> None:
    executor, spool = service
    _file(tmp_path, spool, "a", "a.light", "timeout")
    _file(tmp_path, spool, "b", "b.light", "pictures")
    (spool.inbox / "b" / "breaks").touch()
    await asyncio.wait_for(executor._take_and_run_batch(), GUARD_S)
    assert (spool.processing / "a" / "message.txt").read_text() == "TimeoutError: the reader's own network is slow"
    meta = yaml.safe_load((spool.outbox / "b" / "result" / "meta.yaml").read_text())
    assert meta["figures"] == {"1": "text", "2": "error", "3": "text", "4": "text"}
    assert not executor._stopping
