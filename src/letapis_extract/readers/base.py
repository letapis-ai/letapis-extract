"""Reader types: manifest, result, refusal.

The reader knows nothing about the service's transport: read(path, workdir)
does not know whether the two sides are bound by HTTP, a file or a queue.
Types live here so that tasks/ may import readers without importing the core.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel


class ReaderManifest(BaseModel):
    """Module declaration; extensions are the source of truth for the ext→reader map."""

    name: str
    extensions: list[str]
    version: int  # raised by the author when the output changes: files read before are read again
    # light | heavy_vlm. heavy_vlm: the reader calls a model server —
    # the executor runs one heavy task at a time so calls queue behind each other
    # instead of piling onto the server.
    resource_class: str
    options: dict = {}
    content_rule: str = "any"  # any | text_layer_present | text_layer_absent
    # A spare reader acts only for the extensions the config gives it by name.
    spare: bool = False
    model: dict | None = None  # {model, runtime}; None when no model
    protocol_version: int = 1
    # The declaration carries the way to build the reader.
    # Contract: build(*, max_file_bytes: int, model_url: str = "",
    # model_name: str = "") -> Reader. The service calls it with those keyword
    # numbers at discovery and per task (the model pair from the settings), and
    # never learns the reader's name; a factory with another signature is
    # unavailable, not a crash at the first task. A factory that also names
    # `deadline_s` or `memory_mb` is given the limits of one reading process.
    # None — declared, not buildable.
    build: Callable[..., object] | None = None
    # Optional startup warm-up, contract: warm() -> None, called once per
    # available reader at discovery, in the startup thread, before any task:
    # the reader's heavy imports land here instead of inside a pool thread,
    # where two readers importing the same package at once can each see the
    # other's half-built modules. A failing warm marks the reader
    # unavailable, the same path a failed build takes. None — nothing to warm.
    warm: Callable[[], object] | None = None
    # Module names the reader needs; checked at discovery with find_spec, so a
    # reader whose dependencies are absent is unavailable, not a crash.
    # Heavy imports inside read() stay the reader's own business.
    requires: list[str] = []


@dataclass
class Figure:
    index: int
    png: bytes
    md: str  # what a model read off the picture; empty until the figure pass
    labels: str = ""  # words the document itself carries inside the picture


_LABELS_TITLE = "Labels in the document"


def figure_text(figure: Figure) -> str:
    """The content of fig_N.md: the document's exact words first, a model's reading after."""
    parts = [
        f"## {title}\n\n{text.strip()}\n"
        for title, text in (
            (_LABELS_TITLE, figure.labels),
            # A heading inside the picture goes below the one that names the model.
            ("Read by the model", re.sub(r"^(?=#{1,4} )", "##", figure.md, flags=re.M)),
        )
        if text.strip()
    ]
    return "\n".join(parts)


def labels_in(text: str) -> str:
    """The document's own words back out of a fig_N.md; they stand on one line."""
    head = f"## {_LABELS_TITLE}\n\n"
    return text.removeprefix(head).split("\n", 1)[0] if text.startswith(head) else ""


@dataclass
class ResultFolder:
    """The result shape: index.md content plus figures (fig_N.png + fig_N.md)."""

    markdown: str
    figures: list[Figure] = field(default_factory=list)
    # The same reading for a picture inside a document: only what the reader vouches
    # for. None — `markdown` serves there as well.
    figure_markdown: str | None = None
    # How many pages the file has; None — the format has none, or the reader does not say.
    pages: int | None = None
    # {title, level, page, line of `markdown`}, all from 1; [] — the file has none, None — not looked at or failed.
    chapters: list[dict] | None = None
    chapters_error: str | None = None
    # Chapters the reader found by itself in a file that has none of its own: `level` may be None, `by` says how.
    # None — not looked for; [] — `chapters_found_quiet` says why there are none.
    chapters_found: list[dict] | None = None
    chapters_found_quiet: str | None = None
    # Page from 1 -> its first line of `markdown`, from 1; a page without text is not there.
    page_lines: dict[int, int] = field(default_factory=dict)
    # Pages that gave no text: number from 1 -> reason code; `empty` — blank, or its contents are lost.
    pages_unread: dict[int, str] = field(default_factory=dict)
    # Large pictures the reader did not take: page number from 1, or 0 for an unknown page -> how many.
    pictures_left: dict[int, int] = field(default_factory=dict)
    # Kinds of text a decoder failure lost, in words a reader understands; empty — nothing lost.
    text_lost: list[str] = field(default_factory=list)


@dataclass
class Refusal:
    """Normal refusal: unsupported_ext | too_big | needs_runtime_unavailable |
    corrupt_input | no_text | converter_timeout."""

    code: str
    message: str = ""
    # A failed model request: "page" — the model answered, but the answer is unusable;
    # "server" — no usable answer. Empty for every other refusal.
    fault: str = ""


class ReaderReplaced(Exception):
    """Other code of the reader lies on the disk than this worker knows and named in /health.

    No word about the file: it goes back to the queue, and the worker leaves for one that knows that code.
    """


class Reader(Protocol):
    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal: ...

    # Optional, heavy readers only: `deadline_s(path) -> float | None` — the seconds
    # this file may take to read; the service falls back to its setting without it.