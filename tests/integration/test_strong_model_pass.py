"""The pass that describes the pictures of finished results on somebody else's node.

The node is a double: a stdlib server with the `/health` and `/v1/chat/completions` of the
real one, started by the probe. Time is an argument, so nobody waits for the pauses.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from letapis_extract.config import Settings
from letapis_extract.readers.base import Figure, ResultFolder, figure_text
from letapis_extract.spool import SpoolLayout

NAME = "strong-35b"


class Node:
    def __init__(self) -> None:
        self.health = {"model": NAME, "slots": 2, "in_flight": 0, "queued": 0, "vision": {"enabled": True}}
        self.health_status = 200
        self.answers_as = NAME
        self.content = "A line chart of volts."
        self.status = 200
        self.health_after = 200
        self.health_then: dict = {}
        self.asked: list[dict] = []
        self.raw: dict[str, bytes] = {}  # the whole answer about the picture of these words
        self.silent_on = ""  # the words of a picture that gets no answer until the probe is over
        self.over = threading.Event()
        node = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def _send(self, status: int, body: dict | bytes) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._send(node.health_status, node.health)

            def do_POST(self) -> None:
                node.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                node.health_status = node.health_after
                node.health |= node.health_then
                if node.words()[-1] == node.silent_on:
                    node.over.wait(30)
                self._send(node.status, node.raw.get(node.words()[-1]) or {
                    "model": node.answers_as,
                    "choices": [{"finish_reason": "stop", "message": {"content": node.content}}],
                })

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def words(self) -> list[str]:
        return [body["messages"][0]["content"][1]["text"].rsplit(": ", 1)[-1] for body in self.asked]


@pytest.fixture
def node() -> Iterator[Node]:
    double = Node()
    yield double
    double.over.set()
    double.server.shutdown()
    double.server.server_close()


@pytest.fixture
def spool(tmp_path: Path) -> SpoolLayout:
    layout = SpoolLayout(tmp_path / "spool")
    layout.ensure()
    return layout


def _settings(node: Node, **changes) -> Settings:
    return Settings.model_validate({"pictures_model": {"url": node.url, "name": NAME, **changes}})


def _pass(node: Node, spool: SpoolLayout, **changes):
    from letapis_extract.tasks.picture_pass import PicturePass

    return PicturePass(_settings(node, **changes), spool)


def _task(spool: SpoolLayout, folder: str, task_id: str, source: str, state: str) -> Path:
    directory = getattr(spool, folder) / task_id
    directory.mkdir(parents=True)
    spec = {"task_id": task_id, "source_ref": source, "sha256": task_id, "target_path": f"/docs/.letapis/{task_id}"}
    (directory / "spec.json").write_text(json.dumps(spec))
    (directory / "status.json").write_text(json.dumps({"state": state, "reason": "crash" if state == "failed" else ""}))
    return directory


def _result(
    spool: SpoolLayout, task_id: str, labels: list[str], *, source: str | None = None, at: float = 1000.0,
    outcome: str = "waiting",
) -> Path:
    """A finished result whose pictures wait for a description."""
    directory = _task(spool, "outbox", task_id, source or f"/docs/{task_id}.pdf", "done")
    result = directory / "result"
    result.mkdir()
    for index, words in enumerate(labels, start=1):
        figure = Figure(index=index, png=b"png of " + words.encode(), md="", labels=words)
        (result / f"fig_{index}.png").write_bytes(figure.png)
        (result / f"fig_{index}.md").write_text(figure_text(figure), encoding="utf-8")
    meta = {"task_id": task_id, "figures": {str(i): outcome for i in range(1, len(labels) + 1)}}
    (result / "index.md").write_text("text of the document", encoding="utf-8")
    (result / "meta.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
    os.utime(directory / "spec.json", (at, at))  # when the engine sent it
    return directory


def _kept(spool: SpoolLayout) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(spool.pictures.glob("*.json"))]


async def test_a_head_waits_for_a_picture(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts"])
    pictures = _pass(node, spool, busy_pause_s=30)
    node.health |= {"in_flight": 2}

    assert await pictures.step(0.0) == 30
    assert (node.asked, pictures.standing) == ([], "node_busy")

    node.health |= {"in_flight": 1}
    assert await pictures.step(30.0) == 0
    assert (len(node.asked), pictures.standing) == (1, None)
    assert [(r["outcome"], r["text"], r["model"]) for r in _kept(spool)] == [("text", "A line chart of volts.", NAME)]


async def test_a_restart_or_a_second_copy_asks_the_model_again(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts", "amperes"])
    first = _pass(node, spool)
    await first.step(0.0)
    _result(spool, "b", ["volts"], at=2000.0)

    fresh = _pass(node, spool)
    for moment in range(4):
        await fresh.step(float(moment))

    assert sorted(node.words()) == ["amperes", "volts"]


async def test_the_answer_of_another_model_is_kept(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts"])
    pictures = _pass(node, spool, busy_pause_s=30)
    node.answers_as = "granite"

    for moment in range(5):
        assert await pictures.step(float(moment)) == 30

    assert (pictures.standing, _kept(spool)) == ("other_model", [])


@pytest.mark.parametrize(
    ("health_after", "then", "attempts"),
    [(200, {}, [1]), (503, {}, []), (200, {"model": "granite"}, []), (200, {"vision": {"enabled": False}}, [])],
)
async def test_a_dead_node_uses_up_the_attempts_of_a_picture(
    node: Node, spool: SpoolLayout, health_after: int, then: dict, attempts: list[int]
) -> None:
    _result(spool, "a", ["volts"])
    pictures = _pass(node, spool)
    # It broke on this picture, or went away, or was given another model meanwhile.
    node.status, node.health_after, node.health_then = 500, health_after, then

    await pictures.step(0.0)

    assert (len(node.asked), [r["attempts"] for r in _kept(spool)]) == (1, attempts)


async def test_a_picture_that_never_reads_holds_the_others(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts", "amperes"])
    pictures = _pass(node, spool, attempts=3, retry_pause_s=600)
    node.status = 400

    for moment in (0.0, 1.0, 2.0, 599.0):
        await pictures.step(moment)
    assert sorted(node.words()) == ["amperes", "volts"], "asked again before the pause was over"

    for moment in (601.0, 602.0, 1300.0, 1301.0, 9999.0, 99999.0):
        await pictures.step(moment)
    assert len(node.asked) == 6
    assert {r["outcome"] for r in _kept(spool)} == {"error"}


async def test_the_old_edition_of_a_file_is_described(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "old", ["old"], source="/docs/a.pdf", at=1000.0)
    _result(spool, "new", ["new"], source="/docs/a.pdf", at=2000.0)
    _result(spool, "being-read-anew", ["stale"], source="/docs/b.pdf")
    _task(spool, "processing", "b2", "/docs/b.pdf", "running")
    # A task that crashed long ago reads nothing any more and hides nothing.
    _result(spool, "after-a-crash", ["kept"], source="/docs/c.pdf")
    _task(spool, "processing", "c1", "/docs/c.pdf", "failed")

    pictures = _pass(node, spool)
    for moment in range(5):
        await pictures.step(float(moment))

    assert sorted(node.words()) == ["kept", "new"]


def _send_again(node: Node, spool: SpoolLayout, task_id: str) -> None:
    """The engine posts a file the service has read or reads now, and is named the earlier task."""
    from fastapi.testclient import TestClient

    from letapis_extract.server import create_app

    form = {
        "source_ref": "/docs/a.pdf", "ext": ".pdf", "size_bytes": "1", "sha256": task_id,
        "target_path": "/docs/.letapis/a.pdf", "schema": "1",
    }
    answer = TestClient(create_app(_settings(node), spool), base_url="http://127.0.0.1").post("/v1/tasks", data=form, files={"file": b"x"})
    assert (answer.status_code, answer.json()["task_id"]) == (409, task_id)


def _finish(node: Node, spool: SpoolLayout, directory: Path, figures: list[Figure]) -> None:
    """The worker lays the result of a task it was reading."""
    from letapis_extract.tasks.executor import Executor
    from letapis_extract.tasks.models import TaskSpec, TaskStatus

    task_id = directory.name
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref="/docs/a.pdf", ext=".pdf", size_bytes=1, sha256=task_id,
        target_path="/docs/.letapis/a.pdf",
    )
    executor = Executor(_settings(node), spool, warm_readers=False)
    outcome = ResultFolder(markdown="doc", figures=figures)
    executor._publish_result(directory, spec, outcome, "task_id: x\nfigures: {'1': waiting}\n",
                             TaskStatus(state="done", reason=""))
    (spool.outbox / task_id / "status.json").write_text('{"state": "done"}')
    (directory / "status.json").write_text('{"state": "done"}')


async def test_a_file_put_back_as_it_was_is_never_described(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "first", ["old"], source="/docs/a.pdf", at=1000.0)
    _result(spool, "second", ["new"], source="/docs/a.pdf", at=2000.0)
    _send_again(node, spool, "first")

    await _pass(node, spool).step(3000.0)

    assert node.words() == ["old"]


async def test_the_edition_read_last_hides_the_one_sent_last(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "second", ["new"], source="/docs/a.pdf", at=2000.0)
    slow = _task(spool, "processing", "first", "/docs/a.pdf", "running")
    os.utime(slow / "spec.json", (1000.0, 1000.0))

    _finish(node, spool, slow, [Figure(index=1, png=b"png", md="", labels="old")])
    await _pass(node, spool).step(3000.0)

    assert node.words() == ["new"]


async def test_a_file_put_back_while_its_result_is_written_is_never_described(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "second", ["new"], source="/docs/a.pdf", at=2000.0)
    slow = _task(spool, "processing", "first", "/docs/a.pdf", "running")
    os.utime(slow / "spec.json", (1000.0, 1000.0))

    class Figures(list):
        """The request comes in while the pictures are being written."""

        def __iter__(self):
            _send_again(node, spool, "first")
            return super().__iter__()

    _finish(node, spool, slow, Figures([Figure(index=1, png=b"png", md="", labels="old")]))
    await _pass(node, spool).step(3e9)

    assert node.words() == ["old"]


async def test_the_old_files_go_before_the_file_of_today(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "old", ["one", "two"], at=1000.0)
    pictures = _pass(node, spool)
    await pictures.step(0.0)
    _result(spool, "today", ["fresh"], at=2000.0)
    for moment in (1.0, 2.0, 3.0):  # the fresh one is published before the old one goes on
        await pictures.step(moment)

    assert node.words() == ["one", "fresh", "two"]


async def test_an_icon_or_a_broken_folder_stops_the_pass(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "icon", ["icon"], at=4000.0, outcome="skipped:small")
    _result(spool, "no-meta", ["x"], at=3000.0)
    (spool.outbox / "no-meta" / "result" / "meta.yaml").write_text("[broken", encoding="utf-8")
    _result(spool, "no-file", ["y"], at=2000.0)
    (spool.outbox / "no-file" / "result" / "fig_1.png").unlink()
    _result(spool, "good", ["volts"], at=1000.0)

    pictures = _pass(node, spool)
    await pictures.step(0.0)
    await pictures.step(1.0)

    assert node.words() == ["volts"]


async def test_the_scan_model_reads_the_pictures_of_the_strong_one(
    node: Node, spool: SpoolLayout, tmp_path: Path
) -> None:
    from letapis_extract.tasks.executor import Executor

    settings = _settings(node)
    settings.model.url = f"{node.url}/v1/chat/completions"
    figures = [Figure(index=1, png=_png(64), md=""), Figure(index=2, png=_png(8), md="")]

    outcomes, _ = await Executor(settings, spool, warm_readers=False)._fill_figure_text(
        ResultFolder(markdown="doc", figures=figures), tmp_path, "a.pdf"
    )

    assert (outcomes, node.asked) == ({1: "waiting", 2: "skipped:small"}, [])


async def test_a_worker_with_a_strong_model_never_starts_the_pass(node: Node, spool: SpoolLayout) -> None:
    from letapis_extract.tasks.executor import Executor

    _result(spool, "a", ["volts"])
    worker = asyncio.create_task(Executor(_settings(node), spool, warm_readers=False).run())
    try:
        async with asyncio.timeout(10):
            while not any(record["text"] for record in _kept(spool)):
                await asyncio.sleep(0.02)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert _kept(spool)[0]["text"] == node.content


@pytest.mark.parametrize(
    ("vision", "largest"), [({"enabled": True, "max_pixels": 40_000}, 40_000), ({"enabled": True}, 90_000)]
)
async def test_a_photo_over_the_limit_of_the_node_is_never_described(
    node: Node, spool: SpoolLayout, vision: dict, largest: int
) -> None:
    from PIL import Image

    directory = _result(spool, "photo", ["volts"])
    picture = directory / "result" / "fig_1.png"
    Image.new("RGB", (800, 400), "red").save(picture)
    original = picture.read_bytes()
    node.health["vision"] = vision

    await _pass(node, spool, max_pixels=90_000).step(0.0)

    url = node.asked[0]["messages"][0]["content"][0]["image_url"]["url"]
    sent = Image.open(io.BytesIO(base64.b64decode(url.split(",")[1])))
    assert largest * 0.7 < sent.width * sent.height <= largest
    assert sent.width / sent.height == pytest.approx(2, rel=0.15)
    assert picture.read_bytes() == original


def _png(side: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + side.to_bytes(4, "big") * 2


async def _run(pictures, until) -> None:
    """The pass as the worker runs it, until the condition holds or ten seconds are over."""
    running = asyncio.create_task(pictures.run())
    try:
        async with asyncio.timeout(10):
            while not until():
                await asyncio.sleep(0.01)
    except TimeoutError:
        pass
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_half_a_character_in_an_answer_stops_the_pass(node: Node, spool: SpoolLayout) -> None:
    directory = _result(spool, "a", ["volts", "amperes"])
    node.content = "A chart \ud83d of volts."

    await _run(_pass(node, spool, busy_pause_s=0.01), lambda: (directory / "announced").exists())

    assert sorted(node.words()) == ["amperes", "volts"]
    assert "of volts." in (directory / "result.1" / "fig_1.md").read_text(encoding="utf-8")


async def test_a_picture_that_breaks_the_pass_holds_the_others(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "bad", ["volts"], at=2000.0)
    _result(spool, "good", ["amperes"], at=1000.0)
    node.raw["volts"] = b"[" * 100_000  # the parser gives up with an error of its own

    await _run(_pass(node, spool, busy_pause_s=0.01), lambda: any(r["text"] for r in _kept(spool)))

    assert node.words() == ["volts", "amperes"]
    assert sorted((r["outcome"] or "", r["attempts"]) for r in _kept(spool)) == [("", 1), ("text", 1)]


async def test_a_picture_the_worker_died_on_is_the_first_again(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "deadly", ["volts"], at=2000.0)
    _result(spool, "good", ["amperes"], at=1000.0)
    node.silent_on = "volts"
    died = asyncio.create_task(_pass(node, spool).step(0.0))
    try:
        async with asyncio.timeout(5):
            while not node.asked:
                await asyncio.sleep(0.01)
        await _pass(node, spool).step(1.0)  # the next worker over what the dead one left
    finally:
        died.cancel()
        await asyncio.gather(died, return_exceptions=True)

    assert node.words() == ["volts", "amperes"]


async def _asked(node: Node, times: int) -> None:
    async with asyncio.timeout(10):
        while len(node.asked) < times:
            await asyncio.sleep(0.01)


async def test_a_worker_that_leaves_by_itself_costs_the_picture_an_attempt(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts"])
    pictures = _pass(node, spool, retry_pause_s=600)
    node.status = 400
    await pictures.step(0.0)
    node.silent_on = "volts"
    asking = asyncio.create_task(pictures.step(700.0))
    await _asked(node, 2)

    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)

    assert asking.cancelled()
    assert [(r["attempts"], r["reason"]) for r in _kept(spool)] == [(1, "refused:400")]


async def test_a_worker_is_gone_before_the_attempt_is_given_back(node: Node, spool: SpoolLayout) -> None:
    from letapis_extract.tasks.executor import Executor

    _result(spool, "a", ["volts"])
    node.silent_on = "volts"
    worker = asyncio.create_task(Executor(_settings(node), spool, warm_readers=False).run())
    await _asked(node, 1)

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    assert _kept(spool) == []  # at once: after a hung read the process ends right here


async def test_a_stop_of_the_service_costs_the_picture_an_attempt(node: Node, spool: SpoolLayout) -> None:
    from letapis_extract.tasks.executor import Executor

    _result(spool, "a", ["volts"])
    node.silent_on = "volts"
    executor = Executor(_settings(node), spool, warm_readers=False)
    worker = asyncio.create_task(executor.run())
    await _asked(node, 1)

    executor.hand_back()  # the process ends right after it
    kept = _kept(spool)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    assert kept == []


async def test_a_picture_gone_from_the_disk_holds_the_others(node: Node, spool: SpoolLayout) -> None:
    gone = _result(spool, "gone", ["volts", "ohms"], at=2000.0)
    _result(spool, "good", ["amperes"], at=1000.0)
    pictures = _pass(node, spool, busy_pause_s=0.01)
    await pictures.step(0.0)
    (gone / "result" / "fig_2.png").unlink()

    await _run(pictures, lambda: len(node.asked) == 2)

    assert node.words() == ["volts", "amperes"]


@pytest.mark.parametrize("broken", ["result", "task"])
async def test_a_document_that_breaks_the_reading_holds_the_others(
    node: Node, spool: SpoolLayout, broken: str
) -> None:
    _result(spool, "good", ["volts"], at=1000.0)
    if broken == "result":
        directory = _result(spool, "bad", ["x"], at=2000.0)
        (directory / "result" / "meta.yaml").write_text('figures: !!int ""', encoding="utf-8")
    else:
        directory = _task(spool, "processing", "bad", "/docs/b.pdf", "running")
        (directory / "status.json").write_text('{"state": []}')

    pictures = _pass(node, spool, busy_pause_s=0.01)
    await _run(pictures, lambda: node.asked)

    assert node.words() == ["volts"]
    assert pictures.state()["set_aside"] == 1  # nothing waits, and yet not everything is done


async def test_a_pass_that_fails_on_every_step_looks_healthy(node: Node, spool: SpoolLayout) -> None:
    pictures = _pass(node, spool, busy_pause_s=0.01)
    spool.inbox.rmdir()

    await _run(pictures, lambda: pictures.state()["reason"])

    assert pictures.state()["reason"] == "failed:FileNotFoundError"
