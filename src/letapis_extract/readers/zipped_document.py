"""What is looked at in the zip of a LibreOffice or Apple document before Docling opens it."""

from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path
from xml.sax import SAXParseException
from xml.sax.handler import ContentHandler

from defusedxml import sax

MANIFEST = "META-INF/manifest.xml"

#: The parts that hold text: the document, and its page headers and footers.
_TEXT_PARTS = ("content.xml", "styles.xml")
#: With the bracket it is the tag; the same words in a document have none before them.
_LIST_HEADER = re.compile(rb"(</?)text:list-header\b")


def has_a_password(package: zipfile.ZipFile) -> bool:
    """Whether the document itself is encrypted. LibreOffice may also encrypt a library of macros
    alone, and the document is then open."""
    names = set(package.namelist())
    if ".iwpv2" in names or "encrypted-package" in names:
        return True
    if MANIFEST not in names:
        return False
    seen = _Encrypted("content.xml")
    with package.open(MANIFEST) as listed:
        try:
            # Old files name a Manifest.dtd; the parser of Python does not go for it.
            sax.parse(listed, seen, forbid_external=False)
        except SAXParseException:
            return False  # Docling says what is wrong with a broken one
    return seen.found


class _Encrypted(ContentHandler):
    """Whether the manifest calls one part encrypted; keeps nothing of the rest, however long it is."""

    def __init__(self, part: str):
        super().__init__()
        self.part, self.listed, self.found = part, "", False

    def startElement(self, name, attrs):
        tag = name.rpartition(":")[2]
        if tag == "file-entry":
            self.listed = next((value for key, value in attrs.items() if key.rpartition(":")[2] == "full-path"), "")
        elif tag == "encryption-data" and self.listed == self.part:
            self.found = True


def with_list_headers(package: zipfile.ZipFile, path: Path, workdir: Path) -> Path:
    """The file, or a copy whose list headers are list items: Docling drops the text of a header,
    and old OpenOffice decks keep slide titles there. The sizes of the parts are checked by the caller."""
    names = set(package.namelist())
    changed = {}
    for part in _TEXT_PARTS:
        if part in names:
            body, headers = _LIST_HEADER.subn(rb"\1text:list-item", package.read(part))
            if headers:
                changed[part] = body
    if not changed:
        return path
    workdir.mkdir(parents=True, exist_ok=True)
    copy = workdir / f"list_headers{path.suffix.lower()}"
    with zipfile.ZipFile(copy, "w", zipfile.ZIP_DEFLATED) as target:
        for entry in package.infolist():
            if entry.filename in changed:
                target.writestr(entry.filename, changed[entry.filename])
                continue
            same = zipfile.ZipInfo(entry.filename, entry.date_time)
            same.compress_type, same.file_size = entry.compress_type, entry.file_size
            with package.open(entry) as part, target.open(same, "w") as written:
                shutil.copyfileobj(part, written)
    return copy
