"""What reaches fig_N.md: the document's own labels, then the model's reading."""

from __future__ import annotations

import pytest

from letapis_extract.readers.base import Figure, figure_text


@pytest.mark.parametrize(
    ("labels", "md", "expected"),
    [
        ("Scheduler Worker 0", "Flow chart",
         "## Labels in the document\n\nScheduler Worker 0\n\n## Read by the model\n\nFlow chart\n"),
        ("Scheduler Worker 0", "", "## Labels in the document\n\nScheduler Worker 0\n"),
        ("", "Flow chart", "## Read by the model\n\nFlow chart\n"),
        ("", "", ""),
        # A heading the model read stays under the heading that names the model.
        ("", "# Setup\n\nPort\n\n## Menu",
         "## Read by the model\n\n### Setup\n\nPort\n\n#### Menu\n"),
    ],
)
def test_labels_are_lost_or_mixed_with_the_words_of_the_model(labels, md, expected) -> None:
    assert figure_text(Figure(index=1, png=b"", md=md, labels=labels)) == expected
