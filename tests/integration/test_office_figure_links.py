"""index.md of a Word or Excel file links each picture at its place."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("docling")


def _picture(tmp_path: Path, color: str) -> str:
    from PIL import Image

    path = tmp_path / f"{color}.png"
    Image.new("RGB", (200, 80), color).save(path)
    return str(path)


def _word(tmp_path: Path) -> Path:
    from docx import Document

    document = Document()
    document.add_paragraph("Before")
    document.add_picture(_picture(tmp_path, "red"))
    document.add_paragraph("Between")
    document.add_picture(_picture(tmp_path, "blue"))
    document.save(tmp_path / "a.docx")
    return tmp_path / "a.docx"


def _excel(tmp_path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image

    book = Workbook()
    book.active["A1"] = "cell"
    book.active.add_image(Image(_picture(tmp_path, "red")), "C3")
    book.save(tmp_path / "a.xlsx")
    return tmp_path / "a.xlsx"


@pytest.mark.parametrize(
    ("make", "links"),
    [(_word, "Before\n\n![Image](fig_1.png)\n\nBetween\n\n![Image](fig_2.png)"),
     (_excel, "![Image](fig_1.png)")],
)
def test_the_place_of_a_picture_carries_no_link(tmp_path: Path, make, links: str) -> None:
    from letapis_extract.readers.docling_office import build_reader

    result = build_reader(max_file_bytes=10_000_000).read(make(tmp_path), tmp_path)
    assert links in result.markdown
    assert len(result.figures) == links.count("fig_")
