"""The light PDF reader: the words of a file, and what of the file it did not take."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from tests.pdf_make import bookmarked_pdf, build_pdf, drawn_page_pdf, text_page_pdf

pytest.importorskip("pypdfium2")


def _reader(**limits):
    from letapis_extract.readers.pdf_text import build_reader

    return build_reader(max_file_bytes=10_000_000, **limits)


def _lines(tmp_path: Path, *lines: str) -> Path:
    shown = " ".join(f"({line}) Tj 0 -20 Td" for line in lines)
    path = tmp_path / "lines.pdf"
    path.write_bytes(drawn_page_pdf(f"BT /F1 12 Tf 40 700 Td {shown} ET"))
    return path


def test_two_files_at_once_are_both_read_whole(tmp_path: Path) -> None:
    jobs = []
    for name in ("a", "b"):
        work = tmp_path / name
        work.mkdir()
        jobs.append((build_pdf(work / "doc.pdf", "T" * 40, work), work))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda job: _reader().read(*job), jobs * 3))
    for result in results:
        assert isinstance(result, ResultFolder), result
        assert "page number 1 of" in result.markdown and "page number 40 of" in result.markdown


def test_a_page_without_text_is_named_and_the_others_keep_theirs(tmp_path: Path) -> None:
    result = _reader().read(build_pdf(tmp_path / "doc.pdf", "TST", tmp_path), tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.pages_unread == {2: "no_text"}
    assert "page number 1 of" in result.markdown and "page number 3 of" in result.markdown


def _joined(tmp_path: Path, *parts: bytes) -> Path:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument.new()
    for part in parts:
        document.import_pages(pdfium.PdfDocument(part))
    document.save(str(tmp_path / "joined.pdf"))
    return tmp_path / "joined.pdf"


def test_a_page_with_nothing_on_it_passes_for_a_read_one(tmp_path: Path) -> None:
    note = "/Annots [<< /Type /Annot /Subtype /FreeText /Rect [40 40 200 80] /Contents (a note) >>]"
    path = _joined(tmp_path, text_page_pdf("words"), drawn_page_pdf(""), drawn_page_pdf("", note))
    result = _reader().read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.pages_unread == {2: "empty", 3: "no_text"}


def test_a_file_none_of_whose_pages_opens_passes_for_a_scan(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    path.write_bytes(text_page_pdf("words").replace(b"/Kids [3 0 R]", b"/Kids [9 0 R]"))
    result = _reader().read(path, tmp_path)
    assert isinstance(result, Refusal) and result.code == "corrupt_input", result


def test_a_broken_page_does_not_cost_the_others_their_text(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    whole = drawn_page_pdf("BT /F1 12 Tf 40 700 Td (words of the first page) Tj ET")
    path.write_bytes(whole.replace(b"/Kids [3 0 R] /Count 1", b"/Kids [3 0 R 9 0 R] /Count 2"))
    result = _reader().read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.markdown == "words of the first page"
    assert result.pages_unread == {2: "corrupt_input"}


def test_signs_without_a_letter_at_the_edges_cost_the_page_or_the_file_its_text(tmp_path: Path) -> None:
    edge = "\\002" * 1500
    odd = drawn_page_pdf(f"BT /F1 1 Tf 40 700 Td ({edge}odd page{edge}) Tj ET")
    result = _reader().read(_joined(tmp_path, text_page_pdf("plain page"), odd), tmp_path)
    assert isinstance(result, ResultFolder), result
    assert (result.markdown, result.pages_unread) == ("plain page\n\nodd page", {})


def test_a_library_that_does_not_load_passes_for_a_crash_of_the_file() -> None:
    from letapis_extract.readers import pdf_text

    refusal = pdf_text._refusal(pdf_text.NO_LIBRARY, {"error": "no libpdfium for this machine"})
    assert (refusal.code, "libpdfium" in refusal.message) == ("needs_runtime_unavailable", True)


def test_large_pictures_left_behind_are_counted_by_page(tmp_path: Path) -> None:
    result = _reader().read(build_pdf(tmp_path / "doc.pdf", "TSTS", tmp_path), tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.pictures_left == {2: 1, 4: 1}


def test_a_scan_is_refused_as_having_no_text(tmp_path: Path) -> None:
    result = _reader().read(build_pdf(tmp_path / "doc.pdf", "SS", tmp_path), tmp_path)
    assert isinstance(result, Refusal) and result.code == "no_text"


def test_a_file_that_is_no_pdf_is_refused_as_corrupt(tmp_path: Path) -> None:
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"this is not a pdf at all")
    result = _reader().read(path, tmp_path)
    assert isinstance(result, Refusal) and result.code == "corrupt_input"


@pytest.mark.parametrize(
    ("limits", "code"), [({"deadline_s": 0.0}, "timeout"), ({"memory_mb": 1}, "memory_limit")]
)
def test_a_read_over_its_limit_is_ended_and_may_be_tried_again(
    tmp_path: Path, limits: dict, code: str
) -> None:
    from letapis_extract.tasks.models import FINAL_REASONS

    result = _reader(**limits).read(build_pdf(tmp_path / "doc.pdf", "T" * 40, tmp_path), tmp_path)
    assert isinstance(result, Refusal) and result.code == code
    assert result.code not in FINAL_REASONS


def test_a_process_whose_worker_died_before_it_began_reads_on(tmp_path: Path) -> None:
    import subprocess
    import sys

    from letapis_extract.readers import pdf_text

    path = build_pdf(tmp_path / "doc.pdf", "T", tmp_path)
    somebody_else = "1"
    command = [sys.executable, "-m", pdf_text.__name__, str(pdf_text.VERSION),
               path, tmp_path / "out", "60", "500", somebody_else, "20"]
    ended = subprocess.run(command, capture_output=True)
    assert (ended.returncode, (tmp_path / "out").exists()) == (pdf_text.ORPHANED, False)


def test_a_program_replaced_on_the_disk_reads_under_the_version_of_the_former(tmp_path: Path) -> None:
    from letapis_extract.readers.base import ReaderReplaced

    with pytest.raises(ReaderReplaced):
        _reader(version=3).read(build_pdf(tmp_path / "doc.pdf", "T", tmp_path), tmp_path)


def test_a_file_in_the_folder_of_the_user_is_run_as_a_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "json.py").write_text("raise SystemExit('the wrong code ran')")
    monkeypatch.chdir(tmp_path)
    result = _reader().read(build_pdf(tmp_path / "doc.pdf", "T", tmp_path), tmp_path)
    assert isinstance(result, ResultFolder), result


def test_the_memory_of_the_service_does_not_count_for_the_read(tmp_path: Path) -> None:
    held = b"x" * (400 * 2**20)
    result = _reader(memory_mb=300).read(build_pdf(tmp_path / "doc.pdf", "T", tmp_path), tmp_path)
    assert held and isinstance(result, ResultFolder), result


def test_a_line_of_the_document_does_not_become_a_heading(tmp_path: Path) -> None:
    result = _reader().read(_lines(tmp_path, "# not a title", "plain words", "====="), tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.markdown.splitlines() == ["\\# not a title", "plain words", "\\====="]


@pytest.mark.parametrize(
    ("raw", "text"),
    [("auto\ufffematic", "automatic"), ("2020\ufffe2021", "2020-2021"), ("a\r\nb\x01c", "a\nb c")],
)
def test_marks_of_the_library_do_not_reach_the_text(raw: str, text: str) -> None:
    from letapis_extract.readers.pdf_text import clean

    assert clean(raw) == text


def _chapters(tmp_path: Path, pages: list[list[str]], marks: list) -> tuple[list[tuple], list[str]]:
    path = tmp_path / "book.pdf"
    path.write_bytes(bookmarked_pdf(pages, marks))
    result = _reader().read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    chapters = [(c["title"], c["level"], c["page"], c["line"]) for c in result.chapters]
    return chapters, result.markdown.split("\n")


def test_the_chapters_of_a_file_are_lost_or_lead_past_their_headings(tmp_path: Path) -> None:
    chapters, text = _chapters(
        tmp_path,
        [["Running title", "1 Setup", "how to start", "1.1 Wiring", "red to red"], ["2 Use", "press it"]],
        [(1, " 1 Setup ", 1), (2, "1.1 Wiring", "p1"), (1, "2 Use", "p2")],
    )
    assert [c[:3] for c in chapters] == [("1 Setup", 1, 1), ("1.1 Wiring", 2, 1), ("2 Use", 1, 2)]
    assert [text[c[3] - 1] for c in chapters] == ["1 Setup", "1.1 Wiring", "2 Use"]


def test_a_chapter_is_given_the_line_of_the_same_words_met_earlier(tmp_path: Path) -> None:
    chapters, text = _chapters(
        tmp_path, [["see Features below", "Features", "loud", "Features", "quiet"]],
        [(1, "Features", 1), (1, "Features", 1)],
    )
    assert [c[3] for c in chapters] == [2, 4], text


def test_a_heading_broken_over_lines_is_not_found(tmp_path: Path) -> None:
    chapters, _ = _chapters(tmp_path, [["before", "A long name", "of a chapter", "text"]],
                            [(1, "A long name of a chapter", 1)])
    assert chapters == [("A long name of a chapter", 1, 1, 2)]


@pytest.mark.parametrize(("title", "lines", "line"), [
    ("Strapping Pins", ["Signals of the strapping pins should be held", "1.3.9 Strapping Pins", "text"], 2),
    ("SPI", ["1 text", "SPI Boot is the default", "1.3.8 SPI"], 3),
    ("Applications", ["the applications of it are many", "1.3Applications"], 2),
    ("Crystal", ["1 text", "a ground for the crystal is needed"], 1),
    ("C1", ["1 text", "PIC1101"], 1),
    ("C1", ["1 text", "C10 100nF"], 1),
    ("Crystal", ["1 text", "Crystal oscillators are needed here"], 1),
])
def test_a_chapter_leads_to_a_sentence_that_holds_its_words(
    tmp_path: Path, title: str, lines: list[str], line: int
) -> None:
    chapters, _ = _chapters(tmp_path, [lines], [(1, title, 1)])
    assert chapters == [(title, 1, 1, line)]


def test_a_chapter_with_no_heading_of_its_own_leads_nowhere(tmp_path: Path) -> None:
    chapters, text = _chapters(tmp_path, [["one", "two"], ["three"], []],
                               [(1, "Slide 2", 2), (1, "Blank", 3)])
    assert chapters[0][2] == 2 and text[chapters[0][3] - 1] == "three"
    assert chapters[1] == ("Blank", 1, 3, None)


def test_a_folder_of_bookmarks_is_dropped_and_its_children_orphaned(tmp_path: Path) -> None:
    chapters, _ = _chapters(tmp_path, [["GND"]], [(1, "Nets", None), (2, "GND", 1), (1, "  ", 1), (1, "Lost", "p9")])
    assert chapters == [("Nets", 1, None, None), ("GND", 2, 1, 1), ("Lost", 1, None, None)]


def test_a_title_with_a_broken_character_costs_the_file_its_chapters(tmp_path: Path) -> None:
    chapters, _ = _chapters(tmp_path, [["one"]], [(1, "one \ud800", 1), (1, "two", 1)])
    assert [c[0] for c in chapters] == ["one \ufffd", "two"]


def test_a_file_without_bookmarks_reads_as_one_nobody_looked_into(tmp_path: Path) -> None:
    result = _reader().read(build_pdf(tmp_path / "doc.pdf", "TT", tmp_path), tmp_path)
    assert (result.chapters, result.chapters_error, result.pages) == ([], None, 2)


def test_bookmarks_too_deep_to_walk_cost_the_file_its_text_or_pass_for_none(tmp_path: Path) -> None:
    path = tmp_path / "deep.pdf"
    path.write_bytes(bookmarked_pdf([["the text"]], [(n, f"c{n}", 1) for n in range(1, 3000)]))
    result = _reader().read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.markdown == "the text"
    assert result.chapters is None and "RecursionError" in result.chapters_error


def test_a_title_as_long_as_a_book_is_handed_over_whole(tmp_path: Path) -> None:
    chapters, text = _chapters(tmp_path, [["before", "w" * 700, "after"]], [(1, "w" * 700, 1), (1, "after", 1)])
    assert [(len(c[0]), c[0][-1], text[c[3] - 1][0]) for c in chapters] == [(500, "\u2026", "w"), (5, "r", "a")]


@pytest.mark.parametrize("marks", [
    [(1, f"c{n}", 1) for n in range(5001)], [(1, "w" * 499 + str(n), 1) for n in range(1001)],
], ids=["too-many", "too-long-together"])
def test_a_table_of_contents_without_measure_reaches_the_result(tmp_path: Path, marks: list) -> None:
    path = tmp_path / "book.pdf"
    path.write_bytes(bookmarked_pdf([["the text"]], marks))
    result = _reader().read(path, tmp_path)
    assert (result.markdown, result.chapters) == ("the text", None)
    assert "5000" in result.chapters_error or "500000" in result.chapters_error


def test_a_scan_with_a_heavy_table_of_contents_passes_for_one_that_took_too_long(tmp_path: Path) -> None:
    path = tmp_path / "a.pdf"
    path.write_bytes(bookmarked_pdf([[]] * 20_000, [(1, f"C{n}", "p20000") for n in range(4900)]))
    refusal = _reader(chapters_s=0.0).read(path, tmp_path)
    assert refusal.code == "no_text", refusal


def test_chapters_that_took_too_long_cost_the_file_its_text(tmp_path: Path) -> None:
    path = tmp_path / "sheet.pdf"
    path.write_bytes(bookmarked_pdf([[f"pin {n} net" for n in range(5000)]], [(1, f"C{n} gone", 1) for n in range(4900)]))
    result = _reader(chapters_s=0.0).read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert "pin 4999 net" in result.markdown and result.chapters is None
    assert "time" in result.chapters_error


@pytest.mark.parametrize("kind", ["GoToR /F (other.pdf)", "GoToE /F (other.pdf) /T << /R /C /N (x) >>"])
def test_a_chapter_of_another_file_leads_into_this_one(tmp_path: Path, kind: str) -> None:
    chapters, _ = _chapters(tmp_path, [["one"], ["two"]], [(1, "Other", f"/A << /S /{kind} /D [1 /Fit] >>"), (1, "two", 2)])
    assert chapters == [("Other", 1, None, None), ("two", 1, 2, 3)]


def test_the_children_of_a_chapter_without_a_name_go_to_a_stranger(tmp_path: Path) -> None:
    chapters, _ = _chapters(tmp_path, [["x"]], [(1, "A", 1), (1, " ", 1), (2, "B", 1), (3, "C", 1), (1, "D", 1)])
    assert [c[:2] for c in chapters] == [("A", 1), ("B", 1), ("C", 2), ("D", 1)]
