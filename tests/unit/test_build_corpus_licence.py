"""The corpus build restores and checks the licence file too."""

from __future__ import annotations

import hashlib
from pathlib import Path

from benchmarks.build_corpus import build_office, check

LICENCE_SHA = hashlib.sha256(b"MIT License\n").hexdigest()

MANIFEST = {
    "files": [{
        "id": "docx/Strict.docx",
        "format": "docx",
        "kind": "office",
        "source": "office/docx/sources/Strict.docx",
        "source_sha256": None,
        "groundtruth": "office/docx/groundtruth/Strict.docx.md",
        "groundtruth_sha256": None,
    }],
    "license": {
        "path": "office/LICENSE.docling",
        "source": "LICENSE",
        "sha256": LICENCE_SHA,
    },
}


def _make_clone(clone: Path) -> None:
    (clone / "tests" / "data" / "docx" / "sources").mkdir(parents=True)
    (clone / "tests" / "data" / "docx" / "groundtruth").mkdir(parents=True)
    (clone / "tests" / "data" / "docx" / "sources" / "Strict.docx").write_bytes(b"docx")
    (clone / "tests" / "data" / "docx" / "groundtruth" / "Strict.docx.md").write_text("text")
    (clone / "LICENSE").write_bytes(b"MIT License\n")


def test_build_restores_licence_and_files(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    _make_clone(clone)
    corpus = tmp_path / "corpus"
    build_office(corpus, MANIFEST, clone)
    assert (corpus / "office" / "LICENSE.docling").read_bytes() == b"MIT License\n"
    assert (corpus / "office" / "docx" / "sources" / "Strict.docx").is_file()
    assert (corpus / "office" / "docx" / "groundtruth" / "Strict.docx.md").is_file()


def test_check_notices_missing_licence(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    _make_clone(clone)
    corpus = tmp_path / "corpus"
    build_office(corpus, MANIFEST, clone)
    (corpus / "office" / "LICENSE.docling").unlink()
    problems = check(corpus, MANIFEST)
    assert any("LICENSE" in p for p in problems), problems


def test_check_notices_tampered_licence(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    _make_clone(clone)
    corpus = tmp_path / "corpus"
    build_office(corpus, MANIFEST, clone)
    (corpus / "office" / "LICENSE.docling").write_bytes(b"something else\n")
    problems = check(corpus, MANIFEST)
    assert any("LICENSE" in p and "sha256" in p for p in problems), problems
