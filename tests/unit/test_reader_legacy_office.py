"""Old Excel and Word reader: the formats themselves, not somebody's archive.

Fixtures are synthetic and built once with the real writers — xlwt for BIFF8,
textutil for the Word binary — because the point of the reader is the old format,
and a copied real-world file brings its owner's documents into the corpus.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.registry import build_routing, discover_manifests, resolve_reader

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
XLS = FIXTURES / "legacy.xls"
DOC = FIXTURES / "legacy.doc"
IMAGE_DOC = FIXTURES / "image_only.doc"


def write_stub(tmp_path: Path, name: str, body: str,
               shebang: str = "#!/bin/sh") -> str:
    """A stand-in converter: the reader runs a program, and a program is an input.

    The shebang is a parameter because the two stubs need different things: the
    slow one must name its own pid before the reader kills it, which a shell does
    at once, while the talkative one must not fork — a stub that leaves a child
    behind outlives the read.
    """
    script = tmp_path / name
    script.write_text(f"{shebang}\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def peak_rss() -> int:
    """Peak RSS of this process in bytes: macOS counts bytes, Linux kilobytes."""
    import resource
    import sys

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def test_routing_covers_xls() -> None:
    routing = build_routing(discover_manifests())
    assert resolve_reader(routing, ".xls"), (
        f"no reader declares .xls, so the file is refused at the door: {sorted(routing)}"
    )


def test_routing_covers_doc() -> None:
    routing = build_routing(discover_manifests())
    assert resolve_reader(routing, ".doc"), (
        f"no reader declares .doc, so the file is refused at the door: {sorted(routing)}"
    )


def test_reader_declares_only_the_old_formats() -> None:
    from letapis_extract.readers.legacy_office import manifest, manifest_doc

    assert manifest().extensions + manifest_doc().extensions == [".xls", ".doc"], (
        "the reader claims formats beyond the old ones — new formats would "
        "bypass Docling"
    )


def test_xls_reads_cells_into_markdown(tmp_path: Path) -> None:
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(XLS, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real .xls: {getattr(result, 'code', result)}"
    )
    assert "Показатель" in result.markdown, "cell values never reached the output"
    assert "Čēģu" in result.markdown, (
        "the Latvian diacritics are gone: the output is read in the wrong encoding"
    )


def test_xls_date_cell_is_a_date_not_a_serial(tmp_path: Path) -> None:
    """A date column must be searchable as a date, not as the number 45429."""
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(XLS, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real .xls: {getattr(result, 'code', result)}"
    )
    assert "45429" not in result.markdown, "the date left the grid as a serial number"
    assert "2024-05-17" in result.markdown, "the date did not come through datemode"
    assert "2019-11-03" in result.markdown, "the second date did not come through either"


def test_xls_boolean_cell_says_true(tmp_path: Path) -> None:
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(XLS, tmp_path / "work")
    assert isinstance(result, ResultFolder)
    assert "True" in result.markdown, "a boolean cell left as 1"


def test_doc_reads_paragraphs_into_markdown(tmp_path: Path) -> None:
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(DOC, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real .doc: {getattr(result, 'code', result)}"
    )
    assert "Позиций 7" in result.markdown, "the paragraphs never reached the output"
    assert "arhīva" in result.markdown, "the diacritics in the paragraphs are gone"


def test_doc_without_converter_is_refused(tmp_path: Path) -> None:
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    # A platform without a converter is an input, not a tampered environment: the
    # reader picks the converter by platform, and «no converter» it has to name
    # instead of staying silent.
    result = LegacyOfficeReader(
        max_file_bytes=10_000_000, platform_name="win32"
    ).read(DOC, tmp_path / "work")
    assert isinstance(result, Refusal), (
        "without a converter the reader must refuse, not return an empty output"
    )
    assert result.code == "needs_runtime_unavailable"
    assert result.message, "a refusal without a reason: what is missing is not said"


@pytest.mark.parametrize(("platform", "looked_for"), [("win32", "win32"), ("linux", "antiword")])
def test_a_machine_without_a_converter_learns_of_it_file_by_file(platform: str, looked_for: str) -> None:
    from letapis_extract.readers.legacy_office import need_converter

    with pytest.raises(RuntimeError, match=looked_for):
        need_converter(platform, path="")


def test_doc_without_text_is_refused(tmp_path: Path) -> None:
    """A document made only of pictures: an empty index.md would be indexed and
    search would silently never find such a file."""
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    assert IMAGE_DOC.is_file(), "the fixture of a picture-only document is missing"
    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(IMAGE_DOC, tmp_path / "work")
    assert isinstance(result, Refusal), (
        f"the reader returned an output for a document with no text: "
        f"{getattr(result, 'code', result)}"
    )
    assert result.code == "no_text"
    assert result.message, "the refusal has to say what is wrong with the file"


def test_converter_timeout_is_not_a_corrupt_file(tmp_path: Path) -> None:
    """The file is not broken, it did not get in time — the two are different answers."""
    import subprocess

    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    # Never ends and starts nothing, so it is found by its own path however far it got.
    slow = write_stub(tmp_path, "slow_converter", "while :; do :; done")
    result = LegacyOfficeReader(
        max_file_bytes=10_000_000, converter=slow, converter_timeout_s=0.2
    ).read(DOC, tmp_path / "work")
    assert isinstance(result, Refusal), (
        "a converter that did not answer must be refused, not returned as text"
    )
    assert result.code == "converter_timeout", (
        f"a timeout was reported as {result.code!r}: the file is not corrupt"
    )
    assert "within 0.2 s" in result.message, "the refusal has to say how long it waited"

    # Nothing of the stub is left running: the reader kills the process it started.
    running = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True, check=True)
    assert slow not in running.stdout


def test_a_new_workbook_under_the_old_name_is_called_corrupt(tmp_path: Path) -> None:
    from openpyxl import Workbook

    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    book = Workbook()
    book.active.append(["Vendor", "Price"])
    path = tmp_path / "suppliers.xls"
    book.save(path)
    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(path, tmp_path / "work")
    assert not isinstance(result, Refusal), result
    assert "Vendor" in result.markdown


def test_a_new_document_under_the_old_name_is_called_corrupt(tmp_path: Path) -> None:
    from docx import Document

    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    document = Document()
    document.add_paragraph("a letter of today")
    path = tmp_path / "letter.doc"
    document.save(path)
    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(path, tmp_path / "work")
    assert not isinstance(result, Refusal), result
    assert "a letter of today" in result.markdown


def test_converter_output_over_the_limit_is_refused(tmp_path: Path) -> None:
    """The output is not bounded by the input, and the worker must not swallow it:
    a .doc of repeated content comes back as hundreds of megabytes."""
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    chatty = write_stub(
        tmp_path, "chatty_converter", "import sys\nsys.stdout.write('x' * 50_000_000)\n",
        shebang="#!/usr/bin/env python3",
    )
    before = peak_rss()
    result = LegacyOfficeReader(
        max_file_bytes=10_000_000, converter=chatty, max_output_bytes=1024
    ).read(DOC, tmp_path / "work")
    growth = peak_rss() - before
    assert isinstance(result, Refusal), (
        "an unbounded output must be refused, not handed to the worker"
    )
    assert result.code == "too_big"
    assert "1024" in result.message, "the refusal has to say the limit it hit"
    assert growth < 4 * 1024 * 1024, (
        f"the worker swallowed {growth} bytes of output before the limit stopped it"
    )


def test_corrupt_xls_is_refused(tmp_path: Path) -> None:
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    bad = tmp_path / "bad.xls"
    bad.write_bytes(b"this is not a spreadsheet")
    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(bad, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"


def test_corrupt_doc_is_refused(tmp_path: Path) -> None:
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    bad = tmp_path / "bad.doc"
    bad.write_bytes(b"this is not a document")
    result = LegacyOfficeReader(max_file_bytes=10_000_000).read(bad, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"


def test_field_code_cut_keeps_caption_words() -> None:
    """The converter dumps field instructions verbatim: the code is
    index junk, while the caption words around it are content."""
    from letapis_extract.readers.legacy_office import _strip_field_codes

    cleaned = _strip_field_codes(
        "Figure  SEQ Figure \\* ARABIC 1: This is a cute duckling"
    )
    assert "SEQ" not in cleaned, "the field instruction left in the output as text"
    assert "ARABIC" not in cleaned, "the field switch left in the output"
    assert "This is a cute duckling" in cleaned, (
        "cutting the code took the caption with it"
    )
    assert "1:" in cleaned, "the computed number beside the code was cut too"


def test_page_instruction_cut_leaves_other_lines_whole() -> None:
    from letapis_extract.readers.legacy_office import _strip_field_codes

    cleaned = _strip_field_codes("Title\n PAGE   \\* MERGEFORMAT 2\nBody paragraph\n")
    assert "MERGEFORMAT" not in cleaned, "the page field instruction left in the output"
    assert "PAGE" not in cleaned, "the page field keyword left in the output"
    assert "Title" in cleaned and "Body paragraph" in cleaned, (
        "cleaning touched lines that carry no field code"
    )


def test_plain_text_is_returned_unchanged() -> None:
    """The negative side: words that look like fields are prose, and prose is kept."""
    from letapis_extract.readers.legacy_office import _strip_field_codes

    plain = (
        "Summer activities\n"
        "See page 12 for details\n"
        "The whole set applies; a \\* bold\\* mark stays put\n"
    )
    assert _strip_field_codes(plain) == plain, "ordinary prose was changed by the cleaning"
    assert _strip_field_codes("") == "", "empty input must survive the cleaning"


def test_doc_read_cuts_field_codes_from_converter_output(tmp_path: Path) -> None:
    """Through the reader itself: what the converter prints with field
    codes arrives cleaned, and prose arrives word for word."""
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    converter = write_stub(
        tmp_path, "fields_converter",
        'print("Heading")\n'
        'print(r"Figure  SEQ Figure \\* ARABIC 1: a duckling")\n'
        'print("Regular paragraph")\n',
        shebang="#!/usr/bin/env python3",
    )
    result = LegacyOfficeReader(
        max_file_bytes=10_000_000, converter=converter
    ).read(DOC, tmp_path / "work")
    assert isinstance(result, ResultFolder), (
        f"the reader refused a real .doc: {getattr(result, 'code', result)}"
    )
    assert "SEQ" not in result.markdown, "the field instruction reached the index"
    assert "ARABIC" not in result.markdown, "the field switch reached the index"
    assert "a duckling" in result.markdown, "cleaning ate the caption words"
    assert "Heading" in result.markdown and "Regular paragraph" in result.markdown, (
        "prose around the field code was lost"
    )


def test_doc_of_only_field_codes_is_refused(tmp_path: Path) -> None:
    """After the cleaning nothing is left to index — an empty output must be a
    refusal with a reason, the same as a picture-only document."""
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    converter = write_stub(
        tmp_path, "only_fields_converter",
        'print(r" PAGE \\* MERGEFORMAT ")\n',
        shebang="#!/usr/bin/env python3",
    )
    result = LegacyOfficeReader(
        max_file_bytes=10_000_000, converter=converter
    ).read(DOC, tmp_path / "work")
    assert isinstance(result, Refusal), (
        f"a document without text after the cleaning must be refused: "
        f"{getattr(result, 'code', result)}"
    )
    assert result.code == "no_text"

@pytest.mark.parametrize("prose", [
    "Please SET the table and arrange chairs \\* BOLD before dinner.",
    "IF the bus is late, PRINT the notice and mark it \\* MERGEFORMAT.",
    "The NEXT chapter asks you to REF the report \\* CHARFORMAT for style.",
])
def test_prose_that_looks_like_a_field_is_left_alone(prose: str) -> None:
    """Capitalised verbs near a stray backslash-star are prose.
    Cutting them loses index text."""
    from letapis_extract.readers.legacy_office import _strip_field_codes

    assert _strip_field_codes(prose) == prose, "ordinary prose was cut as a field"


def test_long_line_without_switches_is_cut_in_linear_time() -> None:
    """The cut runs in linear time: re-scanning the rest of the line from every
    keyword is quadratic (~2.6 s at this size), and the bound is generous over
    linear scanning and far under that."""
    import time

    from letapis_extract.readers.legacy_office import _strip_field_codes

    for chunk in ("SET value ", "PAGE value "):
        line = chunk * 5000
        start = time.monotonic()
        _strip_field_codes(line)
        elapsed = time.monotonic() - start
        assert elapsed < 1.0, (
            f"a {len(line)}-char line without switches took {elapsed:.2f} s: "
            "the scan grows superlinearly"
        )


def test_one_date_out_of_the_calendar_costs_the_book_its_text() -> None:
    import xlrd

    from letapis_extract.readers.legacy_office import _cell

    assert _cell(3_000_000.0, xlrd.XL_CELL_DATE, 0) == "3000000"
    assert _cell(45123456.75, xlrd.XL_CELL_DATE, 0) == "45123456.75"


def test_a_zip_with_a_broken_name_is_sent_again_and_again(tmp_path) -> None:
    import io
    import zipfile

    from letapis_extract.readers.legacy_office import build_reader

    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as package:
        package.writestr("\u00e9\u00e9.xml", b"x")  # stored with the mark of a UTF-8 name
    path = tmp_path / "a.xls"
    path.write_bytes(packed.getvalue().replace("\u00e9\u00e9".encode(), b"\xff\xfe\xff\xfe"))
    assert build_reader(max_file_bytes=10_000).read(path, tmp_path / "work").code == "corrupt_input"
