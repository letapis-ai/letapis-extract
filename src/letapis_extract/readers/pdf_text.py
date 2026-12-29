"""The text of a PDF, read by PDFium without a model.

PDFium must not be called from two threads of one process, and a call into it cannot be
interrupted. So each file is read by a process of its own, which ends itself when it runs
out of time or memory, or when the service that started it is gone.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

EXTENSIONS = [".pdf"]
DEADLINE_S = 120.0
# Given to the chapters, read and then looked for, after the text is safe on the disk.
CHAPTERS_S = 20.0
MEMORY_MB = 512
# Below this share of the page a raster is an icon or a logo.
MIN_PICTURE_SHARE = 0.02
WATCH_S = 0.1
# Added for the parent's own timeout, which matters only when the child cannot watch itself.
GRACE_S = 5.0

VERSION = 5
BROKEN_FILE, OUT_OF_TIME, OUT_OF_MEMORY, ORPHANED, NO_LIBRARY, REPLACED = 3, 4, 5, 6, 7, 8


def manifest():
    from letapis_extract.readers.base import ReaderManifest

    return ReaderManifest(
        name="pdf_text", extensions=EXTENSIONS, version=VERSION, resource_class="light",
        requires=["pypdfium2"], build=build_reader,
        warm=warm,
    )


def warm() -> None:
    """Load PDFium once at the start: installed is not yet loadable."""
    import pypdfium2  # noqa: F401


def build_reader(*, max_file_bytes: int, model_url: str = "", model_name: str = "",
                 deadline_s: float = DEADLINE_S, memory_mb: int = MEMORY_MB,
                 chapters_s: float = CHAPTERS_S, version: int = VERSION) -> "PdfTextReader":
    return PdfTextReader(max_file_bytes, deadline_s, memory_mb, chapters_s, version)


class PdfTextReader:
    def __init__(self, max_file_bytes: int, deadline_s: float, memory_mb: int, chapters_s: float,
                 version: int = VERSION):
        self.version = version
        self.max_file_bytes = max_file_bytes
        self.process_s = deadline_s
        self.chapters_s = chapters_s
        self.memory_mb = memory_mb

    def deadline_s(self, path: Path) -> float:
        """The process ends itself, so whoever waits for it waits longer than it may last."""
        return self.process_s + self.chapters_s + 2 * GRACE_S

    def read(self, path: Path, workdir: Path):
        from letapis_extract.readers.base import ReaderReplaced, Refusal, ResultFolder

        if path.suffix.lower() not in EXTENSIONS:
            return Refusal("unsupported_ext", f"{path.suffix!r} is not one of {EXTENSIONS}")
        try:
            size = path.stat().st_size
        except OSError as exc:
            return Refusal("needs_runtime_unavailable", f"source file not accessible: {exc}")
        if size > self.max_file_bytes:
            return Refusal("too_big", f"{size} bytes over limit {self.max_file_bytes}")

        out = Path(workdir) / "pdf_text.json"
        command = [sys.executable, "-P", "-m", __name__, str(self.version), str(path), str(out),
                   str(self.process_s), str(self.memory_mb), str(os.getpid()), str(self.chapters_s)]
        try:
            code = subprocess.run(
                command, stdin=subprocess.DEVNULL, timeout=self.process_s + self.chapters_s + GRACE_S,
            ).returncode
        except subprocess.TimeoutExpired:
            code = OUT_OF_TIME
        found = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
        if found.get("pages") and code != 0:  # it ended over the chapters, and the text was safe
            found = settled(found, code, self.chapters_s, self.memory_mb)
            code = 0
        if code == REPLACED:
            raise ReaderReplaced(f"pdf_text on the disk is not version {self.version}, by which this worker reads")
        if code == OUT_OF_TIME:
            return Refusal("timeout", f"not read within {self.process_s:g} s")
        if code == OUT_OF_MEMORY:
            return Refusal("memory_limit", f"reading took more than {self.memory_mb} MB")
        if code not in (0, BROKEN_FILE, NO_LIBRARY):
            raise RuntimeError(f"the reading process ended with code {code}")

        refusal = _refusal(code, found)
        return refusal if refusal is not None else ResultFolder(
            markdown="\n\n".join(found["pages"]),
            pages=found["count"],
            chapters=found["chapters"],
            chapters_error=found["chapters_error"],
            chapters_found=found["chapters_found"],
            chapters_found_quiet=found["chapters_found_quiet"],
            page_lines={int(number): line for number, line in found["page_lines"].items()},
            pages_unread={int(number): why for number, why in found["unread"].items()},
            pictures_left={int(number): count for number, count in found["pictures"].items()},
        )


def settled(found: dict, code: int, seconds: float, memory_mb: int) -> dict:
    """What a process ended over the chapters leaves: bookmarks not read, or read and the search without them cut."""
    why = _why_no_chapters(code, seconds, memory_mb)
    if found["chapters"] is None:
        return found | {"chapters_error": found["chapters_error"] or why}
    if not found["chapters"] and found.get("chapters_found") is None:
        return found | {"chapters_found": [], "chapters_found_quiet": why}
    return found


def _why_no_chapters(code: int, seconds: float, memory_mb: int) -> str:
    return {
        OUT_OF_TIME: f"out of time: not read within {seconds:g} s",
        OUT_OF_MEMORY: f"reading them took more than {memory_mb} MB",
    }.get(code, f"the reading process ended with code {code}")


def _refusal(code: int, found: dict):
    """Why there is no text, by what the reading process left behind; None when there is some."""
    from letapis_extract.readers.base import Refusal

    if code == NO_LIBRARY:
        return Refusal("needs_runtime_unavailable", f"PDFium does not load: {found['error']}")
    if code == BROKEN_FILE:
        return Refusal("corrupt_input", found["error"])
    if found["pages"]:
        return None
    whys = set(found["unread"].values())
    if "error" in whys:  # the reader's own trouble: not a word about the file
        return Refusal("reader_error", "no page was read, and the reader stumbled on some")
    if "corrupt_input" in whys and "no_text" not in whys:
        return Refusal("corrupt_input", "no page could be opened")
    return Refusal("no_text", "no page has text")


def _text_of(textpage) -> str:
    """The text of the page; the library itself recurses once for every sign without a text at its edges."""
    import pypdfium2.raw as raw

    first, last = 0, textpage.count_chars() - 1
    while first <= last and raw.FPDFText_GetTextIndexFromCharIndex(textpage, first) == -1:
        first += 1
    while first <= last and raw.FPDFText_GetTextIndexFromCharIndex(textpage, last) == -1:
        last -= 1
    return textpage.get_text_range(first, last - first + 1) if first <= last else ""


def clean(text: str) -> str:
    """The text of a page as markdown that says what the page says."""
    text = text.replace("\r\n", "\n")
    # U+FFFE is how PDFium spells a hyphen that broke a word at the end of a line.
    text = re.sub(r"(?<=[^\W\d_])\ufffe(?=[^\W\d_])", "", text).replace("\ufffe", "-")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text)
    # A line that markdown would take for a heading.
    return re.sub(r"^( {0,3})(?=#{1,6}(?:\s|$)|=+\s*$|-+\s*$)", r"\1\\", text, flags=re.M).strip()


def extract(path: str) -> tuple[dict, Callable[[], dict], Callable[[], dict]]:
    """What the pages say, the way to the bookmarks and the way to look for chapters without them:
    either may cost more than the text."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    from letapis_extract.readers.bookmarks import page_lines

    texts, unread, pictures = {}, {}, {}
    document = pdfium.PdfDocument(path)
    for number in range(1, len(document) + 1):
        try:
            page = document[number - 1]
            textpage = page.get_textpage()
            text = clean(_text_of(textpage))
        except Exception as exc:  # a page costs the file only itself, whatever is wrong with it
            unread[number] = "corrupt_input" if isinstance(exc, pdfium.PdfiumError) else "error"
            print(f"{path}: page {number} not read: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        textpage.close()
        if text:
            texts[number] = text
        else:  # PDFium hands over lost contents as a blank sheet, so a blank one is named too
            drawn = raw.FPDFPage_CountObjects(page.raw) or raw.FPDFPage_GetAnnotCount(page.raw)
            unread[number] = "no_text" if drawn else "empty"
        try:
            large = sum(
                _share(page, item) >= MIN_PICTURE_SHARE
                for item in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=4)
            )
        except Exception as exc:  # the count of pictures never costs the page its text
            print(f"{path}: pictures of page {number} not counted: {exc}", file=sys.stderr)
            large = 0
        if large:
            pictures[number] = large
        page.close()
    found = {"pages": list(texts.values()), "unread": unread, "pictures": pictures,
             "count": len(document), "page_lines": page_lines(texts), "chapters": None, "chapters_error": None,
             "chapters_found": None, "chapters_found_quiet": None}
    return found, partial(_chapters, document, texts), partial(_look_for_chapters, document, texts)


def _chapters(document, texts: dict[int, str]) -> dict:
    from letapis_extract.readers.bookmarks import chapters

    try:
        return {"chapters": chapters(document, texts)}
    except Exception as exc:  # the chapters never cost the file its text
        return {"chapters_error": f"{type(exc).__name__}: {exc}"[:300]}


def _look_for_chapters(document, texts: dict[int, str]) -> dict:
    from letapis_extract.readers.found_chapters import find

    try:
        chapters, quiet = find(document, texts)
    except Exception as exc:  # nor does the search for them
        chapters, quiet = [], f"{type(exc).__name__}: {exc}"[:300]
    return {"chapters_found": chapters, "chapters_found_quiet": quiet}


def _share(page, item) -> float:
    """The share of the visible page the object covers."""
    left, bottom, right, top = item.get_bounds()
    form = item.container
    while form is not None:  # inside a form the bounds are counted in the frame of the form
        left, bottom, right, top = form.get_matrix().on_rect(left, bottom, right, top)
        form = form.container
    x0, y0, x1, y1 = page.get_bbox()
    width = min(right, x1) - max(left, x0)
    height = min(top, y1) - max(bottom, y0)
    return max(width, 0) * max(height, 0) / ((x1 - x0) * (y1 - y0))


def _watch(until: list[float], memory_mb: int, parent: int) -> None:
    """End this process from beside the call that cannot be interrupted."""
    while True:
        if time.monotonic() >= until[0]:
            os._exit(OUT_OF_TIME)
        if _peak_mb() > memory_mb:
            os._exit(OUT_OF_MEMORY)
        if os.getppid() != parent:
            os._exit(ORPHANED)
        time.sleep(WATCH_S)


def _peak_mb() -> float:
    # Linux hands the peak of the parent over to the child in getrusage, but not here.
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) / 2**10
    except OSError:
        pass
    if sys.platform == "win32":  # it has no such count: the deadline alone bounds the read there
        return 0.0
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 2**10


def main(version: str, *given: str) -> int:
    """The version stands first for ever: a worker of another one may give the rest in another way."""
    return _read(*given) if version == str(VERSION) else REPLACED


def _read(path: str, out: str, deadline_s: str, memory_mb: str, worker: str, chapters_s: str) -> int:
    # Windows keeps the number of a parent that is gone, and may put a launcher in between.
    parent = os.getppid() if sys.platform == "win32" else int(worker)
    if os.getppid() != parent:
        return ORPHANED
    try:
        from pypdfium2 import PdfiumError
    except (ImportError, OSError) as exc:
        _write(out, {"error": f"{type(exc).__name__}: {exc}"})
        return NO_LIBRARY

    until = [time.monotonic() + float(deadline_s)]
    threading.Thread(target=_watch, args=(until, int(memory_mb), parent), daemon=True).start()
    try:
        found, chapters, look_for_chapters = extract(path)
    except PdfiumError as exc:
        _write(out, {"error": f"{type(exc).__name__}: {exc}"})
        return BROKEN_FILE
    _write(out, found)
    if not found["pages"]:  # no text for a chapter to lead to, and the file is refused
        return 0
    until[0] = time.monotonic() + float(chapters_s)
    found |= chapters()
    _write(out, found)
    if found["chapters"] == []:
        _write(out, found | look_for_chapters())
    return 0


def _write(out: str, found: dict) -> None:
    """At one stroke: this process may be ended in the middle, and what was there before stays."""
    fresh = Path(f"{out}.fresh")
    fresh.write_text(json.dumps(found), encoding="utf-8")
    fresh.replace(out)


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
