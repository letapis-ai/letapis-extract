"""Words of the text layer reach the result: running heads, pictures the layout missed, stamped scans.

The layout converter is a seam: it answers a real DoclingDocument built here, so the
markdown is the one Docling would write. The PDFs are real files built in tmp_path.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from tests.pdf_make import drawn_page_pdf, text_page_pdf

pdfium = pytest.importorskip("pypdfium2")
docling = pytest.importorskip("docling_core.types.doc")

PAGE = (612, 792)
LONG = "Text layer words enough to make a page a page with a layer"
MANY = " ".join(f"word{n}" for n in range(40))


def picture_bytes(colour: str = "black") -> io.BytesIO:
    """A picture with something drawn on it; `colour` "white" gives a blank one."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (200, 150), "white")
    draw = ImageDraw.Draw(image)
    for row in range(10, 140, 20):
        draw.rectangle([10, row, 190, row + 8], fill=colour)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG")
    buffer.seek(0)
    return buffer


def make_pdf(tmp_path: Path, pages: list[tuple[str, tuple | None, str]]) -> Path:
    """One (line of the layer, picture box or None, picture colour) per page."""
    document = pdfium.PdfDocument.new()
    for line, box, colour in pages:
        source = pdfium.PdfDocument(text_page_pdf(line))
        document.import_pages(source)
        if box is None:
            continue
        page = document[len(document) - 1]
        left, bottom, width, height = box
        image = pdfium.PdfImage.new(document)
        image.load_jpeg(picture_bytes(colour))
        image.set_matrix(pdfium.PdfMatrix().scale(width, height).translate(left, bottom))
        page.insert_obj(image)
        page.gen_content()
    path = tmp_path / "file.pdf"
    document.save(str(path))
    return path


def prov(page: int, box: tuple = (40, 700, 300, 680)):
    left, top, right, bottom = box
    return docling.ProvenanceItem(
        page_no=page, charspan=(0, 1),
        bbox=docling.BoundingBox(l=left, t=top, r=right, b=bottom, coord_origin="BOTTOMLEFT"),
    )


class Layout:
    """Layout converter: `build(document, page)` fills the pages of the asked range."""

    def __init__(self, build) -> None:
        self.build = build

    def convert(self, path, page_range):
        document = docling.DoclingDocument(name="t")
        for page in range(page_range[0], page_range[1] + 1):
            self.build(document, page)

        class Result:
            pass

        result = Result()
        result.document = document
        return result


class Scans:
    def __init__(self, answer=None) -> None:
        self.answer = answer
        self.calls = 0

    def read(self, path: Path, workdir: Path):
        self.calls += 1
        return self.answer or ResultFolder(markdown="WHOLE PAGE AS THE MODEL READ IT")

    def server_answers(self) -> bool:
        return True


def body(document, page: int) -> None:
    document.add_text(label=docling.DocItemLabel.TEXT, text=f"body of page {page}", prov=prov(page))


def read(tmp_path: Path, path: Path, build=body, scans: Scans | None = None):
    from letapis_extract.readers.pdf import build_reader

    reader = build_reader(max_file_bytes=10_000_000, std_converter_factory=lambda: Layout(build),
                          scan_reader=scans or Scans())
    result = reader.read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    return result


def test_a_running_head_is_written_once_and_a_bare_page_number_never(tmp_path: Path) -> None:
    def build(document, page):
        for text, label in ((f"REGULATION 638/2004 page {page}", docling.DocItemLabel.PAGE_HEADER),
                            (str(page), docling.DocItemLabel.PAGE_FOOTER)):
            document.add_text(label=label, text=text, prov=prov(page),
                              content_layer=docling.ContentLayer.FURNITURE)
        body(document, page)

    markdown = read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")] * 2), build).markdown

    assert markdown.count("REGULATION 638/2004") == 1
    assert "body of page 2" in markdown
    assert "\n1\n" not in f"\n{markdown}\n" and "\n2\n" not in f"\n{markdown}\n"


def test_words_inside_a_picture_that_is_not_cut_stay_in_the_text(tmp_path: Path) -> None:
    def build(document, page):
        icon = document.add_picture(prov=prov(page, (40, 705, 50, 695)))
        document.add_text(label=docling.DocItemLabel.TEXT, text="WORDS IN AN ICON", parent=icon)
        cut = document.add_picture(prov=prov(page, (30, 730, 420, 500)))
        document.add_text(label=docling.DocItemLabel.TEXT, text="WORDS IN A CUT PICTURE", parent=cut)

    result = read(tmp_path, make_pdf(tmp_path, [("WORDS IN A CUT PICTURE and words for a layer", None, "")]), build)

    assert "WORDS IN AN ICON" in result.markdown
    assert "WORDS IN A CUT PICTURE" not in result.markdown, "its words are the figure's labels"
    assert len(result.figures) == 1


def test_a_picture_the_layout_missed_becomes_a_figure_at_its_page(tmp_path: Path) -> None:
    path = make_pdf(tmp_path, [(LONG, (100, 100, 300, 250), "black"), (LONG, None, "")])

    result = read(tmp_path, path)

    assert len(result.figures) == 1
    assert result.markdown.index("body of page 1") < result.markdown.index("(fig_1.png)") \
        < result.markdown.index("body of page 2")


def test_a_picture_the_layout_already_has_is_not_cut_twice(tmp_path: Path) -> None:
    def build(document, page):
        document.add_picture(prov=prov(page, (100, 350, 400, 100)))

    result = read(tmp_path, make_pdf(tmp_path, [(LONG, (100, 100, 300, 250), "black")]), build)

    assert len(result.figures) == 1


@pytest.mark.parametrize("pages", [
    [(LONG, (100, 100, 300, 250), "black")] * 3,
    [(LONG, (100, 100, 300, 250), "white")],
    [(LONG, (20, 20, 570, 20), "black")],
], ids=["the_same_picture_on_three_pages", "one_colour", "a_rule"])
def test_decoration_is_not_a_figure(tmp_path: Path, pages: list) -> None:
    assert read(tmp_path, make_pdf(tmp_path, pages)).figures == []


FULL = (0, 0, *PAGE)


def test_a_stamped_scan_is_read_by_the_model_and_keeps_its_layer_words(tmp_path: Path) -> None:
    scans = Scans()

    result = read(tmp_path, make_pdf(tmp_path, [("Received 22.12.2026 No 17", FULL, "black")]), scans=scans)

    assert "WHOLE PAGE AS THE MODEL READ IT" in result.markdown
    assert "body of page 1" in result.markdown
    assert scans.calls == 1
    assert result.figures == [], "the model reads the whole page, its scan is not a figure too"


@pytest.mark.parametrize("refusal", [
    Refusal(code="needs_runtime_unavailable", message="no model server configured"),
    Refusal(code="needs_runtime_unavailable", message="timed out", fault="server"),
], ids=["no_model", "silent_model"])
def test_a_page_with_a_layer_never_refuses_the_file(tmp_path: Path, refusal: Refusal) -> None:
    path = make_pdf(tmp_path, [("Received 22.12.2026 No 17", FULL, "black")])

    result = read(tmp_path, path, scans=Scans(refusal))

    assert "body of page 1" in result.markdown
    assert result.pages_unread == {1: "needs_runtime_unavailable"}


def test_a_stamped_scan_gets_the_time_of_a_scan_page(tmp_path: Path) -> None:
    from letapis_extract.readers.pdf import build_reader, pdf_deadline_s

    path = make_pdf(tmp_path, [("Received 22.12.2026 No 17", FULL, "black"), (MANY[:60], None, "")])

    assert build_reader(max_file_bytes=10_000_000).deadline_s(path) == pdf_deadline_s(layer_pages=1, scan_pages=1)


def test_words_of_a_cut_picture_that_are_not_in_its_labels_stay_in_the_text(tmp_path: Path) -> None:
    # The layout may hang on a picture a text that lies beside it: its labels do not have it.
    def build(document, page):
        cut = document.add_picture(prov=prov(page, (30, 500, 420, 100)))
        document.add_text(label=docling.DocItemLabel.TEXT, text="Text layer words", parent=cut)

    result = read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")]), build)

    assert "Text layer words" in result.markdown
    assert len(result.figures) == 1


def test_a_formula_the_layout_did_not_decode_keeps_its_words(tmp_path: Path) -> None:
    def build(document, page):
        document.add_formula(text="", orig="Q ev = mrefr (h1 h5)", prov=prov(page))

    assert "mrefr" in read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")]), build).markdown


def test_a_picture_wrapped_in_a_form_is_cut_where_the_page_shows_it(tmp_path: Path) -> None:
    from PIL import Image

    inner = pdfium.PdfDocument.new()
    page = inner.new_page(100, 80)
    image = pdfium.PdfImage.new(inner)
    image.load_jpeg(picture_bytes())
    image.set_matrix(pdfium.PdfMatrix().scale(100, 80))
    page.insert_obj(image)
    page.gen_content()

    document = pdfium.PdfDocument(text_page_pdf(LONG))
    placed = inner.page_as_xobject(0, document).as_pageobject()
    placed.set_matrix(pdfium.PdfMatrix().scale(2, 2).translate(300, 400))
    page = document[0]
    page.insert_obj(placed)
    page.gen_content()
    path = tmp_path / "file.pdf"
    document.save(str(path))

    result = read(tmp_path, path)

    assert len(result.figures) == 1
    size = Image.open(io.BytesIO(result.figures[0].png)).size
    assert size == (400, 320), "200 x 160 points of the page at 144 dpi"


def test_a_page_whose_rasters_cannot_be_read_is_a_page_without_rasters(caplog) -> None:
    from letapis_extract.readers.pdf import _rasters

    class Unreadable:
        def get_size(self):
            return PAGE

        def get_rotation(self):
            return 0

        def get_bbox(self):
            return (0, 0, *PAGE)

        def get_objects(self, **kwargs):
            raise pdfium.PdfiumError("Failed to get pageobject.")

    assert _rasters(Unreadable()) == []
    assert "Failed to get pageobject." in caplog.text


def test_one_raster_without_data_is_skipped_and_the_other_is_still_cut(tmp_path: Path) -> None:
    from letapis_extract.readers.pdf import _backdrops, _cut_missed_rasters

    real = pdfium.PdfDocument(str(make_pdf(tmp_path, [(LONG, (100, 100, 300, 250), "black")])))[0]

    class NoData:
        container = None

        def get_bounds(self):
            return (100, 400, 400, 650)

        def get_data(self):
            raise pdfium.PdfiumError("Failed to get image data.")

    class Page:
        def __getattr__(self, name):
            return getattr(real, name)

        def get_objects(self, **kwargs):
            yield NoData()
            yield from real.get_objects(**kwargs)

        def close(self):
            pass

    read_document = docling.DoclingDocument(name="t")
    body(read_document, 1)
    figures: list = []

    assert _backdrops([Page()], [True]) == set()
    _cut_missed_rasters([Page()], read_document, 1, [], set(), figures)

    assert len(figures) == 1
    markdown = read_document.export_to_markdown()
    assert "body of page 1" in markdown


CUT = (30, 730, 420, 500)  # a picture over the layer line: its labels have those words


def test_a_list_inside_a_cut_picture_keeps_the_words_its_labels_do_not_have(tmp_path: Path) -> None:
    def build(document, page):
        cut = document.add_picture(prov=prov(page, (30, 500, 420, 100)))
        group = document.add_list_group(parent=cut)
        document.add_list_item(text="enough to make", parent=group, prov=prov(page))

    assert "enough to make" in read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")]), build).markdown


def test_a_document_that_rejects_the_deletion_does_not_refuse_the_file(tmp_path: Path) -> None:
    # A picture that does not hang in the tree: what is under it cannot be deleted.
    def build(document, page):
        cut = document.add_picture(prov=prov(page, CUT))
        document.add_text(label=docling.DocItemLabel.TEXT, text="Text layer words", parent=cut)
        document.body.children.remove(cut.get_ref())
        body(document, page)

    assert "body of page 1" in read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")]), build).markdown


def test_a_cut_picture_inside_a_cut_picture_still_loses_its_duplicated_words(tmp_path: Path) -> None:
    def build(document, page):
        outer = document.add_picture(prov=prov(page, CUT))
        inner = document.add_picture(prov=prov(page, CUT), parent=outer)
        document.add_text(label=docling.DocItemLabel.TEXT, text="Text layer words", parent=inner)

    result = read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")]), build)

    assert len(result.figures) == 2
    assert "Text layer words" not in result.markdown


def test_a_stamped_page_that_cannot_be_drawn_is_not_blamed_on_the_model(tmp_path: Path) -> None:
    from letapis_extract.readers.pdf import _ScanTally, build_reader

    class Unloadable:
        def __getitem__(self, index):
            raise pdfium.PdfiumError("Failed to load page.")

    reader = build_reader(max_file_bytes=10_000_000, scan_reader=Scans())
    tally = _ScanTally()

    assert reader._read_stamp(Unloadable(), 1, tmp_path, tally) == []
    assert tally.unread == {1: "corrupt_input"}


def test_a_word_beside_an_unreadable_code_is_not_deleted_from_under_a_cut_picture(tmp_path: Path) -> None:
    # A menu line of a manual: the dot after the letter is a code of the private use area.
    def build(document, page):
        cut = document.add_picture(prov=prov(page, (30, 500, 420, 100)))
        document.add_text(label=docling.DocItemLabel.TEXT, text="a\uf02eLanguage", parent=cut)

    assert "Language" in read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")]), build).markdown


def test_a_word_the_font_misreads_still_goes_from_under_a_cut_picture(tmp_path: Path) -> None:
    path = tmp_path / "file.pdf"
    path.write_bytes(drawn_page_pdf(
        f"BT /F2 18 Tf 40 600 Td <00480049004A004B> Tj ET BT /F1 18 Tf 40 700 Td ({LONG}) Tj ET"))

    def build(document, page):
        cut = document.add_picture(prov=prov(page, (30, 660, 420, 100)))
        document.add_text(label=docling.DocItemLabel.TEXT, text="HIJK", parent=cut)

    assert "HIJK" not in read(tmp_path, path, build).markdown


def test_a_black_drawing_on_a_transparent_ground_is_a_figure(tmp_path: Path) -> None:
    from PIL import Image, ImageDraw

    drawing = Image.new("RGBA", (200, 150), (0, 0, 0, 0))
    pen = ImageDraw.Draw(drawing)
    for row in range(10, 140, 20):
        pen.rectangle([10, row, 190, row + 8], fill=(0, 0, 0, 255))
    document = pdfium.PdfDocument(text_page_pdf(LONG))
    image = pdfium.PdfImage.new(document)
    image.set_bitmap(pdfium.PdfBitmap.from_pil(drawing))
    image.set_matrix(pdfium.PdfMatrix().scale(300, 250).translate(100, 100))
    page = document[0]
    page.insert_obj(image)
    page.gen_content()
    path = tmp_path / "file.pdf"
    document.save(str(path))

    assert len(read(tmp_path, path).figures) == 1


def test_drawing_numbers_in_a_running_foot_are_all_written(tmp_path: Path) -> None:
    def build(document, page):
        document.add_text(label=docling.DocItemLabel.PAGE_FOOTER, text={1: "TM075431", 2: "TM076077"}[page],
                          prov=prov(page), content_layer=docling.ContentLayer.FURNITURE)
        body(document, page)

    markdown = read(tmp_path, make_pdf(tmp_path, [(LONG, None, "")] * 2), build).markdown

    assert "TM075431" in markdown and "TM076077" in markdown
