"""Macro-enabled workbook (.xlsm): read like .xlsx, macros stay out of the output.

The fixture is a genuine macro book — macroEnabled workbook content type plus a
vbaProject part (build_xlsm_fixture.py builds it) — because a renamed .xlsx is
not evidence: the point of the reader is the format, not the extension label.
The macro part is a structurally valid empty OLE container: the boundary is
«macros are not executed and not read», so its bytes must never reach the output.
"""

from __future__ import annotations

import base64
import zipfile
from pathlib import Path

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.registry import build_routing, discover_manifests, resolve_reader

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
XLSM = FIXTURES / "macro_book.xlsm"
SHEET_NAME = "MacroSheet"
COMMENT_TEXT = "The macro book probe comment"
COMMENT_AUTHOR = "Fixture Reviewer"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def test_routing_covers_xlsm() -> None:
    routing = build_routing(discover_manifests())
    assert resolve_reader(routing, ".xlsm"), (
        f"no reader declares .xlsm, so the file is refused at the door: {sorted(routing)}"
    )


def test_office_reader_declares_xlsm() -> None:
    from letapis_extract.readers.docling_office import manifest

    assert ".xlsm" in manifest().extensions, (
        "the office reader does not declare .xlsm: macro books are refused"
    )


def test_xlsm_reads_sheet_and_comment(tmp_path: Path) -> None:
    from letapis_extract.readers.docling_office import DoclingOfficeReader

    assert XLSM.is_file(), "the fixture of a macro book is missing"
    result = DoclingOfficeReader(max_file_bytes=10_000_000).read(XLSM, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real .xlsm: {getattr(result, 'code', result)}"
    )
    assert SHEET_NAME in result.markdown, "the sheet name never reached the output"
    assert COMMENT_TEXT in result.markdown, "the comment never reached the output"
    assert COMMENT_AUTHOR in result.markdown, "the comment lost its author"


def test_xlsm_macro_part_stays_out_of_the_output(tmp_path: Path) -> None:
    """Macros are not executed and not read: the vbaProject part must not appear
    in the output — not as text, not as base64, not in a figure."""
    from letapis_extract.readers.docling_office import DoclingOfficeReader

    with zipfile.ZipFile(XLSM) as archive:
        macro = archive.read("xl/vbaProject.bin")
    assert macro[:8] == OLE_MAGIC, "the fixture's macro part is not an OLE container"

    result = DoclingOfficeReader(max_file_bytes=10_000_000).read(XLSM, tmp_path / "work")
    assert isinstance(result, ResultFolder)
    markdown = result.markdown
    assert "vbaProject" not in markdown, "the macro part is named in the output"
    assert base64.b64encode(macro).decode()[:64] not in markdown, (
        "the macro part left the output as base64"
    )
    for figure in result.figures:
        assert OLE_MAGIC not in figure.png, "the macro container left as a figure"


def test_corrupt_xlsm_is_refused(tmp_path: Path) -> None:
    from letapis_extract.readers.docling_office import DoclingOfficeReader

    bad = tmp_path / "bad.xlsm"
    bad.write_bytes(b"this is not a spreadsheet")
    result = DoclingOfficeReader(max_file_bytes=10_000_000).read(bad, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"