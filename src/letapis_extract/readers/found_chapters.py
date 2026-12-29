"""The chapters of a PDF that carries no bookmarks, found without a model.

The printed contents come first: a line of them counts when its title is met again in the book.
What they placed shows in which letters this book sets its headings, and lines in the same letters
give what the contents left out. Without contents the letters alone are believed, and only when
the numbers in them run in order. A false table of contents is worse than none, so a doubtful one
is refused whole, with the reason.
"""

from __future__ import annotations

import ctypes
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass

from letapis_extract.readers.bookmarks import LONGEST_TITLE, MOST_CHAPTERS, MOST_LETTERS, Lines, Places, flat

#: The printed contents are looked for on the first pages.
FIRST_PAGES = 40
FEWEST_ENTRIES = 5
#: Lines at the top and at the bottom of a page among which headers and footers stand.
EDGE = 5
#: A line met on so many pages belongs to the pages and not to the text.
WORN = 5
FEWEST_CHAPTERS = 3

_ENTRY = re.compile(
    r"^(?P<title>.*?[^\W\d_]{2}.*?)[\s.\u2026\u00b7\u2027_]+(?P<label>\d{1,4}|[ivxlIVXL]{1,7}|\d{1,2}-\d{1,3})\s*$"
)
_NUMBER = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})*)\.?\s*(?=\D)")
_STARTS = re.compile(r"^[\W_]*(\d|[^\W\d_])")
#: `2`, `2.1`, `Chapter 2`, `A.1` at the beginning of a heading.
_COUNTED = re.compile(
    r"^\W*(?:[^\W\d_]+\s+)?(\d{1,2}(?:\.\d{1,2}){0,4}|[A-Z](?:\.\d{1,2}){1,4})(?=[.\s:)]|[^\W\d_a-zA-Z])"
)
_WORD_AND_NUMBER = re.compile(r"^([^\W\d_]+)\.?\s*\d+")
_LABELS = (
    "figure|fig|table|tab|listing|abbildung|abb|tabelle|figur|tabell|figura|tabla|tabella|tableau"
    "|rysunek|rys|tabela|attēls|att|tabula"
    # Escaped: the sources hold no Cyrillic outside the tests.
    "|\u0440\u0438\u0441\u0443\u043d\u043e\u043a|\u0440\u0438\u0441|\u0442\u0430\u0431\u043b\u0438\u0446\u0430|\u0442\u0430\u0431\u043b|\u043b\u0438\u0441\u0442\u0438\u043d\u0433"
    "|그림|표|图|圖|表"
)
#: The line under a picture or over a table; Latvian puts the number first.
_CAPTION = re.compile(
    rf"^\W*(?:(?:{_LABELS})(?![^\W\d_])\.?\s*(?:\d|[A-Z][.-]?\d)"
    r"|\d+(?:[.-]\d+)*\.?\s*(?:attēls|att|tabula|zīm|zīmējums)(?![^\W\d_]))",
    re.I,
)
_BOLD = ("bold", "black", "heavy", "semib", "demi", "medi", "cmbx", "-bd")

#: Height, weight and font: headings of one kind share them.
Style = tuple[int, bool, str]


@dataclass(frozen=True)
class Heading:
    title: str
    page: int
    by: str  # contents | letters


@dataclass(frozen=True)
class Printed:
    """A line of a page as it is printed; the edges count from the lower left corner of the page."""

    text: str
    size: float
    bold: bool
    font: str
    one_font: bool
    left: float
    bottom: float
    right: float
    top: float

    @property
    def style(self) -> Style:
        return round(self.size), self.bold, self.font


@dataclass(frozen=True)
class _Entry:
    title: str
    label: str
    before: str  # the line above, which may hold the beginning of a broken title
    page: int
    row: int  # among the lines of the page that are not empty


def find(document, texts: dict[int, str]) -> tuple[list[dict], str | None]:
    """Title, level, page, line and `by` of every chapter in the order of the text, or none and the reason.

    A level is known by the number of the heading alone; None — there is no number.
    """
    listed, contents = _by_contents(texts)
    printed = {number: _printed(document[number - 1]) for number in texts}
    headings = listed + _in_letters_of(listed, printed, contents) if listed else _by_letters(printed)
    if not headings:
        return [], "no printed contents and no headings numbered in order"
    reason = _doubt(headings)
    return ([], reason) if reason else (_placed(headings, texts), None)


def _doubt(headings: list[Heading]) -> str | None:
    """Why this is no table of contents: a book spreads its chapters over the pages and does not name them alike."""
    if len(headings) < FEWEST_CHAPTERS:
        return f"fewer than {FEWEST_CHAPTERS} headings"
    if len(headings) > MOST_CHAPTERS or sum(len(h.title) for h in headings) > MOST_LETTERS:
        return f"over {MOST_CHAPTERS} headings or {MOST_LETTERS} letters in them"
    if max(Counter(h.page for h in headings).values()) > len(headings) / 2:
        return "over half of the headings stand on one page"
    if len({flat(h.title) for h in headings}) < 0.7 * len(headings):
        return "the headings repeat"
    return None


def _placed(headings: list[Heading], texts: dict[int, str]) -> list[dict]:
    places, found = Places(texts), {}
    for heading in sorted(headings, key=lambda h: h.page):
        title, number = heading.title, _NUMBER.match(heading.title)
        if len(title) > LONGEST_TITLE:
            title = title[: LONGEST_TITLE - 1] + "\u2026"
        line = places.line(heading.page, *_forms(title))
        level = number[1].count(".") + 1 if number else None
        # One heading found in two ways stands on one line.
        found.setdefault((line, flat(title)), {
            "title": title, "level": level, "page": heading.page, "line": line, "by": heading.by})
    return sorted(found.values(), key=lambda c: c["line"])


def _forms(title: str) -> list[str]:
    """The title, and without its number, which may stand apart as in `CHAPTER 1`; a short one proves nothing."""
    bare = _NUMBER.sub("", title)
    return [title, bare] if bare != title and len(flat(bare)) >= 10 else [title]


def _is_caption(title: str) -> bool:
    return _CAPTION.match(title) is not None


def _signature(line: str) -> str:
    """A header or a footer without what changes from page to page."""
    return re.sub(r"[\d\W_]+", "", line).lower()


# --- the printed contents -------------------------------------------------------


def _by_contents(texts: dict[int, str]) -> tuple[list[Heading], set[int]]:
    """The headings the printed contents lead to, and the pages of the contents."""
    listing: dict[int, list[_Entry]] = {}
    for number in (n for n in texts if n <= FIRST_PAGES):
        entries = _entries(texts[number], number)
        lines = len(_filled(texts[number]))
        if len(entries) >= max(FEWEST_ENTRIES, 0.4 * lines) and not _list_of_pictures(entries):
            listing[number] = entries
    if not listing:
        return [], set()
    book = _Book({n: text for n, text in texts.items() if n not in listing})
    furniture = _furniture(texts, listing)
    rows = [_met(e, book) for entries in listing.values() for e in entries if (e.page, e.row) not in furniture]
    shift = _shift(rows)
    headings, last = [], 0
    for entry, pages in rows:
        page = _page_of(entry, pages, shift, book, last)
        if page is not None and not _is_caption(entry.title):
            last = page
            headings.append(Heading(entry.title, page, "contents"))
    return headings, set(listing)


def _filled(text: str) -> list[str]:
    return [line.strip() for line in text.split("\n") if line.strip()]


def _entries(text: str, page: int) -> list[_Entry]:
    entries, before = [], ""
    for row, line in enumerate(_filled(text)):
        match = _ENTRY.match(line)
        if match:
            entries.append(_Entry(match["title"].strip(" .…·"), match["label"], before, page, row))
        before = "" if match else line
    return entries


def _list_of_pictures(entries: list[_Entry]) -> bool:
    """Nearly every line begins with one and the same word and a number, whatever the language."""
    words = Counter(m[1].lower() for e in entries if (m := _WORD_AND_NUMBER.match(e.title)))
    return bool(words) and words.most_common(1)[0][1] >= 0.8 * len(entries)


def _furniture(texts: dict[int, str], listing: dict[int, list[_Entry]]) -> set[tuple[int, int]]:
    """Headers and footers of the contents that look like entries: the page and the row.

    The same words stand in the same place of several pages of the contents, counted from the top or from
    the bottom, and the number beside them goes on with the pages or never changes: `Summary` at the end of
    two chapters has another. An outermost line is judged by the pages of the whole book.
    """
    worn = Counter(s for text in texts.values() for s in {_signature(line) for line in text.split("\n")})
    alike: dict[tuple[int, str], list[_Entry]] = defaultdict(list)
    found = set()
    for number, entries in listing.items():
        rows = len(_filled(texts[number]))
        for entry in entries:
            words = _signature(entry.title)
            if entry.row in (0, rows - 1) and worn[words] >= WORN:
                found.add((number, entry.row))
            if entry.row < EDGE:
                alike[entry.row, words].append(entry)
            if entry.row >= rows - EDGE:
                alike[entry.row - rows, words].append(entry)
    for entries in alike.values():
        steps = Counter((kind, value - e.page) for e in entries for kind, value in [_label(e.label)] if kind)
        labels = Counter(e.label for e in entries)
        for entry in entries:
            kind, value = _label(entry.label)
            # Two pages with one label may be the short contents and the full ones.
            if steps[kind, value - entry.page] > 1 or labels[entry.label] > 2:
                found.add((entry.page, entry.row))
    return found


class _Book:
    """The pages outside the contents as one text: a title is looked for once, and not on every page."""

    def __init__(self, texts: dict[int, str]):
        self.texts = texts
        self._numbers, self._begins, row = list(texts), [], 0
        for text in texts.values():
            self._begins.append(row)
            row += text.count("\n") + 1
        self._lines = Lines("\n".join(texts.values()))
        self._pages: dict[int, Lines] = {}

    def pages_with(self, title: str) -> list[int]:
        """The pages where the title has a line of its own, or one with little beside it."""
        title = flat(title)
        if len(title) < 2:
            return []
        rows = {*self._lines.alone(title), *self._lines.with_little(title)}
        return sorted({self._numbers[bisect_right(self._begins, row) - 1] for row in rows})

    def begins_on(self, title: str, page: int) -> bool:
        """The title broken over lines, or without its number."""
        if page not in self.texts:
            return False
        lines = self._pages.setdefault(page, Lines(self.texts[page]))
        return any(len(flat(t)) >= 10 and lines.heading(t, 0) is not None for t in _forms(title))


def _met(entry: _Entry, book: _Book) -> tuple[_Entry, list[int]]:
    """The entry with its title whole, and the pages where that stands as a heading."""
    whole = _Entry(f"{entry.before} {entry.title}", entry.label, "", entry.page, entry.row)
    if entry.before and entry.title[:1].islower():
        return whole, book.pages_with(whole.title)
    pages = book.pages_with(entry.title)
    if not pages and entry.before and (broken := book.pages_with(whole.title)):
        return whole, broken
    return entry, pages


def _label(label: str) -> tuple[str | None, int]:
    """The kind of numbering and the number: the pages before the body are counted apart, in Roman figures."""
    if label.isdigit():
        return "arabic", int(label)
    if "-" in label:
        return None, 0
    values = [{"i": 1, "v": 5, "x": 10, "l": 50}[c] for c in label.lower()]
    return "roman", sum(-a if a < b else a for a, b in zip(values, [*values[1:], 0], strict=True))


def _shift(rows: list[tuple[_Entry, list[int]]]) -> dict[str, int]:
    """How far the page of the file is from the printed one, by the vote of the entries."""
    votes: dict[str, Counter] = defaultdict(Counter)
    for entry, pages in rows:
        kind, number = _label(entry.label)
        if kind:
            votes[kind].update(page - number for page in pages)
    best = {kind: count.most_common(1)[0] for kind, count in votes.items() if count}
    return {kind: shift for kind, (shift, votes_for) in best.items() if votes_for >= 2}


def _page_of(entry: _Entry, pages: list[int], shift: dict[str, int], book: _Book, last: int) -> int | None:
    kind, number = _label(entry.label)
    if kind not in shift:
        return next((page for page in pages if page >= max(last, entry.page)), None)
    near = [number + shift[kind] + d for d in (0, 1, -1)]
    stands = next((page for page in near if page in pages), None)
    # The label names the page, so a title broken over lines is trusted there.
    return stands if stands is not None else next((page for page in near if book.begins_on(entry.title, page)), None)


# --- the letters ----------------------------------------------------------------


def _printed(page) -> list[Printed]:
    """The lines of a page; three letters of a line are asked, not all."""
    import pypdfium2.raw as raw

    textpage = page.get_textpage()
    try:
        count = textpage.count_chars()
        if count <= 0:
            return []
        buffer = (ctypes.c_ushort * (count + 1))()
        got = raw.FPDFText_GetText(textpage, 0, count, buffer)
        text = bytes(buffer)[: max(got - 1, 0) * 2].decode("utf-16-le", "replace")
        printed, at = [], 0
        for line in text.split("\n"):
            letters = [i for i, sign in enumerate(line) if sign.isalnum()]
            asked = {letters[0], letters[len(letters) // 2], letters[-1]} if letters else ()
            seen = [s for i in sorted(asked) if (s := _letter(textpage, at + i)) is not None]
            at += len(line) + 1
            if seen:
                sizes, bold, fonts, left, bottom, right, top = zip(*seen, strict=True)
                printed.append(Printed(line.strip(), max(sizes), all(bold), fonts[0], len(set(fonts)) == 1,
                                       min(left), min(bottom), max(right), max(top)))
        return printed
    finally:
        textpage.close()


def _letter(textpage, index: int) -> tuple | None:
    import pypdfium2.raw as raw

    char, box = raw.FPDFText_GetCharIndexFromTextIndex(textpage, index), raw.FS_RECTF()
    if char < 0 or not raw.FPDFText_GetLooseCharBox(textpage, char, box):
        return None
    name, flags = ctypes.create_string_buffer(128), ctypes.c_int()
    size = raw.FPDFText_GetFontInfo(textpage, char, name, 128, flags)
    font = name.raw[: max(min(size, 128) - 1, 0)].decode("latin-1").split("+")[-1]
    bold = raw.FPDFText_GetFontWeight(textpage, char) >= 600 or any(word in font.lower() for word in _BOLD)
    return round(abs(box.top - box.bottom), 1), bold, font, box.left, box.bottom, box.right, box.top


def _in_letters_of(listed: list[Heading], printed: dict[int, list[Printed]], contents: set[int]) -> list[Heading]:
    """What stands in the letters of the headings the contents placed, and is not among them."""
    known: dict[int, set[str]] = defaultdict(set)
    for heading in listed:
        known[heading.page].add(flat(heading.title)[-12:])
    more = []
    for items in _styles(printed, contents).values():
        placed = sum(flat(title)[-12:] in known[page] for page, title in items)
        if placed < max(3, 0.5 * len(items)):
            continue
        for page, title in items:
            if page > 1 and not any(flat(title) in tail or tail in flat(title) for tail in known[page]):
                more.append(Heading(title, page, "letters"))
    return more


def _by_letters(printed: dict[int, list[Printed]]) -> list[Heading]:
    listing = {
        number for number, lines in printed.items()
        if number <= FIRST_PAGES and len(lines) >= FEWEST_ENTRIES
        and sum(bool(_ENTRY.match(line.text)) for line in lines) >= 0.4 * len(lines)
    }
    # Large letters alone are warnings and labels as often as chapters.
    return [Heading(title, page, "letters") for items in _styles(printed, listing).values() if _in_order(items)
            for page, title in items]


def _in_order(items: list[tuple[int, str]]) -> bool:
    """Numbers that only grow: 1, 1.1, 1.2, 2. The steps of an instruction begin anew, and do not."""
    numbers = [
        tuple(int(part) if part.isdigit() else 100 + ord(part) for part in match[1].split("."))
        for _, title in items if (match := _COUNTED.match(title))
    ]
    if len(numbers) < max(3, 0.5 * len(items)) or numbers[0][0] > 3:
        return False
    return sum(a < b for a, b in zip(numbers, numbers[1:], strict=False)) >= 0.8 * (len(numbers) - 1)


def _styles(printed: dict[int, list[Printed]], contents: set[int]) -> dict[Style, list[tuple[int, str]]]:
    """The styles whose lines stand as headings do, each with its lines: the page and the title."""
    letters: Counter = Counter()
    for lines in printed.values():
        for line in lines:
            letters[line.style] += len(line.text)
    if not letters:
        return {}
    body = letters.most_common(1)[0][0]
    fit: dict[Style, list[tuple[int, str]]] = defaultdict(list)
    unfit: Counter = Counter()
    for page, style, title, stands in _blocks(printed):
        if page in contents:
            continue
        if not stands:
            unfit[style] += 1
        elif not _is_caption(title):
            fit[style].append((page, title))
    pages = max(printed)
    return {style: items for style, items in fit.items() if _of_headings(style, items, unfit[style], body, pages)}


def _of_headings(style: Style, items: list[tuple[int, str]], unfit: int, body: Style, pages: int) -> bool:
    size, bold, _ = style
    if size < body[0] * 1.12 and not (bold and size >= body[0] - 1 and style != body):
        return False
    words = Counter(m[1].lower() for _, title in items if (m := _WORD_AND_NUMBER.match(title)))
    if words and words.most_common(1)[0][1] > 0.5 * len(items) and size < body[0] * 1.2:
        return False  # captions in a language the list of labels does not know
    if len(items) < 2 or unfit > len(items) or len(items) > 2 * pages:
        return False
    return max(Counter(page for page, _ in items).values()) <= max(3, len(items) / 2)


def _blocks(printed: dict[int, list[Printed]]):
    """The runs of lines in one style: the page, the style, the text, and whether it stands as a heading does."""
    repeated = _repeated(printed)
    for number, lines in printed.items():
        at = 0
        while at < len(lines):
            run = [lines[at]]
            while at + len(run) < len(lines) and _goes_on(run[-1], lines[at + len(run)]):
                run.append(lines[at + len(run)])
            at += len(run)
            text = " ".join(line.text for line in run)
            first = _STARTS.match(text)
            stands = (
                len(run) <= 3 and run[0].one_font
                and first is not None and not first[1].islower()
                and 3 <= len(flat(text)) <= 120
                and not re.search(r"[.,;:\u2026]\s*$|\.{4}|(\. ){4}", text)
                and not any((number, id(line)) in repeated for line in run)
                and all(_alone(line, lines) for line in run)
            )
            yield number, run[0].style, text, stands


def _goes_on(line: Printed, below: Printed) -> bool:
    return line.style == below.style and -0.5 * line.size < line.bottom - below.top < 0.9 * line.size


def _repeated(printed: dict[int, list[Printed]]) -> set[tuple[int, int]]:
    """Headers and footers: the same words at the same height of three pages or more."""
    def place(line: Printed) -> tuple[str, int]:
        return _signature(line.text), round(line.bottom / 6)

    pages = Counter(p for lines in printed.values() for p in {place(line) for line in lines})
    found = set()
    for number, lines in printed.items():
        for line in lines:
            words, height = place(line)
            if sum(pages[words, height + d] for d in (-1, 0, 1)) >= 3:
                found.add((number, id(line)))
    return found


def _alone(line: Printed, lines: list[Printed]) -> bool:
    """Nothing close by in its row: not a cell of a table and not a word of a drawing."""
    for other in lines:
        if other is line or min(other.top, line.top) - max(other.bottom, line.bottom) <= 0.4 * (line.top - line.bottom):
            continue
        if max(other.left - line.right, line.left - other.right) < 2.5 * line.size:
            return False
    return True
