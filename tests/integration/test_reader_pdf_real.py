"""The real standard pipeline reads a text-layer page of a mixed PDF.

Needs the weights of the standard Docling pipeline in the HF cache (pulled on first
use) — an integration probe, outside the default set. The scan page goes to a stub
here: the model path is measured by the benchmark, not by a probe.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from letapis_extract.readers.base import ResultFolder
from tests.pdf_make import build_pdf, drawn_page_pdf

pytestmark = pytest.mark.model


class BlankScan:
    def read(self, path, workdir):
        return ResultFolder(markdown="SCANNED PAGE TEXT")


def test_text_page_is_read_by_the_real_pipeline_and_order_is_kept(tmp_path: Path) -> None:
    from letapis_extract.readers.pdf import build_reader

    pdf = build_pdf(tmp_path / "mixed.pdf", "TST", tmp_path)
    reader = build_reader(max_file_bytes=10_000_000, scan_reader=BlankScan())
    result = reader.read(pdf, tmp_path)
    assert isinstance(result, ResultFolder), result
    text = result.markdown
    assert "Text layer page number 1" in text
    assert "SCANNED PAGE TEXT" in text
    assert "Text layer page number 3" in text
    assert text.index("number 1") < text.index("SCANNED PAGE TEXT") < text.index("number 3")


def _chart_page() -> str:
    """A landscape page as it is seen, 792 by 612: prose, and a bar chart under it."""
    say = lambda x, y, size, words: f"BT /F1 {size} Tf {x} {y} Td ({words}) Tj ET"  # noqa: E731
    prose = [say(90, 540 - 16 * n, 11, "The pump keeps the pressure steady while the load on the line changes.")
             for n in range(6)]
    bars = [f"{color} rg {250 + 80 * n} 150 50 {height} re f"
            for n, (color, height) in enumerate([("1 0 0", 60), ("0 0.5 0", 120), ("1 0 0", 180), ("0 0 1", 230)])]
    names = [say(255 + 80 * n, 134, 11, name) for n, name in enumerate(["North", "South", "West", "East"])]
    ticks = [f"0 G 225 {150 + 50 * n} m 230 {150 + 50 * n} l S " + say(200, 146 + 50 * n, 11, str(10 * n))
             for n in range(5)]
    return "\n".join([*prose, "0 G 1 w 230 150 m 230 400 l S 230 150 m 580 150 l S", *bars, "0 g", *names, *ticks])


@pytest.mark.parametrize(
    ("page_keys", "onto_the_sheet"),
    [("/Rotate 90", "0 1 -1 0 612 0 cm"), ("/Rotate 270 /CropBox [20 30 600 780]", "0 -1 1 0 0 792 cm")],
    ids=["turned", "turned-and-cropped"],
)
def test_a_picture_is_cut_from_another_place_of_a_turned_page(
    tmp_path: Path, page_keys: str, onto_the_sheet: str
) -> None:
    from letapis_extract.readers.pdf import build_reader

    path = tmp_path / "landscape.pdf"
    path.write_bytes(drawn_page_pdf(f"q {onto_the_sheet}\n{_chart_page()}\nQ", page_keys))
    result = build_reader(max_file_bytes=10_000_000, scan_reader=BlankScan()).read(path, tmp_path)

    assert isinstance(result, ResultFolder), result
    assert len(result.figures) == 1, "the layout saw no chart: the page says nothing about places"
    figure = result.figures[0]
    assert set(figure.labels.split()) >= {"North", "South", "West", "East"}
    assert "pump" not in figure.labels
    cut = Image.open(io.BytesIO(figure.png)).convert("RGB")
    assert cut.width > cut.height, "the chart lies on its side"
    colors = {cut.getpixel((x, y)) for x in range(0, cut.width, 4) for y in range(0, cut.height, 4)}
    assert {(255, 0, 0), (0, 0, 255)} <= colors, "the bars are outside the cut"
