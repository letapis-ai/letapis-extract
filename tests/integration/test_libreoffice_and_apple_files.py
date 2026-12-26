"""LibreOffice and Apple files, saved by those programs, through the reader."""

from __future__ import annotations

import tracemalloc
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("docling")

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.docling_office import build_reader

OFFICE = Path(__file__).parents[1] / "fixtures" / "office"


def _outcome(path: Path, tmp_path: Path) -> ResultFolder | Refusal:
    return build_reader(max_file_bytes=10_000_000).read(path, tmp_path)


def _text(name: str, tmp_path: Path) -> str:
    result = _outcome(OFFICE / name, tmp_path)
    assert isinstance(result, ResultFolder), f"{name} was refused: {result}"
    return result.markdown


@pytest.mark.parametrize("name, words", [
    ("contract.odt", ["Līguma pārskats 2026", "Поставщик передаёт оборудование", "| Hidrauliskais sūknis |",
                      "Сверить номер договора с бухгалтерией"]),
    ("budget.ods", ["| Februāris |", "13820", "2026-03-31", "38295", "Shipping crate"]),
    ("training.odp", ["Klientu apmācība 2026", "| Даугавпилс |", "## Speaker notes",
                      "Проверить расписание поездов перед выездом"]),
    ("tall_table.numbers", ["## Sheet_1", "| ROW1 ", "COLUMN600"]),
    ("footnotes.pages", ["Some plain text to parse", "family of iApps productivity tools"]),
    ("notes.key", ["A sample presentation", "| Cell four ", "A nice note"]),
])
def test_a_file_of_libreoffice_or_apple_is_not_read(name: str, words: list[str], tmp_path: Path) -> None:
    text = _text(name, tmp_path)
    assert [word for word in words if word not in text] == []


def test_rows_of_a_numbers_table_beyond_the_first_256_lie_over_one_another(tmp_path: Path) -> None:
    lines = _text("tall_table.numbers", tmp_path).splitlines()
    rows = [line.strip("| ") for line in lines if line.startswith("| ROW")]
    assert rows == [f"ROW{number}" for number in range(1, 601)]


def _without_the_portion_size(source: Path, target: Path) -> Path:
    """The same Numbers file whose tables do not say how many rows a portion has.

    The number of the field is changed to one nobody reads, so no length in the file moves.
    """
    from docling.backend.iwork import iwa

    named, unnamed = b"\x10\x80\x02", b"\x78\x80\x02"  # field 2 = 256, field 15 = 256
    changed = 0
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for entry in old.infolist():
            data = old.read(entry)
            if entry.filename.endswith(".iwa"):
                stream = iwa.decompress(data)
                for table in (item for item in iwa.iter_objects(data) if item.message_type == 6001):
                    for store in iwa.read_fields(table.payload)[4]:
                        portions = iwa.read_fields(store)[3][0]
                        assert portions.count(named) == 1
                        stream = stream.replace(portions, portions.replace(named, unnamed))
                        changed += 1
                data = b"".join(map(_snappy_chunk, (stream[at:at + 60_000] for at in range(0, len(stream), 60_000))))
            new.writestr(entry, data)
    assert changed == 2
    return target


def _snappy_chunk(plain: bytes) -> bytes:
    """One chunk of an .iwa member: Snappy with nothing compressed, one literal."""
    size, length = len(plain), b""
    while size > 127:
        length += bytes([size & 127 | 128])
        size >>= 7
    block = length + bytes([size]) + b"\xf4" + (len(plain) - 1).to_bytes(2, "little") + plain
    return b"\x00" + len(block).to_bytes(3, "little") + block


def test_a_tall_table_that_does_not_say_its_portion_size_is_read_by_a_guess(tmp_path: Path) -> None:
    result = _outcome(_without_the_portion_size(OFFICE / "tall_table.numbers", tmp_path / "a.numbers"), tmp_path)
    assert isinstance(result, Refusal)
    assert (result.code, "portion" in result.message) == ("corrupt_input", True)


def test_the_sheet_names_of_an_ods_are_lost(tmp_path: Path) -> None:
    text = _text("budget.ods", tmp_path)
    assert text.index("## Pārskats") < text.index("Februāris") < text.index("## Склад") < text.index("Shipping crate")


@pytest.mark.parametrize("name, note, furniture", [
    ("contract.odt", "Pielikums Nr. 7 glabājas arhīvā Jelgavā.", "SIA Ziemeļu Tehnika"),
    ("footnotes.pages", "What does APXL stand for?!?!?", "THIS IS SOME FOOTER TEXT"),
])
def test_a_footnote_or_a_page_header_is_lost(name: str, note: str, furniture: str, tmp_path: Path) -> None:
    text = _text(name, tmp_path)
    assert (text.count(note), text.count(furniture)) == (1, 1)


def _edited(name: str, target: Path, before: str, insert: str, part: str = "content.xml") -> Path:
    """A file of LibreOffice with one more piece of XML in one of its parts."""
    with zipfile.ZipFile(OFFICE / name) as source, zipfile.ZipFile(target, "w") as edited:
        for entry in source.infolist():
            body = source.read(entry)
            if entry.filename == part:
                assert before.encode() in body
                body = body.replace(before.encode(), (insert + before).encode(), 1)
            edited.writestr(entry, body)
    return target


def _text_of(path: Path, tmp_path: Path) -> str:
    result = _outcome(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    return result.markdown


_HEADER_OF_A_LIST = "<text:list><text:list-header><text:p>Illness and Social Order</text:p></text:list-header></text:list>"


def test_a_slide_title_of_an_old_openoffice_deck_is_lost(tmp_path: Path) -> None:
    """Such decks keep a paragraph without a bullet as the header of a list."""
    deck = _edited("training.odp", tmp_path / "old.odp", "</draw:page>",
                   f"<draw:frame><draw:text-box>{_HEADER_OF_A_LIST}</draw:text-box></draw:frame>")
    assert "Illness and Social Order" in _text_of(deck, tmp_path)


def test_the_header_of_a_list_in_a_page_header_is_lost(tmp_path: Path) -> None:
    path = _edited("contract.odt", tmp_path / "a.odt", "</style:header>", _HEADER_OF_A_LIST, "styles.xml")
    assert "Illness and Social Order" in _text_of(path, tmp_path)


def test_a_word_of_the_document_is_changed_along_with_the_tag(tmp_path: Path) -> None:
    path = _edited("contract.odt", tmp_path / "a.odt", "</office:text>",
                   f"{_HEADER_OF_A_LIST}<text:p>The tag text:list-header is described here</text:p>")
    assert "The tag text:list-header is described here" in _text_of(path, tmp_path)


def test_a_bullet_or_a_link_in_speaker_notes_is_lost(tmp_path: Path) -> None:
    deck = _edited(
        "training.odp", tmp_path / "a.odp", "</presentation:notes>",
        '<draw:frame presentation:class="notes"><draw:text-box><text:p>Say hello</text:p>'
        "<text:list><text:list-item><text:p>Show the map</text:p></text:list-item></text:list>"
        '<text:p>Send <text:a xlink:type="simple" xlink:href="http://example.org/">the form</text:a> later</text:p>'
        "</draw:text-box></draw:frame>")
    text = _text_of(deck, tmp_path)
    assert [words for words in ("Say hello", "Show the map", "the form", "later") if words not in text] == []


def test_every_paragraph_of_one_note_gets_a_heading_of_its_own(tmp_path: Path) -> None:
    deck = _edited("training.odp", tmp_path / "a.odp", "</presentation:notes>",
                   '<draw:frame presentation:class="notes"><draw:text-box><text:p>Say hello</text:p>'
                   "<text:p>Say goodbye</text:p></draw:text-box></draw:frame>")
    assert _text_of(deck, tmp_path).count("## Speaker notes") == 2  # the deck has two slides


def test_a_password_on_the_macros_alone_hides_the_document(tmp_path: Path) -> None:
    path = _edited(
        "contract.odt", tmp_path / "a.odt", "</manifest:manifest>",
        '<manifest:file-entry manifest:full-path="Basic/Library/Module1.xml" manifest:media-type="text/xml" '
        'manifest:size="10"><manifest:encryption-data manifest:checksum-type="SHA1/1K" manifest:checksum="x"/>'
        "</manifest:file-entry>", "META-INF/manifest.xml")
    assert "Līguma pārskats 2026" in _text_of(path, tmp_path)


def test_an_old_file_is_refused_for_the_doctype_of_its_manifest(tmp_path: Path) -> None:
    path = _edited("contract.odt", tmp_path / "a.odt", "<manifest:manifest",
                   '<!DOCTYPE manifest:manifest PUBLIC "-//OpenOffice.org//DTD Manifest 1.0//EN" "Manifest.dtd">',
                   "META-INF/manifest.xml")
    assert "Līguma pārskats 2026" in _text_of(path, tmp_path)


@pytest.mark.parametrize("ext, part, code", [
    (".odt", "content.xml", "too_big"),
    (".odt", "META-INF/manifest.xml", "too_big"),
    (".docx", "META-INF/manifest.xml", "corrupt_input"),  # Docling has a limit of its own for Word
])
def test_a_part_that_unpacks_to_hundreds_of_megabytes_is_taken_into_memory(
    ext: str, part: str, code: str, tmp_path: Path
) -> None:
    path, megabyte = tmp_path / f"a{ext}", b" " * 2**20
    if ext == ".docx":
        from docx import Document

        Document().save(tmp_path / "base")
    base = tmp_path / "base" if ext == ".docx" else OFFICE / "contract.odt"
    with zipfile.ZipFile(base) as source, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target:
        for entry in source.infolist():
            if entry.filename != part:
                target.writestr(entry, source.read(entry))
        with target.open(part, "w") as unpacked:
            for _ in range(200):
                unpacked.write(megabyte)
    _outcome(OFFICE / "contract.odt", tmp_path / "warm")  # the imports are not the file's memory

    tracemalloc.start()
    try:
        result = _outcome(path, tmp_path / "work")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert isinstance(result, Refusal)
    assert (result.code, peak < 100 * 2**20) == (code, True), f"{peak >> 20} MB"


def test_a_comment_in_a_pages_document_is_lost(tmp_path: Path) -> None:
    assert "comment about UIMA annotators" in _text("comments.pages", tmp_path)


def test_a_comment_on_a_keynote_slide_is_called_a_speaker_note(tmp_path: Path) -> None:
    text = _text("notes.key", tmp_path)
    assert "A nice comment" in text
    assert text.count("## Speaker notes") == 1


@pytest.mark.parametrize("name", ["contract_password.odt", "budget_password.ods", "password.numbers"])
def test_a_password_is_not_named_as_the_reason(name: str, tmp_path: Path) -> None:
    result = _outcome(OFFICE / name, tmp_path)
    assert isinstance(result, Refusal)
    assert (result.code, "password" in result.message) == ("corrupt_input", True)


def test_a_document_without_a_word_comes_back_as_an_empty_text(tmp_path: Path) -> None:
    from odfdo import Document

    empty = tmp_path / "empty.odt"
    Document("text").save(empty)
    result = _outcome(empty, tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "no_text"


@pytest.mark.parametrize("ext", [".odt", ".ods", ".odp", ".pages", ".numbers", ".key"])
def test_a_broken_file_is_not_called_broken(ext: str, tmp_path: Path) -> None:
    broken = tmp_path / f"broken{ext}"
    broken.write_bytes((OFFICE / "contract.odt").read_bytes()[:4000])
    result = _outcome(broken, tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"
