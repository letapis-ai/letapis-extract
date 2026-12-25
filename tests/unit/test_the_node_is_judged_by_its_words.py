"""What the model's node says before a picture is sent to it, and what its answer is worth.

Heads work on the same node: a picture goes only where nobody is kept waiting by it.
"""

from __future__ import annotations

import pytest

NAME = "strong-35b"
FREE = {"status": "ok", "model": NAME, "slots": 2, "in_flight": 0, "queued": 0, "vision": {"enabled": True}}


@pytest.mark.parametrize(
    ("status", "change", "reason"),
    [
        (200, {}, None),
        (200, {"in_flight": 1}, None),
        (200, {"in_flight": 2}, "node_busy"),
        (200, {"in_flight": 1, "queued": 1}, "node_busy"),
        (200, {"in_flight": 1, "slots": 1}, "node_busy"),
        (200, {"queued": None}, "node_busy"),  # not known is not free
        (200, {"in_flight": "0"}, "node_busy"),
        (200, {"vision": {"enabled": False}}, "no_vision"),
        (200, {"vision": None}, "no_vision"),
        (200, {"model": "another"}, "other_model"),
        (200, {"model": None}, None),  # a node need not name its model here: the answer does
        (503, {}, "node_unreachable"),
        (None, {}, "node_unreachable"),
    ],
)
def test_a_picture_is_sent_to_a_node_that_is_not_free(status, change: dict, reason) -> None:
    from letapis_extract.tasks.strong_model import why_not_now

    assert why_not_now(status, {**FREE, **change}, NAME) == reason


def test_a_body_that_is_no_object_is_taken_for_a_free_node() -> None:
    from letapis_extract.tasks.strong_model import why_not_now

    assert why_not_now(200, None, NAME) == "node_unreachable"


def _body(text, finish="stop", model=NAME) -> dict:
    return {"model": model, "choices": [{"finish_reason": finish, "message": {"content": text}}]}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, _body(" A line chart. \n"), ("described", "A line chart.")),
        (200, _body("A line chart.", model="another"), ("node", "other_model")),
        (200, _body("A line chart.", model=None), ("node", "other_model")),
        (200, _body(""), ("picture", "empty")),
        (200, _body(None), ("picture", "empty")),
        (200, _body("A line ch", finish="length"), ("picture", "cut_short")),
        (200, {"model": NAME, "choices": []}, ("picture", "unreadable")),
        (200, None, ("unsure", "unreadable")),
        (400, None, ("picture", "refused:400")),
        (413, None, ("picture", "refused:413")),
        (401, None, ("node", "refused:401")),
        (404, None, ("node", "refused:404")),  # no such model or address, whatever the picture
        (429, None, ("node", "refused:429")),
        (500, None, ("unsure", "refused:500")),
        (None, None, ("unsure", "no_answer")),
    ],
)
def test_the_answer_is_blamed_on_the_wrong_side(status, body, expected) -> None:
    from letapis_extract.tasks.strong_model import read_answer

    answer = read_answer(status, body, NAME)
    assert (answer.kind, answer.text if answer.kind == "described" else answer.reason) == expected


def test_a_request_loses_the_words_of_the_document() -> None:
    from letapis_extract.tasks.strong_model import request_body

    body = request_body(b"png", "Volts Amperes", NAME)
    picture, text = body["messages"][0]["content"]
    assert body["model"] == NAME
    assert picture["image_url"]["url"] == "data:image/png;base64,cG5n"
    assert "Volts Amperes" in text["text"]
    assert "Volts" not in request_body(b"png", "", NAME)["messages"][0]["content"][1]["text"]


@pytest.mark.parametrize(
    ("vision", "limit"),
    [
        ({"max_pixels": 100, "size_multiple": 32}, (100, 32)),
        ({"enabled": True}, (9, 1)),
        ({"max_pixels": 0, "size_multiple": "32"}, (9, 1)),
        (None, (9, 1)),
    ],
)
def test_the_limit_the_node_names_is_passed_over(vision, limit) -> None:
    from letapis_extract.tasks.strong_model import pixel_limit

    assert pixel_limit({"vision": vision}, 9) == limit


@pytest.mark.parametrize(
    "size", [(4000, 3000), (3000, 4000), (200_000, 20), (20, 200_000), (1921, 1920)]
)
def test_a_shrunk_picture_is_still_over_the_limit(size: tuple[int, int]) -> None:
    from letapis_extract.tasks.strong_model import fitting_size

    width, height = fitting_size(*size, 3_686_400, 32)
    assert width * height <= 3_686_400
    assert (width % 32, height % 32) == (0, 0)
    assert width * height > 3_686_400 * 0.9
    assert fitting_size(1920, 1920, 3_686_400, 32) == (1920, 1920)
    assert fitting_size(101, 7, 3_686_400, 32) == (101, 7)
