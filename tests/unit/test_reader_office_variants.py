"""Macro-enabled, slide show and binary files of Office, each asked of whoever reads its extension."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.registry import acting_reader, build_routing, build_with, discover_manifests

FIXTURES = Path(__file__).parents[1] / "fixtures" / "poi"


def read(path: Path, workdir: Path) -> ResultFolder | Refusal:
    manifests = discover_manifests()
    name = acting_reader(build_routing(manifests), path.suffix)
    assert name, f"nobody reads {path.suffix}"
    manifest = next(item for item in manifests if item.name == name)
    return build_with(manifest, {"max_file_bytes": 10_000_000}, {}).read(path, workdir)


@pytest.mark.parametrize(("file", "words"), [
    ("SimpleMacro.docm", "This is a macro word processing document"),
    ("SimpleMacro.pptm", "This is a macro slideshow"),
    ("testPPT.ppsx", "test file data"),
    ("testVarious.xlsb", "This is a string"),
])
def test_an_office_variant_is_not_read(tmp_path: Path, file: str, words: str) -> None:
    result = read(FIXTURES / file, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert words in result.markdown


def test_a_protected_binary_workbook_is_not_named_so(tmp_path: Path) -> None:
    result = read(FIXTURES / "protected_passtika.xlsb", tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input" and "password" in result.message


@pytest.mark.parametrize("extension", [".ppsx", ".xlsb"])
def test_a_broken_file_is_taken_for_a_fault_of_the_machine(tmp_path: Path, extension: str) -> None:
    broken = tmp_path / f"broken{extension}"
    broken.write_bytes(b"PK\x03\x04 and nothing of a document")
    result = read(broken, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input"


@pytest.mark.parametrize("extension", [".ppsx", ".xlsb"])
def test_a_zip_bomb_is_unpacked(tmp_path: Path, extension: str) -> None:
    bomb = tmp_path / f"bomb{extension}"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as package, package.open("xl/big.bin", "w") as part:
        for _ in range(130):
            part.write(bytes(2**20))
    result = read(bomb, tmp_path / "work")
    assert isinstance(result, Refusal)
    assert result.code == "too_big"


def test_pictures_of_a_binary_workbook_are_dropped_without_a_count(tmp_path: Path) -> None:
    from letapis_extract.readers.binary_workbook import BinaryWorkbookReader

    copy = tmp_path / "with_picture.xlsb"
    copy.write_bytes((Path(__file__).parents[1] / "fixtures" / "poi" / "testVarious.xlsb").read_bytes())
    with zipfile.ZipFile(copy, "a") as package:
        package.writestr("xl/media/image1.png", b"\x89PNG")
    result = BinaryWorkbookReader(10_000_000).read(copy, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert result.pictures_left == {0: 1}
