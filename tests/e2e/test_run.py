"""One command holds both processes: the reading, the stop, the worker that leaves."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from docx import Document
from websockets.sync.client import connect

from letapis_extract.config import Settings, SpoolConfig
from letapis_extract.spool import SpoolLayout
from tests.e2e.program import Program
from tests.integration.test_a_text_pdf_through_the_service import _post

PANEL_WAITS_S = 1.5  # then the panel kills


def _reads(health: dict) -> bool:
    return health["state"] == "ok"


def _document(folder: Path) -> Path:
    path = folder / "letter.docx"
    document = Document()
    document.add_paragraph("one command reads this")
    document.save(path)
    return path


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _until(true, seconds: float = 60.0) -> None:
    deadline = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < deadline, "it never came true"
        time.sleep(0.05)


def _begin(upload: socket.socket) -> None:
    """The head of an upload; back when the service has begun to take its body, which it says by 100."""
    upload.sendall(b"POST /v1/tasks HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000000\r\n"
                   b"Expect: 100-continue\r\nContent-Type: multipart/form-data; boundary=b\r\n\r\n")
    upload.settimeout(10)
    assert b" 100 " in upload.recv(100)


def test_one_command_does_not_read_or_leaves_a_process_behind(tmp_path: Path) -> None:
    with Program(tmp_path, "run") as program:
        worker = program.health(_reads)["workers"][0]["pid"]
        assert program.outcome(program.post(_document(tmp_path)).json()["task_id"])["state"] == "done"
        with connect(program.url.replace("http", "ws") + "/v1/events"):
            assert program.stop() < PANEL_WAITS_S
        assert not _alive(worker)


def test_a_worker_that_left_by_itself_is_not_raised_or_does_not_say_why(tmp_path: Path) -> None:
    # Any worker is over one megabyte: it leaves after its first beat, every time.
    with Program(tmp_path, "run", worker={"max_rss_mb": 1}) as program:
        health = program.health(lambda h: h.get("worker_process", {}).get("falls_in_a_row", 0) >= 2)
        assert "MB" in health["worker_process"]["last_exit"]


def test_the_worker_runs_what_lies_in_the_folder_the_command_was_given_in(tmp_path: Path) -> None:
    (tmp_path / "yaml.py").write_text("raise SystemExit('the wrong code ran')")
    with Program(tmp_path, "run") as program:
        health = program.health(lambda h: _reads(h) or h["worker_process"]["falls_in_a_row"] > 0)
        assert _reads(health), health["worker_process"]


SLOW_READER = '''
import time
from pathlib import Path
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(name="slow", extensions=[".slow"], version=1, resource_class="light", build=build)


def build(**kwargs):
    return Slow()


class Slow:
    def read(self, path, workdir):
        if path.read_text() == "slow" and not Path(__file__).with_name("read_fast").exists():
            time.sleep(60)
        return ResultFolder(markdown="read")
'''


@pytest.fixture
def slow_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A reader of the user's own, on the path the way an installed package is."""
    package = tmp_path / "plugin"
    info = package / "slow_reader-0.1.dist-info"
    info.mkdir(parents=True)
    (package / "slow_reader.py").write_text(SLOW_READER)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: slow-reader\nVersion: 0.1\n")
    (info / "entry_points.txt").write_text("[letapis_extract.readers]\nslow = slow_reader:manifest\n")
    monkeypatch.setenv("PYTHONPATH", str(package))
    return package


def test_a_stop_in_the_middle_of_a_read_costs_the_file_a_failure(tmp_path: Path, slow_reader: Path) -> None:
    path = tmp_path / "a.slow"
    path.write_text("slow")
    with Program(tmp_path, "run") as program:
        program.health(_reads)
        task_id = program.post(path).json()["task_id"]
        _until((program.spool / "processing" / task_id / "work").is_dir)
        assert program.stop() < PANEL_WAITS_S
    (slow_reader / "read_fast").touch()
    with Program(tmp_path, "run") as program:
        program.health(lambda _: True)
        assert program.outcome(task_id)["state"] == "done"
        assert '"failed"' not in (program.spool / "events.jsonl").read_text()


def test_two_hung_files_stop_the_reading_of_the_rest(tmp_path: Path, slow_reader: Path) -> None:
    paths = [tmp_path / name for name in ("hung1.slow", "hung2.slow", "good.slow")]
    for path in paths:
        path.write_text("slow" if "hung" in path.name else "good")
    with Program(tmp_path, "run", limits={"light_read_timeout_s": 2}, worker={"concurrency": 2}) as program:
        program.health(_reads)
        hung1, hung2, good = [program.post(path).json()["task_id"] for path in paths]
        assert program.outcome(good, timeout=45)["state"] == "done"
        for task_id in (hung1, hung2):
            task = program.outcome(task_id)
            assert (task["state"], task["reason"]) == ("rejected", "timeout")


def test_a_second_copy_on_another_port_breaks_the_reading_of_the_first(tmp_path: Path, slow_reader: Path) -> None:
    path = tmp_path / "a.slow"
    path.write_text("slow")
    with Program(tmp_path, "run") as first:
        first.health(_reads)
        task_id = first.post(path).json()["task_id"]
        _until((first.spool / "processing" / task_id / "work").is_dir)
        (tmp_path / "second").mkdir()
        with Program(tmp_path / "second", "run", spool={"path": str(first.spool)}) as second:
            assert second.process.wait(60) != 0
            assert str(first.spool) in second.log.read_text() and str(first.process.pid) in second.log.read_text()
        assert first.outcome_now(task_id)["state"] == "running"
        assert first.health(lambda _: True)["state"] == "busy"


def test_a_stop_during_an_upload_costs_the_file_being_read_a_failure(tmp_path: Path, slow_reader: Path) -> None:
    path = tmp_path / "a.slow"
    path.write_text("slow")
    with Program(tmp_path, "run") as program:
        program.health(_reads)
        task_id = program.post(path).json()["task_id"]
        _until((program.spool / "processing" / task_id / "work").is_dir)
        with socket.create_connection(("127.0.0.1", program.port)) as upload:
            _begin(upload)
            program.process.terminate()
            _until((program.spool / "inbox" / task_id / "spec.json").is_file, seconds=5)
            assert program.process.poll() is None, "the upload was not waited for: the probe shows nothing"


def test_a_worker_raised_again_reads_other_settings_than_the_service(tmp_path: Path) -> None:
    with Program(tmp_path, "run", worker={"max_rss_mb": 1}) as program:
        program.health(lambda h: h.get("worker_process", {}).get("falls_in_a_row", 0) >= 1)
        program.config.write_text(program.config.read_text().replace(str(program.spool), str(tmp_path / "other")))
        program.health(lambda h: h["worker_process"]["falls_in_a_row"] >= 3)
        assert not (tmp_path / "other").exists()


CONVERTING_READER = """
import subprocess, sys
from pathlib import Path
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(name="slow", extensions=[".slow"], version=1, resource_class="light", build=lambda **kwargs: Slow())


class Slow:
    def read(self, path, workdir):
        converter = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        Path({note!r}).write_text(str(converter.pid))
        converter.wait()
        return ResultFolder(markdown="read")
"""


def test_a_converter_outlives_the_service(tmp_path: Path, slow_reader: Path) -> None:
    note = tmp_path / "converter.pid"
    (slow_reader / "slow_reader.py").write_text(CONVERTING_READER.format(note=str(note)))
    path = tmp_path / "a.slow"
    path.write_text("slow")
    with Program(tmp_path, "run") as program:
        program.health(_reads)
        program.post(path)
        _until(lambda: note.is_file() and note.read_text().strip())
        converter = int(note.read_text())
        program.stop()
        try:
            _until(lambda: not _alive(converter), seconds=3)
        finally:
            if _alive(converter):
                os.kill(converter, 9)  # started by this probe


def test_a_program_started_again_during_an_upload_leaves_the_queue_to_nobody(tmp_path: Path) -> None:
    (tmp_path / "again").mkdir()
    with Program(tmp_path, "run") as former:
        former.health(_reads)
        upload = socket.create_connection(("127.0.0.1", former.port))
        _begin(upload)
        former.process.terminate()
        with Program(tmp_path / "again", "run", spool={"path": str(former.spool)}) as again:
            _until(lambda: f"held by process {former.process.pid}" in again.log.read_text())
            assert former.process.poll() is None, "the upload was not waited for: the probe shows nothing"
            upload.close()
            former.process.wait(20)
            assert again.health(_reads)["state"] == "ok"


STUCK_READER = """
import time
from letapis_extract.readers.base import ReaderManifest, ResultFolder

built = []


def manifest():
    return ReaderManifest(name="slow", extensions=[".slow"], version=1, resource_class="light", build=build)


def build(**kwargs):
    built.append(1)
    if len(built) > 1:  # the second time it is built for a file, in the loop of the worker
        open({note!r}, "w").close()
        time.sleep(60)
    return object()
"""


def test_a_worker_that_hears_nobody_outlives_the_service(tmp_path: Path, slow_reader: Path) -> None:
    note = tmp_path / "stuck"
    (slow_reader / "slow_reader.py").write_text(STUCK_READER.format(note=str(note)))
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    told = json.dumps({"mark": "m", "settings": Settings(spool=SpoolConfig(path=str(spool.root))).model_dump()})
    worker = subprocess.Popen([sys.executable, "-P", "-m", "letapis_extract", "worker", "--leashed"],
                              stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=tmp_path)
    try:
        worker.stdin.write(told.encode() + b"\n")
        worker.stdin.flush()
        (tmp_path / "a.slow").write_text("slow")
        _post(spool, "t1", tmp_path / "a.slow")
        _until(note.exists)
        worker.stdin.close()
        worker.wait(10)
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()


def test_a_stop_from_the_keyboard_ends_in_a_traceback(tmp_path: Path) -> None:
    with Program(tmp_path, "run") as program:
        program.health(_reads)
        program.process.send_signal(signal.SIGINT)
        program.process.wait(20)
        assert "Traceback" not in program.log.read_text()
