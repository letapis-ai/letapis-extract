"""legacy_office reader: .xls and .doc without LibreOffice.

Docling refuses both formats unless LibreOffice sits on PATH
(`msexcel_backend.py:1286`, `msword_backend.py:1017` → `convert_to_modern_format`),
and a gigabyte somebody has to install by hand is not a dependency a service can
carry. This reader takes the old containers apart itself: xlrd for the
spreadsheet, the platform's own text converter for the Word binary. The shape of
the output is the office reader's — one markdown grid per sheet, paragraphs for
the document — so search cannot tell an old file from a new one.

A new file under an old name goes to the office reader: the content says what it is.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder

#: Which program turns a .doc into text on which platform, in the order tried.
CONVERTERS_BY_PLATFORM = {
    "darwin": ("textutil",),
    "linux": ("antiword", "catdoc"),
}

#: How each of them is asked: textutil wants its own flags, the others print.
CONVERTER_ARGS = {
    "textutil": ("-convert", "txt", "-stdout"),
    "antiword": (),
    "catdoc": (),
}

#: How long a converter may take on one file.
CONVERTER_TIMEOUT_S = 120

#: A .doc is an OLE2 container. textutil answers 0 on a file that is not one and
#: echoes its bytes back, so the name alone does not make the file a document.
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

#: A file of today's Office is a zip, whatever its name says; the folder inside tells the kind.
ZIP_MAGIC = b"PK\x03\x04"
MODERN_KINDS = {"xl": ".xlsx", "word": ".docx", "ppt": ".pptx"}


EXTENSIONS = [".xls", ".doc"]


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="legacy_office",
        extensions=[".xls"],
        # version 3: a file of today's Office under an old name has its footnotes, page headers
        # and footers in the text; it is read by docling_office, whose own version is not seen here.
        version=3,
        resource_class="light",
        requires=["xlrd"],
        build=build_reader,
        warm=warm,
    )


def manifest_doc() -> ReaderManifest:
    """The same reader for .doc, declared apart: it needs a program of the machine, and .xls does not."""
    return ReaderManifest(
        name="legacy_word",
        extensions=[".doc"],
        # version 2: the same as version 3 of legacy_office.
        version=2,
        resource_class="light",
        build=build_reader,
        warm=need_converter,
    )


def need_converter(platform: str = sys.platform, path: str | None = None) -> None:
    """Fail when nothing on the machine turns a .doc into text; `path` is where to look, PATH by default."""
    if _find_converter(platform, path) is None:
        raise RuntimeError(_no_converter(platform))


def warm():
    """Land xlrd in the startup thread, like the other readers land theirs."""
    import xlrd  # noqa: F401
    import xlrd.xldate  # noqa: F401


def build_reader(
    max_file_bytes: int, model_url: str = "", model_name: str = ""
) -> "LegacyOfficeReader":
    """The declaration's factory: the service calls it with its numbers.

    ``model_url``/``model_name`` are the model server's address and served
    name; a legacy reader has no model and ignores both.
    """
    return LegacyOfficeReader(max_file_bytes=max_file_bytes)


def _cell(value: object, cell_type: int, datemode: int) -> str:
    """One cell as text: a date stays a date, a boolean says true, a pipe stops
    being a column and a line break stops breaking the grid."""
    import xlrd
    from xlrd.xldate import xldate_as_datetime

    if cell_type == xlrd.XL_CELL_DATE:
        try:
            return xldate_as_datetime(value, datemode).date().isoformat()
        except (ValueError, OverflowError):  # no such day in the calendar: the number itself stays
            return str(value) if value != int(value) else str(int(value))
    if cell_type == xlrd.XL_CELL_BOOLEAN:
        return "True" if value else "False"
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).replace("|", "\\|")
    for break_ in ("\r\n", "\n", "\r"):
        text = text.replace(break_, " ")
    return text.strip()


def _grid(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    body = ["| " + " | ".join(row) + " |" for row in padded]
    separator = "| " + " | ".join(["---"] * width) + " |"
    return "\n".join([body[0], separator, *body[1:]])


def _spreadsheet_markdown(path: Path) -> str:
    import xlrd

    book = xlrd.open_workbook(str(path))
    grids = []
    for index in range(book.nsheets):
        sheet = book.sheet_by_index(index)
        rows = []
        for row in range(sheet.nrows):
            cells = []
            for column in range(sheet.ncols):
                cell = sheet.cell(row, column)
                cells.append(_cell(cell.value, cell.ctype, book.datemode))
            rows.append(cells)
        grid = _grid(rows)
        if grid:
            grids.append(grid)
    return "\n\n".join(grids)


def _modern_kind(path: Path) -> str | None:
    """The extension a zip of today's Office should have had; None for any other zip."""
    with zipfile.ZipFile(path) as package:
        folders = {name.split("/", 1)[0] for name in package.namelist()}
    return next((ext for folder, ext in MODERN_KINDS.items() if folder in folders), None)


def _read_as_modern(path: Path, workdir: Path, max_file_bytes: int) -> ResultFolder | Refusal:
    """An old name on a new file: the office reader takes it under the name it should have had."""
    from letapis_extract.readers import docling_office

    try:
        ext = _modern_kind(path)
    except OSError:
        raise
    except Exception as exc:  # zipfile answers a strange archive with errors of many kinds
        return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
    if ext is None:
        return Refusal(code="corrupt_input", message=f"{path.name}: a zip, but not an Office file")
    workdir.mkdir(parents=True, exist_ok=True)
    renamed = workdir / f"renamed{ext}"
    shutil.copyfile(path, renamed)
    return docling_office.build_reader(max_file_bytes=max_file_bytes).read(renamed, workdir)


def _no_converter(platform: str) -> str:
    known = ", ".join(CONVERTERS_BY_PLATFORM.get(platform, ()))
    return f"no text converter for .doc on {platform}" + (f" (looked for: {known})" if known else "")


def _find_converter(platform: str, path: str | None = None) -> str | None:
    for name in CONVERTERS_BY_PLATFORM.get(platform, ()):
        found = shutil.which(name, path=path)
        if found:
            return found
    return None


#: How much of the converter's output is taken at a time.
CHUNK = 65536


def _stop(process: subprocess.Popen, expired: threading.Event | None = None) -> None:
    """Kill the converter and reap it, so nothing of it outlives the read."""
    if expired is not None:
        expired.set()
    if process.poll() is None:
        process.kill()
    process.wait()


def _document_text(path: Path, converter: str, limit: int, timeout: float) -> str | Refusal:
    """The text of a document, or the reason there is none.

    The output is read in pieces and cut while it arrives: it is not bounded by the
    input, and a .doc of repeated content comes back as hundreds of megabytes that
    the worker would swallow before any limit is applied after the fact. A timeout
    is not a corrupt file: the file is whole and a retry would pass.
    """
    name = Path(converter).name
    process = subprocess.Popen(
        [converter, *CONVERTER_ARGS.get(name, ()), str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    expired = threading.Event()
    timer = threading.Timer(timeout, _stop, args=(process, expired))
    timer.start()
    chunks: list[bytes] = []
    total = 0
    try:
        while chunk := process.stdout.read(CHUNK):
            total += len(chunk)
            if total > limit:
                return Refusal(
                    code="too_big",
                    message=(f"{name} produced more than {limit} bytes "
                             f"for {path.name}"),
                )
            chunks.append(chunk)
        if expired.is_set():
            return Refusal(
                code="converter_timeout",
                message=f"{name} did not answer within {timeout:g} s on {path.name}",
            )
        code = process.wait()
        if code != 0:
            detail = process.stderr.read().decode("utf-8", "replace").strip()[:200]
            raise RuntimeError(f"{name} failed on {path.name}: {detail}")
    finally:
        timer.cancel()
        _stop(process)
    return b"".join(chunks).decode("utf-8", "replace")


# Field dump: keyword + <=3 args + documented Word star-switch; prose collisions excluded.
_FIELD_SWITCH = r'(?i:Caps|FirstCap|Upper|Lower|Alphabetic|ArabicDash|Arabic|CardText|DollarText|Hex|OrdText|Ordinal|Roman|Charformat|MergeFormat)'
_FIELD_ARG = r'(?:[ \t]+(?:[^ \t\\]+|"[^"]*")){0,3}'
_FIELD_CODE_RE = re.compile(
    r'\b(?:SEQ|PAGE|TOC|HYPERLINK|STYLEREF|NOTEREF|INCLUDETEXT|INCLUDEPICTURE|'
    r'DOCPROPERTY|LISTNUM|AUTONUM|MERGEFIELD|DATETIME)\b'
    + _FIELD_ARG + r'[ \t]*\\\*[ \t]*' + _FIELD_SWITCH + r'\b'
)


def _strip_field_codes(text: str) -> str:
    """Drop the dumped field instructions, keep everything around them.

    A computed result beside a code stays: the renderer would have shown that
    number (a caption's «1»), while the instruction itself is index junk.
    """
    return _FIELD_CODE_RE.sub("", text)


class LegacyOfficeReader:
    """read(path, workdir): the old formats into the office reader's shape.

    `platform_name` names the machine the text converter is looked up for. A
    platform without one is an answer with a reason, not a crash and not an empty
    page: the file is named as unread instead of arriving as nothing.
    """

    def __init__(
        self,
        max_file_bytes: int,
        platform_name: str | None = None,
        converter: str | None = None,
        max_output_bytes: int | None = None,
        converter_timeout_s: float = CONVERTER_TIMEOUT_S,
    ):
        self.max_file_bytes = max_file_bytes
        self.platform_name = platform_name or sys.platform
        # A converter named by the caller wins over the platform search; the
        # output limit defaults to the service's own file limit, and a test may
        # name a smaller one.
        self.converter = converter
        self.max_output_bytes = (
            max_file_bytes if max_output_bytes is None else max_output_bytes
        )
        self.converter_timeout_s = converter_timeout_s

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix not in EXTENSIONS:
            return Refusal(
                code="unsupported_ext",
                message=f"reader declares {EXTENSIONS}, got {path.suffix!r}",
            )
        try:
            # Source access is the environment, never a verdict on the file.
            size = path.stat().st_size
        except OSError as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"source file not accessible: {type(exc).__name__}: {exc}",
            )
        if size > self.max_file_bytes:
            return Refusal(
                code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}"
            )

        try:
            # The first bytes are read from the source too: the same boundary.
            with path.open("rb") as handle:
                head = handle.read(8)
            if head.startswith(ZIP_MAGIC):
                return _read_as_modern(path, Path(workdir), self.max_file_bytes)
        except OSError as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"source file not accessible: {type(exc).__name__}: {exc}",
            )

        converter = self.converter
        if suffix == ".doc":
            if head != OLE2_MAGIC:
                return Refusal(
                    code="corrupt_input",
                    message=(f"{path.name}: not an OLE2 container, first bytes {head.hex()}"),
                )
            if converter is None:
                converter = _find_converter(self.platform_name)
            if converter is None:
                return Refusal(
                    code="needs_runtime_unavailable",
                    message=f"{_no_converter(self.platform_name)}; file not read",
                )

        try:
            if suffix == ".xls":
                outcome: str | Refusal = _spreadsheet_markdown(path)
            else:
                outcome = _document_text(
                    path, converter, self.max_output_bytes, self.converter_timeout_s
                )
            if isinstance(outcome, Refusal):
                return outcome
            markdown = outcome
            if suffix == ".doc":
                markdown = _strip_field_codes(markdown)
        except ImportError as exc:  # xlrd missing or broken — runtime, not the file
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"legacy runtime unavailable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # noqa: BLE001 — the library's hierarchy is not the reader's contract
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")

        if not markdown.strip():
            return Refusal(
                code="no_text",
                message=f"{path.name}: nothing to extract — the document has no text layer",
            )
        return ResultFolder(markdown=markdown)