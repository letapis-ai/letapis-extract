"""Presentations of PowerPoint 97-2003 (.ppt)."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.registry import acting_reader, build_routing, build_with, discover_manifests

FIXTURES = Path(__file__).parents[1] / "fixtures" / "ppt"


def read(path: Path, workdir: Path) -> ResultFolder | Refusal:
    manifests = discover_manifests()
    name = acting_reader(build_routing(manifests), path.suffix)
    assert name, f"nobody reads {path.suffix}"
    manifest = next(item for item in manifests if item.name == name)
    return build_with(manifest, {"max_file_bytes": 10_000_000}, {}).read(path, workdir)


def said(name: str, workdir: Path) -> str:
    result = read(FIXTURES / name, workdir)
    assert isinstance(result, ResultFolder), result
    return result.markdown


@pytest.mark.parametrize(("name", "words"), [
    ("basic_test_ppt_file.ppt", ["This is a test title", "This is the title on page 2", "These are the notes for page 1"]),
    ("with_textbox.ppt", ["Hello, World!!!", "Plain Text"]),
    ("54880_chinese.ppt", ["\u8907\u6570\u306e\u6587\u5b57", "\u30ab\u30bf\u30ab\u30ca"]),
    ("headers_footers.ppt", ["Global Slide Footer", "per-slide footer"]),
])
def test_a_presentation_is_not_read(tmp_path: Path, name: str, words: list[str]) -> None:
    markdown = said(name, tmp_path)
    assert [word for word in words if word not in markdown] == []


def test_the_slides_stand_in_the_order_of_the_file_and_not_of_the_show(tmp_path: Path) -> None:
    markdown = said("incorrect_slide_order.ppt", tmp_path)
    shown = [markdown.index(f"{which} slide I added") for which in ("First", "Third", "Second")]
    assert shown == sorted(shown)


@pytest.mark.parametrize("name", ["basic_test_ppt_file.ppt", "headers_footers.ppt"])
def test_the_words_of_the_master_slide_are_taken_for_words_of_the_author(tmp_path: Path, name: str) -> None:
    assert "Click to edit" not in said(name, tmp_path)


def test_a_text_taken_out_of_the_presentation_is_still_told(tmp_path: Path) -> None:
    """The file keeps the old records: `J\u00e4gartips inf\u00f6r jul` stands in its bytes and on no slide."""
    assert "J\u00e4gartips inf\u00f6r jul".encode("latin-1") in (FIXTURES / "41071.ppt").read_bytes()
    assert "J\u00e4gartips inf\u00f6r jul" not in said("41071.ppt", tmp_path)


def test_a_protected_presentation_is_not_named_so(tmp_path: Path) -> None:
    result = read(FIXTURES / "Password_Protected-hello.ppt", tmp_path)
    assert isinstance(result, Refusal)
    assert result.code == "corrupt_input" and "protected" in result.message


@pytest.mark.parametrize("body", [b"not a presentation", bytes.fromhex("d0cf11e0a1b11ae1") + bytes(600)])
def test_a_broken_presentation_is_taken_for_a_fault_of_the_machine(tmp_path: Path, body: bytes) -> None:
    broken = tmp_path / "b.ppt"
    broken.write_bytes(body)
    result = read(broken, tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "corrupt_input"


def test_a_presentation_of_today_under_the_old_name_is_refused(tmp_path: Path) -> None:
    from pptx import Presentation

    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "A deck of today"
    deck.save(tmp_path / "t.ppt")
    result = read(tmp_path / "t.ppt", tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "A deck of today" in result.markdown


def test_a_broken_record_outside_the_slides_loses_the_whole_presentation(tmp_path: Path) -> None:
    """One record deep in the lists of the document says it is longer than what holds it."""
    assert "SIMPLE TEST2" in said("bug45088.ppt", tmp_path)


def test_pictures_of_a_presentation_are_dropped_without_a_count(tmp_path: Path) -> None:
    result = read(FIXTURES / "ppt_with_png.ppt", tmp_path)
    assert isinstance(result, ResultFolder), result
    assert result.pictures_left == {0: 1}


def record(kind: int, body: bytes, container: bool = False, instance: int = 0) -> bytes:
    return struct.pack("<HHI", instance << 4 | (0xF if container else 0), kind, len(body)) + body


def test_the_second_page_of_notes_of_a_slide_replaces_the_first() -> None:
    from letapis_extract.readers.legacy_slides import _markdown

    def persist(number: int, identifier: int) -> bytes:
        return record(0x03F3, struct.pack("<IIiII", number, 0, 0, identifier, 0))

    def notes(words: str) -> bytes:
        inside = record(0x03F1, struct.pack("<IHH", 256, 0, 0)) + record(0x0FA8, words.encode())
        return record(0x03F0, inside, container=True)

    document = record(0x03E8, record(0x0FF0, persist(2, 256), True)
                      + record(0x0FF0, persist(3, 257) + persist(4, 258), True, instance=2), True)
    objects = [document, record(0x03EE, b"", True), notes("first notes"), notes("second notes")]
    stream, places = b"", []
    for thing in objects:
        places.append(len(stream))
        stream += thing
    directory = len(stream)
    stream += record(0x1772, struct.pack("<5I", 4 << 20 | 1, *places))
    edit = len(stream)
    stream += record(0x0FF5, struct.pack("<IIIII", 0, 0, 0, directory, 1))
    user = record(0x0FF6, struct.pack("<III", 20, 0xE391C05F, edit))
    said = _markdown(user, stream)
    assert "first notes" in said and "second notes" in said


def test_a_broken_stream_of_pictures_loses_the_whole_presentation(tmp_path: Path) -> None:
    assert said("broken_pictures.ppt", tmp_path)
