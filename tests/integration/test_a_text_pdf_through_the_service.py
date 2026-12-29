"""A PDF with text goes through the service without a model and past a heavy task."""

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
from letapis_extract.tasks.models import TaskSpec
from tests.integration.test_reader_plug_in import declare_reader
from tests.pdf_make import bookmarked_pdf, build_pdf

GUARD_S = 60
HOLDS = '''
import threading
from letapis_extract.readers.base import ReaderManifest, ResultFolder

started, release = threading.Event(), threading.Event()


def manifest():
    return ReaderManifest(name="holds_the_model", extensions=[".held"], version=1,
                          resource_class="heavy_vlm", build=lambda **kwargs: Holds())


class Holds:
    def read(self, path, workdir):
        started.set()
        release.wait()
        return ResultFolder(markdown="held")
'''


def _post(spool: SpoolLayout, task_id: str, source: Path) -> None:
    directory = spool.inbox / task_id
    directory.mkdir(parents=True)
    (directory / f"file{source.suffix}").write_bytes(source.read_bytes())
    spec = TaskSpec(schema=1, task_id=task_id, source_ref=f"docs/{source.name}", ext=source.suffix,
                    size_bytes=source.stat().st_size, sha256="cd" * 32,
                    target_path=f"docs/.letapis/{source.name}")
    (directory / "spec.json").write_text(spec.model_dump_json(by_alias=True), encoding="utf-8")


async def test_a_mixed_pdf_passes_a_heavy_task_and_says_what_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = f"{tmp_path.name}_holds"
    declare_reader(tmp_path, monkeypatch, dist="holds-the-model", pkg=package,
                   entry_name="holds_the_model", module_body=HOLDS)
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    executor = Executor(Settings(), spool)
    holds = importlib.import_module(f"{package}.reader")
    (tmp_path / "a.held").write_bytes(b"x")
    _post(spool, "a0heavy", tmp_path / "a.held")
    _post(spool, "b0mixed", build_pdf(tmp_path / "doc.pdf", "TSTS", tmp_path))
    result = spool.outbox / "b0mixed" / "result"

    async def published() -> None:
        while not result.is_dir():
            await asyncio.sleep(0.02)

    batch = asyncio.create_task(executor._take_and_run_batch())
    try:
        await asyncio.wait_for(published(), GUARD_S)
        assert holds.started.is_set() and (spool.processing / "a0heavy").is_dir()
    finally:
        holds.release.set()
        await asyncio.wait_for(asyncio.gather(batch, return_exceptions=True), GUARD_S)

    text = (result / "index.md").read_text(encoding="utf-8")
    assert "page number 1 of" in text and "page number 3 of" in text
    meta = yaml.safe_load((result / "meta.yaml").read_text(encoding="utf-8"))
    assert (meta["reader"], meta["pages_unread"]) == ("pdf_text", {"2": "no_text", "4": "no_text"})
    assert meta["pictures_not_taken"] == {"count": 2, "pages": [2, 4]}
    status = json.loads((spool.outbox / "b0mixed" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "done"


async def test_a_chapter_in_the_meta_leads_to_another_line_of_the_text(tmp_path: Path) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    book = tmp_path / "book.pdf"
    book.write_bytes(bookmarked_pdf(
        [["Title page"], [], ["how it is", "2 Use: \"press\"", "done"]],
        [(1, "Title page", 1), (1, '2 Use: "press"', "p3")],
    ))
    _post(spool, "a0book", book)
    await asyncio.wait_for(Executor(Settings(), spool)._take_and_run_batch(), GUARD_S)

    result = spool.outbox / "a0book" / "result"
    written = (result / "meta.yaml").read_text(encoding="utf-8")
    meta = yaml.safe_load(written)
    text = (result / "index.md").read_text(encoding="utf-8").split("\n")
    assert (meta["pages"], meta["pages_unread"]) == (3, {"2": "empty"})
    assert [(c["title"], c["page"], text[c["line"] - 1]) for c in meta["chapters"]] == [
        ("Title page", 1, "Title page"), ('2 Use: "press"', 3, '2 Use: "press"'),
    ]
    assert sum(line.startswith("- {title:") for line in written.splitlines()) == 2


@pytest.mark.parametrize(
    ("limits", "state", "reason"),
    [({"read_process_memory_mb": 1}, "rejected", "memory_limit"),
     ({"read_process_timeout_s": 1e-9}, "rejected", "timeout"),
     # The process ends itself in time: the worker, which would have to leave, waits for that.
     ({"light_read_timeout_s": 0.01}, "done", "")],
)
async def test_the_limits_of_a_reading_process_are_not_the_ones_in_the_config(
    tmp_path: Path, limits: dict, state: str, reason: str
) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    _post(spool, "a0text", build_pdf(tmp_path / "doc.pdf", "T" * 40, tmp_path))
    executor = Executor(Settings.model_validate({"limits": limits}), spool)
    await asyncio.wait_for(executor._take_and_run_batch(), GUARD_S)

    [event] = spool.read_events(terminal_only=True)
    assert (event.state.value, event.reason) == (state, reason)


async def test_the_meta_does_not_sign_the_text_nor_say_where_pages_begin(tmp_path: Path) -> None:
    import hashlib

    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    book = tmp_path / "book.pdf"
    book.write_bytes(bookmarked_pdf([["Title page", "by nobody"], [], ["how it is"]], []))
    _post(spool, "a0book", book)
    await asyncio.wait_for(Executor(Settings(), spool)._take_and_run_batch(), GUARD_S)

    result = spool.outbox / "a0book" / "result"
    meta = yaml.safe_load((result / "meta.yaml").read_text(encoding="utf-8"))
    laid = (result / "index.md").read_bytes()
    assert meta.get("text_sha256") == hashlib.sha256(laid).hexdigest()
    lines = laid.decode("utf-8").split("\n")
    assert {page: lines[line - 1] for page, line in meta.get("page_lines", {}).items()} == {1: "Title page", 3: "how it is"}
