"""A PDF without bookmarks: the chapters are found by its printed contents or by its letters, or a reason is given."""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.readers.base import ResultFolder
from tests.pdf_make import bookmarked_pdf, drawn_page_pdf

pytest.importorskip("pypdfium2")

BOOK = [
    ["Contents", "1 Setup ........ 2", "1.1 Wiring ........ 3", "2 Use ........ 4", "2.1 Daily care ........ 5",
     "3 Faults ........ 6"],
    ["1 Setup", "how to start"], ["1.1 Wiring", "red to red"], ["2 Use", "press it"],
    ["2.1 Daily care", "wipe it"], ["3 Faults", "call us"],
]


def _read(tmp_path: Path, pdf: bytes) -> ResultFolder:
    from letapis_extract.readers.pdf_text import build_reader

    path = tmp_path / "book.pdf"
    path.write_bytes(pdf)
    result = build_reader(max_file_bytes=10_000_000).read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    return result


def _article(*headings: str) -> bytes:
    """A page for each heading: large letters over a text of small ones."""
    import io

    import pypdfium2 as pdfium

    document = pdfium.PdfDocument.new()
    for heading in headings:
        body = " ".join("(the plain words of the text go on and on here) Tj 0 -14 Td" for _ in range(20))
        page = drawn_page_pdf(f"BT /F1 20 Tf 40 700 Td ({heading}) Tj /F1 10 Tf 0 -40 Td {body} ET")
        document.import_pages(pdfium.PdfDocument(page))
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def test_a_book_with_printed_contents_is_handed_over_without_chapters(tmp_path: Path) -> None:
    result = _read(tmp_path, bookmarked_pdf(BOOK, []))
    found = getattr(result, "chapters_found", None) or []
    text = result.markdown.split("\n")
    assert [(c["title"], c["level"], c["page"], c["by"], text[c["line"] - 1]) for c in found] == [
        ("1 Setup", 1, 2, "contents", "1 Setup"), ("1.1 Wiring", 2, 3, "contents", "1.1 Wiring"),
        ("2 Use", 1, 4, "contents", "2 Use"), ("2.1 Daily care", 2, 5, "contents", "2.1 Daily care"),
        ("3 Faults", 1, 6, "contents", "3 Faults"),
    ]
    assert result.chapters == []


def test_numbered_headings_in_large_letters_are_not_seen(tmp_path: Path) -> None:
    result = _read(tmp_path, _article("1 Introduction", "2 Method", "2.1 Data", "3 Results"))
    found = getattr(result, "chapters_found", None) or []
    assert [(c["title"], c["level"], c["page"], c["by"]) for c in found] == [
        ("1 Introduction", 1, 1, "letters"), ("2 Method", 1, 2, "letters"),
        ("2.1 Data", 2, 3, "letters"), ("3 Results", 1, 4, "letters"),
    ]


def test_captions_of_tables_and_figures_pass_for_chapters(tmp_path: Path) -> None:
    result = _read(tmp_path, _article("Table 1: Results", "Figure 3: Errors", "Figure 4: Conflicts", "Table 5: Settings"))
    assert getattr(result, "chapters_found", None) == []
    assert getattr(result, "chapters_found_quiet", None)


def test_the_lines_of_the_pages_are_lost_with_a_refused_table_of_contents(tmp_path: Path) -> None:
    result = _read(tmp_path, bookmarked_pdf([["one", "two"], [], ["three"]], [(1, f"c{n}", 1) for n in range(5001)]))
    assert result.chapters is None
    assert getattr(result, "page_lines", None) == {1: 1, 3: 4}


def test_a_search_out_of_time_passes_for_bookmarks_that_could_not_be_read() -> None:
    from letapis_extract.readers import pdf_text

    settled = getattr(pdf_text, "settled", None)
    assert settled, "nothing tells a search that was ended from bookmarks that were not read"
    looked = {"pages": ["the text"], "chapters": [], "chapters_error": None}
    ended = settled(looked, pdf_text.OUT_OF_TIME, 20.0, 512)
    assert (ended["chapters"], ended["chapters_error"], ended["chapters_found"]) == ([], None, [])
    assert "time" in ended["chapters_found_quiet"]


TITLES = [f"{n} Part of kind {letter}" for n, letter in enumerate("abcdefgh", 1)]
LISTED = [f"{title} ........ {n}" for n, title in enumerate(TITLES, 1)]


def _headed(label: str | int, *lines: str) -> list[str]:
    return ["Example Specification", f"Copyright The Example Alliance {label}", *lines]


HEADED_BOOK = [_headed("vi", *LISTED[:4]), _headed("vii", *LISTED[4:])] + [
    _headed(n, "words before", title, "words") for n, title in enumerate(TITLES, 1)]


def test_the_header_of_the_contents_pages_passes_for_a_chapter(tmp_path: Path) -> None:
    found = getattr(_read(tmp_path, bookmarked_pdf(HEADED_BOOK, [])), "chapters_found", None) or []
    assert [(c["title"], c["page"]) for c in found] == [(title, n + 2) for n, title in enumerate(TITLES, 1)]


def test_a_heading_whose_number_stands_apart_is_left_for_the_top_of_its_page(tmp_path: Path) -> None:
    titles = ["Reliable Systems", "Storage and Retrieval", "Encoding of Data", "Replication of Data", "Batch Processing"]
    listed = [line for n, title in enumerate(titles, 1)
              for line in (f"{n}. {title} ........ {n}", f"{n}.1 Part {n} of it ........ {n}")]
    pages = [[f"CHAPTER {n}", "a saying of somebody", title, "the text", f"{n}.1 Part {n} of it"]
             for n, title in enumerate(titles, 1)]
    result = _read(tmp_path, bookmarked_pdf([listed, *pages], []))
    text = result.markdown.split("\n")
    assert [text[c["line"] - 1] for c in result.chapters_found if c["level"] == 1] == titles


@pytest.mark.parametrize("label", ["Рисунок 3", "Рис. 2.1", "ТАБЛИЦА 4", "Табл. 5", "Листинг 6"])
def test_a_russian_caption_passes_for_a_chapter(label: str) -> None:
    from letapis_extract.readers.found_chapters import _is_caption

    assert _is_caption(f"{label} Схема горелки")
