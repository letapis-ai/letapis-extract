"""The PDF reader splits a file page by page — text layer to the standard
pipeline, a page without one to the model of the pictures reader.

No model and no weights: the standard converter and the scan reader are seams
(stubs that record what they were given). The PDFs are small real files built in
tmp_path, so the page probe runs on genuine text and image-only pages.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from tests.pdf_make import build_pdf

pytest.importorskip("pypdfium2")


class StdStub:
    """Standard converter: records the page ranges, answers `LAYER a-b`."""

    def __init__(self) -> None:
        self.ranges: list[tuple[int, int]] = []

    def convert(self, path, page_range):
        self.ranges.append(tuple(page_range))
        text = f"LAYER {page_range[0]}-{page_range[1]}"

        class Doc:
            pictures: list = []

            def export_to_markdown(self_inner, **_) -> str:
                return text

        class Result:
            document = Doc()

        return Result()


class ScanStub:
    """Scan reader: records the PNG it got, answers `SCAN <n>` in call order."""

    def __init__(self, refuse: dict[int, Refusal] | None = None) -> None:
        self.calls: list[Path] = []
        self.refuse = refuse or {}
        self.sizes: list[int] = []

    def read(self, path: Path, workdir: Path):
        self.calls.append(Path(path))
        self.sizes.append(Path(path).stat().st_size)
        index = len(self.calls)
        if index in self.refuse:
            return self.refuse[index]
        return ResultFolder(markdown=f"SCAN {index}")


def _reader(std=None, scan=None, limit: int = 10_000_000):
    from letapis_extract.readers.pdf import build_reader

    std = std or StdStub()
    scan = scan or ScanStub()
    reader = build_reader(
        max_file_bytes=limit, std_converter_factory=lambda: std, scan_reader=scan
    )
    return reader, std, scan


def _pdf(tmp_path: Path, pages: str) -> Path:
    return build_pdf(tmp_path / "doc.pdf", pages, tmp_path)


def test_text_layer_file_goes_to_the_standard_pipeline_only(tmp_path: Path) -> None:
    reader, std, scan = _reader()
    result = reader.read(_pdf(tmp_path, "TTT"), tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.markdown.strip() == "LAYER 1-3"
    assert std.ranges == [(1, 3)]
    assert scan.calls == []


def test_scanned_file_goes_page_by_page_to_the_model_only(tmp_path: Path) -> None:
    reader, std, scan = _reader()
    result = reader.read(_pdf(tmp_path, "SS"), tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.markdown.split() == ["SCAN", "1", "SCAN", "2"]
    assert std.ranges == []
    assert len(scan.calls) == 2
    assert all(call.suffix == ".png" and size > 0 for call, size in zip(scan.calls, scan.sizes))
    assert len({call.name for call in scan.calls}) == 2


def test_mixed_file_keeps_page_order_and_splits_by_kind(tmp_path: Path) -> None:
    reader, std, scan = _reader()
    result = reader.read(_pdf(tmp_path, "TTST"), tmp_path)
    assert isinstance(result, ResultFolder), result
    parts = [part for part in result.markdown.split("\n\n") if part.strip()]
    assert parts == ["LAYER 1-2", "SCAN 1", "LAYER 4-4"]
    assert std.ranges == [(1, 2), (4, 4)]
    assert len(scan.calls) == 1


def test_a_blank_scan_page_is_skipped_not_fatal(tmp_path: Path) -> None:
    refuse = {1: Refusal(code="no_text", message="blank")}
    reader, _, _ = _reader(scan=ScanStub(refuse))
    result = reader.read(_pdf(tmp_path, "SST"), tmp_path)
    assert isinstance(result, ResultFolder), result
    parts = [part for part in result.markdown.split("\n\n") if part.strip()]
    assert parts == ["SCAN 2", "LAYER 3-3"]


def test_every_page_blank_is_no_text(tmp_path: Path) -> None:
    refuse = {1: Refusal(code="no_text", message="blank")}
    reader, _, _ = _reader(scan=ScanStub(refuse))
    result = reader.read(_pdf(tmp_path, "S"), tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "no_text"


def test_model_runtime_failure_refuses_the_whole_file(tmp_path: Path) -> None:
    refuse = {2: Refusal(code="needs_runtime_unavailable", message="no metal")}
    reader, _, _ = _reader(scan=ScanStub(refuse))
    result = reader.read(_pdf(tmp_path, "SSS"), tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "needs_runtime_unavailable"


def test_standard_pipeline_runtime_failure_is_runtime_not_corrupt(tmp_path: Path) -> None:
    from letapis_extract.readers.pdf import build_reader

    def broken():
        raise OSError("no weights")

    reader = build_reader(
        max_file_bytes=10_000_000, std_converter_factory=broken, scan_reader=ScanStub()
    )
    result = reader.read(_pdf(tmp_path, "T"), tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "needs_runtime_unavailable"


def test_a_file_that_is_not_a_pdf_is_corrupt_input(tmp_path: Path) -> None:
    reader, std, scan = _reader()
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"this is not a pdf at all")
    result = reader.read(path, tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"
    assert std.ranges == [] and scan.calls == []


def test_over_the_size_limit_and_foreign_extension_are_refused(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path, "T")
    reader, _, _ = _reader(limit=10)
    big = reader.read(pdf, tmp_path)
    assert isinstance(big, Refusal) and big.code == "too_big"
    reader, _, _ = _reader()
    other = tmp_path / "doc.txt"
    other.write_bytes(pdf.read_bytes())
    foreign = reader.read(other, tmp_path)
    assert isinstance(foreign, Refusal) and foreign.code == "unsupported_ext"


def test_the_service_routes_pdf_to_a_light_reader() -> None:
    from letapis_extract.readers.registry import acting_reader, build_routing, discover_manifests

    manifests = discover_manifests()
    name = acting_reader(build_routing(manifests), ".pdf")
    assert next(m for m in manifests if m.name == name).resource_class == "light"


# --- the read deadline the reader reports (Fork 1) ------------------------------


def test_deadline_grows_with_pages_and_a_scan_costs_more_than_a_layer_page() -> None:
    from letapis_extract.readers.pdf import pdf_deadline_s

    assert pdf_deadline_s(layer_pages=0, scan_pages=0) > 0
    assert pdf_deadline_s(layer_pages=10, scan_pages=0) > pdf_deadline_s(layer_pages=1, scan_pages=0)
    assert pdf_deadline_s(layer_pages=0, scan_pages=10) > pdf_deadline_s(layer_pages=10, scan_pages=0)


def test_deadline_covers_the_measured_honest_reading_time() -> None:
    from letapis_extract.readers.pdf import pdf_deadline_s

    # Measured timings: a scan page up to 13.0 s on the model, a layer page up
    # to 2.6 s on the standard pipeline, a cold start up to 24 s.
    assert pdf_deadline_s(layer_pages=0, scan_pages=23) >= 23 * 13.0 + 24
    assert pdf_deadline_s(layer_pages=52, scan_pages=0) >= 52 * 2.6 + 24
    # and a one-page scan is not given more than its two attempts and the start
    assert pdf_deadline_s(layer_pages=0, scan_pages=1) <= 150


def test_reader_deadline_is_computed_from_the_pages_of_the_file(tmp_path: Path) -> None:
    from letapis_extract.readers.pdf import pdf_deadline_s

    reader, _, _ = _reader()
    deadline = reader.deadline_s(_pdf(tmp_path, "TTST"))
    assert deadline == pdf_deadline_s(layer_pages=3, scan_pages=1)


def test_reader_deadline_of_an_unreadable_file_is_none(tmp_path: Path) -> None:
    reader, _, _ = _reader()
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"nope")
    assert reader.deadline_s(path) is None


def test_a_huge_page_is_drawn_within_the_pixel_cap(tmp_path: Path) -> None:
    from PIL import Image

    # 300 px at 14.4 dpi = a 1500 x 1500 pt page: at 200 dpi it would be ~4167 px a side.
    huge = tmp_path / "huge.pdf"
    Image.new("RGB", (300, 300), "white").save(huge, "PDF", resolution=14.4)

    class SizeScan(ScanStub):
        def read(self, path: Path, workdir: Path):
            with Image.open(path) as image:
                self.drawn = image.size
            return super().read(path, workdir)

    scan = SizeScan()
    reader, _, _ = _reader(scan=scan)
    result = reader.read(huge, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert max(scan.drawn) <= 3500, scan.drawn


def test_an_ordinary_page_is_drawn_at_200_dpi(tmp_path: Path) -> None:
    from PIL import Image

    # a 200 dpi scan of an A4 sheet: 1654 x 2339 px of picture = 595 x 842 pt
    a4 = tmp_path / "a4.pdf"
    Image.new("RGB", (1654, 2339), "white").save(a4, "PDF", resolution=200)

    class SizeScan(ScanStub):
        def read(self, path: Path, workdir: Path):
            with Image.open(path) as image:
                self.drawn = image.size
            return super().read(path, workdir)

    scan = SizeScan()
    reader, _, _ = _reader(scan=scan)
    assert isinstance(reader.read(a4, tmp_path), ResultFolder)
    assert abs(scan.drawn[0] - 1654) <= 2 and abs(scan.drawn[1] - 2339) <= 2, scan.drawn
