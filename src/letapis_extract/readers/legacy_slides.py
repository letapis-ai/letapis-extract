"""legacy_slides reader: .ppt of PowerPoint 97-2003, by the MS-PPT specification.

Every save may append records and leave the former ones in the stream, so the file is not read through
from its beginning: the live objects are found by the persist directory (MS-PPT 2.1.2), and only they
are told. Master slides are left alone, their words are the template's. Pictures are counted, not read.
"""

from __future__ import annotations

import io
import logging
import struct
from collections.abc import Iterator
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.legacy_office import ZIP_MAGIC, _read_as_modern

log = logging.getLogger(__name__)

EXTENSIONS = [".ppt"]

#: CurrentUserAtom.headerToken of an encrypted presentation.
_ENCRYPTED = 0xF3D1C4DF

_HEADER_FOOTER = 0x0FD9
_SLIDE_PERSIST = 0x03F3
_NOTES_ATOM = 0x03F1
_SLIDE_LISTS = 0x0FF0
_COMMENT = 0x2EE0
_TEXT_HEADER = 0x0F9F
_UNICODE, _BYTES, _STRING = 0x0FA0, 0x0FA8, 0x0FBA
#: Instances of a SlideListWithText: the slides, their notes. Masters have their own.
_SLIDES, _NOTES = 0, 2
_TITLES = (0, 6)
#: Record types of OfficeArtBlip, one picture each (MS-ODRAW 2.2.23).
_PICTURES = range(0xF018, 0xF118)
#: A chain of saves longer than this is a loop.
_MOST_SAVES = 10_000


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="legacy_slides",
        extensions=EXTENSIONS,
        version=1,
        resource_class="light",
        requires=["xlrd"],
        build=build_reader,
        warm=warm,
    )


def warm():
    import xlrd.compdoc  # noqa: F401


def build_reader(max_file_bytes: int, model_url: str = "", model_name: str = "") -> "LegacySlidesReader":
    return LegacySlidesReader(max_file_bytes)


class _Broken(ValueError):
    """The file is not a presentation that can be read; the words say why."""


def _records(data: bytes, at: int = 0) -> Iterator[tuple[int, int, int, bytes]]:
    """(version, instance, type, body) of the records standing one after another."""
    while at + 8 <= len(data):
        first, kind, size = struct.unpack_from("<HHI", data, at)
        if size > len(data) - at - 8:
            raise _Broken("a record is longer than what holds it")
        yield first & 0xF, first >> 4, kind, data[at + 8:at + 8 + size]
        at += 8 + size


def _inside(data: bytes, spare_the_broken: bool = False) -> Iterator[tuple[int, int, bytes]]:
    """(instance, type, body) of every record under `data`, containers before what they hold.

    `spare_the_broken` ends a broken container quietly, for the document: its lists of the slides stand
    beside, and a slide is read strictly. A broken record straight under `data` is never spared.
    """
    stack = [_records(data)]
    while stack:
        try:
            record = next(stack[-1], None)
        except _Broken:
            if not spare_the_broken or len(stack) == 1:
                raise
            record = None
        if record is None:
            stack.pop()
            continue
        version, instance, kind, body = record
        yield instance, kind, body
        if version == 0xF:
            stack.append(_records(body))


def _at(stream: bytes, offset: int) -> bytes:
    record = next(_records(stream, offset), None)
    if record is None:
        raise _Broken("a record is named past the end of the stream")
    return record[3]


def _live(user: bytes, stream: bytes) -> tuple[dict[int, int], int]:
    """The persist directory, the newest save first, and the number of the document in it."""
    _size, token, offset = struct.unpack_from("<III", user, 8)
    if token == _ENCRYPTED:
        raise _Broken("protected, the presentation is encrypted")
    places: dict[int, int] = {}
    document = None
    for _ in range(_MOST_SAVES):
        edit = _at(stream, offset)
        offset, directory, number = struct.unpack_from("<III", edit, 8)
        document = number if document is None else document
        entries, at = _at(stream, directory), 0
        while at + 4 <= len(entries):
            head = struct.unpack_from("<I", entries, at)[0]
            first, count = head & 0xFFFFF, head >> 20
            for step, place in enumerate(struct.unpack_from(f"<{count}I", entries, at + 4)):
                places.setdefault(first + step, place)
            at += 4 + 4 * count
        if not offset:
            return places, document
    raise _Broken("the chain of saves does not end")


def _words(kind: int, body: bytes) -> str:
    """The text of an atom; bytes are the low halves of UTF-16. `*` alone stands for a number of a page."""
    said = body.decode("latin-1" if kind == _BYTES else "utf-16-le", "replace")
    rows = (" ".join(row.split()) for row in said.replace("\r", "\n").replace("\x0b", "\n").split("\n"))
    return "\n".join(row for row in rows if row and row != "*")


def _texts(data: bytes) -> list[str]:
    """What a slide or a page of notes says: its text boxes, its own header and footer, its comments."""
    said = []
    for _, kind, body in _inside(data):
        if kind in (_UNICODE, _BYTES):
            said.append(_words(kind, body))
        elif kind in (_HEADER_FOOTER, _COMMENT):
            # Of the strings of a comment the second one is its text; of a header and footer all are.
            said += [_words(_STRING, part) for _, instance, inner, part in _records(body)
                     if inner == _STRING and (kind == _HEADER_FOOTER or instance == 1)]
    return said


def _listed(document: bytes) -> dict[int, list[tuple[int, int, list[str]]]]:
    """By list: (persist number, slide identifier, the texts of its placeholders), in the order of the show."""
    lists: dict[int, list] = {_SLIDES: [], _NOTES: []}
    for instance, kind, body in _inside(document, spare_the_broken=True):
        if kind != _SLIDE_LISTS or instance not in lists:
            continue
        title = False
        for _, _, inner, part in _records(body):
            if inner == _SLIDE_PERSIST:
                number, _flags, _count, identifier = struct.unpack_from("<IIiI", part)
                lists[instance].append((number, identifier, []))
            elif inner == _TEXT_HEADER:
                title = struct.unpack_from("<I", part)[0] in _TITLES
            elif inner in (_UNICODE, _BYTES) and lists[instance] and (words := _words(inner, part)):
                lists[instance][-1][2].append(f"# {words}" if title else words)
    return lists


def _markdown(user: bytes, stream: bytes) -> str:
    places, number = _live(user, stream)
    if number not in places:
        raise _Broken("the document is not among the live objects")
    document = _at(stream, places[number])
    lists = _listed(document)
    notes: dict[int, list[str]] = {}
    for persist, _identifier, listed in lists[_NOTES]:
        if persist not in places:
            continue
        page = _at(stream, places[persist])
        slide = next((struct.unpack_from("<I", body)[0] for _, kind, body in _inside(page) if kind == _NOTES_ATOM), 0)
        notes[slide] = [*notes.get(slide, []), *listed, *_texts(page)]
    parts = []
    for persist, identifier, listed in lists[_SLIDES]:
        boxes = _texts(_at(stream, places[persist])) if persist in places else []
        parts += [*listed, *boxes]
        if said := [text for text in notes.get(identifier, []) if text]:
            parts += ["## Speaker notes", *said]
    # The header and footer of the whole presentation stand in the document, once.
    for _, kind, body in _inside(document, spare_the_broken=True):
        if kind == _HEADER_FOOTER:
            parts += [_words(_STRING, part) for _, _, inner, part in _records(body) if inner == _STRING]
    return "\n\n".join(part for part in parts if part)


def _pictures(container) -> int:
    """How many pictures the file keeps; a broken stream of pictures costs the count, never the words."""
    found = 0
    try:
        for _, _, kind, _ in _records(container.get_named_stream("Pictures") or b""):
            found += kind in _PICTURES
    except Exception as exc:  # noqa: BLE001 — somebody else's bytes: xlrd fails with its own kinds
        log.warning("the pictures were not counted to the end: %s: %s", type(exc).__name__, exc)
    return found


class LegacySlidesReader:
    """read(path, workdir): slide by slide in the order of the show, each with its notes."""

    def __init__(self, max_file_bytes: int):
        self.max_file_bytes = max_file_bytes

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        import xlrd.compdoc

        path = Path(path)
        try:
            size = path.stat().st_size
            if size > self.max_file_bytes:
                return Refusal(code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}")
            data = path.read_bytes()
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"source file not accessible: {type(exc).__name__}: {exc}")
        if data.startswith(ZIP_MAGIC):
            return _read_as_modern(path, Path(workdir), self.max_file_bytes)
        try:
            container = xlrd.compdoc.CompDoc(data, logfile=io.StringIO())
            user, stream = (container.get_named_stream(name) for name in ("Current User", "PowerPoint Document"))
            if not user or not stream:
                raise _Broken("no presentation inside")
            markdown = _markdown(user, stream)
            pictures = _pictures(container)
        except _Broken as exc:
            return Refusal(code="corrupt_input", message=f"{path.name}: {exc}")
        except Exception as exc:  # noqa: BLE001 — somebody else's bytes: struct, xlrd and their kinds
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
        if not markdown:
            return Refusal(code="no_text", message=f"{path.name}: the slides have no text")
        return ResultFolder(markdown=markdown, pictures_left={0: pictures} if pictures else {})
