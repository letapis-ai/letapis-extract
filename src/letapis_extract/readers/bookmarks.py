"""The chapters of a PDF: its own bookmarks, each with its place in the text that was read.

A bookmark points at a page. The line is found by the title among the lines of that page; a
title that is not there leads to the first line of the page. A table of contents is somebody
else's data: what is over the limits here is refused whole, and a title alone is cut.
"""

from __future__ import annotations

import ctypes
import re
import sys
from bisect import bisect_right
from collections.abc import Iterator

#: A heading may be broken over this many lines.
SPREAD = 5
#: Letters and figures beside the title in the line of a heading, its number as a rule; a sentence has more.
MOST_BESIDE = 4
MOST_CHAPTERS = 5000
LONGEST_TITLE = 500
MOST_LETTERS = 500_000


class TooMuch(ValueError):
    """The table of contents is over a limit."""


def chapters(document, texts: dict[int, str]) -> list[dict]:
    """Title, level from 1, page from 1 and line of every bookmark, in the order of the file.

    `texts` holds the text of each page that has any, by number. No page — the bookmark has no target here.
    """
    places = Places(texts)
    nameless: list[int] = []  # levels of the bookmarks above that have no title and are left out
    found, letters = [], 0
    for bookmark in document.get_toc(max_depth=sys.maxsize):
        level = bookmark.level + 1
        while nameless and nameless[-1] >= level:
            nameless.pop()
        title = _title(bookmark)
        if not title:
            nameless.append(level)
            continue
        letters += len(title)
        if len(found) == MOST_CHAPTERS or letters > MOST_LETTERS:
            raise TooMuch(f"over {MOST_CHAPTERS} chapters or {MOST_LETTERS} letters in their titles")
        page = _page(bookmark, len(document))
        found.append({"title": title, "level": level - len(nameless), "page": page, "line": places.line(page, title)})
    return found


def page_lines(texts: dict[int, str]) -> dict[int, int]:
    """The line of the result each page begins on, from 1; the pages stand in it with one empty line between them."""
    begins, line = {}, 1
    for number, text in texts.items():
        begins[number] = line
        line += text.count("\n") + 2
    return begins


class Places:
    """Where the headings stand in the result, asked for in the order of the document."""

    def __init__(self, texts: dict[int, str]):
        self._texts = texts
        self._begins = page_lines(texts)
        self._pages: dict[int, Lines] = {}
        self._after: dict[int, int] = {}  # where the search goes on for the next title of the same page

    def line(self, page: int | None, *titles: str) -> int | None:
        """The line of the first of the titles that is met, all of them of one heading, or the first line of the
        page without it; None when the page has no text."""
        begin = self._begins.get(page)
        if begin is None:
            return None
        if page not in self._pages:
            self._pages[page] = Lines(self._texts[page])
        start = self._after.get(page, 0)
        row = next((row for t in titles if (row := self._pages[page].heading(t, start)) is not None), None)
        if row is None:
            return begin
        self._after[page] = row + 1
        return begin + row


def _title(bookmark) -> str:
    # The library's own get_title refuses a title with half a character in it.
    import pypdfium2.raw as raw

    size = raw.FPDFBookmark_GetTitle(bookmark, None, 0)
    buffer = ctypes.create_string_buffer(size)
    raw.FPDFBookmark_GetTitle(bookmark, buffer, size)
    title = buffer.raw[: max(size - 2, 0)].decode("utf-16-le", "replace").strip()
    return title if len(title) <= LONGEST_TITLE else title[: LONGEST_TITLE - 1] + "\u2026"


def _page(bookmark, count: int) -> int | None:
    """The page of this file the bookmark leads to; None when it leads nowhere or into another file."""
    import pypdfium2.raw as raw

    action = raw.FPDFBookmark_GetAction(bookmark)
    if action and raw.FPDFAction_GetType(action) in (raw.PDFACTION_REMOTEGOTO, raw.PDFACTION_EMBEDDEDGOTO):
        return None
    target = bookmark.get_dest()
    index = target.get_index() if target is not None else None
    return index + 1 if index is not None and index < count else None


def flat(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).lower()


def _whole(title: str) -> re.Pattern:
    """The title as words of their own: not `C1` in `PIC1101`; a number may touch a word, as in `1.3Pins`."""
    edge = lambda sign: r"\d" if sign.isdigit() else r"[^\W\d_]"  # noqa: E731
    between = r"[\W_]*".join(map(re.escape, title))
    return re.compile(f"(?<!{edge(title[0])}){between}(?!{edge(title[-1])})", re.I)


class Lines:
    """The lines of a page or of a book, searched as one string: a page may have thousands, and as many bookmarks."""

    def __init__(self, text: str):
        self._raw = text.split("\n")
        rows = self._rows = [flat(row) for row in self._raw]
        self._parted = "\n" + "\n".join(rows) + "\n"
        self._joined = "".join(rows)
        self._in_parted, self._in_joined = [], []  # where each row begins
        at_parted, at_joined = 1, 0
        for row in rows:
            self._in_parted.append(at_parted)
            self._in_joined.append(at_joined)
            at_parted += len(row) + 1
            at_joined += len(row)

    def heading(self, title: str, start: int) -> int | None:
        """The row the title stands on: alone, else with little beside it, else at the beginning of a few.
        Of several, the first from `start` on, else the first of all."""
        cut = len(title) == LONGEST_TITLE
        title = flat(title)
        if not title:
            return None
        for rows in (self.alone(title), self.with_little(title), self._begins(title, cut)):
            first = None
            for row in rows:
                if row >= start:
                    return row
                first = row if first is None else first
            if first is not None:
                return first
        return None

    def alone(self, title: str) -> Iterator[int]:
        at = self._parted.find(f"\n{title}\n")
        while at >= 0:
            yield bisect_right(self._in_parted, at + 1) - 1
            at = self._parted.find(f"\n{title}\n", at + 1)

    def with_little(self, title: str) -> Iterator[int]:
        whole, at = _whole(title), self._parted.find(title)
        while at >= 0:
            row = bisect_right(self._in_parted, at) - 1
            if len(self._rows[row]) - len(title) <= MOST_BESIDE and whole.search(self._raw[row]):
                yield row
            at = self._parted.find(title, self._in_parted[row] + len(self._rows[row]))

    def _begins(self, title: str, cut: bool) -> Iterator[int]:
        whole, at = _whole(title), self._joined.find(title)
        while at >= 0:
            row = bisect_right(self._in_joined, at) - 1
            last = bisect_right(self._in_joined, at + len(title) - 1) - 1
            if self._in_joined[row] == at and len(self._rows[row]) > 2 and last - row < SPREAD:
                shown = "\n".join(self._raw[row:last + 1])
                found = whole.search(shown)
                # Text may go on behind a heading in its line, with a capital; a small letter goes on with a sentence.
                if cut or found and not next(filter(str.isalnum, shown[found.end():]), "").islower():
                    yield row
            at = self._joined.find(title, at + 1)
