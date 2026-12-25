"""What is said to the strong model's node and how its words are read. No I/O here.

The node serves other work first: a picture is sent only where nobody waits because of it.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

# Raised when the wording changes: a kept description answers the wording it was asked with.
PROMPT_VERSION = 1
PROMPT = (
    "This picture was cut out of a document. Write a short text by which a person would find it "
    "with search: what kind of picture it is, what it is about, and what its axes, parts or fields "
    "are (at most 5 sentences). Then list the labels you can read, verbatim. State only what is "
    "visible. Do not describe trends, comparisons, highlights or conclusions. Answer in the "
    "language of the labels."
)
MAX_LABELS_CHARS = 3000
MAX_ANSWER_TOKENS = 4000

# Refusals about the request's right or address, not about the picture in it.
_NODE_REFUSALS = {401, 403, 404, 408, 429}


@dataclass(frozen=True)
class Answer:
    """`described` carries the text. Otherwise whose fault it is: the `picture`'s, the
    `node`'s, or `unsure` — then the node's health decides."""

    kind: str
    text: str = ""
    reason: str = ""


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def why_not_now(status: int | None, body: object, name: str) -> str | None:
    """Why no picture may be sent to the node now, or None when it may."""
    if status != 200 or not isinstance(body, dict):
        return "node_unreachable"
    vision = body.get("vision")
    if not isinstance(vision, dict) or vision.get("enabled") is not True:
        return "no_vision"
    if body.get("model") not in (None, name):
        return "other_model"
    busy, queued, slots = body.get("in_flight"), body.get("queued"), body.get("slots")
    if not _is_count(busy) or not _is_count(queued) or busy > 1 or queued:
        return "node_busy"
    if _is_count(slots) and busy >= slots:
        return "node_busy"
    return None


def pixel_limit(body: object, default: int) -> tuple[int, int]:
    """The most pixels the node takes in one picture, and the step its sides are cut to."""
    vision = body.get("vision") if isinstance(body, dict) else None
    vision = vision if isinstance(vision, dict) else {}
    most, step = vision.get("max_pixels"), vision.get("size_multiple")
    return (
        most if _is_count(most) and most > 0 else default,
        step if _is_count(step) and step > 0 else 1,
    )


def fitting_size(width: int, height: int, most: int, step: int) -> tuple[int, int]:
    """The size to send a picture in: its own when it fits, else the largest that does."""
    if width * height <= most:
        return width, height
    scale = (most / (width * height)) ** 0.5
    short = max(int(min(width, height) * scale) // step * step, step)
    # A strip a step wide is wider than its share: the long side pays for it.
    long = max(min(int(max(width, height) * scale), most // short) // step * step, step)
    return (long, short) if width >= height else (short, long)


def request_body(png: bytes, labels: str, name: str) -> dict:
    text = PROMPT
    if labels:
        text += (
            "\n\nExact labels from the document's own text layer, in no particular order: "
            + labels[:MAX_LABELS_CHARS]
        )
    picture = "data:image/png;base64," + base64.b64encode(png).decode()
    return {
        "model": name,
        "max_tokens": MAX_ANSWER_TOKENS,
        "temperature": 0,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": picture}},
            {"type": "text", "text": text},
        ]}],
    }


def read_answer(status: int | None, body: object, name: str) -> Answer:
    """The answer of `/v1/chat/completions`; status None — it never came."""
    if status is None:
        return Answer("unsure", reason="no_answer")
    if status != 200:
        if status in _NODE_REFUSALS:
            return Answer("node", reason=f"refused:{status}")
        kind = "picture" if 400 <= status < 500 else "unsure"
        return Answer(kind, reason=f"refused:{status}")
    if not isinstance(body, dict):
        return Answer("unsure", reason="unreadable")
    if body.get("model") != name:
        return Answer("node", reason="other_model")
    try:
        choice = body["choices"][0]
        text, finish = choice["message"]["content"], choice.get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        return Answer("picture", reason="unreadable")
    if finish == "length":
        return Answer("picture", reason="cut_short")
    if not isinstance(text, str) or not text.strip():
        return Answer("picture", reason="empty")
    # Half of a surrogate pair is legal in JSON and cannot be written to a file.
    return Answer("described", text=text.strip().encode("utf-8", "replace").decode("utf-8"))
