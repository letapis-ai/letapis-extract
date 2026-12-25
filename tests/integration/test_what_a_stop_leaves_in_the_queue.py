"""What a worker finds in the folders after the one before it left, was ended or ran out of room."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from letapis_extract.config import Settings
from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import GIVE_BACK_WITHIN_S, HANDED_BACK, Executor
from tests.integration.test_a_text_pdf_through_the_service import _post


@pytest.fixture
def spool(tmp_path: Path) -> SpoolLayout:
    layout = SpoolLayout(tmp_path / "spool")
    layout.ensure()
    return layout


def _task(spool: SpoolLayout, tmp_path: Path, folder: str = "processing", task_id: str = "t1") -> Path:
    (tmp_path / "a.txt").write_text("words")
    _post(spool, task_id, tmp_path / "a.txt")
    where = getattr(spool, folder) / task_id
    if folder != "inbox":
        (spool.inbox / task_id).rename(where)
    return where


async def _run(spool: SpoolLayout, until, settings: Settings | None = None) -> None:
    settings = settings or Settings.model_validate({"heartbeat": {"worker_interval_s": 0.05}})
    reader = type("Reader", (), {"read": lambda self, path, workdir: ResultFolder(markdown=path.read_text())})()
    worker = asyncio.create_task(Executor(settings, spool, {".txt": reader}).run())
    try:
        async with asyncio.timeout(10):
            while not until():
                assert not worker.done(), worker.exception()
                await asyncio.sleep(0.02)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def _states(spool: SpoolLayout) -> list[str]:
    return [event.state.value for event in spool.read_events()]


async def test_a_worker_ended_after_the_result_was_out_calls_the_file_failed(spool, tmp_path: Path) -> None:
    left = _task(spool, tmp_path)
    out = spool.outbox / "t1"
    (out / "result").mkdir(parents=True)
    (out / "spec.json").write_text((left / "spec.json").read_text())
    (out / "status.json").write_text('{"state": "done", "reason": ""}')
    await _run(spool, lambda: not left.exists())
    assert _states(spool) == ["done"]


async def test_a_result_without_its_status_locks_the_file_for_ever(spool, tmp_path: Path) -> None:
    left = _task(spool, tmp_path)
    (spool.outbox / "t1" / "result").mkdir(parents=True)
    (spool.outbox / "t1" / "spec.json").write_text((left / "spec.json").read_text())
    await _run(spool, lambda: _states(spool))
    client = TestClient(create_app(Settings(), spool), base_url="http://127.0.0.1")
    answer = client.get("/v1/tasks/t1").json()
    assert (answer["state"], answer["reason"], answer["final"]) == ("failed", "crash", False)


async def test_scraps_of_a_result_hold_the_room_they_wait_for(spool) -> None:
    scrap = spool.outbox / ".tmp-t9" / "result"
    scrap.mkdir(parents=True)
    no_room = Settings.model_validate({"limits": {"min_free_mb": 10**12}})
    await _run(spool, lambda: not scrap.exists(), no_room)


def test_half_an_upload_of_a_service_that_was_ended_stays_for_ever(spool) -> None:
    (spool.inbox / ".tmp-t9").mkdir()
    create_app(Settings(), spool)
    assert not (spool.inbox / ".tmp-t9").exists()


async def test_a_file_held_by_somebody_when_the_worker_came_up_waits_for_the_next_worker(spool, tmp_path: Path) -> None:
    left = _task(spool, tmp_path)
    (left / HANDED_BACK).touch()
    in_the_way = spool.inbox / "t1" / "something"
    in_the_way.mkdir(parents=True)
    looks = iter(range(20))

    def read() -> bool:
        if next(looks, None) is None and in_the_way.exists():  # the worker has long been at work
            in_the_way.rmdir()
            in_the_way.parent.rmdir()
        return "done" in _states(spool)

    await _run(spool, read)
    assert "failed" not in _states(spool)


async def test_a_file_that_can_never_go_back_is_waited_for_without_end(spool, tmp_path: Path) -> None:
    left = _task(spool, tmp_path)
    (spool.inbox / "t1" / "something").mkdir(parents=True)
    executor = Executor(Settings(), spool)
    (left / HANDED_BACK).touch()
    executor._recover_crashed()
    executor._give_back(time.monotonic() + 1)
    assert _states(spool) == [], "it was given up at once"
    executor._give_back(time.monotonic() + GIVE_BACK_WITHIN_S)
    assert json.loads((left / "status.json").read_text())["reason"] == "crash"
    assert _states(spool) == ["failed"]


async def test_a_disk_that_filled_up_ends_the_worker_and_the_files_beside(spool, tmp_path: Path) -> None:
    left = _task(spool, tmp_path, "inbox")
    figures = type("Figures", (list,), {"__iter__": lambda self: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space"))})
    outcome = ResultFolder(markdown="words", figures=figures())
    reader = type("Reader", (), {"read": lambda self, path, workdir: outcome})()
    await Executor(Settings(), spool, {".txt": reader})._take_and_run_batch()
    status = json.loads((spool.processing / left.name / "status.json").read_text())
    assert (status["state"], status["reason"]) == ("failed", "disk_full")
    assert not list(spool.outbox.iterdir()), "what was written stays and holds the room"


@pytest.mark.parametrize(("folder", "torn", "outcome"), [
    ("inbox", {"spec.json": ""}, ("failed", "crash")),
    ("processing", {"spec.json": ""}, ("failed", "crash")),
    ("processing", {"status.json": '{"state": "rejected", "reason": "no_text"}'}, ("rejected", "no_text")),
    ("rejected", {"status.json": '{"state": "running", "reason": ""}'}, ("failed", "crash")),
    ("cancelled", {"status.json": '{"state": "accepted", "reason": ""}'}, ("cancelled", "moved_by_engine")),
    ("outbox", {"status.json": ""}, (None, "no_such_task")),
])
async def test_a_task_that_lost_its_outcome_to_a_kill_runs_for_ever(
    spool, tmp_path: Path, folder: str, torn: dict, outcome: tuple
) -> None:
    left = _task(spool, tmp_path, folder)
    for name, text in torn.items():
        (left / name).write_text(text)
    client = TestClient(create_app(Settings(), spool), base_url="http://127.0.0.1")
    said = lambda: tuple(client.get("/v1/tasks/t1").json().get(key) for key in ("state", "reason"))  # noqa: E731
    await _run(spool, lambda: said() == outcome and (_states(spool) or not outcome[0]))
    assert _states(spool) == [outcome[0]] * bool(outcome[0]), "the engine is not told"


async def test_a_file_met_by_a_replaced_program_is_failed_and_the_former_worker_stays(spool, tmp_path: Path) -> None:
    from letapis_extract.readers.base import ReaderReplaced

    _task(spool, tmp_path, "inbox")

    def read(self, path, workdir):
        raise ReaderReplaced("other code lies on the disk")

    async with asyncio.timeout(10):
        await Executor(Settings(), spool, {".txt": type("Reader", (), {"read": read})()}).run()
    assert (spool.inbox / "t1" / "file.txt").read_text() == "words"
    assert _states(spool) == ["running"]


async def test_a_refused_file_leaves_its_copy_in_the_queue(spool, tmp_path: Path) -> None:
    _task(spool, tmp_path, "inbox")
    reader = type("Reader", (), {"read": lambda self, path, workdir: Refusal("no_text", "no page has text")})()
    await Executor(Settings(), spool, {".txt": reader})._take_and_run_batch()
    assert not list((spool.rejected / "t1").glob("file*"))
    answer = TestClient(create_app(Settings(), spool), base_url="http://127.0.0.1").get("/v1/tasks/t1").json()
    assert (answer["reason"], answer["message"]) == ("no_text", "no page has text")


async def test_what_was_refused_long_ago_is_kept_for_ever(spool) -> None:
    week = 7 * 24 * 3600
    for folder, name, age, state in (("rejected", "old", week + 60, "rejected"), ("rejected", "late", week - 3600, "rejected"),
                                     ("cancelled", "old", week + 60, "cancelled"), ("processing", "old", week + 60, "failed")):
        status = getattr(spool, folder) / name / "status.json"
        status.parent.mkdir()
        status.write_text(json.dumps({"state": state, "reason": "crash"}))
        os.utime(status, (time.time() - age,) * 2)
    await _run(spool, lambda: not (spool.rejected / "old").exists())
    left = [path.name for folder in (spool.rejected, spool.cancelled, spool.processing) for path in folder.iterdir()]
    assert left == ["late"]


def _result(spool: SpoolLayout, tmp_path: Path) -> Path:
    out = _task(spool, tmp_path, "outbox")
    (out / "result").mkdir()
    (out / "result" / "index.md").write_text("words")
    return out


@pytest.mark.parametrize("status", [None, '{"state": "archived", "reason": ""}'], ids=["unreadable", "a-later-word"])
async def test_a_result_whose_status_says_nothing_to_this_program_is_deleted(
    spool, tmp_path: Path, status: str | None
) -> None:
    out = _result(spool, tmp_path)
    if status is None:
        (out / "status.json").mkdir()  # there, and not to be read
    else:
        (out / "status.json").write_text(status)
    Executor(Settings(), spool)._recover_crashed()
    assert (out / "result" / "index.md").read_text() == "words"


async def test_a_result_that_was_kept_but_cannot_be_read_holds_the_file_for_ever(spool, tmp_path: Path) -> None:
    out = _result(spool, tmp_path)
    (out / "status.json").write_text('{"state": "archived", "reason": ""}')
    client = TestClient(create_app(Settings(), spool), base_url="http://127.0.0.1")
    assert client.get("/v1/tasks/t1").status_code == 404
    again = _post(spool, "t2", tmp_path / "a.txt")
    assert (spool.inbox / "t2").is_dir(), again


async def test_a_folder_the_cleanup_cannot_list_ends_the_heartbeat(spool) -> None:
    spool.cancelled.rmdir()
    settings = Settings.model_validate({"heartbeat": {"worker_interval_s": 0.05}})
    loop = asyncio.create_task(Executor(settings, spool)._heartbeat_loop())
    try:
        async with asyncio.timeout(5):
            while not spool.heartbeat_file.exists():
                assert not loop.done(), loop.exception()
                await asyncio.sleep(0.02)
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
