"""binary_workbook reader: .xlsb, the binary workbook of Excel, which Docling does not read."""

from __future__ import annotations

import zipfile
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.legacy_office import _cell, _grid

EXTENSIONS = [".xlsb"]


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="binary_workbook",
        extensions=EXTENSIONS,
        version=1,
        resource_class="light",
        requires=["python_calamine", "docling"],
        build=build_reader,
        warm=warm,
    )


def warm():
    """Land the library in the startup thread, like the other readers land theirs."""
    import python_calamine  # noqa: F401


def build_reader(max_file_bytes: int, model_url: str = "", model_name: str = "") -> "BinaryWorkbookReader":
    return BinaryWorkbookReader(max_file_bytes)


def _markdown(path: Path) -> str:
    from python_calamine import CalamineWorkbook

    book = CalamineWorkbook.from_path(str(path))
    grids = []
    for name in book.sheet_names:
        rows = book.get_sheet_by_name(name).to_python()
        grid = _grid([[_cell(value, None, 0) for value in row] for row in rows])
        if grid:
            grids.append(grid)
    return "\n\n".join(grids)


class BinaryWorkbookReader:
    """read(path, workdir): one markdown grid per sheet, as the reader of the old workbook writes."""

    def __init__(self, max_file_bytes: int):
        self.max_file_bytes = max_file_bytes

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"source file not accessible: {type(exc).__name__}: {exc}")
        if size > self.max_file_bytes:
            return Refusal(code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}")
        try:
            from docling.backend.utils.archive_limits import ArchiveLimitError, ArchiveLimits, check_archive_limits
            from docling.datamodel.backend_options import MsWordBackendOptions
            from python_calamine import PasswordError
        except ImportError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"{type(exc).__name__}: {exc}")
        pictures = 0
        try:
            # The unpacked sizes come first: calamine takes a sheet into memory whole.
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as package:
                    check_archive_limits(package, ArchiveLimits.from_options(MsWordBackendOptions()))
                    pictures = sum(name.startswith("xl/media/") for name in package.namelist())
            markdown = _markdown(path)
        except ArchiveLimitError as exc:
            return Refusal(code="too_big", message=f"{path.name}: {exc}")
        except PasswordError:
            return Refusal(code="corrupt_input", message=f"{path.name}: protected by a password")
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 — the library's hierarchy is not the reader's contract
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
        if not markdown.strip():
            return Refusal(code="no_text", message=f"{path.name}: the workbook is empty")
        return ResultFolder(markdown=markdown, pictures_left={0: pictures} if pictures else {})
