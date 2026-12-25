"""The measure: normalized content containment of ground-truth items.

Ground truth is a markdown file; the reader output is a markdown string. Both
sides lose their dressing (images, link URLs, markdown symbols) and are
compared as token sequences. Every ground-truth line, and every cell of a
table row, counts as one item. Two rules keep the count honest:

- a match consumes the output tokens it was found on, so a ground-truth line
  repeated N times needs N occurrences in the output;
- a short item (at most SHORT_ITEM_MAX_TOKENS tokens) counts only when it is
  a whole line or a whole cell of the output — one- and two-word fragments
  occur by chance inside sentences, while runs of three or more words rarely
  do, so longer items keep plain containment.

Case and accent shape are folded (NFC, lowercase); diacritics themselves are
kept — «importētajām» and «importētajam» stay different items.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

DEFAULT_THRESHOLD = 0.95
SHORT_ITEM_MAX_TOKENS = 2

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>\n]+>")
_RULE_ROW_RE = re.compile(r"^[\s|:\-]+$")


@dataclass
class CompareResult:
    """One file's verdict: share of ground-truth items found, and what is missing."""

    counted: bool
    ratio: float
    matched: int
    total: int
    missing: list[str] = field(default_factory=list)
    skipped: bool = False  # ground truth carries no items — out of the denominator


def _clean(text: str) -> str:
    """Drop markdown dressing that differs between serializers, keep the words."""
    text = _IMAGE_RE.sub(" ", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    return unicodedata.normalize("NFC", text).lower()


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(_clean(text))


def _items(markdown: str) -> list[str]:
    """Ground-truth items: table cells row by row, otherwise whole lines."""
    items: list[str] = []
    for line in markdown.splitlines():
        stripped = line.strip()
        if not stripped or _RULE_ROW_RE.match(stripped):
            continue
        if "|" in stripped:
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            cells = [cell for cell in cells if _tokens(cell)]
            if cells:
                items.extend(cells)
                continue
        if _tokens(stripped):
            items.append(stripped)
    return items


def _output_spans(text: str) -> tuple[list[str], list[tuple[int, int]]]:
    """Flat output tokens plus the token ranges of every whole line and cell.

    Cells are located by splitting each cleaned line on its pipes; when the
    segment tokens do not tile the line exactly (cleaning joined something
    across a pipe), the line keeps its whole-line span only.
    """
    flat: list[str] = []
    spans: list[tuple[int, int]] = []
    for line in text.splitlines():
        cleaned = _clean(line)
        start = len(flat)
        flat.extend(_TOKEN_RE.findall(cleaned))
        end = len(flat)
        if end > start:
            spans.append((start, end))
            if "|" in cleaned:
                position = start
                cell_spans: list[tuple[int, int]] = []
                for segment in cleaned.split("|"):
                    size = len(_TOKEN_RE.findall(segment))
                    if size:
                        cell_spans.append((position, position + size))
                    position += size
                if position == end:
                    spans.extend(cell_spans)
    return flat, spans


def _find(
    flat: list[str],
    used: list[bool],
    spans: list[tuple[int, int]],
    needle: list[str],
) -> tuple[int, int] | None:
    """First free span the needle fits: a whole line or cell when short, any window otherwise."""
    size = len(needle)
    candidates = spans if size <= SHORT_ITEM_MAX_TOKENS else (
        (start, start + size) for start in range(len(flat) - size + 1)
    )
    for start, end in candidates:
        if end - start != size:
            continue
        if any(used[start:end]):
            continue
        if flat[start:end] == needle:
            return start, end
    return None


def compare_texts(
    groundtruth: str, output: str, threshold: float = DEFAULT_THRESHOLD
) -> CompareResult:
    """Compare one file: ground-truth markdown against the reader's output."""
    items = _items(groundtruth)
    if not items:
        return CompareResult(
            counted=False, ratio=0.0, matched=0, total=0, skipped=True
        )
    flat, spans = _output_spans(output)
    used = [False] * len(flat)
    matched = 0
    missing: list[str] = []
    for item in items:
        found = _find(flat, used, spans, _tokens(item))
        if found is None:
            missing.append(item)
            continue
        matched += 1
        for position in range(found[0], found[1]):
            used[position] = True
    ratio = matched / len(items)
    counted = ratio >= threshold - 1e-9
    return CompareResult(
        counted=counted, ratio=ratio, matched=matched, total=len(items), missing=missing
    )