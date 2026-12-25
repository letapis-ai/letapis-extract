"""A picture nobody can read must not be asked about forever, nor given up at once."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _fail(record, reason: str, now: float):
    from letapis_extract.tasks.picture_store import after_failure

    return after_failure(record, reason, now, attempts=3, pause_s=600)


@pytest.mark.parametrize(("last", "outcome"), [("empty", "no_text"), ("cut_short", "error"), ("refused:400", "error")])
def test_the_third_failure_leaves_the_picture_waiting(last: str, outcome: str) -> None:
    from letapis_extract.tasks.picture_store import is_due

    first = _fail(None, "no_answer", 1000.0)
    assert (is_due(None, 0), is_due(first, 1599), is_due(first, 1600)) == (True, False, True)
    second = _fail(first, "no_answer", 1600.0)
    assert is_due(second, 2200)
    third = _fail(second, last, 2200.0)
    assert (third["outcome"], third["reason"]) == (outcome, last)
    assert not is_due(third, 10**9)


@pytest.mark.parametrize(
    "change", [{"png": b"other"}, {"labels": "Amperes"}, {"model": "other"}, {"png": b"pn", "labels": "gVolts"}]
)
def test_another_question_gets_the_kept_answer(change: dict) -> None:
    from letapis_extract.tasks.picture_store import key_of

    asked = {"png": b"png", "labels": "Volts", "model": "strong"}
    assert key_of(**asked) == key_of(**asked)
    assert key_of(**asked) != key_of(**{**asked, **change})


@pytest.mark.parametrize("md", ["Flow chart\n\n## Read by the model\n\nx", ""])
@pytest.mark.parametrize("labels", ["Scheduler Worker 0", ""])
def test_the_words_of_the_document_come_back_changed(labels: str, md: str) -> None:
    from letapis_extract.readers.base import Figure, figure_text, labels_in

    assert labels_in(figure_text(Figure(index=1, png=b"", md=md, labels=labels))) == labels


@pytest.mark.parametrize(
    ("spoiled", "kept"),
    [({"not_before": "1230.0", "attempts": "2"}, (1230.0, 2)), ({"text": 7}, None), ({"at": "noon"}, None)],
)
def test_a_record_spoiled_on_the_disk_is_worked_by_as_it_is(tmp_path: Path, spoiled: dict, kept: tuple | None) -> None:
    from letapis_extract.tasks.picture_store import PictureStore

    good = {"outcome": None, "text": "", "reason": "", "attempts": 1, "not_before": 5.0, "at": 5.0}
    (tmp_path / "k.json").write_text(json.dumps({**good, **spoiled}))

    record = PictureStore(tmp_path).get("k")

    assert (record and (record["not_before"], record["attempts"])) == kept


def test_an_edition_that_was_not_laid_leaves_its_half_behind(tmp_path: Path) -> None:
    from letapis_extract.tasks.revisions import lay_revision

    (tmp_path / "result" / "a_folder").mkdir(parents=True)  # neither linked nor copied as a file

    with pytest.raises(OSError):
        lay_revision(tmp_path, 1, {})

    assert [p.name for p in tmp_path.iterdir()] == ["result"]
