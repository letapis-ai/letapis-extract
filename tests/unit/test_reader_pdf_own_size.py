"""A raster that lies in the PDF finer than 144 dpi is cut at its own size, so its small text stays readable."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from tests.pdf_make import text_page_pdf
from tests.unit.test_reader_pdf_layer_words import LONG, read

pdfium = pytest.importorskip("pypdfium2")


def _raster(document, width: int, height: int):
    from PIL import Image, ImageDraw

    picture = Image.new("RGB", (width, height), "white")
    ImageDraw.Draw(picture).rectangle([width // 10, height // 10, width // 2, height // 2], fill="black")
    data = io.BytesIO()
    picture.save(data, "JPEG")
    data.seek(0)
    raster = pdfium.PdfImage.new(document)
    raster.load_jpeg(data)
    return raster


def _cut_size(tmp_path: Path, pixels: tuple, matrix, form=None) -> tuple:
    """The size of the figure cut from a page with one raster, placed on it by `matrix`,
    or drawn by `form` inside a form the page places by `matrix`."""
    from PIL import Image

    document = pdfium.PdfDocument(text_page_pdf(LONG))
    page = document[0]
    if form is None:
        placed = _raster(document, *pixels)
    else:
        inner = pdfium.PdfDocument.new()
        sheet = inner.new_page(400, 400)
        raster = _raster(inner, *pixels)
        raster.set_matrix(form)
        sheet.insert_obj(raster)
        sheet.gen_content()
        placed = inner.page_as_xobject(0, document).as_pageobject()
    placed.set_matrix(matrix)
    page.insert_obj(placed)
    page.gen_content()
    path = tmp_path / "file.pdf"
    document.save(str(path))
    figures = read(tmp_path, path).figures
    assert len(figures) == 1
    return Image.open(io.BytesIO(figures[0].png)).size


def _near(size: tuple, expected: tuple) -> bool:
    return all(abs(got - want) <= 1 for got, want in zip(size, expected))


def test_a_fine_raster_is_cut_smaller_than_it_is(tmp_path: Path) -> None:
    size = _cut_size(tmp_path, (800, 600), pdfium.PdfMatrix(200, 0, 0, 150, 100, 300))
    assert _near(size, (800, 600)), size


def test_a_raster_turned_by_its_matrix_is_measured_by_the_wrong_side(tmp_path: Path) -> None:
    size = _cut_size(tmp_path, (800, 600), pdfium.PdfMatrix(0, 200, -150, 0, 300, 300))
    assert _near(size, (600, 800)), size


def test_a_raster_in_a_form_is_measured_without_the_scale_of_the_form(tmp_path: Path) -> None:
    size = _cut_size(tmp_path, (800, 600), pdfium.PdfMatrix(2, 0, 0, 2, 100, 300),
                     form=pdfium.PdfMatrix(100, 0, 0, 75, 0, 0))
    assert _near(size, (800, 600)), size


def test_a_huge_raster_is_cut_past_the_pixels_a_model_is_sent(tmp_path: Path) -> None:
    width, height = _cut_size(tmp_path, (3000, 2250), pdfium.PdfMatrix(200, 0, 0, 150, 100, 300))
    assert 3_600_000 < width * height <= 3_686_400, (width, height)


def test_a_raster_that_cannot_be_measured_leaves_the_others_unmeasured(tmp_path: Path) -> None:
    from PIL import Image

    from letapis_extract.readers.pdf import _cut_box

    document = pdfium.PdfDocument(text_page_pdf(LONG))
    real = document[0]
    fine = _raster(document, 800, 600)
    fine.set_matrix(pdfium.PdfMatrix(200, 0, 0, 150, 100, 300))
    real.insert_obj(fine)
    real.gen_content()

    class Broken:
        container = None

        def get_bounds(self):
            return (100, 300, 300, 450)

        def get_matrix(self):
            raise pdfium.PdfiumError("Failed to get matrix of pageobject.")

    class Page:
        def __getattr__(self, name):
            return getattr(real, name)

        def get_objects(self, **kwargs):
            yield Broken()
            yield from real.get_objects(**kwargs)

    size = Image.open(io.BytesIO(_cut_box(Page(), (100, 300, 300, 450), 1).png)).size
    assert _near(size, (800, 600)), size
