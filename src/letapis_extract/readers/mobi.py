"""mobi reader: mobitool of libmobi makes an EPUB of the book, and the EPUB reader reads it.

libmobi is LGPL and is called as a program of its own.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.epub import EpubReader
from letapis_extract.readers.epub import warm as warm_epub
from letapis_extract.readers.programs import find_program, need_program, run_program, tail

EXTENSIONS = [".mobi", ".azw3"]

#: How long mobitool may take on one book.
CONVERTER_TIMEOUT_S = 180


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="mobi",
        extensions=EXTENSIONS,
        version=1,
        resource_class="light",
        requires=["docling", "bs4"],
        build=build_reader,
        warm=warm,
    )


def need_mobitool(path: str | None = None) -> None:
    need_program("mobitool", path)


def warm():
    need_mobitool()
    warm_epub()


def build_reader(max_file_bytes: int, model_url: str = "", model_name: str = "") -> "MobiReader":
    return MobiReader(max_file_bytes)


class MobiReader:
    """read(path, workdir): the book as the EPUB reader tells it; `search_path` is where mobitool is looked for."""

    def __init__(self, max_file_bytes: int, search_path: str | None = None):
        self.max_file_bytes = max_file_bytes
        self.search_path = search_path

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"source file not accessible: {type(exc).__name__}: {exc}")
        if size > self.max_file_bytes:
            return Refusal(code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}")
        converter = find_program("mobitool", self.search_path)
        if converter is None:
            return Refusal(code="needs_runtime_unavailable", message="no program mobitool on this machine; file not read")
        out = Path(workdir) / "mobi"
        try:
            out.mkdir(parents=True, exist_ok=True)
            printed = Path(workdir) / "mobitool.txt"
            code, complaints = run_program([converter, "-e", "-o", str(out), str(path.absolute())], printed,
                                           CONVERTER_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return Refusal(code="converter_timeout", message=f"mobitool did not answer within {CONVERTER_TIMEOUT_S} s on {path.name}")
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"{type(exc).__name__}: {exc}")
        books = list(out.glob("*.epub"))
        if code != 0 or not books:
            said = tail(printed) + tail(complaints)
            if "Document is encrypted" in said:
                return Refusal(code="corrupt_input", message=f"{path.name}: protected, the book is encrypted")
            last = said.strip().splitlines()[-1:] or [f"code {code}"]
            return Refusal(code="corrupt_input", message=f"{path.name}: mobitool: {last[0][:200]}")
        # The EPUB it makes is unpacked and larger than the book.
        outcome = EpubReader(self.max_file_bytes * 2).read(books[0], Path(workdir))
        if isinstance(outcome, Refusal):
            outcome.message = outcome.message.replace(books[0].name, path.name)
        return outcome
