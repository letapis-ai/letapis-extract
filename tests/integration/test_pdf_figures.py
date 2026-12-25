"""Pictures on the text-layer pages of a PDF are laid out beside the document.

The PDFs are drawn by the probe; the layout model's answer — where the pictures
are — is the input, given as a real DoclingDocument. No weights are loaded.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from letapis_extract.readers.base import ResultFolder
from tests.pdf_make import drawn_page_pdf

pytest.importorskip("pypdfium2")
pytest.importorskip("docling_core")

BODY = "BT /F1 12 Tf 40 740 Td (Body text of the page, outside of any picture) Tj ET "
# A black square with a label under it; the picture's frame below covers both.
DIAGRAM = "0 0 0 rg 100 500 100 100 re f BT /F1 14 Tf 100 480 Td (Scheduler) Tj ET "
FRAME = (90, 470, 210, 610)  # left, bottom, right, top
SQUARE_SHARE = 100 * 100 / (120 * 140)


class LayoutStub:
    """The converter: `Before N`, the given pictures and `After N` for every page."""

    def __init__(self, frames: dict[int, list[tuple]], size: tuple) -> None:
        self.frames, self.size = frames, size

    def convert(self, path, page_range):
        from docling_core.types.doc import (
            BoundingBox,
            CoordOrigin,
            DocItemLabel,
            DoclingDocument,
            ProvenanceItem,
            Size,
        )

        document = DoclingDocument(name="probe")
        for page in range(page_range[0], page_range[1] + 1):
            document.add_page(page_no=page, size=Size(width=self.size[0], height=self.size[1]))
            document.add_text(label=DocItemLabel.TEXT, text=f"Before {page}")
            for left, bottom, right, top in self.frames.get(page, []):
                box = BoundingBox(
                    l=left, b=bottom, r=right, t=top, coord_origin=CoordOrigin.BOTTOMLEFT
                )
                document.add_picture(
                    prov=ProvenanceItem(page_no=page, bbox=box, charspan=(0, 0))
                )
            document.add_text(label=DocItemLabel.TEXT, text=f"After {page}")
        return SimpleNamespace(document=document)


class ScanStub:
    def read(self, path, workdir):
        return ResultFolder(markdown="SCAN")


def _read(tmp_path: Path, pages: list, frames: dict, size=(612, 792)) -> ResultFolder:
    """Read a file of these pages; None stands for a page without a text layer."""
    import pypdfium2 as pdfium

    from letapis_extract.readers.pdf import build_reader

    document = pdfium.PdfDocument.new()
    for page in pages:
        document.import_pages(pdfium.PdfDocument(page or drawn_page_pdf("0 0 9 9 re f")))
    path = tmp_path / "doc.pdf"
    document.save(str(path))
    reader = build_reader(
        max_file_bytes=10_000_000,
        scan_reader=ScanStub(),
        std_converter_factory=lambda: LayoutStub(frames, size),
    )
    result = reader.read(path, tmp_path)
    assert isinstance(result, ResultFolder), result
    return result


def _dark_share(png: bytes) -> float:
    from PIL import Image

    pixels = Image.open(io.BytesIO(png)).convert("L").histogram()
    return sum(pixels[:100]) / sum(pixels)


def test_a_picture_on_a_text_page_is_lost(tmp_path: Path) -> None:
    result = _read(tmp_path, [drawn_page_pdf(BODY + DIAGRAM)], {1: [FRAME]})
    assert result.markdown == "Before 1\n\n![Image](fig_1.png)\n\nAfter 1"
    assert [figure.index for figure in result.figures] == [1]
    assert _dark_share(result.figures[0].png) == pytest.approx(SQUARE_SHARE, abs=0.05)
    assert result.figures[0].labels == "Scheduler"


def test_picture_numbers_start_over_after_a_scanned_page(tmp_path: Path) -> None:
    page = drawn_page_pdf(BODY + DIAGRAM)
    result = _read(tmp_path, [page, None, page], {1: [FRAME], 3: [FRAME]})
    assert result.markdown.split("\n\n") == [
        "Before 1", "![Image](fig_1.png)", "After 1", "SCAN",
        "Before 3", "![Image](fig_2.png)", "After 3",
    ]
    assert [figure.index for figure in result.figures] == [1, 2]


def test_an_icon_is_laid_out_as_a_picture(tmp_path: Path) -> None:
    # 60x60 pt: 120 pixels a side when drawn, yet 0.7 % of the page.
    icon = (20, 20, 80, 80)
    result = _read(tmp_path, [drawn_page_pdf(BODY + DIAGRAM)], {1: [icon, FRAME]})
    assert [figure.labels for figure in result.figures] == ["Scheduler"]


def test_letters_of_a_font_without_a_character_table_reach_the_labels(tmp_path: Path) -> None:
    # PDFium answers plain letters for such codes: 0036 0026 0027 come out as 6&'.
    broken = "BT /F2 14 Tf 100 490 Td <003600260027> Tj ET "
    label = "BT /F1 14 Tf 100 474 Td (Worker) Tj ET "
    result = _read(tmp_path, [drawn_page_pdf(BODY + broken + label)], {1: [FRAME]})
    assert [figure.labels for figure in result.figures] == ["Worker"]


@pytest.mark.parametrize(
    ("keys", "size", "frame"),
    [
        ("/Rotate 90", (792, 612), (470, 402, 610, 522)),
        ("/Rotate 180", (612, 792), (402, 182, 522, 322)),
        ("/Rotate 270", (792, 612), (182, 90, 322, 210)),
        ("/CropBox [50 60 600 780]", (550, 720), (40, 410, 160, 550)),
    ],
)
def test_a_turned_or_cropped_page_gives_labels_from_another_place(
    tmp_path: Path, keys: str, size: tuple, frame: tuple
) -> None:
    result = _read(tmp_path, [drawn_page_pdf(BODY + DIAGRAM, keys)], {1: [frame]}, size)
    assert [figure.labels for figure in result.figures] == ["Scheduler"]
    assert _dark_share(result.figures[0].png) == pytest.approx(SQUARE_SHARE, abs=0.05)
