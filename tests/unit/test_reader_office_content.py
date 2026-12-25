"""What the office reader must CARRY, not only that it reads.

The contract tests of `test_reader_docling.py` ask whether a file is read at
all; these ask whether the output says what a person searching the corpus
needs: which sheet a table belongs to, and who wrote a comment.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.comments import Comment

from letapis_extract.readers.base import ResultFolder
from letapis_extract.readers.docling_office import DoclingOfficeReader

#: Excel 365 stores threaded comments in their own parts, away from the legacy
#: comment sheet; the namespace is what both parts declare.
THREADED_NS = "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
COMMENTS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments"
COMMENTS_CONTENT = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"
)
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
P15_NS = "http://schemas.microsoft.com/office/powerpoint/2012/main"
THREADING_URI = "{C676402C-5697-4E1C-873F-D02D1690AC5C}"
COMMENT_AUTHORS_REL = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/commentAuthors"
)
PPTX_COMMENTS_CONTENT = (
    "application/vnd.openxmlformats-officedocument.presentationml.comments+xml"
)
PPTX_COMMENT_AUTHORS_CONTENT = (
    "application/vnd.openxmlformats-officedocument.presentationml.commentAuthors+xml"
)


def _read(path: Path, tmp_path: Path) -> str:
    result = DoclingOfficeReader(max_file_bytes=10_000_000).read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real file: {getattr(result, 'code', result)}"
    )
    return result.markdown


def make_two_sheet_book(path: Path) -> Path:
    wb = Workbook()
    first = wb.active
    first.title = "Duck Observations"
    first.append(["name", "count"])
    first.append(["mallard", "3"])
    second = wb.create_sheet("Products")
    second.append(["item", "price"])
    second.append(["feed", "12"])
    wb.save(path)
    return path


def make_commented_cell(path: Path) -> Path:
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Budget"
    sheet["A1"] = "total"
    sheet["A1"].comment = Comment("Why not a forecast?", "Jane Editor")
    wb.save(path)
    return path


def make_threaded_comment(path: Path) -> Path:
    """A cell carrying an Excel 365 threaded comment.

    openpyxl writes legacy comments only, so the two parts Excel keeps a
    threaded comment in are added to the saved package: the person list and
    the thread itself. The legacy comment stays — Excel writes a shim of it
    for readers that know nothing about threads.
    """
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Data"
    sheet["A1"] = "value"
    sheet["A1"].comment = Comment("legacy shim", "Someone")
    buffer = io.BytesIO()
    wb.save(buffer)

    persons = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<root xmlns:tc="{THREADED_NS}">'
        f'<tc:person id="p1" displayName="Jane Smith" initials="JS" userId="jane"/>'
        f"</root>"
    )
    thread = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<root xmlns:tc="{THREADED_NS}">'
        f'<tc:threadedComment ref="A1" id="c1" personId="p1" dT="2026-06-18T17:12:37.410">'
        f"<tc:text>Threaded answer</tc:text>"
        f"</tc:threadedComment></root>"
    )
    with zipfile.ZipFile(buffer) as source, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        for entry in source.infolist():
            target.writestr(entry, source.read(entry.filename))
        target.writestr("xl/persons/person.xml", persons)
        target.writestr("xl/threadedComments/threadedComment1.xml", thread)
    return path


def make_book_with_no_data(path: Path) -> Path:
    wb = Workbook()
    wb.save(path)
    return path


def make_speaker_noted_deck(path: Path) -> Path:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Slide title"
    slide.notes_slide.notes_text_frame.text = "SPEAKER NOTE secret: say the price is 100"
    presentation.save(path)
    return path


def make_deck_with_slide_comment(path: Path) -> Path:
    """A pptx whose slide carries a reviewer comment and a response to it.

    python-pptx reads slide comments but does not write them, so the parts
    PowerPoint keeps them in join the package: the comment list on the slide
    and the author list on the presentation, with their relationships and
    content types. A response is a second `p:cm` of the same thread, marked
    by threadingInfo pointing at the parent — the shape Office writes.
    """
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Slide title"
    base = path.with_name("base_pptx_comment.pptx")
    presentation.save(base)

    comments = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:cmLst xmlns:p="{P_NS}">'
        '<p:cm authorId="0" dt="2026-01-04T05:48:07" idx="1">'
        '<p:pos x="1000" y="1000"/>'
        "<p:text>Check the price.</p:text>"
        "</p:cm>"
        '<p:cm authorId="1" dt="2026-01-05T09:12:00" idx="1">'
        '<p:pos x="1000" y="1096"/>'
        "<p:text>Price is confirmed.</p:text>"
        '<p:extLst><p:ext uri="' + THREADING_URI + '">'
        f'<p15:threadingInfo xmlns:p15="{P15_NS}" timeZoneBias="-120">'
        '<p15:parentCm authorId="0" idx="1"/>'
        "</p15:threadingInfo>"
        "</p:ext></p:extLst>"
        "</p:cm>"
        "</p:cmLst>"
    ).encode()
    authors = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:cmAuthorLst xmlns:p="{P_NS}">'
        '<p:cmAuthor id="0" name="Jane Editor" initials="JE" lastIdx="1" clrIdx="0"/>'
        '<p:cmAuthor id="1" name="Sam Reviewer" initials="SR" lastIdx="1" clrIdx="1"/>'
        "</p:cmAuthorLst>"
    ).encode()

    with zipfile.ZipFile(base) as original:
        types = original.read("[Content_Types].xml").decode()
        slide_rels = original.read("ppt/slides/_rels/slide1.xml.rels").decode()
        pres_rels = original.read("ppt/_rels/presentation.xml.rels").decode()

    _repacked(
        base,
        path,
        parts={
            "ppt/comments/comment1.xml": comments,
            "ppt/commentAuthors.xml": authors,
        },
        edits={
            "[Content_Types].xml": types.replace(
                "</Types>",
                f'<Override PartName="/ppt/comments/comment1.xml"'
                f' ContentType="{PPTX_COMMENTS_CONTENT}"/>'
                f'<Override PartName="/ppt/commentAuthors.xml"'
                f' ContentType="{PPTX_COMMENT_AUTHORS_CONTENT}"/>'
                "</Types>",
            ).encode(),
            "ppt/slides/_rels/slide1.xml.rels": slide_rels.replace(
                "</Relationships>",
                f'<Relationship Id="rIdC1" Type="{COMMENTS_REL}"'
                ' Target="../comments/comment1.xml"/>'
                "</Relationships>",
            ).encode(),
            "ppt/_rels/presentation.xml.rels": pres_rels.replace(
                "</Relationships>",
                f'<Relationship Id="rIdC2" Type="{COMMENT_AUTHORS_REL}"'
                ' Target="commentAuthors.xml"/>'
                "</Relationships>",
            ).encode(),
        },
    )
    base.unlink()
    return path


def _repacked(source: Path, target: Path, parts: dict[str, bytes],
              edits: dict[str, bytes]) -> None:
    """The same package with extra parts and rewritten ones — how Office files
    carry a part no Python writer knows how to produce."""
    with zipfile.ZipFile(source) as original:
        entries = [(entry, original.read(entry.filename)) for entry in original.infolist()]
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as packed:
        for entry, data in entries:
            packed.writestr(entry, edits.get(entry.filename, data))
        for name, data in parts.items():
            packed.writestr(name, data)


def make_docx_with_word_comment(path: Path) -> Path:
    """A docx whose paragraph carries a reviewer comment.

    python-docx reads comments but does not write them, so the part Word keeps
    them in joins the package with its relationship and its content type.
    """
    import docx

    document = docx.Document()
    document.add_paragraph("Body text")
    base = path.with_name("base_word_comment.docx")
    document.save(base)

    with zipfile.ZipFile(base) as original:
        types = original.read("[Content_Types].xml").decode()
        rels = original.read("word/_rels/document.xml.rels").decode()

    comments = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:comments xmlns:w="{W_NS}">'
        '<w:comment w:id="0" w:author="Jane Editor" w:initials="JE"'
        ' w:date="2026-01-04T05:48:07Z">'
        "<w:p><w:r><w:t>Review this.</w:t></w:r></w:p>"
        "</w:comment></w:comments>"
    ).encode()
    _repacked(
        base,
        path,
        parts={"word/comments.xml": comments},
        edits={
            "[Content_Types].xml": types.replace(
                "</Types>",
                f'<Override PartName="/word/comments.xml" ContentType="{COMMENTS_CONTENT}"/>'
                "</Types>",
            ).encode(),
            "word/_rels/document.xml.rels": rels.replace(
                "</Relationships>",
                f'<Relationship Id="rIdC1" Type="{COMMENTS_REL}" Target="comments.xml"/>'
                "</Relationships>",
            ).encode(),
        },
    )
    base.unlink()
    return path


def make_docx_with_generator_marker(path: Path) -> Path:
    """A docx carrying the marker its generator leaves in the body."""
    import docx

    document = docx.Document()
    document.add_paragraph("Body text")
    base = path.with_name("base_marker.docx")
    document.save(base)
    with zipfile.ZipFile(base) as original:
        body = original.read("word/document.xml")
    _repacked(
        base,
        path,
        parts={},
        edits={
            "word/document.xml": body.replace(
                b"<w:body>", b"<w:body><!-- Created by docx4j 3.3.7 -->", 1
            )
        },
    )
    base.unlink()
    return path


def make_book_with_hidden_sheet(path: Path) -> Path:
    wb = Workbook()
    visible = wb.active
    visible.title = "Visible"
    visible["A1"] = "public number"
    hidden = wb.create_sheet("Hidden")
    hidden["A1"] = "hidden number"
    hidden.sheet_state = "hidden"
    wb.save(path)
    return path


def test_every_sheet_name_reaches_the_output(tmp_path: Path) -> None:
    """A person finds a spreadsheet's table by its sheet name, so the name has to be text."""
    markdown = _read(make_two_sheet_book(tmp_path / "book.xlsx"), tmp_path)
    assert "## Duck Observations" in markdown, (
        f"the sheet name is gone from the output: {markdown[:200]!r}"
    )
    assert "## Products" in markdown, (
        f"the second sheet name is gone from the output: {markdown[:200]!r}"
    )


def test_a_cell_comment_reaches_the_output_with_its_author(tmp_path: Path) -> None:
    markdown = _read(make_commented_cell(tmp_path / "c.xlsx"), tmp_path)
    assert "[author: Jane Editor]" in markdown, (
        f"the comment carries no author: {markdown[:300]!r}"
    )
    assert "Why not a forecast?" in markdown, (
        f"the comment text is gone: {markdown[:300]!r}"
    )


def test_a_threaded_comment_keeps_its_own_author(tmp_path: Path) -> None:
    """Excel 365 threads carry author and time in their own parts; the legacy
    shim beside them must not be what the output says."""
    markdown = _read(make_threaded_comment(tmp_path / "t.xlsx"), tmp_path)
    assert "[author: Jane Smith" in markdown, (
        f"the threaded comment lost its author: {markdown[:300]!r}"
    )
    assert "Threaded answer" in markdown, (
        f"the threaded comment text is gone: {markdown[:300]!r}"
    )
    assert "legacy shim" not in markdown, (
        f"the shim Excel keeps for old readers was published instead of the thread: {markdown[:300]!r}"
    )


def test_a_hidden_sheet_stays_out_of_the_output(tmp_path: Path) -> None:
    """Comments widen what is read; hidden sheets are a separate decision and
    do not come along with it."""
    markdown = _read(make_book_with_hidden_sheet(tmp_path / "h.xlsx"), tmp_path)
    assert "public number" in markdown
    assert "hidden number" not in markdown, (
        f"a hidden sheet entered the corpus: {markdown[:300]!r}"
    )


def test_a_word_comment_reaches_the_output(tmp_path: Path) -> None:
    """The layer is widened for comments; a Word comment is one of them."""
    markdown = _read(make_docx_with_word_comment(tmp_path / "c.docx"), tmp_path)
    assert "[author: Jane Editor" in markdown, (
        f"the Word comment did not reach the output: {markdown[:300]!r}"
    )
    assert "Review this." in markdown


def test_a_slide_comment_and_its_response_reach_the_output(tmp_path: Path) -> None:
    """A slide comment takes the PPTX path through the same comment_section
    branch a Word comment does; the response to it must arrive beside it."""
    markdown = _read(make_deck_with_slide_comment(tmp_path / "c.pptx"), tmp_path)
    assert "[author: Jane Editor" in markdown, (
        f"the slide comment did not reach the output: {markdown[:300]!r}"
    )
    assert "Check the price." in markdown
    assert "Price is confirmed." in markdown, (
        f"the response to the comment is gone: {markdown[:300]!r}"
    )


def test_a_generator_marker_stays_out_of_the_output(tmp_path: Path) -> None:
    """A docx generator leaves its name in the body as an XML comment. Docling
    carries it in the same layer as comments; a person never wrote it."""
    markdown = _read(make_docx_with_generator_marker(tmp_path / "g.docx"), tmp_path)
    assert "Body text" in markdown
    assert "docx4j" not in markdown, (
        f"the generator's marker entered the corpus: {markdown[:300]!r}"
    )


def test_a_speaker_note_is_told_apart_from_the_slide_text(tmp_path: Path) -> None:
    """A speaker note is the author's words, but not the words on the slide:
    a search has to be able to tell them apart."""
    markdown = _read(make_speaker_noted_deck(tmp_path / "n.pptx"), tmp_path)
    lines = markdown.splitlines()
    note = next(i for i, line in enumerate(lines) if "SPEAKER NOTE" in line)
    mark = next((i for i, line in enumerate(lines) if "Speaker notes" in line), None)
    assert mark is not None, (
        f"the speaker note is indistinguishable from slide text: {markdown[:300]!r}"
    )
    assert mark < note, f"the mark stands after the note it marks: {markdown[:300]!r}"


def test_a_sheet_with_no_data_gets_no_heading(tmp_path: Path) -> None:
    """A heading says which sheet a table belongs to; with no table there is
    nothing to say, and a heading alone is what the cutter refuses to chunk."""
    markdown = _read(make_book_with_no_data(tmp_path / "e.xlsx"), tmp_path)
    assert "## Sheet" not in markdown, (
        f"an empty sheet published a heading: {markdown[:300]!r}"
    )


def test_a_picture_that_cannot_be_opened_is_lost_in_silence(tmp_path) -> None:
    import io
    import zipfile

    from docx import Document
    from PIL import Image

    from letapis_extract.readers.docling_office import build_reader

    shot = io.BytesIO()
    Image.new("RGB", (64, 64), "red").save(shot, "PNG")
    document = Document()
    document.add_paragraph("words of the document")
    document.add_picture(io.BytesIO(shot.getvalue()))
    whole = io.BytesIO()
    document.save(whole)
    path = tmp_path / "a.docx"
    with zipfile.ZipFile(whole) as package, zipfile.ZipFile(path, "w") as broken:
        for name in package.namelist():
            broken.writestr(name, b"no picture" if name.startswith("word/media/") else package.read(name))

    result = build_reader(max_file_bytes=10_000_000).read(path, tmp_path)

    assert "words of the document" in result.markdown
    assert (result.figures, sum(result.pictures_left.values())) == ([], 1)


@pytest.mark.parametrize("kind", ["xlsx", "pptx"])
def test_a_chart_whose_numbers_are_in_the_text_is_counted_as_a_lost_picture(tmp_path: Path, kind: str) -> None:
    from letapis_extract.readers.docling_office import build_reader

    path = tmp_path / f"chart.{kind}"
    if kind == "xlsx":
        from openpyxl import Workbook
        from openpyxl.chart import BarChart, Reference

        book = Workbook()
        for row in (["month", "sold"], ["jan", 1017], ["feb", 2023]):
            book.active.append(row)
        chart = BarChart()
        chart.add_data(Reference(book.active, min_col=2, min_row=1, max_row=3), titles_from_data=True)
        chart.set_categories(Reference(book.active, min_col=1, min_row=2, max_row=3))
        book.active.add_chart(chart, "E2")
        book.save(path)
    else:
        from pptx import Presentation
        from pptx.chart.data import CategoryChartData
        from pptx.enum.chart import XL_CHART_TYPE

        deck, numbers = Presentation(), CategoryChartData()
        numbers.categories = ["jan", "feb"]
        numbers.add_series("sold", (1017, 2023))
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_chart(XL_CHART_TYPE.PIE, 0, 0, 4_000_000, 3_000_000, numbers)
        deck.save(path)

    result = build_reader(max_file_bytes=10_000_000).read(path, tmp_path)

    assert "2023" in result.markdown
    assert result.pictures_left == {}
