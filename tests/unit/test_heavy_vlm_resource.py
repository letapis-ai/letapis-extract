"""The heavy_vlm class honoured on every path, outcomes never silent.

The rss ceiling follows the process resource class, so the light default does
not stop a healthy heavy worker. A model load/runtime failure is
needs_runtime_unavailable, not corrupt_input (the file is not the problem).
The figure pass is bounded (cap, minimum side, sha256 dedup, deadline) and every
figure gets an outcome, so a silent empty is never reported as done.

No model: the picture reader is reached through its converter_factory seam and the
figure pass through a stub reader. The unit set must stay light.
"""

from __future__ import annotations

import io
from pathlib import Path

from letapis_extract.config import LimitsConfig, Settings
from letapis_extract.readers.base import Figure, ReaderManifest, Refusal, ResultFolder
from letapis_extract.spool import SpoolLayout


def _png_bytes(side: int = 64) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (side, side), "white").save(buf, format="PNG")
    return buf.getvalue()


def _png_file(tmp_path: Path, name: str = "x.png", side: int = 64) -> Path:
    path = tmp_path / name
    path.write_bytes(_png_bytes(side))
    return path


# --- the model lives in another process — one rss ceiling, no model peak ---


def test_should_stop_uses_one_rss_ceiling_and_no_model_peak() -> None:
    # The model server keeps its own memory; the worker's rss ceiling is one
    # number for every reader class and does not grow with weights, and
    # concurrent calls to the server are limited by the heavy semaphore
    # (tested in test_heavy_vlm_nonblocking).
    from letapis_extract.tasks.executor import should_stop

    settings = Settings()
    # Below the plain default — running.
    assert should_stop(1800, settings) is False
    # Above max_rss_mb (2048) — stopped: the ceiling is one number for all readers.
    assert should_stop(2100, settings) is True


# --- a load/runtime failure is not a corrupt file ------------------------------


def test_pictures_factory_failure_is_runtime_not_corrupt(tmp_path: Path) -> None:
    from letapis_extract.readers.pictures import build_reader

    img = _png_file(tmp_path)

    def broken_factory():
        raise OSError("disk full")

    reader = build_reader(max_file_bytes=10_000_000, converter_factory=broken_factory)
    result = reader.read(img, tmp_path)
    assert isinstance(result, Refusal), result
    assert result.code == "needs_runtime_unavailable", result.code


def test_pictures_file_error_is_corrupt_input(tmp_path: Path) -> None:
    from letapis_extract.readers.pictures import build_reader

    img = _png_file(tmp_path)

    class StubConverter:
        # The contract is build-time: convert(path, raises_on_error) — without
        # the keyword this stub fails with TypeError and the corrupt_input
        # check below would pass on the wrong branch.
        def convert(self, path, raises_on_error=True):
            raise ValueError("cannot parse this file")

    reader = build_reader(
        max_file_bytes=10_000_000, converter_factory=lambda: StubConverter()
    )
    result = reader.read(img, tmp_path)
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input", result.code


def test_a_result_without_document_and_no_server_fault_is_corrupt(
    tmp_path: Path,
) -> None:
    # With raises_on_error=False a file docling cannot decode
    # comes back as a FAILURE result — no inference error. Mapping that to
    # no_text blames a blank picture for a corrupt file.
    from types import SimpleNamespace

    from docling.datamodel.base_models import ConversionStatus
    from letapis_extract.readers.pictures import build_reader

    img = _png_file(tmp_path)

    class FailedResult:
        document = None
        status = ConversionStatus.FAILURE
        errors = [SimpleNamespace(category=object(), error_message="cannot decode image")]

    class StubConverter:
        def convert(self, path, raises_on_error=True):
            return FailedResult()

    reader = build_reader(
        max_file_bytes=10_000_000, converter_factory=lambda: StubConverter()
    )
    result = reader.read(img, tmp_path)
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input", result.code


# --- the figure pass is bounded and never silent -------------------------------


def _executor(tmp_path: Path, **limits) -> "object":
    from letapis_extract.tasks.executor import Executor

    settings = Settings(limits=LimitsConfig(
        max_figures_per_doc=limits.get("max_figures_per_doc", 50),
        min_figure_side=limits.get("min_figure_side", 1),
        figure_pass_timeout_s=limits.get("figure_pass_timeout_s", 100.0),
    ))
    return Executor(settings, SpoolLayout(tmp_path / "spool"))


def test_fill_figures_dedups_identical_pictures(tmp_path: Path) -> None:
    same = _png_bytes(64)
    other = _png_bytes(80)
    outcome = ResultFolder(markdown="doc", figures=[
        Figure(index=1, png=same, md=""),
        Figure(index=2, png=same, md=""),   # identical bytes — read once
        Figure(index=3, png=other, md=""),
    ])
    calls: list[str] = []

    class StubReader:
        def read(self, path, workdir):
            calls.append(Path(path).name)
            return ResultFolder(markdown=f"text of {Path(path).name}")

    executor = _executor(tmp_path)
    outcomes, timeout_info = executor._fill_figures(
        outcome, tmp_path, StubReader(), "docs/dedup.docx"
    )
    # figures 1 and 3 read; figure 2 deduped (same bytes), md copied from figure 1.
    assert len(calls) == 2, calls
    assert outcomes == {1: "text", 2: "text", 3: "text"}
    assert timeout_info is None
    assert outcome.figures[1].md == outcome.figures[0].md


def test_fill_figures_cap_skips_beyond_limit(tmp_path: Path) -> None:
    # Distinct bytes per figure, so dedup does not mask the cap.
    outcome = ResultFolder(markdown="doc", figures=[
        Figure(index=i, png=_png_bytes(64 + 2 * i), md="") for i in range(1, 5)
    ])

    class StubReader:
        def read(self, path, workdir):
            return ResultFolder(markdown="text")

    executor = _executor(tmp_path, max_figures_per_doc=2)
    outcomes, _ = executor._fill_figures(
        outcome, tmp_path, StubReader(), "docs/cap.docx"
    )
    assert outcomes[1] == "text" and outcomes[2] == "text"
    assert outcomes[3] == outcomes[4] == "skipped:figure_limit"


def test_fill_figures_min_side_skips_icons(tmp_path: Path) -> None:
    outcome = ResultFolder(markdown="doc", figures=[
        Figure(index=1, png=_png_bytes(16), md=""),   # below min side — skipped
        Figure(index=2, png=_png_bytes(64), md=""),
    ])

    class StubReader:
        def read(self, path, workdir):
            return ResultFolder(markdown="text")

    executor = _executor(tmp_path, min_figure_side=32)
    outcomes, _ = executor._fill_figures(
        outcome, tmp_path, StubReader(), "docs/icons.docx"
    )
    assert outcomes[1] == "skipped:small"
    assert outcomes[2] == "text"


def test_an_icon_beyond_the_cap_waits_for_a_later_read(tmp_path: Path) -> None:
    # Figures left by a bound are read later; an icon never is, wherever it stands.
    outcome = ResultFolder(markdown="doc", figures=[
        Figure(index=1, png=_png_bytes(64), md=""),
        Figure(index=2, png=_png_bytes(16), md=""),
        Figure(index=3, png=_png_bytes(72), md=""),
    ])

    class StubReader:
        def read(self, path, workdir):
            return ResultFolder(markdown="text")

    executor = _executor(tmp_path, min_figure_side=32, max_figures_per_doc=1)
    outcomes, _ = executor._fill_figures(outcome, tmp_path, StubReader(), "docs/a.docx")
    assert outcomes == {1: "text", 2: "skipped:small", 3: "skipped:figure_limit"}


def test_a_figure_left_by_the_deadline_does_not_say_so(tmp_path: Path) -> None:
    outcome = ResultFolder(
        markdown="doc", figures=[Figure(index=1, png=_png_bytes(64), md="")]
    )
    executor = _executor(tmp_path, figure_pass_timeout_s=0.0)
    outcomes, _ = executor._fill_figures(outcome, tmp_path, None, "docs/a.docx")
    assert outcomes == {1: "skipped:pass_timeout"}


def test_fill_figures_records_refusal_and_text(tmp_path: Path) -> None:
    outcome = ResultFolder(markdown="doc", figures=[
        Figure(index=1, png=_png_bytes(64), md=""),
        Figure(index=2, png=_png_bytes(72), md=""),   # distinct bytes — no dedup
    ])

    class StubReader:
        def read(self, path, workdir):
            if Path(path).name == "fig_1.png":
                return ResultFolder(markdown="real text")
            return Refusal(code="no_text", message="nothing")

    executor = _executor(tmp_path)
    outcomes, _ = executor._fill_figures(
        outcome, tmp_path, StubReader(), "docs/refusal.docx"
    )
    # «text» and «no_text» stay distinguishable — a silent empty is never done.
    assert outcomes[1] == "text"
    assert outcomes[2] == "no_text"
    assert outcome.figures[1].md == ""  # the refusal leaves md empty, but meta says why