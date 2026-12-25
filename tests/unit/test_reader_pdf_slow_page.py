"""Scan pages the model failed on: which failures cost a page, and which refuse the file.

Page codes: T text layer, R read, U the server did not answer (twice), C the model
answered but the answer is cut off, B blank.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from letapis_extract.config import Settings
from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.spool import SpoolLayout
from tests.unit.test_reader_pdf import StdStub, _pdf

pytest.importorskip("pypdfium2")


def failed(fault: str) -> Refusal:
    refusal = Refusal(code="needs_runtime_unavailable", message=f"model failed: {fault}")
    refusal.fault = fault
    return refusal


class Scans:
    """Scan reader answering by the file's scan pages; a U page fails on both attempts."""

    def __init__(self, pages: str, answers: bool = True) -> None:
        self.script = []
        for code in pages.replace("T", ""):
            self.script += [code, code] if code == "U" else [code]
        self.answers = answers

    def read(self, path: Path, workdir: Path):
        code = self.script.pop(0)
        if code == "U":
            return failed("server")
        if code == "C":
            return failed("page")
        if code == "B":
            return Refusal(code="no_text", message="blank")
        number = int(path.stem.rsplit("_", 1)[1])
        return ResultFolder(markdown=f"SCAN {number}")

    def server_answers(self) -> bool:
        return self.answers


def read(tmp_path: Path, pages: str, **scans):
    from letapis_extract.readers.pdf import build_reader

    path = _pdf(tmp_path, pages.translate(str.maketrans("RUCB", "SSSS")))
    reader = build_reader(max_file_bytes=10_000_000, std_converter_factory=StdStub,
                          scan_reader=Scans(pages, **scans))
    return reader.read(path, tmp_path)


@pytest.mark.parametrize("pages", [
    # more than a quarter of the non-blank scans lost, blank pages not counted
    "RUBUBUBUBUBUB", "RUURUURUU", "RRUU", "RBBBUU",
    # the model answered no scan of the file, with or without a layer
    "TU", "TUU", "TUBUBUBUBUB", "UU",
    # three server failures in a row, a blank page does not break the run
    "TUUU", "UUTU", "UBUBUB", "RRRRRRRRRUUU",
    # a cut off answer is an answer, but the server failures still count
    "CU", "UUCU",
])
def test_a_file_the_model_is_not_serving_is_refused(tmp_path: Path, pages: str) -> None:
    result = read(tmp_path, pages)

    assert isinstance(result, Refusal), result
    assert result.code == "needs_runtime_unavailable"


@pytest.mark.parametrize("pages, unread", [
    ("RRRU", [4]), ("TRRRU", [5]), ("URRR", [1]), ("RRBRBUB", [6]),
    ("UURRRRRR", [1, 2]),
    # page failures cost the page, however many, and never the file
    ("C", [1]), ("CCCC", [1, 2, 3, 4]), ("TCC", [2, 3]),
    # a cut off answer breaks the run of server failures
    ("UUCURRRRRRRRR", [1, 2, 3, 4]),
])
def test_a_served_file_is_published_with_its_lost_pages_named(tmp_path: Path, pages: str, unread: list) -> None:
    result = read(tmp_path, pages)

    assert isinstance(result, ResultFolder), result
    assert sorted(result.pages_unread) == unread


def test_the_text_around_a_lost_page_stays_and_the_page_says_why(tmp_path: Path) -> None:
    result = read(tmp_path, "TRRRUCR")

    assert result.markdown.split("\n\n") == [
        "LAYER 1-1", "SCAN 2", "SCAN 3", "SCAN 4", "page 5 was not read: the model did not answer",
        "page 6 was not read: the model's answer was cut off", "SCAN 7"]
    assert result.pages_unread == {5: "needs_runtime_unavailable", 6: "output_incomplete"}


def test_a_server_whose_port_is_closed_refuses_the_file(tmp_path: Path) -> None:
    result = read(tmp_path, "RRRRU", answers=False)

    assert isinstance(result, Refusal), result


def test_the_published_meta_names_the_unread_pages(tmp_path: Path) -> None:
    from letapis_extract.tasks.executor import Executor
    from letapis_extract.tasks.models import TaskSpec, TaskStatus
    from letapis_extract.tasks.revisions import meta_text

    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    outcome = ResultFolder(markdown="text")
    outcome.pages_unread = {2: "needs_runtime_unavailable"}
    spec = TaskSpec(schema=1, task_id="t1", source_ref=str(tmp_path / "a.pdf"), ext=".pdf",
                    size_bytes=1, sha256="0" * 64, target_path=str(tmp_path))

    executor = Executor(Settings(), spool)
    executor._publish_result(spool.processing / "t1", spec, outcome, meta_text(executor._meta_of(spec, outcome, "pdf", 4)),
                             TaskStatus(state="done", reason=""))

    meta = yaml.safe_load((spool.outbox / "t1" / "result" / "meta.yaml").read_text())
    assert meta.get("pages_unread") == {"2": "needs_runtime_unavailable"}


def test_a_file_has_time_for_both_attempts_on_every_scan_page() -> None:
    from letapis_extract.readers import pictures
    from letapis_extract.readers.pdf import pdf_deadline_s

    assert pdf_deadline_s(layer_pages=0, scan_pages=10) >= 10 * 2 * pictures.VLM_CALL_TIMEOUT_S
    # 1038 answers of the model: two took 20-30 s, none longer.
    assert pictures.VLM_CALL_TIMEOUT_S >= 2 * 25.0
