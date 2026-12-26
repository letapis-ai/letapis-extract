"""Footnotes, page headers and slide numbers of the office reader, and the tables of an unknown Docling."""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.readers.base import ResultFolder
from letapis_extract.readers.docling_office import DoclingOfficeReader


def _read(path: Path, tmp_path: Path) -> str:
    result = DoclingOfficeReader(max_file_bytes=10_000_000).read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    return result.markdown


def _word_of_three_sections(path: Path, header, footer=None) -> Path:
    """Every section has a header part of its own, as Word leaves it when "link to previous" is off."""
    from docx import Document

    document = Document()
    for number in range(3):
        section = document.sections[0] if number == 0 else document.add_section()
        section.header.is_linked_to_previous = section.footer.is_linked_to_previous = False
        header(section.header, number)
        if footer:
            footer(section.footer, number)
        document.add_paragraph(f"Body of section {number}")
    document.save(path)
    return path


def test_a_page_header_repeated_by_every_section_is_printed_every_time(tmp_path: Path) -> None:
    path = _word_of_three_sections(
        tmp_path / "a.docx", lambda part, _: setattr(part.paragraphs[0], "text", "Northern Machinery Ltd"))
    assert _read(path, tmp_path).count("Northern Machinery Ltd") == 1


def test_a_header_is_printed_again_because_its_page_number_changed(tmp_path: Path) -> None:
    path = _word_of_three_sections(
        tmp_path / "a.docx",
        lambda part, number: setattr(part.paragraphs[0], "text", f"Northern Machinery Ltd\t\t{number + 71}"))
    assert _read(path, tmp_path).count("Northern Machinery Ltd") == 1


def test_a_header_of_one_section_alone_is_lost_as_a_repeat(tmp_path: Path) -> None:
    path = _word_of_three_sections(
        tmp_path / "a.docx", lambda part, number: setattr(part.paragraphs[0], "text", f"Chapter {'ABC'[number]}"))
    text = _read(path, tmp_path)
    assert [text.count(f"Chapter {letter}") for letter in "ABC"] == [1, 1, 1]


def test_a_letterhead_drawn_as_a_table_is_lost(tmp_path: Path) -> None:
    from docx.shared import Inches

    def letterhead(part, _):
        table = part.add_table(1, 2, Inches(6))
        table.cell(0, 0).text, table.cell(0, 1).text = "Northern Machinery Ltd", "Reg. 40003"

    path = _word_of_three_sections(tmp_path / "a.docx", letterhead)
    text = _read(path, tmp_path)
    assert (text.count("Northern Machinery Ltd"), text.count("Reg. 40003")) == (1, 1)


def test_a_page_number_alone_gets_into_the_text(tmp_path: Path) -> None:
    path = _word_of_three_sections(
        tmp_path / "a.docx", lambda part, _: setattr(part.paragraphs[0], "text", "Northern Machinery Ltd"),
        lambda part, number: setattr(part.paragraphs[0], "text", f"- {number + 71} -"))
    text = _read(path, tmp_path)
    assert "Northern Machinery Ltd" in text
    assert [number for number in ("71", "72", "73") if number in text] == []


def test_the_number_of_a_document_is_taken_for_a_page_number(tmp_path: Path) -> None:
    path = _word_of_three_sections(
        tmp_path / "a.docx", lambda part, _: setattr(part.paragraphs[0], "text", "*1028849*"))
    assert _read(path, tmp_path).count("1028849") == 1


def test_the_numbers_of_merged_letters_are_taken_for_page_numbers(tmp_path: Path) -> None:
    path = _word_of_three_sections(
        tmp_path / "a.docx",
        lambda part, number: setattr(part.paragraphs[0], "text", f"Invoice No\t{1028849 + number}"))
    text = _read(path, tmp_path)
    assert [number for number in ("1028849", "1028850", "1028851") if number not in text] == []


def test_hidden_words_of_a_page_header_are_printed(tmp_path: Path) -> None:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.shared import Inches

    def hide(paragraph) -> None:
        mark = OxmlElement("w:rPr")
        mark.append(OxmlElement("w:vanish"))
        paragraph._p.get_or_add_pPr().append(mark)
        for run in paragraph.runs:
            run.font.hidden = True

    document = Document()
    header = document.sections[0].header
    header.paragraphs[0].text = "Northern Machinery Ltd"
    header.add_paragraph("Open bullet", style="List Bullet")
    hide(header.add_paragraph("Secret bullet", style="List Bullet"))
    cell = header.add_table(1, 1, Inches(6)).cell(0, 0)
    cell.paragraphs[0].text = "Open cell"
    hide(cell.add_paragraph("Secret cell"))
    header.add_paragraph("Open heading", style="Heading 1")
    hide(header.add_paragraph("Secret under the heading"))
    document.add_paragraph("Body")
    document.save(tmp_path / "a.docx")

    text = _read(tmp_path / "a.docx", tmp_path)
    assert [words for words in ("Open bullet", "Open cell", "Open heading") if words not in text] == []
    assert "Secret" not in text


def _deck_with_footers(path: Path, slides: int) -> Path:
    import copy

    from pptx import Presentation

    deck = Presentation()
    layout = deck.slide_layouts[5]
    for number in range(slides):
        slide = deck.slides.add_slide(layout)
        slide.shapes.title.text = f"Topic {'ABCDE'[number]}"
        for shape in layout.placeholders:
            kind = shape.placeholder_format.type.name
            if kind in ("FOOTER", "SLIDE_NUMBER"):
                slide.shapes._spTree.append(copy.deepcopy(shape._element))
                slide.shapes[-1].text_frame.text = "Internal use only" if kind == "FOOTER" else str(number + 71)
    deck.save(path)
    return path


def test_the_footer_and_the_number_of_every_slide_get_into_the_text(tmp_path: Path) -> None:
    text = _read(_deck_with_footers(tmp_path / "a.pptx", 3), tmp_path)
    assert (text.count("Internal use only"), "72" in text) == (1, False)


@pytest.mark.parametrize("docling, rows, refused", [
    ("99.0.0", 257, True),   # nobody has looked whether its rows are whole
    ("99.0.0", 256, False),  # one portion: there is nothing to lay over it
    ("2.159.1", 600, False),
])
def test_a_tall_apple_table_loses_rows_in_silence_under_an_unknown_docling(docling: str, rows: int, refused: bool) -> None:
    from letapis_extract.readers.docling_office import tall_table_refusal

    refusal = tall_table_refusal([3, rows], docling)
    assert (refusal is not None) == refused
    if refusal:
        assert (refusal.code, str(rows) in refusal.message) == ("needs_runtime_unavailable", True)
