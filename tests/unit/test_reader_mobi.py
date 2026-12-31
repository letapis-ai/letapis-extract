"""Mobipocket books (.mobi, .azw3), read through mobitool of libmobi."""

from __future__ import annotations

import tracemalloc
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.programs import find_program
from letapis_extract.readers.registry import acting_reader, build_routing, build_with, discover_manifests

FIXTURES = Path(__file__).parents[1] / "fixtures" / "mobi"


def read(name: str, workdir: Path) -> ResultFolder | Refusal:
    manifests = discover_manifests()
    path = FIXTURES / name
    reader = acting_reader(build_routing(manifests), path.suffix)
    assert reader, f"nobody reads {path.suffix}"
    manifest = next(item for item in manifests if item.name == reader)
    return build_with(manifest, {"max_file_bytes": 10_000_000}, {}).read(path, workdir)


needs_mobitool = pytest.mark.skipif(find_program("mobitool") is None, reason="libmobi is not installed")


@needs_mobitool
@pytest.mark.parametrize(("name", "words"), [
    ("testMOBI.mobi", "The caf\u00e9 opened at dawn"),
    ("testMOBI_stored.mobi", "The caf\u00e9 opened at dawn"),
    ("testMOBI_hybrid.mobi", "Die neue H\u00e4lfte"),
    ("testMOBI_kf8.azw3", "Zw\u00f6lf B\u00f6gen"),
])
def test_a_book_is_not_read(tmp_path: Path, name: str, words: str) -> None:
    result = read(name, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert words in result.markdown


@needs_mobitool
@pytest.mark.parametrize(("name", "why"), [
    ("testMOBI_encrypted.mobi", "protected"),
    ("testMOBI_unknown_compression.mobi", "Corrupted"),
])
def test_a_book_that_cannot_be_read_is_not_refused_with_its_reason(tmp_path: Path, name: str, why: str) -> None:
    result = read(name, tmp_path)
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input" and why in result.message and name in result.message


def test_a_machine_without_mobitool_is_taken_for_one_with_a_broken_book(tmp_path: Path) -> None:
    from letapis_extract.readers.mobi import MobiReader, need_mobitool

    with pytest.raises(RuntimeError, match="mobitool"):
        need_mobitool(path=str(tmp_path))
    result = MobiReader(10_000_000, search_path=str(tmp_path)).read(FIXTURES / "testMOBI.mobi", tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "needs_runtime_unavailable" and "mobitool" in result.message


def test_a_program_that_says_much_is_held_in_memory_whole(tmp_path: Path) -> None:
    program = tmp_path / "mobitool"
    program.write_text("#!/bin/sh\nhead -c 40000000 /dev/zero\nhead -c 40000000 /dev/zero >&2\nexit 1\n")
    program.chmod(0o755)
    from letapis_extract.readers.mobi import MobiReader

    tracemalloc.start()
    try:
        result = MobiReader(10_000_000, search_path=str(tmp_path)).read(FIXTURES / "testMOBI.mobi", tmp_path / "work")
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert isinstance(result, Refusal) and result.code == "corrupt_input"
    assert peak < 10_000_000
