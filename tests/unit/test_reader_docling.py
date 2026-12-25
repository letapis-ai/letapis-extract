"""Office reader on real Docling: the contract probes.

Contract tests live in tests/unit/: corrupt fixture → corrupt_input,
determinism (same input → equal folders), refusal by code.
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.docling_office import DoclingOfficeReader, manifest
from letapis_extract.readers.registry import build_routing, discover_manifests, resolve_reader


def make_xlsx(path: Path, rows: list[list[str]]) -> Path:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


def make_pptx(path: Path, title: str, body: list[str]) -> Path:
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])  # Title only
    slide.shapes.title.text = title
    box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(8), Inches(4))
    frame = box.text_frame
    for index, line in enumerate(body):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = line
    prs.save(path)
    return path


def make_docx(path: Path, title: str, body: list[str]) -> Path:
    from docx import Document

    doc = Document()
    doc.add_heading(title, level=0)
    for line in body:
        doc.add_paragraph(line)
    doc.save(path)
    return path


def test_manifest_declares_xlsx() -> None:
    declared = manifest()
    assert declared.name == "docling_office"
    assert ".xlsx" in declared.extensions
    assert declared.resource_class == "light"
    assert declared.content_rule == "any"


def test_reads_xlsx_into_markdown(tmp_path: Path) -> None:
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["Отчёт", "Число"], ["строка", "42"]])
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(xlsx, tmp_path / "work")
    assert isinstance(result, ResultFolder)
    assert "42" in result.markdown
    assert "строка" in result.markdown


def test_manifest_declares_pptx() -> None:
    declared = manifest()
    assert ".pptx" in declared.extensions, (
        f"the reader does not cover .pptx: it declares {declared.extensions}"
    )


def test_manifest_declares_docx() -> None:
    declared = manifest()
    assert ".docx" in declared.extensions, (
        f"the reader does not cover .docx: it declares {declared.extensions}"
    )


def test_routing_maps_pptx_to_this_reader() -> None:
    # The executor picks a reader by this map, so an undeclared extension
    # never reaches the reader at all — the task is refused at the door.
    routing = build_routing(discover_manifests())
    assert resolve_reader(routing, ".pptx") == [
        {"reader": "docling_office", "when": "any"}
    ], f"routing has no reader for .pptx: {routing}"


def test_routing_maps_docx_to_this_reader() -> None:
    routing = build_routing(discover_manifests())
    assert resolve_reader(routing, ".docx") == [
        {"reader": "docling_office", "when": "any"}
    ], f"routing has no reader for .docx: {routing}"


def test_reads_pptx_into_markdown(tmp_path: Path) -> None:
    deck = make_pptx(
        tmp_path / "t.pptx",
        "Extractor Backends",
        ["Docling — current baseline", "MarkItDown — everything else"],
    )
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(deck, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real pptx: {getattr(result, 'code', result)}"
    )
    assert "Extractor Backends" in result.markdown
    assert "MarkItDown — everything else" in result.markdown


def test_reads_docx_into_markdown(tmp_path: Path) -> None:
    doc = make_docx(
        tmp_path / "t.docx",
        "Budget forecast",
        ["Revenue grows by twelve percent", "Appendix lists the regions"],
    )
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(doc, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real docx: {getattr(result, 'code', result)}"
    )
    assert "Budget forecast" in result.markdown
    assert "Revenue grows by twelve percent" in result.markdown


def test_corrupt_pptx_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pptx"
    bad.write_bytes(b"this is not a presentation")
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(bad, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"


def test_corrupt_docx_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"this is not a document")
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(bad, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"


def test_corrupt_input_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"this is not a spreadsheet")
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(bad, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"


def test_unsupported_extension_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "t.pdf"
    other.write_bytes(b"%PDF-1.4")
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    result = reader.read(other, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "unsupported_ext"


def test_too_big_is_refused(tmp_path: Path) -> None:
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a"]])
    reader = DoclingOfficeReader(max_file_bytes=1)
    result = reader.read(xlsx, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "too_big"


def test_determinism_same_input_same_folder(tmp_path: Path) -> None:
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["grid", "row"], ["a", "1"]])
    reader = DoclingOfficeReader(max_file_bytes=10_000_000)
    first = reader.read(xlsx, tmp_path / "w1")
    second = reader.read(xlsx, tmp_path / "w2")
    assert isinstance(first, ResultFolder)
    assert isinstance(second, ResultFolder)
    assert first.markdown == second.markdown


def test_a_failing_converter_factory_is_never_blamed_on_the_file(tmp_path: Path) -> None:
    # The import race raises KeyError while the runtime loads, and an
    # environment failure must never become a verdict on the file.
    def broken_factory():
        raise KeyError("docling_core.types.doc")

    doc = make_docx(tmp_path / "t.docx", "Budget forecast", ["Revenue grows"])
    reader = DoclingOfficeReader(
        max_file_bytes=10_000_000, converter_factory=broken_factory
    )
    result = reader.read(doc, tmp_path / "work")
    assert isinstance(result, Refusal), (
        f"an exception from the converter factory was not a refusal: {result!r}"
    )
    assert result.code == "needs_runtime_unavailable", (
        f"the environment failure was blamed on the file: {result.code!r}: "
        f"{result.message!r}"
    )


def test_an_import_error_inside_conversion_is_never_blamed_on_the_file(tmp_path: Path) -> None:
    # Docling lazy-imports deep inside convert(); a missing module there is the
    # environment, and the sibling readers already map it that way (pdf.py
    # _read_layer, pictures.py read: except (ImportError, OSError)). The seam
    # replaces the whole environment phase, so the injection is a pair: a stub
    # namespace standing in for the imports, and the converter that fails.
    from types import SimpleNamespace

    class BrokenConverter:
        def convert(self, path):
            raise ModuleNotFoundError("No module named 'docling.backend.xyz'")

    doc = make_docx(tmp_path / "t.docx", "Budget forecast", ["Revenue grows"])
    reader = DoclingOfficeReader(
        max_file_bytes=10_000_000,
        converter_factory=lambda: (SimpleNamespace(), BrokenConverter()),
    )
    result = reader.read(doc, tmp_path / "work")
    assert isinstance(result, Refusal), (
        f"an ImportError inside conversion was not a refusal: {result!r}"
    )
    assert result.code == "needs_runtime_unavailable", (
        f"the environment failure was blamed on the file: {result.code!r}: "
        f"{result.message!r}"
    )
