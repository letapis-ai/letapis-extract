# -*- coding: utf-8 -*-
"""The source file the task points at cannot be accessed: environment, never crash.

Input, not substitution: a regular file stands where a directory component
would have to be, so ``stat`` answers with ``NotADirectoryError`` (an
``OSError``) from the real filesystem. The defect this catches on the code
before the fix: the error escapes ``read()`` uncaught and the executor marks
the task FAILED/crash, instead of the refusal ``needs_runtime_unavailable``
the environment failures answer with everywhere else.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal


def _unreadable(tmp_path: Path, name: str) -> Path:
    blocker = tmp_path / "blocker"
    blocker.write_text("I am a regular file, not a directory", encoding="utf-8")
    return blocker / name


def _docling_reader():
    from letapis_extract.readers.docling_office import DoclingOfficeReader

    return DoclingOfficeReader(max_file_bytes=10_000_000)


def _pdf_reader():
    from letapis_extract.readers.pdf import build_reader

    return build_reader(max_file_bytes=10_000_000)


def _pictures_reader():
    from letapis_extract.readers.pictures import build_reader

    return build_reader(max_file_bytes=10_000_000)


def _legacy_reader():
    from letapis_extract.readers.legacy_office import LegacyOfficeReader

    return LegacyOfficeReader(max_file_bytes=10_000_000)


@pytest.mark.parametrize(
    "make_reader, name",
    [
        (_docling_reader, "t.docx"),
        (_pdf_reader, "t.pdf"),
        (_pictures_reader, "t.png"),
        (_legacy_reader, "t.doc"),
    ],
)
def test_an_unreadable_source_is_never_a_crash(
    tmp_path: Path, make_reader, name: str
) -> None:
    ghost = _unreadable(tmp_path, name)
    reader = make_reader()
    try:
        result = reader.read(ghost, tmp_path / "work")
    except OSError as exc:
        pytest.fail(
            f"the filesystem error escaped read() and would mark the task "
            f"crashed: {type(exc).__name__}: {exc}"
        )
    assert isinstance(result, Refusal), (
        f"an unreadable source was not a refusal: {result!r}"
    )
    assert result.code == "needs_runtime_unavailable", (
        f"the environment failure was classified as {result.code!r}: "
        f"{result.message!r}"
    )