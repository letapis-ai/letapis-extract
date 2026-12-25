"""Which words of a PDF's text layer are fit to be a label of a picture."""

from __future__ import annotations

import pytest

from letapis_extract.readers.pdf import _readable


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("top-\ud835\udc58", "top-\U0001d458"),  # a mathematical k comes as two halves
        ("co\u00adoperate", "co\u00adoperate"),  # a soft hyphen is no broken letter
        ("\uf031\uf032", ""),  # a symbol font's own codes
    ],
)
def test_a_rare_character_is_taken_for_an_unreadable_one(word: str, expected: str) -> None:
    assert _readable(word) == expected
