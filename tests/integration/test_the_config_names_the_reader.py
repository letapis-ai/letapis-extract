"""Two readers of one format: the config of the service says which one acts, and every
answer of the service about that format follows it.

The readers are declared by real entry points; the probes set the config, the files and
the calls, and read the answers.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from letapis_extract.config import Settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout
from tests.integration.test_reader_plug_in import (
    declare_reader,
    read_result,
    read_status,
    submit_file,
    wait_event,
    write_heartbeat,
)

READER = '''
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(name="{name}", extensions={extensions}, version={version},
                          resource_class="light", spare={spare}, requires={requires},
                          build=build, warm=warm)


def build(**kwargs):
    return Reader()


def warm():
    with open({warmed!r}, "a") as log:
        log.write("{name}\\n")
    if {fails}:
        raise RuntimeError("no licence")


class Reader:
    def read(self, path, workdir):
        return ResultFolder(markdown="read by {name}")
'''


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Declares readers of `.two`, then starts the service over one spool as often as asked."""
    warmed = tmp_path / "warmed.log"
    running: list[TestClient] = []

    def declare(name: str, extensions=(".two",), spare: bool = False, requires=(),
                version: int = 1, fails: bool = False) -> None:
        home = tmp_path / f"dist_{name}"
        home.mkdir()
        declare_reader(home, monkeypatch, dist=f"dist-{name}", pkg=f"{tmp_path.name}_{name}", entry_name=name,
                       module_body=READER.format(name=name, extensions=list(extensions), spare=spare,
                                                 requires=list(requires), warmed=str(warmed), version=version,
                                                 fails=fails))

    def stop() -> None:
        while running:
            running.pop().__exit__(None, None, None)

    def start(routing: dict | None = None, *, reads: bool = True):
        stop()
        settings = Settings.model_validate({
            "readers": {"routing": routing or {}}, "heartbeat": {"worker_interval_s": 0.2},
        })
        spool = SpoolLayout(tmp_path / "spool")
        client = TestClient(create_app(settings, spool, embed_executor=reads), base_url="http://127.0.0.1")
        client.__enter__()
        running.append(client)
        return client, spool

    start.declare, start.warmed = declare, warmed
    yield start
    stop()


def _file(tmp_path: Path) -> Path:
    path = tmp_path / "a.two"
    path.write_bytes(b"the same bytes")
    return path


def _named(entries: list[dict], extension: str) -> list[str]:
    return [entry["name"] for entry in entries if extension in entry["extensions"]]


def _read(client, spool, path: Path) -> str:
    task_id = submit_file(client, path, source_ref="docs/a.two").json()["task_id"]
    wait_event(spool, task_id)
    return read_result(client, task_id)["markdown"]


def test_a_spare_reader_does_not_act_until_the_config_names_it(service, tmp_path: Path) -> None:
    service.declare("aspare", spare=True)
    service.declare("zmain")
    client, spool = service()
    assert _read(client, spool, _file(tmp_path)) == "read by zmain"
    assert service.warmed.read_text().split() == ["zmain"], "a spare reader was warmed for nothing"


def test_a_file_read_by_the_former_reader_is_read_again_by_the_named_one(service, tmp_path: Path) -> None:
    service.declare("second", spare=True)
    service.declare("first")
    path = _file(tmp_path)
    assert _read(*service(), path) == "read by first"
    client, spool = service({".two": [{"reader": "second"}]})
    assert _read(client, spool, path) == "read by second"
    again = submit_file(client, path, source_ref="docs/a.two")
    assert again.status_code == 409, "the finished reading of the acting reader is not taken for one"


def test_health_names_one_acting_reader_and_the_others_apart(service) -> None:
    service.declare("aspare", extensions=(".two", ".own"), spare=True)
    service.declare("zmain")
    health = service(reads=False)[0].get("/health").json()
    assert _named(health["readers"], ".two") == ["zmain"]
    assert {"name": "aspare", "version": 1, "extensions": [".own", ".two"]} in health["spare_readers"]


def test_a_spare_reader_takes_no_format_by_itself_even_alone(service, tmp_path: Path) -> None:
    service.declare("aspare", spare=True)
    client, _ = service(reads=False)
    assert _named(client.get("/health").json()["readers"], ".two") == []
    assert submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["reason"] == "ext"
    client, _ = service({".two": [{"reader": "aspare"}]}, reads=False)
    assert _named(client.get("/health").json()["readers"], ".two") == ["aspare"]


def _done_by(spool: SpoolLayout, task_id: str, reader: str, version: int) -> None:
    (spool.inbox / task_id).rename(spool.outbox / task_id)
    (spool.outbox / task_id / "result").mkdir()
    (spool.outbox / task_id / "status.json").write_text(
        f'{{"state": "done", "reason": "", "reader": "{reader}", "reader_version": {version}}}', encoding="utf-8")


def test_a_file_sent_before_the_new_worker_spoke_passes_for_read_by_it(service, tmp_path: Path) -> None:
    # The program was updated and started again: the last word on the disk is of the worker before.
    service.declare("main", version=2)
    client, spool = service(reads=False)
    path = _file(tmp_path)
    done = submit_file(client, path, source_ref="docs/a.two").json()["task_id"]
    _done_by(spool, done, "main", 1)
    write_heartbeat(spool, readers=[{"name": "main", "version": 1, "extensions": [".two"]}], unavailable=[])
    named = [r["version"] for r in client.get("/health").json()["readers"] if r["name"] == "main"]
    assert named == [1], "/health names a reader that has read nothing yet"
    assert submit_file(client, path, source_ref="docs/a.two").json()["task_id"] == done
    _worker(spool)
    named = [r["version"] for r in client.get("/health").json()["readers"] if r["name"] == "main"]
    again = submit_file(client, path, source_ref="docs/a.two")
    assert (named, again.status_code) == ([2], 202), "the reading of the former version stands for the new one"


def test_a_reader_that_cannot_work_is_named_with_what_is_not_read(service, tmp_path: Path) -> None:
    service.declare("zmain", requires=["no_such_module_here"])
    service.declare("aspare", spare=True)
    client, spool = service()
    health = client.get("/health").json()
    broken = next(r for r in health["unavailable_readers"] if r["name"] == "zmain")
    assert broken["extensions"] == [".two"] and "no_such_module_here" in broken["reason"]
    assert _named(health["readers"], ".two") == [], "the spare one took the place silently"
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    wait_event(spool, task_id)
    assert read_status(spool, task_id)["reason"] == "needs_runtime_unavailable"


@pytest.mark.parametrize("named", ["zmian", "other"], ids=["misspelled", "reads-another-format"])
def test_a_wrong_name_in_the_config_is_said_aloud_and_refuses_for_now_only(
    service, tmp_path: Path, caplog: pytest.LogCaptureFixture, named: str
) -> None:
    service.declare("zmain")
    service.declare("other", extensions=(".other",))
    client, spool = service({".two": [{"reader": named}]})
    assert any(named in line and ".two" in line for line in caplog.messages), caplog.messages
    health = client.get("/health").json()
    assert _named(health["readers"], ".two") == []
    assert _named(health["unavailable_readers"], ".two") == [named]
    assert _named(health["readers"], ".other") == ["other"]
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    wait_event(spool, task_id)
    assert client.get(f"/v1/tasks/{task_id}").json()["final"] is False


def test_a_reader_acting_after_another_failed_to_warm_is_named_and_was_never_warmed(service) -> None:
    service.declare("alpha", fails=True)
    service.declare("beta", fails=True)
    client, spool = service(reads=False)
    _worker(spool)
    health = client.get("/health").json()
    assert _named(health["readers"], ".two") == []
    assert _named(health["unavailable_readers"], ".two") == ["alpha"]


def test_a_file_asked_of_one_reader_is_answered_with_the_waiting_task_of_another(service, tmp_path: Path) -> None:
    service.declare("first")
    service.declare("second", spare=True)
    client, _ = service({".two": [{"reader": "first"}, {"reader": "second"}]}, reads=False)
    waiting = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    asked = submit_file(client, _file(tmp_path), source_ref="docs/a.two", reader="second")
    assert asked.status_code == 202, asked.json()
    again = submit_file(client, _file(tmp_path), source_ref="docs/a.two")
    assert (again.status_code, again.json()["task_id"]) == (409, waiting)


def test_an_extension_switched_off_stays_off_when_its_reader_is_broken(service, tmp_path: Path) -> None:
    service.declare("zmain", requires=["no_such_module_here"])
    client, _ = service({".two": []}, reads=False)
    health = client.get("/health").json()
    for key in ("readers", "spare_readers", "unavailable_readers"):
        assert _named(health[key], ".two") == [], key
    assert submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["reason"] == "ext"


def test_the_extension_in_the_config_is_found_in_any_case(service) -> None:
    service.declare("first")
    service.declare("second", spare=True)
    health = service({".TWO": [{"reader": "second"}]}, reads=False)[0].get("/health").json()
    assert _named(health["readers"], ".two") == ["second"]


def _worker(spool: SpoolLayout, routing: dict | None = None) -> None:
    """A worker of its own, started with this choice of readers, until the inbox is empty."""
    import asyncio

    from letapis_extract.tasks.executor import Executor

    settings = Settings.model_validate({"readers": {"routing": routing or {}}})

    async def work() -> None:
        worker = asyncio.create_task(Executor(settings, spool).run())
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not any([*spool.inbox.iterdir(), *spool.processing.iterdir()]):
                break
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(work())


def test_a_file_waiting_while_its_reader_was_put_aside_is_refused_for_good(service, tmp_path: Path) -> None:
    service.declare("aspare", spare=True)
    client, _ = service({".two": [{"reader": "aspare"}]}, reads=False)
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    client, spool = service()
    wait_event(spool, task_id)
    answer = client.get(f"/v1/tasks/{task_id}").json()
    assert (answer["final"], answer["reason"]) == (False, "needs_runtime_unavailable")
    assert "aspare" in answer["message"]


def test_a_file_is_read_by_one_reader_and_health_names_another(service, tmp_path: Path) -> None:
    # The program was replaced on the disk: its worker came up anew and chooses otherwise.
    service.declare("second", spare=True)
    service.declare("first")
    client, spool = service({".two": [{"reader": "second"}]}, reads=False)
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    _worker(spool)
    health = client.get("/health").json()
    assert read_result(client, task_id)["meta"]["reader"] == "first"
    assert _named(health["readers"], ".two") == ["first"]


def test_a_result_is_out_while_health_still_names_the_reader_before(service, tmp_path: Path) -> None:
    import asyncio

    from letapis_extract.tasks.executor import Executor

    service.declare("second", spare=True)
    service.declare("first")
    client, spool = service(reads=False)
    write_heartbeat(spool, readers=[{"name": "first", "version": 1, "extensions": [".two"]}], unavailable=[])
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    settings = Settings.model_validate({"readers": {"routing": {".two": [{"reader": "second"}]}}})

    async def named_when_it_is_out() -> list[str]:
        worker = asyncio.create_task(Executor(settings, spool).run())
        try:
            async with asyncio.timeout(10):
                while not (spool.outbox / task_id).is_dir():
                    await asyncio.sleep(0)
            return _named(client.get("/health").json()["readers"], ".two")
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    assert asyncio.run(named_when_it_is_out()) == ["second"]


def test_a_worker_whose_beat_cannot_be_written_reads_unheard(
    service, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio

    from letapis_extract.tasks.executor import Executor

    service.declare("main")
    client, spool = service(reads=False)
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    in_the_way = spool.heartbeat_file.with_suffix(".tmp")
    in_the_way.mkdir()  # the beat is written here first

    async def work() -> tuple[bool, bool]:
        worker = asyncio.create_task(Executor(Settings(), spool).run())
        try:
            async with asyncio.timeout(10):
                while not any("beat" in line for line in caplog.messages):
                    await asyncio.sleep(0)
            waited = (spool.inbox / task_id).is_dir()
            in_the_way.rmdir()
            async with asyncio.timeout(10):
                while not (spool.outbox / task_id).is_dir():
                    await asyncio.sleep(0.02)
            return waited, spool.heartbeat_file.is_file()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    assert asyncio.run(work()) == (True, True)


@pytest.mark.parametrize("rival", [True, False], ids=["another-reads-it", "nobody-else"])
def test_a_reader_whose_warm_up_failed_is_waited_for_or_named(service, tmp_path: Path, rival: bool) -> None:
    service.declare("alpha", fails=True)
    if rival:
        service.declare("beta")
    client, spool = service(reads=False)  # no worker has spoken yet: the file is taken by the word of serve
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    _worker(spool)
    health, answer = client.get("/health").json(), client.get(f"/v1/tasks/{task_id}").json()
    if rival:
        assert (answer["state"], answer["reader"]) == ("done", "beta")
        assert _named(health["readers"], ".two") == ["beta"]
    else:
        assert (answer["reason"], answer["final"]) == ("needs_runtime_unavailable", False)
        assert (_named(health["readers"], ".two"), _named(health["unavailable_readers"], ".two")) == ([], ["alpha"])


@pytest.mark.parametrize("handed_back", [False, True])
def test_a_task_of_the_former_program_waits_for_the_reader_written_in_it(
    service, tmp_path: Path, handed_back: bool
) -> None:
    import json

    service.declare("main")
    client, spool = service(reads=False)
    task_id = submit_file(client, _file(tmp_path), source_ref="docs/a.two").json()["task_id"]
    path = spool.inbox / task_id / "spec.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"chosen_reader": "gone", "chosen_version": 9}))
    if handed_back:
        (spool.inbox / task_id / "handed_back").touch()
        (spool.inbox / task_id).rename(spool.processing / task_id)
    _worker(spool)
    assert read_result(client, task_id)["markdown"] == "read by main"


async def test_a_wrong_name_for_pictures_costs_the_documents_theirs(service, tmp_path: Path) -> None:
    from letapis_extract.readers.base import Figure, ResultFolder
    from letapis_extract.tasks.executor import Executor

    service.declare("other")
    settings = Settings.model_validate({"readers": {"routing": {".png": [{"reader": "other"}]}}})
    document = ResultFolder(markdown="text", figures=[Figure(index=1, png=b"a picture", md="")])
    outcomes, _ = await Executor(settings, SpoolLayout(tmp_path / "spool"))._fill_figure_text(document, tmp_path, "a")
    assert (outcomes, document.figures[0].md) == ({1: "unavailable"}, "")


def test_a_misspelled_name_behind_the_right_one_stops_the_format(
    service, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service.declare("zmain")
    client, spool = service({".two": [{"reader": "zmain"}, {"reader": "zmian"}]})
    assert _named(client.get("/health").json()["readers"], ".two") == ["zmain"]
    assert _read(client, spool, _file(tmp_path)) == "read by zmain"
    assert any("zmian" in line for line in caplog.messages), "nobody is told of the misspelled name"


def test_a_reader_whose_formats_are_switched_off_passes_for_one_not_installed(service) -> None:
    service.declare("zmain")
    health = service({".two": []}, reads=False)[0].get("/health").json()
    assert {"name": "zmain", "version": 1, "extensions": []} in health["spare_readers"]


def test_of_two_readers_of_a_format_the_one_installed_last_acts_and_nobody_is_told(
    service, caplog: pytest.LogCaptureFixture
) -> None:
    service.declare("alpha")
    service.declare("beta")
    health = service(reads=False)[0].get("/health").json()
    assert _named(health["readers"], ".two") == ["alpha"]
    assert any("alpha" in line and "beta" in line and ".two" in line for line in caplog.messages)
