"""`letapis-extract read FILE`: what the author of a reader sees, without a running service."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from email.message import EmailMessage
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).parents[2] / "examples" / "letapis-read-eml"


def _installed(folder: Path, monkeypatch: pytest.MonkeyPatch, points: dict[str, str]) -> None:
    info = folder / "reader_under_test-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: reader-under-test\nVersion: 0.1.0\n")
    (info / "entry_points.txt").write_text(
        "[letapis_extract.readers]\n" + "".join(f"{name} = {target}\n" for name, target in points.items()))
    monkeypatch.syspath_prepend(str(folder))


def _read(folder: Path, file: Path) -> int:
    from letapis_extract.__main__ import main

    config = folder / "extract.yaml"
    config.write_text("{}")
    with pytest.raises(SystemExit) as left:
        main(["--config", str(config), "read", str(file)])
    return left.value.code


def _mail(folder: Path, **content: str) -> Path:
    mail = EmailMessage()
    mail["Subject"], mail["From"] = "Žurnāls", "a@example.org"
    mail.set_content("Teksts вложен", **content)
    file = folder / "one.EML"
    file.write_bytes(bytes(mail))
    return file


def test_the_example_of_the_guide_does_not_read_a_message(tmp_path, monkeypatch, capsys) -> None:
    points = tomllib.loads((EXAMPLE / "pyproject.toml").read_text())["project"]["entry-points"]
    monkeypatch.syspath_prepend(str(EXAMPLE / "src"))
    _installed(tmp_path, monkeypatch, points["letapis_extract.readers"])
    assert _read(tmp_path, _mail(tmp_path)) == 0
    assert capsys.readouterr().out.startswith("# Žurnāls\n\n- From: a@example.org\n\nTeksts вложен")
    assert _read(tmp_path, _mail(tmp_path, subtype="html")) == 1, "a refusal passes for a result"
    said = capsys.readouterr()
    assert said.out == "" and "no_text" in said.err and "no plain text" in said.err


def test_a_reader_that_did_not_load_is_not_named_to_its_author(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "broken_eml.py").write_text(
        "from letapis_extract.readers.base import ReaderManifest\n"
        "def manifest(): return ReaderManifest(name='eml', extensions=['.eml'], version=1)\n")
    _installed(tmp_path, monkeypatch, {"eml": "broken_eml:manifest"})
    assert _read(tmp_path, _mail(tmp_path)) == 1
    assert "eml: manifest factory failed" in (said := capsys.readouterr().err) and "resource_class" in said


HALF_READER = """
from letapis_extract.readers.base import Figure, ReaderManifest, ResultFolder
def build(**_): return Half()
def manifest(): return ReaderManifest(name="half", extensions=[".half"], version=1, resource_class="light", build=build)
class Half:
    def read(self, path, workdir):
        return ResultFolder(markdown="cover\\n" * 50_000, pages_unread={2: "no_text", 3: "no_text"},
                            pictures_left={4: 2}, chapters_error="torn outline", figures=[
                                Figure(1, b"png", md=""), Figure(2, b"png", md="a chart of volts"),
                                Figure(3, b"png", md="", labels="amperes")])
"""


def _half(folder: Path) -> Path:
    (folder / "half_reader.py").write_text(HALF_READER)
    file = folder / "book.half"
    file.write_text("x")
    return file


def test_what_was_not_read_is_kept_from_the_reader(tmp_path, monkeypatch, capsys) -> None:
    file = _half(tmp_path)
    _installed(tmp_path, monkeypatch, {"half": "half_reader:manifest"})
    assert _read(tmp_path, file) == 0
    said = capsys.readouterr().err
    assert "pages without text: 2 (no_text), 3 (no_text)" in said
    assert "pictures left out: 2" in said and "torn outline" in said
    assert "pictures inside that no model has read: fig_1, fig_3\n" in said, "one is read, and it is not named so"
    assert "words found on pictures, not in this text: fig_2, fig_3\n" in said


def test_a_link_to_a_file_under_another_name_is_refused(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "blobs").mkdir()
    blob = _half(tmp_path).rename(tmp_path / "blobs" / "9f2c1e")
    link = tmp_path / "book.half"
    link.symlink_to(blob)
    _installed(tmp_path, monkeypatch, {"half": "half_reader:manifest"})
    assert _read(tmp_path, link) == 0, capsys.readouterr().err


def test_the_first_lines_of_a_long_text_end_in_a_traceback(tmp_path, monkeypatch) -> None:
    file = _half(tmp_path)
    _installed(tmp_path, monkeypatch, {"half": "half_reader:manifest"})
    program = subprocess.Popen(
        [sys.executable, "-m", "letapis_extract", "read", str(file)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env={**os.environ, "PYTHONPATH": str(tmp_path), "LETAPIS_EXTRACT_CONFIG": ""})
    assert program.stdout.readline() == "cover\n"
    program.stdout.close()
    said = program.stderr.read()
    program.stderr.close()
    program.wait(60)
    assert "Traceback" not in said and "BrokenPipe" not in said, said
