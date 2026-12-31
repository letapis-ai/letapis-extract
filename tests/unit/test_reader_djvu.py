"""DjVu books, read through the programs of DjVuLibre."""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.programs import find_program
from letapis_extract.readers.registry import acting_reader, build_routing, build_with, discover_manifests

BOOK = Path(__file__).parents[1] / "fixtures" / "djvu" / "book.djvu"

needs_djvulibre = pytest.mark.skipif(find_program("djvused") is None, reason="DjVuLibre is not installed")


def read(path: Path, workdir: Path) -> ResultFolder | Refusal:
    manifests = discover_manifests()
    name = acting_reader(build_routing(manifests), path.suffix)
    assert name, f"nobody reads {path.suffix}"
    manifest = next(item for item in manifests if item.name == name)
    return build_with(manifest, {"max_file_bytes": 10_000_000}, {}).read(path, workdir)


@needs_djvulibre
def test_a_book_is_not_read_by_its_pages(tmp_path: Path) -> None:
    result = read(BOOK, tmp_path)
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.split("\n")
    assert "The lighthouse keeper counts the ships." in rows
    assert 'Quote " back \\ and \u0433\u0430\u0432\u0430\u043d\u044c.' in rows
    assert result.pages == 3 and result.pages_unread == {2: "no_text"}
    assert {page: rows[line - 1] for page, line in result.page_lines.items()} == {1: "Harbour notes", 3: "Winter"}


@needs_djvulibre
def test_the_outline_of_a_book_is_not_its_chapters(tmp_path: Path) -> None:
    result = read(BOOK, tmp_path)
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.split("\n")
    told = [(c["title"], c["level"], c["page"], c["line"] and rows[c["line"] - 1]) for c in result.chapters]
    assert told == [("Harbour notes", 1, 1, "Harbour notes"), ("Blank leaf", 2, 2, None),
                    ("Winter", 1, 3, "Winter"), ("Elsewhere", 1, None, None)]


@needs_djvulibre
@pytest.mark.parametrize("kept", [0.8, 0.95])
def test_a_cut_book_gives_a_part_of_its_text(tmp_path: Path, kept: float) -> None:
    cut = tmp_path / "cut.djvu"
    data = BOOK.read_bytes()
    cut.write_bytes(data[: int(len(data) * kept)])
    result = read(cut, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input"


@needs_djvulibre
def test_a_broken_book_is_taken_for_a_fault_of_the_machine(tmp_path: Path) -> None:
    broken = tmp_path / "b.djvu"
    broken.write_bytes(b"not a book at all")
    result = read(broken, tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "corrupt_input"


def test_a_machine_without_djvulibre_is_taken_for_one_with_a_broken_book(tmp_path: Path) -> None:
    from letapis_extract.readers.djvu import DjvuReader, need_djvulibre

    with pytest.raises(RuntimeError, match="djvu"):
        need_djvulibre(path=str(tmp_path))
    result = DjvuReader(10_000_000, search_path=str(tmp_path)).read(BOOK, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "needs_runtime_unavailable" and "djvu" in result.message


def stand_ins(folder: Path, djvused: str) -> str:
    """Programs in place of DjVuLibre: a `djvused` of these words, a `djvutxt` of one page; `$3` is the command asked of `djvused -u -e`."""
    folder.mkdir()
    for name, body in {"djvused": djvused, "djvutxt": """echo '(page 0 0 1 1 "open words")'"""}.items():
        program = folder / name
        program.write_text(f"#!/bin/sh\n{body}\n")
        program.chmod(0o755)
    return str(folder)


ONE_PAGE = """case "$3" in
n) echo {pages};;
print-outline) echo '{outline}';;
ls) echo '1 P 10 a.djvu';;
esac"""


@pytest.mark.parametrize("outline", ['(bookmarks ("a"))', '(bookmarks "a" "b")', "))"])
def test_a_broken_outline_crashes_the_reader(tmp_path: Path, outline: str) -> None:
    from letapis_extract.readers.djvu import DjvuReader

    programs = stand_ins(tmp_path / "bin", ONE_PAGE.format(pages=1, outline=outline))
    result = DjvuReader(10_000_000, search_path=programs).read(BOOK, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "open words" in result.markdown and result.chapters is None and result.chapters_error


def test_an_answer_that_is_no_number_crashes_the_reader(tmp_path: Path) -> None:
    from letapis_extract.readers.djvu import DjvuReader

    programs = stand_ins(tmp_path / "bin", ONE_PAGE.format(pages="many", outline=""))
    result = DjvuReader(10_000_000, search_path=programs).read(BOOK, tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "corrupt_input", result


def test_the_calls_of_one_book_outlast_its_time_together(tmp_path: Path) -> None:
    from letapis_extract.readers.djvu import DjvuReader

    programs = stand_ins(tmp_path / "bin", "sleep 0.7\n" + ONE_PAGE.format(pages=1, outline=""))
    result = DjvuReader(10_000_000, search_path=programs, budget_s=1).read(BOOK, tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "converter_timeout", result


def damaged_copy(path: Path, pages: list[int]) -> Path:
    """The book with the hidden text of these chunks spoiled, its length kept: chunk 1 is page 1, chunk 2 page 3."""
    data = bytearray(BOOK.read_bytes())
    chunks = [i for i in range(len(data)) if data.startswith(b"TXTz", i)]
    for number in pages:
        at = chunks[number - 1]
        size = int.from_bytes(data[at + 4:at + 8], "big")
        data[at + 8:at + 8 + size] = b"\xff" * size
    path.write_bytes(data)
    return path


@needs_djvulibre
@pytest.mark.parametrize(("chunk", "lost", "kept"), [(1, 1, "Winter"), (2, 3, "Harbour notes")])
def test_one_damaged_page_loses_the_whole_book(tmp_path: Path, chunk: int, lost: int, kept: str) -> None:
    result = read(damaged_copy(tmp_path / "d.djvu", [chunk]), tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert result.pages == 3 and result.pages_unread == {lost: "corrupt_input", 2: "no_text"}
    rows = result.markdown.split("\n")
    assert rows[0] == kept and {page: rows[line - 1] for page, line in result.page_lines.items()} == {4 - lost: kept}


@needs_djvulibre
def test_a_book_with_every_text_damaged_is_taken_for_one_without_text(tmp_path: Path) -> None:
    result = read(damaged_copy(tmp_path / "d.djvu", [1, 2]), tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "corrupt_input", result
