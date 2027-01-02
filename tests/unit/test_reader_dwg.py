"""DWG drawings, read through the ezdwg library.

Every drawing here is written by ezdwg itself in the test: the repository carries no
human drawings, and the library reads what it wrote — so the probes pin the reader's
rules (block text under the sheet it is inserted in, no orphan blocks, no formatting
codes, refusals instead of crashes), not ezdwg's decoder.
"""

from __future__ import annotations

from pathlib import Path

import ezdwg

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.registry import acting_reader, build_routing, build_with, discover_manifests


def read(path: Path, workdir: Path) -> ResultFolder | Refusal:
    manifests = discover_manifests()
    name = acting_reader(build_routing(manifests), path.suffix)
    assert name, f"nobody reads {path.suffix}"
    manifest = next(item for item in manifests if item.name == name)
    return build_with(manifest, {"max_file_bytes": 10_000_000}, {}).read(path, workdir)


def drawing_with_a_stamp_and_an_orphan(path: Path) -> None:
    """A stamp block inserted twice, its attribute value, two model texts at known
    heights, one paper-space text, and a block nobody ever inserts. AC1015: the
    AC1032 writer does not take paper space."""
    doc = ezdwg.new("AC1015")
    stamp = doc.blocks.new("STAMP")
    stamp.add_attdef("SCALE", "1:100", insert=(0.0, 0.0), height=2.5)
    stamp.add_mtext(r"\fArial|b0|i0|c0;\PScale note", (0.0, 0.0), char_height=2.5)
    stamp.add_text("Stamp words", (0.0, -5.0), height=2.0)
    first = doc.modelspace().add_blockref("STAMP", insert=(10.0, 20.0))
    doc.modelspace().add_attrib(first, "SCALE", "1:50", insert=(10.0, 18.0), height=2.5)
    doc.modelspace().add_blockref("STAMP", insert=(10.0, 60.0))
    doc.modelspace().add_text("Low words", (0.0, 30.0), height=2.0)
    doc.modelspace().add_text("High words", (0.0, 120.0), height=2.0)
    doc.paperspace().add_text("Paper title", (10.0, 10.0), height=5.0)
    orphan = doc.blocks.new("LOOSE")
    orphan.add_text("Orphan words", (0.0, 0.0), height=2.0)
    saved = doc.save(path)
    assert not saved.diagnostics


def test_the_text_of_a_block_is_not_lost(tmp_path: Path) -> None:
    """Block content reaches the sheet it is inserted in, once per sheet, with its
    attribute as `TAG: value`; the sheet names head the sections."""
    path = tmp_path / "blocks.dwg"
    drawing_with_a_stamp_and_an_orphan(path)
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert "# Model" in rows
    assert "Scale note" in result.markdown and result.markdown.count("Scale note") == 1
    assert "Stamp words" in result.markdown
    assert "SCALE: 1:50" in result.markdown
    assert "Paper title" in result.markdown
    assert rows.index("High words") < rows.index("Low words")  # top to bottom


def test_an_unreferenced_block_stays_out_of_the_text(tmp_path: Path) -> None:
    """A block nobody inserts contributes nothing; only the stamp's own words are there."""
    path = tmp_path / "blocks.dwg"
    drawing_with_a_stamp_and_an_orphan(path)
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "Orphan words" not in result.markdown


def test_formatting_codes_do_not_survive(tmp_path: Path) -> None:
    """MTEXT formatting and unicode escapes become ordinary text; a multi-line
    inscription stays one inscription."""
    path = tmp_path / "codes.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_mtext(
        r"\C7;\fArial|b0|i0|c0;\H3.5;First\PSecond \U+0101rd", (0.0, 0.0), char_height=2.0
    )
    doc.modelspace().add_text("Plain\\text", (0.0, 50.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    for code in ("\\C", "\\f", "\\H", "\\U+"):
        assert code not in result.markdown
    rows = result.markdown.splitlines()
    # the paragraphs of one inscription are separate lines, and they stay together
    assert "First" in rows and rows.index("First") + 1 == rows.index("Second ārd")
    assert "Plain\\text" in rows  # a backslash of the words themselves stays


def test_a_cut_word_is_glued_back(tmp_path: Path) -> None:
    """A word cut across two inscriptions of one annotation arrives whole, on one line:
    the raw strings meet before cleaning, so the seam keeps its place."""
    path = tmp_path / "cut.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_mtext("Tehnolo", (100.0, 100.0), char_height=2.0, rect_width=50.0)
    doc.modelspace().add_mtext(r"\U+0123isk\U+0101 \U+0161uve", (110.0, 100.0), char_height=2.0, rect_width=50.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "Tehnoloģiskā šuve" in result.markdown.splitlines()


def test_a_cut_text_entity_is_glued_back(tmp_path: Path) -> None:
    """The same eye on TEXT: a word cut in half is one line again."""
    path = tmp_path / "cut_text.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_text("Technolo", (100.0, 60.0), height=3.0)
    doc.modelspace().add_text("ģiska šuve", (103.0, 60.0), height=3.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "Technoloģiska šuve" in result.markdown.splitlines()


def test_neighbouring_labels_stay_apart(tmp_path: Path) -> None:
    """Labels of one row and size are separate annotations unless a word continues:
    a series of marks must not fuse into one."""
    path = tmp_path / "labels.dwg"
    doc = ezdwg.new("AC1032")
    for i, label in enumerate(("BGB1", "BGB2", "BGB3")):
        doc.modelspace().add_mtext(label, (200.0 + i, 50.0), char_height=5.0, rect_width=10.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert all(row in rows for row in ("BGB1", "BGB2", "BGB3"))
    assert not any("BGB1BGB2" in row or "BGB2BGB3" in row for row in rows)


def test_the_page_lines_point_at_their_sheet_headers(tmp_path: Path) -> None:
    """Every sheet names its own header line, the contract of base.py: a markdown line, from 1."""
    path = tmp_path / "two_sheets.dwg"
    doc = ezdwg.new("AC1015")
    doc.modelspace().add_text("Model words", (0.0, 0.0), height=2.0)
    doc.paperspace().add_text("Sheet words", (0.0, 0.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    back = ezdwg.read(str(path))
    expected = {f"# {name}" for name, entry in back.layouts().items() if not entry["model"]} | {"# Model"}
    assert result.pages == 2
    assert {rows[line - 1] for line in result.page_lines.values()} == expected
    for chapter in result.chapters:
        assert rows[chapter["line"] - 1] == f"# {chapter['title']}"


def test_the_dimension_numbers_gather_into_one_line(tmp_path: Path) -> None:
    """The anonymous blocks of dimensions carry their numbers in a row; under the sheet they
    become one `Dimensions:` line, each value once, and words stay inscriptions."""
    from letapis_extract.readers import dwg

    bucket = getattr(dwg, "dimension_value", None)
    assert bucket is not None, "the reader does not separate the dimension noise yet"
    assert bucket("300") and bucket("-12.5") and bucket("1 200")
    assert not bucket("Gāzes spiediena regulators") and not bucket("gab.")


def test_percent_codes_become_letters(tmp_path: Path) -> None:
    """`%%c`, `%%d`, `%%p` stand for Ø, °, ±; the underline toggles leave no trace.
    AutoCAD does not tell case: the upper-case codes mean the same."""
    path = tmp_path / "percent.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_text("50%%c 25%%d 5%%p %%uoff%%o", (0.0, 0.0), height=2.0)
    doc.modelspace().add_text("70%%C 30%%D 5%%P %%Uoff%%O", (0.0, 50.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert "50Ø 25° 5± off" in rows
    assert "70Ø 30° 5± off" in rows


def test_a_number_with_a_sign_stays_a_number(tmp_path: Path) -> None:
    """Only what becomes markup is escaped: «-0.200» and «+0.000» are numbers, and a backslash
    before them would show the reader of the search a mark the drawing never had."""
    path = tmp_path / "signs.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_text("-0.200 level", (0.0, 0.0), height=2.0)
    doc.modelspace().add_text("+0.000 datum", (0.0, 50.0), height=2.0)
    doc.modelspace().add_text("- dash line", (0.0, 100.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert "-0.200 level" in rows and "+0.000 datum" in rows  # numbers stay as the drawing has them
    assert "\\- dash line" in rows  # a real list marker loses its mark


def test_the_leader_mapping_reads_where_the_library_keeps_text() -> None:
    """The label of a leader lives in the context of its row, not in the styles list; the
    writer of ezdwg cannot produce a MULTILEADER, so the mapping is probed against the
    decoder's own schema (_core.pyi) with rows of that shape."""
    from letapis_extract.readers import dwg

    texts = getattr(dwg, "mleader_texts", None)
    assert texts is not None, "the reader does not read leader labels yet"
    row = (7, 2, ((), (), (), ("label words",)), (629151, 6, 6, False), (), (), (),
           ((1, 2, 3.0, "extra words"),))
    assert texts(row) == ["label words", "extra words"]
    assert texts((1, 2, (), (), (), (), (), ())) == []


def test_block_text_follows_the_geography_of_its_insertions(tmp_path: Path) -> None:
    """A sheet reads top to bottom: the text of a block inserted high comes before the text
    of the same block inserted low, whatever order the decoder hands them over."""
    path = tmp_path / "geography.dwg"
    doc = ezdwg.new("AC1032")
    low = doc.blocks.new("LOW")
    low.add_text("Low block words", (0.0, 0.0), height=2.0)
    high = doc.blocks.new("HIGH")
    high.add_text("High block words", (0.0, 0.0), height=2.0)
    doc.modelspace().add_blockref("LOW", insert=(0.0, 10.0))
    doc.modelspace().add_blockref("HIGH", insert=(0.0, 200.0))
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert "Low block words" in rows and "High block words" in rows
    assert rows.index("High block words") < rows.index("Low block words")


def test_an_empty_sheet_is_named_unread(tmp_path: Path) -> None:
    """A sheet with geometry only is a page that gave no text: it is counted and named,
    not dropped without a trace."""
    path = tmp_path / "empty_sheet.dwg"
    doc = ezdwg.new("AC1015")
    doc.modelspace().add_line((0.0, 0.0), (10.0, 0.0))
    doc.modelspace().add_circle((5.0, 5.0), 2.0)
    doc.paperspace().add_text("Sheet words", (10.0, 10.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    back = ezdwg.read(str(path))
    sheet = next(name for name, entry in back.layouts().items() if not entry["model"])
    rows = result.markdown.splitlines()
    assert result.pages == 2
    assert result.pages_unread == {1: "no_text"}  # the model space first, geometry only
    assert f"# {sheet}" in rows


def test_the_decision_about_failures_reaches_the_answer(tmp_path: Path) -> None:
    """What the read says about a set of decoder failures is a decision over the list alone —
    no library, no file: nothing read at all and decoders stumbled is a broken file; text
    without the stumbled kinds is a read that proceeds."""
    from letapis_extract.readers import dwg

    outcome = getattr(dwg, "loss_outcome", None)
    assert outcome is not None, "the reader does not decide anything about its failures yet"
    assert outcome([], True) == ("proceed", "whole")
    assert outcome(["mtext_entities"], True) == ("proceed", "partial:mtext_entities")
    assert outcome(["text_entities", "mleader_entities"], False) == ("refuse", "corrupt_input")
    assert outcome([], False) == ("proceed", "whole")  # an empty drawing is no_text, not corrupt


def test_a_sheet_that_holds_only_its_own_viewport_is_not_a_sheet(tmp_path: Path) -> None:
    """An untouched paper layout carries nothing but its viewport and the marks of its space
    block: it is not a page, and it must not tell the reader of the search that a page gave
    no text."""
    path = tmp_path / "view_only.dwg"
    doc = ezdwg.new("AC1015")
    doc.modelspace().add_text("Model words", (0.0, 0.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert result.pages == 1
    assert result.pages_unread == {}
    assert [row for row in rows if row.startswith("# ")] == ["# Model"]


def test_a_sheet_with_drawing_but_no_inscriptions_stays_unread(tmp_path: Path) -> None:
    """Guard of the neighbouring case the exclusion could break: a sheet whose only content
    is a drawing is a page — counted, and named no_text, not silently dropped."""
    path = tmp_path / "drawing_only.dwg"
    doc = ezdwg.new("AC1015")
    doc.modelspace().add_text("Words here", (0.0, 50.0), height=2.0)
    doc.paperspace().add_line((0.0, 0.0), (0.0, 10.0))
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert result.pages == 2
    assert result.pages_unread == {2: "no_text"}


def test_words_do_not_become_headings(tmp_path: Path) -> None:
    """An inscription that starts with a mark of markdown stays words, not a heading of
    the document the text becomes."""
    path = tmp_path / "marks.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_text("# Hash words", (0.0, 0.0), height=2.0)
    doc.modelspace().add_text("- dash line", (0.0, 50.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = result.markdown.splitlines()
    assert "Hash words" in result.markdown and "dash line" in result.markdown
    assert sum(1 for line in rows if line.lstrip().startswith("#")) == 1  # the sheet header only


def test_the_layer_names_close_the_text(tmp_path: Path) -> None:
    """The last line names the layers; a bare list of up to 2000 characters is not it."""
    path = tmp_path / "layers.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_text("Some words", (0.0, 0.0), height=2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    rows = [row for row in result.markdown.splitlines() if row.strip()]
    assert rows[-1].startswith("Layers:")


def test_a_corrupt_file_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    """Broken bytes come back as `corrupt_input`; the reader process may die, the
    service call must not."""
    path = tmp_path / "broken.dwg"
    path.write_bytes(b"AC1032" + bytes(range(256)) * 4)
    result = read(path, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input"


def test_a_drawing_without_text_refuses_no_text(tmp_path: Path) -> None:
    """Geometry alone is not silence: the refusal says there is nothing to read."""
    path = tmp_path / "geometry.dwg"
    doc = ezdwg.new("AC1032")
    doc.modelspace().add_line((0.0, 0.0), (10.0, 0.0))
    doc.modelspace().add_circle((5.0, 5.0), 2.0)
    assert not doc.save(path).diagnostics
    result = read(path, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "no_text"
