"""Every text row of a drawing reaches one outcome, and the answer says so.

The rule: a non-empty row is written under a sheet, or kept out on purpose because no
sheet inserts its block, or lost and the kind of the loss is named. There is no fourth outcome, so
the outcomes of a set of rows add up to the number of those rows.

The input is the rows, their owners, the block names and the inserts as plain mappings — an
argument, never a swapped library: every probe here feeds mappings and checks what comes out.
"""

from __future__ import annotations


def _place(rows, placements, block_names, inserts, record_to_sheet=None, model_name="Model",
           active_sheet=None, tables=()):
    from letapis_extract.readers import dwg

    place_rows = getattr(dwg, "place_rows", None)
    assert place_rows is not None, "the reader disposes of its rows inline, so nothing can be asked"
    return place_rows(rows, placements, block_names, inserts, record_to_sheet or {}, model_name,
                      active_sheet, tables)


def _row(handle: int, kind: str, *lines: str) -> dict:
    return {"handle": handle, "kind": kind, "lines": list(lines)}


def test_a_row_without_a_usable_insertion_point_still_reaches_a_sheet() -> None:
    # the decoder answered, and the row carries no point to place it at: the text is still text
    placed = _place([_row(7, "mtext", "wall type")], {7: (0, 0)}, {}, {})
    assert placed["by_sheet"]["Model"] == [_row(7, "mtext", "wall type")]
    assert placed["lost"] == []


def test_an_attribute_of_an_insert_that_stands_inside_a_block_goes_to_that_block() -> None:
    # 11 is the insert, 20 the header of the block it stands in, 7 the attribute of that insert
    placed = _place([_row(7, "attrib", "TAG: value")],
                    {7: (0, 11), 11: (0, 20)}, {20: "DOOR"}, {11: "DOOR"})
    assert placed["by_block"]["DOOR"] == [_row(7, "attrib", "TAG: value")]
    assert placed["lost"] == []


def test_a_row_whose_owner_has_no_name_reaches_a_sheet_instead_of_vanishing() -> None:
    placed = _place([_row(7, "text", "note")], {7: (0, 99)}, {}, {}, active_sheet="Layout1")
    assert placed["by_sheet"]["Layout1"] == [_row(7, "text", "note")]
    assert placed["lost"] == []


def test_a_row_nested_deeper_than_the_limit_reaches_a_sheet_instead_of_vanishing() -> None:
    # nine inserts deep: past the limit the sheet the file was saved on stands in
    placements = {1: (0, 2), 2: (0, 3), 3: (0, 4), 4: (0, 5), 5: (0, 6),
                  6: (0, 7), 7: (0, 8), 8: (0, 9), 9: (0, 10)}
    inserts = {handle: f"B{handle}" for handle in range(2, 11)}
    placed = _place([_row(1, "mtext", "deep")], placements, {}, inserts)
    assert placed["by_sheet"]["Model"] == [_row(1, "mtext", "deep")]
    assert placed["lost"] == []


def test_a_table_without_a_block_is_named_as_a_loss_of_tables() -> None:
    placed = _place([], {5: (0, 6)}, {}, {}, tables=[(5, None)])
    assert placed["lost"] == ["tables"]
    assert placed["by_sheet"] == {} and placed["by_block"] == {}


def test_the_outcomes_of_a_set_of_rows_add_up_to_the_number_of_those_rows() -> None:
    rows = [_row(1, "mtext", "a"), _row(2, "text", "b"), _row(3, "attrib", "c"),
            _row(4, "dimension", "d"), _row(5, "mtext", "e"), _row(6, "text", "")]
    placements = {1: (0, 10), 2: (0, 0), 3: (0, 20), 4: (0, 30), 5: (0, 40), 6: (0, 0)}
    block_names = {10: "BLK_A", 30: None}
    placed = _place(rows, placements, block_names, {20: "BLK_B"})
    # one outcome per row, and the row without text is the outcome that says so
    assert sum(placed["counts"].values()) == len(rows)
    assert placed["counts"]["no text"] == len([r for r in rows if not any(l.strip() for l in r["lines"])])
    assert set(placed["counts"]) <= {"sheet", "block", "no text"}
