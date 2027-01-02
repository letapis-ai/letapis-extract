"""A sheet that received text is written, whatever named it.

The library names the active sheet in its own way and the layout rows name the sheets of the
file; when the two disagree, or the rows answer nothing, the labels land under a name the file's
own list does not hold. Such a sheet must not fall out of the answer.

The input is the names as lists — an argument, never a swapped library: every probe here feeds
lists and checks the order that comes out of them.
"""

from __future__ import annotations


def test_a_sheet_that_received_text_is_written_even_when_the_file_named_no_such_sheet() -> None:
    from letapis_extract.readers import dwg

    sheets_to_write = getattr(dwg, "sheets_to_write", None)
    assert sheets_to_write is not None, "the reader decides its sheets inline, so nothing can be asked"
    # the layout rows answered nothing: the model space and the sheet the library called active
    assert sheets_to_write("Model", [], ["Layout1"]) == ["Model", "Layout1"]
    # the sheets of the file keep their order after the model space
    assert sheets_to_write("Model", ["Sheet 1", "Sheet 2"], []) == ["Model", "Sheet 1", "Sheet 2"]
    # a name already held appears once, and a stranger follows the sheets of the file
    assert sheets_to_write("Model", ["Sheet 1"], ["Model", "Sheet 1", "Layout1"]) == [
        "Model", "Sheet 1", "Layout1"]
    # nothing was written anywhere: the file's own sheets are still the answer
    assert sheets_to_write("Model", ["Sheet 1"], []) == ["Model", "Sheet 1"]
