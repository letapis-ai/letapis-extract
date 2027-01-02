"""A partial read reaches the answer: the lost kinds become words a reader understands,
the decision follows them, and they land in meta.yaml and in the words the CLI leaves out.

The input is the list of failures — an argument, never a swapped library: every probe here
feeds a list and checks what comes out of it.
"""

from __future__ import annotations

from letapis_extract.readers.base import ResultFolder


def test_a_failed_kind_becomes_a_word_the_reader_understands() -> None:
    from letapis_extract.readers import dwg

    text_lost_of = getattr(dwg, "text_lost_of", None)
    assert text_lost_of is not None, "the reader does not name its losses yet"
    assert text_lost_of(["mtext_entities", "viewport_entities"]) == ["text"]
    assert text_lost_of(["attrib_entities"]) == ["attributes"]
    assert text_lost_of(["text_entities", "mleader_entities"]) == ["text"]
    assert text_lost_of(["dimension_entities"]) == ["dimensions"]
    assert text_lost_of(["insert_entities", "table_placements"]) == ["inserted blocks", "tables"]
    # without block names the contents of the blocks cannot be found at all
    assert text_lost_of(["block_header_names"]) == ["inserted blocks"]
    # the machine and the furniture lose no text, however they fail
    assert text_lost_of(["viewport_entities", "object_headers", "layer_names"]) == []
    # misplaced is not lost: text survives when the map of spaces fails
    assert text_lost_of(["entity_placements", "layout_objects"]) == []


def test_an_auxiliary_failure_over_an_empty_drawing_is_no_text_not_corrupt() -> None:
    from letapis_extract.readers import dwg

    loss_outcome = getattr(dwg, "loss_outcome", None)
    assert loss_outcome is not None
    assert loss_outcome([], True) == ("proceed", "whole")
    assert loss_outcome([], False) == ("proceed", "whole")  # no text and no text-kind failed: no_text comes later
    assert loss_outcome(["text"], False) == ("refuse", "corrupt_input")
    assert loss_outcome(["attributes", "dimensions"], True) == ("proceed", "partial:attributes,dimensions")


def test_a_lost_kind_reaches_meta_yaml_and_the_words_that_are_left_out(tmp_path) -> None:
    from letapis_extract.tasks.executor import Executor
    from letapis_extract.tasks.models import TaskSpec
    from letapis_extract.__main__ import _left_out

    spec = TaskSpec(schema=1, task_id="t1", source_ref="drawing.dwg", ext=".dwg",
                    size_bytes=10, sha256="0" * 64, target_path="/out/drawing.md")
    folder = ResultFolder(markdown="# Model\nWords\n", text_lost=["text"])
    meta = Executor._meta_of(None, spec, folder, "dwg", 1)
    assert meta.get("text_lost") == ["text"]
    whole = ResultFolder(markdown="# Model\nWords\n")
    assert "text_lost" not in Executor._meta_of(None, spec, whole, "dwg", 1)
    said = _left_out(folder)
    assert any("text" in phrase for phrase in said)
    assert _left_out(whole) == []
