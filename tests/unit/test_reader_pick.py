"""The runner must pick the candidate by the service's own rule."""

from __future__ import annotations

from letapis_extract.readers.registry import pick_candidate


def test_any_candidate_wins_even_when_not_first() -> None:
    candidates = [
        {"reader": "vlm", "when": "text_layer_absent"},
        {"reader": "std", "when": "any"},
    ]
    assert pick_candidate(candidates) == {"reader": "std", "when": "any"}


def test_without_any_the_first_declared_wins() -> None:
    candidates = [{"reader": "a", "when": "x"}, {"reader": "b", "when": "y"}]
    assert pick_candidate(candidates) == {"reader": "a", "when": "x"}


def test_empty_candidates_pick_nothing() -> None:
    assert pick_candidate([]) is None
