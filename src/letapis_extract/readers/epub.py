"""epub reader: the parts of a book in the order of its spine, each through Docling's HTML input.

Docling has an EPUB input of its own, but it logs a part it cannot read and goes on, so a protected book
comes out short without a word; and it joins the parts into one page, where a chapter's title is met first
in the printed contents. Reading part by part answers both.
"""

from __future__ import annotations

import io
import logging
import posixpath
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.bookmarks import LONGEST_TITLE, MOST_CHAPTERS, Lines

log = logging.getLogger(__name__)

EXTENSIONS = [".epub"]

#: What holds the text of a book; a part of another kind in the reading order is a picture and the like.
_TEXT_KINDS = {"application/xhtml+xml", "text/html", "text/x-oeb1-document", "application/x-dtbook+xml"}
#: libmobi lays several documents of a KF8 book into one part, and the parser of HTML stops at the end of the first.
_BETWEEN_DOCUMENTS = re.compile(r"(?<=</html>)", re.I)
#: The encoding a part names in its first lines, as XML or as HTML writes it.
_DECLARED = re.compile(rb"""(?:encoding|charset)\s*=\s*["']?\s*([A-Za-z0-9._:-]+)""")

#: A font the book hides from a copier of fonts; the text around it is open.
_FONT_OBFUSCATION = {"http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"}

_NCX = "application/x-dtbncx+xml"


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="epub",
        extensions=EXTENSIONS,
        version=1,
        resource_class="light",
        requires=["docling", "bs4"],
        build=build_reader,
        warm=warm,
    )


def build_reader(max_file_bytes: int, model_url: str = "", model_name: str = "") -> "EpubReader":
    return EpubReader(max_file_bytes)


def _load_runtime():
    """Every third-party import this reader makes, as the office reader gathers its own."""
    from defusedxml import ElementTree
    from docling.backend.epub_backend import _decode_utf8_member_names
    from docling.backend.html_backend import HTMLDocumentBackend  # noqa: F401 - bs4 lands here
    from docling.backend.utils.archive_limits import ArchiveLimitError, ArchiveLimits, check_archive_limits
    from docling.datamodel.backend_options import MsWordBackendOptions
    from docling.datamodel.base_models import DocumentStream, InputFormat
    from docling.document_converter import DocumentConverter

    return SimpleNamespace(
        xml=ElementTree.fromstring,
        utf8_names=_decode_utf8_member_names,
        converter=lambda: DocumentConverter(allowed_formats=[InputFormat.HTML]),
        stream=DocumentStream,
        too_much_unpacked=ArchiveLimitError,
        check_unpacked_size=lambda package: check_archive_limits(
            package, ArchiveLimits.from_options(MsWordBackendOptions())),
    )


def warm():
    _load_runtime()


class _Unreadable(ValueError):
    """The book cannot be read whole; the words say why."""


def _name(element) -> str:
    return element.tag.rpartition("}")[2]


def _all(element, name: str) -> list:
    return [node for node in element.iter() if _name(node) == name]


def _member(base: str, href: str) -> str:
    """The name in the archive of a reference made from a file of `base`."""
    return posixpath.normpath(posixpath.join(base, unquote(href.partition("#")[0])))


def _protected(package: zipfile.ZipFile, xml) -> bool:
    if "META-INF/encryption.xml" not in package.namelist():
        return False
    listed = xml(package.read("META-INF/encryption.xml"))
    return any(method.get("Algorithm") not in _FONT_OBFUSCATION for method in _all(listed, "EncryptionMethod"))


def _lists_contents(nav) -> bool:
    return any(key.endswith("type") and "toc" in value.split() for key, value in nav.attrib.items())


def _is_contents(package: zipfile.ZipFile, part: str, xml) -> bool:
    """A table of contents the package does not mark as one."""
    try:
        return any(map(_lists_contents, _all(xml(package.read(part)), "nav")))
    except Exception:  # what does not parse is not known to be the contents
        return False


def _reading_order(package: zipfile.ZipFile, opf, base: str, items: dict, xml) -> tuple[list[str], int]:
    """The parts that hold text, in the order of the spine, and how many pictures stand there as pages.

    A reference that leads to no file costs nothing when every part of text stands in the order
    anyway; else what it should have named is lost, and the book is refused.
    """
    names = set(package.namelist())
    parts, dangling, skipped, pictures = [], [], 0, 0
    for ref in _all(opf, "itemref"):
        item, seen = items.get(ref.get("idref")), set()
        while item is not None and item.get("media-type") not in _TEXT_KINDS and item.get("fallback") in items.keys() - seen:
            seen.add(item.get("fallback"))
            item = items[item.get("fallback")]
        if item is None or not item.get("href"):
            dangling.append(ref.get("idref"))
        elif item.get("media-type") not in _TEXT_KINDS:
            skipped += 1
            pictures += (item.get("media-type") or "").startswith("image/")
        else:
            parts.append(_found(base, item.get("href"), names))
    if dangling:
        guide = {_found(base, entry.get("href"), names) for entry in _all(opf, "reference")
                 if entry.get("type") == "toc" and entry.get("href")}
        left = {_found(base, item.get("href"), names) for item in items.values()
                if item.get("media-type") in _TEXT_KINDS and item.get("href")
                and "nav" not in (item.get("properties") or "").split()} - set(parts) - guide
        if any(not _is_contents(package, part, xml) for part in left):
            raise _Unreadable(f"the reading order names {dangling[0]!r}, which leads to no file")
    if skipped or dangling:
        log.info("parts of the reading order not read: %d without text, %d leading nowhere", skipped, len(dangling))
    # A part named twice is read once, where it is named first.
    return list(dict.fromkeys(parts)), pictures


def _found(base: str, href: str, names: set[str]) -> str:
    """The member a reference means: its name decoded, or as written when the archive keeps it escaped."""
    decoded = _member(base, href)
    written = posixpath.normpath(posixpath.join(base, href.partition("#")[0]))
    return written if decoded not in names and written in names else decoded


def _package(package: zipfile.ZipFile, xml) -> tuple[list[str], int, list]:
    """The parts in the order of reading, the pictures among its pages, and the files that list the chapters, each with its reader."""
    opf_path = _all(xml(package.read("META-INF/container.xml")), "rootfile")[0].get("full-path")
    if opf_path not in package.namelist():
        opf_path = unquote(opf_path)
    opf = xml(package.read(opf_path))
    base = posixpath.dirname(opf_path)
    items = {item.get("id"): item for item in _all(opf, "item")}
    names = set(package.namelist())
    parts, pictures = _reading_order(package, opf, base, items, xml)
    nav = next((i for i in items.values() if "nav" in (i.get("properties") or "").split()), None)
    ncx = next((i for i in items.values() if i.get("media-type") == _NCX), None)
    listed = [(_found(base, item.get("href"), names), entries) for item, entries in ((nav, _of_nav), (ncx, _of_ncx))
              if item is not None]
    return parts, pictures, listed


def _contents(package: zipfile.ZipFile, listed: list, xml) -> tuple[list | None, str | None]:
    """The chapters of the first list that has any; a broken or endless list costs the chapters, not the book."""
    try:
        for path, entries in listed:
            if path in package.namelist():
                found = entries(xml(package.read(path)), posixpath.dirname(path), set(package.namelist()))
                if len(found) > MOST_CHAPTERS:
                    return None, f"over {MOST_CHAPTERS} chapters in the table of contents"
                if found:
                    return found, None
    except Exception as exc:  # somebody else's data, as the bookmarks of a PDF are
        return None, f"the table of contents does not read: {type(exc).__name__}: {exc}"
    return [], None


def _title(element) -> str:
    return " ".join("".join(element.itertext()).split())[:LONGEST_TITLE]


def _of_nav(root, base: str, names: set[str]) -> list:
    found: list = []

    def walk(node, level: int) -> None:
        for child in node:
            if _name(child) == "a" and child.get("href") and _title(child):
                found.append((_title(child), level, _found(base, child.get("href"), names)))
            walk(child, level + (_name(child) == "ol"))

    for nav in _all(root, "nav"):
        if _lists_contents(nav):
            walk(nav, 0)
    return found


def _of_ncx(root, base: str, names: set[str]) -> list:
    found: list = []

    def walk(node, level: int) -> None:
        for point in (child for child in node if _name(child) == "navPoint"):
            label = next((child for child in point if _name(child) == "navLabel"), None)
            content = next((child for child in point if _name(child) == "content"), None)
            if label is not None and content is not None and _title(label):
                found.append((_title(label), level, _found(base, content.get("src", ""), names)))
            walk(point, level + 1)

    for nav_map in _all(root, "navMap"):
        walk(nav_map, 1)
    return found


def _decoded(raw: bytes) -> str:
    """The words of a part. EPUB asks for UTF-8 or UTF-16; old books declare an encoding of their own."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        declared = _DECLARED.search(raw[:1024])
        if declared is None:
            raise
        return raw.decode(declared[1].decode("ascii"))


def _markdown_of(package: zipfile.ZipFile, part: str, converter, stream) -> tuple[str, int]:
    """The text of a part and how many pictures it holds; they are not read."""
    try:
        raw = package.read(part)
        documents = _BETWEEN_DOCUMENTS.split(_decoded(raw))
    except (KeyError, LookupError, UnicodeError, zipfile.BadZipFile) as exc:
        raise _Unreadable(f"the part {part} cannot be read: {type(exc).__name__}") from exc
    texts, pictures = [], 0
    for document in filter(str.strip, documents):
        # With its mark, so that the parser of HTML does not go by what the part declares.
        source = stream(name="part.html", stream=io.BytesIO(document.encode("utf-8-sig")))
        try:
            result = converter.convert(source)
        except (ImportError, OSError):
            raise
        except Exception as exc:  # docling's exception hierarchy is not the contract
            raise _Unreadable(f"the part {part} cannot be read: {type(exc).__name__}: {exc}") from exc
        if result.errors:  # a partial success comes back without an exception, short of its text
            raise _Unreadable(f"the part {part} is read only in part: {result.errors[0].error_message[:200]}")
        pictures += len(result.document.pictures)
        texts.append(result.document.export_to_markdown(
            escape_html=False, escape_underscores=False, image_placeholder="").strip())
    return "\n\n".join(text for text in texts if text), pictures


def _chapters(contents: list, texts: dict[str, str], begins: dict[str, int]) -> list[dict]:
    """A chapter stands on the heading of its title in its part, else on the line that holds the title."""
    lines = {part: Lines(text) for part, text in texts.items()}
    headings = {part: Lines("\n".join(row if row.startswith("#") else "" for row in text.split("\n")))
                for part, text in texts.items()}
    after: dict[str, int] = {}
    found = []
    for title, level, part in contents:
        line = None
        if part in begins:
            start = after.get(part, 0)
            row = headings[part].heading(title, start)
            row = lines[part].heading(title, start) if row is None else row
            if row is not None:
                after[part] = row + 1
            line = begins[part] + (row or 0)
        found.append({"title": title, "level": level, "page": None, "line": line})
    return found


class EpubReader:
    """read(path, workdir): the text of the parts, and the contents of the author as chapters."""

    def __init__(self, max_file_bytes: int):
        self.max_file_bytes = max_file_bytes

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"source file not accessible: {type(exc).__name__}: {exc}")
        if size > self.max_file_bytes:
            return Refusal(code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}")
        try:
            loaded = _load_runtime()
        except Exception as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"docling runtime unavailable: {type(exc).__name__}: {exc}")
        try:
            return self._book(path, loaded)
        except _Unreadable as exc:
            return Refusal(code="corrupt_input", message=f"{path.name}: {exc}")
        except loaded.too_much_unpacked as exc:
            return Refusal(code="too_big", message=f"{path.name}: {exc}")
        except (ImportError, OSError) as exc:
            return Refusal(code="needs_runtime_unavailable", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 — a book is somebody else's data
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")

    def _book(self, path: Path, loaded) -> ResultFolder | Refusal:
        with zipfile.ZipFile(path) as package:
            loaded.check_unpacked_size(package)
            loaded.utf8_names(package)
            if _protected(package, loaded.xml):
                return Refusal(code="corrupt_input", message=f"{path.name}: protected, its parts are encrypted")
            parts, pictures, listed = _package(package, loaded.xml)
            contents, contents_error = _contents(package, listed, loaded.xml)
            converter = loaded.converter()
            texts, begins, line, taken = {}, {}, 1, 0
            for part in parts:
                text, held = _markdown_of(package, part, converter, loaded.stream)
                pictures += held
                taken += len(text)
                if taken > self.max_file_bytes:
                    return Refusal(code="too_big", message=f"{path.name}: the text is over {self.max_file_bytes} letters")
                # A part without words gives no lines, and its chapters stand where the next words are.
                begins[part] = line
                texts[part] = text
                if text:
                    line += text.count("\n") + 2
        markdown = "\n\n".join(text for text in texts.values() if text)
        if not markdown:
            return Refusal(code="no_text", message=f"{path.name}: the book has no text")
        left = {0: pictures} if pictures else {}
        if contents is None:
            return ResultFolder(markdown=markdown, chapters_error=contents_error, pictures_left=left)
        chapters = _chapters(contents, texts, begins)
        last = markdown.count("\n") + 1
        for chapter in chapters:
            if chapter["line"] is not None:
                chapter["line"] = min(chapter["line"], last)
        return ResultFolder(markdown=markdown, chapters=chapters, pictures_left=left)
