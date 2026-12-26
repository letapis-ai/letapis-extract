"""Docling 2.159.1 lays the rows of a tall Apple table over one another; here they are kept.

Pages, Numbers and Keynote store a table in portions of 256 rows, and Docling takes the number of
a portion for its first row: https://github.com/docling-project/docling/issues/5635. The module
goes away with the Docling that has the repair.
"""

from __future__ import annotations

from collections.abc import Iterable

from letapis_extract.readers.base import Refusal

#: The only release this repair was tried on.
REPAIRED = "2.159.1"
ROWS_IN_A_PORTION = 256
_PORTION_SIZE_FIELD = 2


def repair(archives, docling: str) -> None:
    """Replace the walk over the portions in Docling's `archives` module, if it is the known one."""
    if docling != REPAIRED:
        return

    def iwa_placements(store, objects):
        container = store.get(archives.STORE_TILES_FIELD, [None])[0]
        if not isinstance(container, bytes):
            return
        portions = archives.safe_fields(container)
        size = portions.get(_PORTION_SIZE_FIELD, [None])[0]
        for entry in portions.get(archives.TILE_LIST_FIELD, []):
            if not isinstance(entry, bytes):
                continue
            fields = archives.safe_fields(entry)
            number = fields.get(archives.TILE_ENTRY_ROW_FIELD, [0])[0]
            reference = fields.get(archives.TILE_ENTRY_TILE_FIELD, [None])[0]
            target = archives.read_reference(reference) if isinstance(reference, bytes) else None
            portion = objects.get(target) if target is not None else None
            if portion is None or portion.message_type != archives.TST_TILE:
                continue
            yield from archives.iwa_tile_placements(portion, _first_row(number, size))

    archives.iwa_placements = iwa_placements


def _first_row(number: object, size: object) -> int:
    """Where a portion begins. Files of 2013 leave the size out, and with one portion it is not needed."""
    if number == 0:
        return 0
    if not isinstance(number, int) or not isinstance(size, int) or size <= 0:
        raise ValueError("a tall table does not say how many rows a portion of it has; "
                         "save the document again in a current Pages, Numbers or Keynote")
    return number * size


def tall_table_refusal(rows: Iterable[int], docling: str) -> Refusal | None:
    """Refuse a table of more than one portion under a Docling nobody has looked at.

    The code is the temporary one: the file is whole, and is read once the program is put right.
    """
    tallest = max(rows, default=0)
    if docling == REPAIRED or tallest <= ROWS_IN_A_PORTION:
        return None
    return Refusal(
        code="needs_runtime_unavailable",
        message=(f"a table of {tallest} rows: Docling {docling} is not known to keep the rows "
                 f"beyond {ROWS_IN_A_PORTION}, only {REPAIRED} is"),
    )
