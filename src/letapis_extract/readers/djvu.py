"""djvu reader: the text layer and the outline of a DjVu book, through the programs of DjVuLibre.

DjVuLibre is GPL and is called as programs of its own. A scan without a text layer is not recognized here.
"""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.bookmarks import LONGEST_TITLE, MOST_CHAPTERS, Places, page_lines
from letapis_extract.readers.programs import find_program, need_program, run_program, tail

EXTENSIONS = [".djvu"]

#: How long all the programs together may take on one book; under the deadline of the light lane.
CONVERTER_TIMEOUT_S = 240

_PROGRAMS = ("djvutxt", "djvused")
#: `djvutxt -detail=page` writes one record per page: `()`, `(page x y x y "text")`, or the line `failed`
#: for a page it cannot read, in the place of that page's record, and still ends with success.
_PAGE = re.compile(rb'''^(?:\((?:page[^"]*"((?:[^"\\]|\\.)*)"\s*)?\)|(failed)$)''', re.M)
_TOKEN = re.compile(rb'[()]|"(?:[^"\\]|\\.)*"|[^\s()"]+')
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|.)", re.S)
_ESCAPED = {b"n": b"\n", b"t": b"\t", b"r": b"\r", b"b": b"\b", b"f": b"\f", b"v": b"\v", b"a": b"\a"}


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="djvu",
        extensions=EXTENSIONS,
        version=1,
        resource_class="light",
        build=build_reader,
        warm=need_djvulibre,
    )


def need_djvulibre(path: str | None = None) -> None:
    for name in _PROGRAMS:
        need_program(name, path)


def build_reader(max_file_bytes: int, model_url: str = "", model_name: str = "") -> "DjvuReader":
    return DjvuReader(max_file_bytes)


class _Broken(ValueError):
    """The book cannot be read whole; the words say why."""


def _text(quoted: bytes) -> str:
    """The words of a string as DjVuLibre writes it, without its quotes."""
    def plain(match: re.Match) -> bytes:
        said = match[1]
        return bytes([int(said, 8) & 0xFF]) if said[:1].isdigit() else _ESCAPED.get(said, said)

    return _ESCAPE.sub(plain, quoted).decode("utf-8", "replace")


def _lines(text: str) -> str:
    """Columns, regions and paragraphs are parted by control characters; each parts lines here."""
    rows = (row.rstrip() for row in re.split(r"[\n\v\x1d\x1f]", text))
    return "\n".join(row for row in rows if row)


def _whole_in_length(path: Path) -> bool:
    """A DjVu file says how long it is. A cut one is read by the programs in part and without a word."""
    with path.open("rb") as handle:
        head = handle.read(12)
    return head[:8] == b"AT&TFORM" and path.stat().st_size >= 12 + int.from_bytes(head[8:], "big")


def _nodes(said: bytes) -> list:
    """The nested lists of `print-outline`; a string stays in its quotes."""
    stack: list[list] = [[]]
    for token in _TOKEN.findall(said):
        if token == b"(":
            stack.append([])
        elif token == b")":
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(token)
    return stack[0]


def _outline(said: bytes, ids: dict[str, int], pages: int) -> list[tuple[str, int, int | None]]:
    """Title, level from 1 and page of every entry, in the order of the book."""
    found: list[tuple[str, int, int | None]] = []
    waiting = [(entry, 1) for root in _nodes(said) for entry in reversed(root[1:])]
    while waiting and len(found) <= MOST_CHAPTERS:
        entry, level = waiting.pop()
        title = " ".join(_text(entry[0][1:-1]).split())[:LONGEST_TITLE]
        target = _text(entry[1][1:-1])
        name = target.removeprefix("#")
        page = None
        if target.startswith("#"):
            page = int(name) if name.isdigit() and 0 < int(name) <= pages else ids.get(name)
        if title:
            found.append((title, level, page))
        waiting.extend((child, level + 1) for child in reversed(entry[2:]))
    return found


class DjvuReader:
    """read(path, workdir): the pages of the text layer; `search_path` is where the programs are looked for."""

    def __init__(self, max_file_bytes: int, search_path: str | None = None, budget_s: float = CONVERTER_TIMEOUT_S):
        self.max_file_bytes = max_file_bytes
        self.search_path = search_path
        self.budget_s = budget_s

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"source file not accessible: {type(exc).__name__}: {exc}")
        if size > self.max_file_bytes:
            return Refusal(code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}")
        programs = {name: find_program(name, self.search_path) for name in _PROGRAMS}
        if None in programs.values():
            missing = " and ".join(name for name, found in programs.items() if found is None)
            return Refusal(code="needs_runtime_unavailable", message=f"no program {missing} on this machine; file not read")
        try:
            if not _whole_in_length(path):
                raise _Broken("not a DjVu file, or a cut one")
            return self._book(path.absolute(), Path(workdir), programs)
        except _Broken as exc:
            return Refusal(code="corrupt_input", message=f"{path.name}: {exc}")
        except subprocess.TimeoutExpired:
            return Refusal(code="converter_timeout", message=f"DjVuLibre did not answer within {self.budget_s} s on {path.name}")
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 — a book is somebody else's data
            return Refusal(code="corrupt_input", message=f"{path.name}: {type(exc).__name__}: {exc}")

    def _asked(self, command: list[str], into: Path, until: float) -> bytes:
        """What a program says, taken through a file: the text of a book may be long."""
        left = until - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(command, self.budget_s)
        code, complaints = run_program(command, into, left)
        if code != 0:
            last = tail(complaints).strip().splitlines()[-1:] or [f"code {code}"]
            raise _Broken(f"{Path(command[0]).name}: {last[0][:200]}")
        if into.stat().st_size > self.max_file_bytes:
            raise _Broken(f"{Path(command[0]).name} says more than {self.max_file_bytes} bytes")
        return into.read_bytes()

    def _book(self, path: Path, workdir: Path, programs: dict[str, str]) -> ResultFolder | Refusal:
        workdir.mkdir(parents=True, exist_ok=True)
        said, until = workdir / "djvu.txt", time.monotonic() + self.budget_s
        ask = [programs["djvused"], "-u", "-e"]
        pages = int(self._asked([*ask, "n", str(path)], said, until))
        said_by_pages = self._asked([programs["djvutxt"], "-detail=page", str(path)], said, until)
        records = _PAGE.findall(said_by_pages)
        if len(records) != pages:
            raise _Broken(f"{len(records)} pages of text for {pages} pages")
        read = ((number, _lines(_text(record))) for number, (record, _) in enumerate(records, 1))
        texts = {number: text for number, text in read if text}
        damaged = [number for number, (_, failed) in enumerate(records, 1) if failed]
        if not texts and damaged:
            raise _Broken(f"no page with text reads, damaged: {len(damaged)} of {pages}")
        if not texts:
            return Refusal(code="no_text", message=f"{path.name}: nothing to extract — the book has no text layer")
        unread = {number: "no_text" for number in range(1, pages + 1) if number not in texts}
        unread.update(dict.fromkeys(damaged, "corrupt_input"))
        result = ResultFolder(
            markdown="\n\n".join(texts.values()), pages=pages, page_lines=page_lines(texts),
            pages_unread=unread,
        )
        outline = self._asked([*ask, "print-outline", str(path)], said, until)
        listed = self._asked([*ask, "ls", str(path)], said, until).decode("utf-8", "replace")
        try:
            # A line of `ls`: the number of the page, `P`, its size, its name.
            ids = {row[3]: int(row[0]) for row in (line.split(None, 3) for line in listed.splitlines())
                   if len(row) == 4 and row[1] == "P"}
            chapters = _outline(outline, ids, pages)
        except Exception as exc:  # somebody else's data: a broken outline costs the chapters, not the book
            result.chapters_error = f"the outline does not read: {type(exc).__name__}: {exc}"
            return result
        if len(chapters) > MOST_CHAPTERS:
            result.chapters_error = f"over {MOST_CHAPTERS} chapters in the outline"
            return result
        places = Places(texts)
        result.chapters = [{"title": title, "level": level, "page": page, "line": places.line(page, title)}
                           for title, level, page in chapters]
        return result
