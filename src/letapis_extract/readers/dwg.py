"""DWG drawings, read through the ezdwg library: the text of every sheet, once per sheet.

The file is read by a process of its own, which ends itself when it runs out of time or memory,
or when the service that started it is gone — the same shape as the PDF text reader. The text
comes from the low-level decoders (the whole file, block definitions included) and is cleaned
the way the library's own high-level layer cleans MTEXT; the high-level layer builds the whole
document in memory and costs several times more for the same words.

What the text looks like: one section per sheet, headed `# <sheet name>` (the model space is
`# Model`); under a sheet the inscriptions top to bottom and left to right, then the text of
each block inserted in it, once per sheet; block attributes as `TAG: value`; the numbers of the
dimensions on one `Dimensions:` line, each value once; the layer names on the last line,
`Layers: …`. An inscription the export cut in half arrives whole: the raw strings of one
annotation meet before cleaning, on the evidence that a word continues. Formatting codes and
`\\U+XXXX` escapes become ordinary text; `%%c`, `%%d`, `%%p` become Ø, °, ±.

A block nobody inserts contributes nothing; the contents of a dimension's anonymous block are
numbers for the `Dimensions:` line and words as inscriptions. A sheet that gave no text is
counted and named in `pages_unread`, not dropped.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Iterable
from pathlib import Path

EXTENSIONS = [".dwg"]
DEADLINE_S = 120.0
MEMORY_MB = 512
WATCH_S = 0.1
GRACE_S = 5.0
#: The geometry of one annotation: the same owner, row, letter height and direction, and the
#: next fragment starting inside the previous one's width — the signature of an export that
#: cuts words in half.
ROW_EPS = 0.1
OVERLAP_EPS = 0.5

VERSION = 2
BROKEN_FILE, OUT_OF_TIME, OUT_OF_MEMORY, ORPHANED, NO_LIBRARY, REPLACED = 3, 4, 5, 6, 7, 8

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

#: The bare toggles and the characters around a code at an edge of a raw string, for the join
#: decision only: the cleaner runs once, on the whole joined string.
_TOGGLES = set("PlLkOKoq~")
_PARAM_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789|.-_/,#*")
_ESCAPE = re.compile(r"\\U\+[0-9A-Fa-f]{4}")


def _strip_codes(value: str, lead: bool) -> str:
    """The formatting codes, braces and whitespace at one edge of a raw string, removed.

    A walk by hand, not a repeated regular expression: over the long fragments of an export
    the regex backtracks catastrophically, and the join decision must not hang on them.
    """
    if lead:
        i, n = 0, len(value)
        while i < n:
            ch = value[i]
            if ch in "{}~" or ch.isspace():
                i += 1
                continue
            if ch == "\\" and i + 1 < n and value[i + 1].isalpha():
                j = i + 1
                while j < n and value[j].isalpha():
                    j += 1
                if j < n and value[j] == ";":  # a parameterized code, up to its semicolon
                    i = j + 1
                    continue
                if j == i + 2 and value[i + 1] in _TOGGLES:  # a bare toggle
                    i += 2
                    continue
            break
        return value[i:]
    j = len(value)
    while j > 0:
        ch = value[j - 1]
        if ch in "{}~" or ch.isspace():
            j -= 1
            continue
        if ch == ";":  # the end of a parameterized code: back over its parameters to the slash
            k = j - 1
            while k > 0 and value[k] in _PARAM_CHARS:
                k -= 1
            if k > 0 and value[k - 1] == "\\" and value[k].isalpha():
                j = k - 1
                continue
            break
        if j >= 2 and value[j - 2] == "\\" and value[j - 1] in _TOGGLES:
            j -= 2
            continue
        break
    return value[:j]
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
#: `%%` codes stand for letters; the underline toggles leave no trace. AutoCAD does not
#: tell case: the upper-case code means the same.
_PERCENT_CODE = re.compile(r"%%([cdpuo])", re.IGNORECASE)
_PERCENT_LETTERS = {"c": "Ø", "d": "°", "p": "±", "u": "", "o": ""}


def continues(prev_raw: str, next_raw: str) -> str | None:
    """Which continuation rule fires between two raw strings, or None when they are separate.

    The export cuts a word in half wherever an encoded letter begins; the rules below tell a
    cut from two annotations that merely stand side by side (cells, series of marks, rows of
    numbers). G0 a seam of whitespace; G1 the next begins with an encoded letter and the
    previous holds no paragraph break of its own; G2 both edges lower-case — a word cut in
    half; G3 a field ending in `-`, `,`, `:` or `/` before a value; G4 an encoded character
    (an en-dash) between a value and its number.
    """
    if next_raw[:1].isspace():
        return "G0"
    if prev_raw[-1:].isspace():
        head = _strip_codes(next_raw, True)
        return "G3" if head[:1].isalnum() else None
    head = _strip_codes(next_raw, True)
    tail = _strip_codes(prev_raw.rstrip(), False)
    if head.startswith("\\U+") and "\\P" not in prev_raw:
        return "G1"
    if tail and tail[-1].islower() and head[:1].islower():
        return "G2"  # a word cut in half: both edges lowercase — an upper-case start is a new label
    if tail and tail[-1] in " -,:/" and head[:1].isalnum():
        return "G3"
    if _ESCAPE.search(tail[-8:]) and head[:1].isalnum():
        return "G4"
    return None


def dimension_value(text: str) -> bool:
    """A string with no letter of any alphabet is a dimension number, not an inscription."""
    return bool(text) and not _LETTER.search(text)


def mleader_texts(row) -> list[str]:
    """The label text of one MULTILEADER row, where the library keeps it: in the context of
    the row (`[3][0]`, the way `_mleader_dxf` reads it) and in the content list of field 7,
    tuples of `(handle, index, width, text)`. The writer of ezdwg cannot produce a leader,
    so the shape follows the decoder's own schema (_core.pyi)."""
    texts: list[str] = []
    context = row[2] if len(row) > 2 else ()
    if isinstance(context, (list, tuple)) and len(context) > 3:
        content = context[3]
        if isinstance(content, (list, tuple)) and content and isinstance(content[0], str):
            if content[0].strip():
                texts.append(content[0])
    content_list = row[7] if len(row) > 7 else ()
    if isinstance(content_list, (list, tuple)):
        for item in content_list:
            if isinstance(item, (list, tuple)) and len(item) > 3 and isinstance(item[3], str):
                if item[3].strip():
                    texts.append(item[3])
    return texts


def _percent(text: str) -> str:
    return _PERCENT_CODE.sub(lambda m: _PERCENT_LETTERS[m.group(1).lower()], text)


#: Only what becomes markdown is escaped: a marker followed by a space («# », «- », «+ »,
#: «* »), a quote, and an indent markdown takes for a code block. A sign stuck to its word
#: («-0.200», «+0.000», «-Samontēts») is a word, and the reader of the search must see it
#: as the drawing has it.
_ESCAPED_PREFIXES = ("- ", "+ ", "* ", "# ")


def _escaped(line: str) -> str:
    stripped = line.lstrip(" ")
    if line.startswith("    ") or stripped.startswith(_ESCAPED_PREFIXES) or stripped.startswith(">"):
        return "\\" + line
    return line


def _plain(clean, value: str) -> str:
    """The library's cleaner for MTEXT text, then the codes it leaves; newlines stay: the
    paragraphs of one inscription are separate lines, and they stay together."""
    return _percent(_CONTROL.sub(" ", clean(value).replace("\r", "")))


def _folded(value: str) -> str:
    """Text the library hands over as it is: no codes to unfold, but percent codes become
    letters and control characters go."""
    return _percent(_CONTROL.sub(" ", value.replace("\r", "")))


def manifest():
    from letapis_extract.readers.base import ReaderManifest

    return ReaderManifest(
        name="dwg", extensions=EXTENSIONS, version=VERSION, resource_class="light",
        requires=["ezdwg"], build=build_reader, warm=warm,
    )


def warm() -> None:
    """Load ezdwg once at the start: installed is not yet loadable."""
    import ezdwg  # noqa: F401


def build_reader(*, max_file_bytes: int, model_url: str = "", model_name: str = "",
                 deadline_s: float = DEADLINE_S, memory_mb: int = MEMORY_MB,
                 version: int = VERSION) -> "DwgReader":
    return DwgReader(max_file_bytes, deadline_s, memory_mb, version)


class DwgReader:
    def __init__(self, max_file_bytes: int, process_s: float, memory_mb: int, version: int = VERSION):
        self.version = version
        self.max_file_bytes = max_file_bytes
        self.process_s = process_s
        self.memory_mb = memory_mb

    def deadline_s(self, path: Path) -> float:
        """The process ends itself, so whoever waits for it waits a little longer."""
        return self.process_s + GRACE_S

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

        out = Path(workdir) / "dwg.json"
        Path(workdir).mkdir(parents=True, exist_ok=True)
        command = [sys.executable, "-P", "-m", __name__, str(self.version), str(path), str(out),
                   str(self.process_s), str(self.memory_mb), str(os.getpid())]
        try:
            code = subprocess.run(
                command, stdin=subprocess.DEVNULL, timeout=self.process_s + GRACE_S,
            ).returncode
        except subprocess.TimeoutExpired:
            code = OUT_OF_TIME
        found = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
        if code == REPLACED:
            raise ReaderReplaced(f"dwg on the disk is not version {self.version}, by which this worker reads")
        if code == OUT_OF_TIME:
            return Refusal("timeout", f"not read within {self.process_s:g} s")
        if code == OUT_OF_MEMORY:
            return Refusal("memory_limit", f"reading took more than {self.memory_mb} MB")
        if code not in (0, BROKEN_FILE, NO_LIBRARY):
            raise RuntimeError(f"the reading process ended with code {code}")

        if code == NO_LIBRARY:
            return Refusal("needs_runtime_unavailable", f"ezdwg does not load: {found.get('error', '')}")
        if code == BROKEN_FILE:
            return Refusal("corrupt_input", found.get("error", "the drawing does not read"))

        sheets = found.get("sheets") or []
        if not any(sheet["lines"] for sheet in sheets):
            return Refusal("no_text", "the drawing has no text to read")

        # The line numbers the contract of base.py asks for: markdown lines, from 1. Every
        # sheet is a page; a sheet that gave no text is named in pages_unread, not dropped.
        lines: list[str] = []
        page_lines: dict[int, int] = {}
        chapters: list[dict] = []
        pages_unread: dict[int, str] = {}
        for number, sheet in enumerate(sheets, 1):
            if not sheet["lines"]:
                pages_unread[number] = "no_text"
                continue
            if lines:
                lines.append("")
            page_lines[number] = len(lines) + 1
            chapters.append({"title": sheet["name"], "level": 1, "page": number,
                             "line": page_lines[number]})
            lines.append(f"# {sheet['name']}")
            lines.extend(_escaped(line) for line in sheet["lines"])
        layers = found.get("layers") or []
        if layers:
            lines.append("")
            lines.append("Layers: " + ", ".join(str(name) for name in layers))
        return ResultFolder(
            markdown="\n".join(lines),
            pages=len(sheets),
            chapters=chapters,
            page_lines=page_lines,
            pages_unread=pages_unread,
            text_lost=list(found.get("text_lost") or []),
        )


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


def _write(out: str, found: dict) -> None:
    """At one stroke: this process may be ended in the middle, and what was there before stays."""
    fresh = Path(f"{out}.fresh")
    fresh.write_text(json.dumps(found, ensure_ascii=False), encoding="utf-8")
    fresh.replace(out)


def _position(*candidates) -> tuple[float, float]:
    """The first point of floats among the fields of a row; (0, 0) when there is none.
    Booleans are flags, not numbers, and never a point."""
    def walk(node):
        if isinstance(node, (list, tuple)):
            if len(node) >= 3 and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                      for v in node[:3]):
                return (float(node[0]), float(node[1]))
            for item in node:
                found = walk(item)
                if found:
                    return found
        return None

    for candidate in candidates:
        found = walk(candidate)
        if found:
            return found
    return (0.0, 0.0)


def _joins(previous: dict, following: dict) -> bool:
    """Whether two fragments of one row are one annotation: the geometry of a row, and the
    evidence that a word continues."""
    if previous["x"] > following["x"]:
        return False
    return (following["x"] <= previous["x"] + previous["width"] + OVERLAP_EPS
            and continues(previous["raw"], following["raw"]) is not None)


def _group_and_glue(records: list[dict]) -> list[dict]:
    """The inscriptions of one row, joined where a word continues.

    A record: x, width, height, direction, owner, raw. The fragments of one annotation share
    owner, row, height and direction; the chain grows left to right.
    """
    groups: dict[tuple, list[dict]] = {}
    for record in records:
        key = (record["owner"], round(record["y"], 1), round(record["height"], 2), str(record["direction"]))
        groups.setdefault(key, []).append(record)
    joined: list[dict] = []
    for group in groups.values():
        group.sort(key=lambda record: record["x"])
        run = [group[0]]
        for record in group[1:]:
            previous = run[-1]
            if _joins(previous, record):
                previous["raw"] += record["raw"]
                previous["width"] = max(previous["width"], record["x"] + record["width"] - previous["x"])
            else:
                joined.extend(run)
                run = [record]
        joined.extend(run)
    return joined


def _safe(failures: list[str], label: str, fn, default):
    """One decoder failing costs its part of the text, not the file; the failures are named."""
    try:
        return fn()
    except Exception as exc:  # a drawing is somebody else's data: one bad row must not kill it
        print(f"decoder {label}: {type(exc).__name__}: {exc}", file=sys.stderr)
        failures.append(label)
        return default


#: What a failed decoder costs the reader of the answer, in words a person understands;
#: the machine and the furniture lose no text, however they fail.
TEXT_LOST_WORDS = {
    "mtext_entities": "text", "text_entities": "text", "mleader_entities": "text",
    "attrib_entities": "attributes", "dimension_entities": "dimensions",
    "insert_entities": "inserted blocks", "table_placements": "tables",
    # without the block names the contents of the blocks cannot be found at all
    "block_header_names": "inserted blocks",
}


def text_lost_of(failed: list[str]) -> list[str]:
    """The kinds of text a set of decoder failures lost."""
    return sorted({TEXT_LOST_WORDS[label] for label in failed if label in TEXT_LOST_WORDS})


def loss_outcome(text_lost: list[str], has_text: bool) -> tuple[str, str]:
    """What the read says about the kinds of text it lost: nothing read at all is a broken
    file; text minus some kinds proceeds, and carries the loss in the answer."""
    if text_lost and not has_text:
        return ("refuse", "corrupt_input")
    if text_lost:
        return ("proceed", "partial:" + ",".join(text_lost))
    return ("proceed", "whole")


def sheets_to_write(model_name: str, sheets: Iterable[str], received: Iterable[str]) -> list[str]:
    """The sheets the answer names, in reading order: the model space, then the paper sheets of
    the file, then every other name a label, an insert, a dimension or a table landed under.
    The two lists come from different hands — the layout rows of the file and the library's own
    view of its layouts — and a name can arrive that the file's rows never held; a sheet left out
    of the answer loses its text without the answer saying so."""
    order = [model_name] + [name for name in sheets if name != model_name]
    return order + sorted(set(received) - set(order))


def _resolve(handle: int, placements: dict, block_names: dict, inserts: dict,
             record_to_sheet: dict, model_name: str, active_sheet: str | None,
             depth: int = 0) -> tuple[str, str]:
    """("sheet", name) when a sheet holds the entity, ("block", name) when a block definition does.

    The sheet the file was saved on stands in wherever the file names no owner, however deep the
    nesting runs: a row with no owner is text of the drawing, not a row without a place.
    """
    if depth > 8:
        return ("sheet", active_sheet or model_name)
    placement = placements.get(handle)
    if placement is None:
        return ("sheet", active_sheet or model_name)
    mode, owner = placement  # (mode, owner): the row of decode_entity_placements is (handle, mode, owner)
    if mode == 1 or not owner:
        return ("sheet", active_sheet or model_name)
    if owner in record_to_sheet:
        return ("sheet", record_to_sheet[owner])
    if owner in inserts:
        held = placements.get(owner)
        holder = block_names.get(held[1]) if held else None
        if holder and not holder.upper().startswith(("*MODEL", "*PAPER")):
            return ("block", holder)  # the insert stands inside a block definition
        return _resolve(owner, placements, block_names, inserts, record_to_sheet, model_name,
                        active_sheet, depth + 1)
    name = block_names.get(owner) or ""
    if name.upper().startswith("*MODEL"):
        return ("sheet", model_name)
    if name.upper().startswith("*PAPER"):
        return ("sheet", active_sheet or model_name)
    return ("block", name) if name else ("sheet", active_sheet or model_name)


def place_rows(rows: list[dict], placements: dict, block_names: dict, inserts: dict,
               record_to_sheet: dict, model_name: str, active_sheet: str | None,
               tables: list[tuple] = ()) -> dict:
    """Where every row of text goes: under a sheet or under a block definition.

    One outcome per row, so the outcomes add up to the number of the rows: a sheet takes the row,
    a block definition takes it, and a row with no text of its own says so. A table whose block is
    missing or unnamed has no place to go, and that is a loss of tables.
    """
    by_sheet: dict[str, list[dict]] = {}
    by_block: dict[str, list[dict]] = {}
    table_blocks: dict[str, list[str]] = {}
    counts: Counter = Counter()
    lost: set[str] = set()
    for row in rows:
        if not any(line.strip() for line in row["lines"]):
            counts["no text"] += 1
            continue
        where, name = _resolve(row["handle"], placements, block_names, inserts, record_to_sheet,
                               model_name, active_sheet)
        if where == "sheet":
            by_sheet.setdefault(name, []).append(row)
            counts["sheet"] += 1
        else:
            by_block.setdefault(name, []).append(row)
            counts["block"] += 1
    for handle, block_handle in tables:
        name = block_names.get(block_handle) if isinstance(block_handle, int) else None
        where, sheet = _resolve(handle, placements, block_names, inserts, record_to_sheet,
                                model_name, active_sheet)
        if where == "sheet" and name:
            table_blocks.setdefault(sheet, []).append(name)
        else:
            lost.add("tables")
    return {"by_sheet": by_sheet, "by_block": by_block, "tables": table_blocks,
            "lost": sorted(lost), "counts": counts}


def extract(path: str) -> dict:
    """What the sheets of one drawing say: sections with their lines, and the layer names."""
    import ezdwg
    # The library's own cleaner for MTEXT text, called from this one place; the package
    # version is pinned in the dependencies, and a probe catches its removal.
    from ezdwg.document import _decode_mtext_plain_text as clean

    failures: list[str] = []
    layouts = _safe(failures, "layout_objects", lambda: ezdwg.raw.decode_layout_objects(path), [])
    block_names: dict[int, str] = {
        handle: str(name)
        for handle, name in _safe(failures, "block_header_names",
                                  lambda: ezdwg.raw.decode_block_header_names(path), [])
    }
    layer_names = [str(name) for _, name in
                   _safe(failures, "layer_names", lambda: ezdwg.raw.decode_layer_names(path), [])]
    placements = {int(row[0]): (int(row[1]), int(row[2])) for row in
                  _safe(failures, "entity_placements", lambda: ezdwg.raw.decode_entity_placements(path), [])}
    # An insert carries flat coordinates: handle, px, py, pz, sx, sy, sz, rotation, name.
    inserts = [(int(r[0]), (float(r[1]), float(r[2])), str(r[8] or "")) for r in
               _safe(failures, "insert_entities", lambda: ezdwg.raw.decode_insert_entities(path), [])]
    insert_names = {handle: name for handle, _, name in inserts}

    model_name, sheets = "Model", []
    record_to_sheet: dict[int, str] = {}
    for row in layouts:
        name = str(row[1])
        record_to_sheet[int(row[4])] = name
        if name.lower() == "model" or int(row[2]) == 0:
            model_name = name
        else:
            sheets.append(name)
    # The sheet a file was saved on owns the entities stored without an owner; the library
    # names it from the layouts themselves, not from flags.
    active_sheet = None
    try:
        for name, entry in ezdwg.read(path).layouts().items():
            if entry.get("active") and not entry.get("model"):
                active_sheet = str(name)
                break
    except Exception as exc:  # the first paper sheet stands in until it answers
        print(f"the active sheet is unknown, the first paper sheet stands in: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
    if active_sheet is None and sheets:
        active_sheet = sheets[0]

    def space_of(handle: int) -> str:
        """The sheet an entity belongs to; "" when a block definition holds it."""
        where, name = _resolve(handle, placements, block_names, insert_names, record_to_sheet,
                               model_name, active_sheet)
        return name if where == "sheet" else ""

    # The inserts of every sheet, grouped once: the walk over a sheet must not scan the whole
    # file's inserts for each of its sheets.
    inserts_by_space: dict[str, list[tuple]] = {}
    for handle, pos, name in inserts:
        space = space_of(handle)
        if space:
            inserts_by_space.setdefault(space, []).append((pos, name))

    # The machine of a sheet: its own viewports and the BLOCK/ENDBLK marks of its space block
    # (the library names them by type; the codes are not assumed). A sheet holding nothing
    # beyond its machine is not a sheet: it counts in no pages, unread or all.
    viewport_handles = {int(r[0]) for r in
                        _safe(failures, "viewport_entities", lambda: ezdwg.raw.decode_viewport_entities(path), [])}
    marker_handles: set[int] = set()
    for row in _safe(failures, "object_headers", lambda: ezdwg.raw.list_object_headers_with_type(path), []):
        if any(name in ("BLOCK", "ENDBLK") for name in row if isinstance(name, str)):
            marker_handles.add(int(row[0]))
    content_per_space: Counter = Counter()
    for handle, (mode, owner) in placements.items():
        if handle in viewport_handles or handle in marker_handles:
            continue
        space = space_of(handle)
        if space:
            content_per_space[space] += 1

    # Every text fragment of the file, with the geometry of its row, before any cleaning.
    mtext_records: list[dict] = []
    for row in _safe(failures, "mtext_entities", lambda: ezdwg.raw.decode_mtext_entities(path), []):
        row = list(row) + [None] * 11
        insertion = row[2]
        if not isinstance(insertion, (list, tuple)) or len(insertion) < 3:
            insertion = (0.0, 0.0, 0.0)  # no point stored: the text still belongs to the drawing
        raw_value = str(row[1] or "")
        height = float(row[6] or 0)
        width = float(row[5] or 0)
        if width <= 0:  # no rectangle width stored: the advance of the characters stands in
            width = 0.7 * height * len(raw_value)
        mtext_records.append({
            "handle": int(row[0]), "x": float(insertion[0]), "y": float(insertion[1]),
            "width": width, "height": height, "direction": row[8],
            "owner": row[10] if row[10] is not None else placements.get(int(row[0]), (0, 0))[1],
            "raw": raw_value,
        })
    text_records: list[dict] = []
    for row in _safe(failures, "text_entities", lambda: ezdwg.raw.decode_text_entities(path), []):
        row = list(row) + [None] * 9
        insertion = row[2]
        metrics = row[5] if isinstance(row[5], (list, tuple)) else ()
        if not isinstance(insertion, (list, tuple)) or len(insertion) < 3:
            insertion = (0.0, 0.0, 0.0)
        height = float(metrics[2]) if len(metrics) > 2 else 0.0
        text_records.append({
            "handle": int(row[0]), "x": float(insertion[0]), "y": float(insertion[1]),
            # TEXT has no rectangle width of its own; the advance of its characters at this
            # height stands in, so that a cut word still meets its own half.
            "width": 0.7 * height * len(str(row[1] or "")), "height": height,
            "direction": float(metrics[3]) if len(metrics) > 3 else 0.0,
            "owner": row[8] if row[8] is not None else placements.get(int(row[0]), (0, 0))[1],
            "raw": str(row[1] or ""),
        })

    rows: list[dict] = []
    for record in _group_and_glue(mtext_records):
        if record["raw"].strip():
            rows.append({"handle": record["handle"], "kind": "mtext",
                         "pos": (record["x"], record["y"]),
                         "lines": [line for line in _plain(clean, record["raw"]).split("\n") if line.strip()]})
    for record in _group_and_glue(text_records):
        if record["raw"].strip():
            rows.append({"handle": record["handle"], "kind": "text",
                         "pos": (record["x"], record["y"]),
                         "lines": [line for line in _folded(record["raw"]).split("\n") if line.strip()]})
    for row in _safe(failures, "mleader_entities", lambda: ezdwg.raw.decode_mleader_entities(path), []):
        for value in mleader_texts(row):
            rows.append({"handle": int(row[0]), "kind": "mleader", "pos": _position(row[2]),
                         "lines": [line for line in _plain(clean, value).split("\n") if line.strip()]})
    for row in _safe(failures, "attrib_entities", lambda: ezdwg.raw.decode_attrib_entities(path), []):
        text, tag = str(row[1] or ""), str(row[2] or "")
        value = " ".join(line for line in _folded(text.strip()).split("\n") if line.strip())
        if value.strip():
            rows.append({"handle": int(row[0]), "kind": "attrib", "pos": _position(row[4]),
                         "lines": [f"{tag}: {value}"]})
    dim_rows = _safe(failures, "dimension_entities", lambda: ezdwg.raw.decode_dimension_entities(path), [])
    for kind, inner in dim_rows:
        if not isinstance(inner, (list, tuple)) or len(inner) < 2:
            continue
        override = str(inner[1]) if len(inner) > 1 else ""
        if override.strip():  # a dimension speaks as an inscription only when a person typed its text
            handle = int(inner[0]) if inner and isinstance(inner[0], int) else 0
            rows.append({"handle": handle, "kind": "dimension",
                         "pos": _position(inner[2] if len(inner) > 2 else None),
                         "lines": [line for line in _plain(clean, override).split("\n") if line.strip()]})

    table_rows = [(int(row[0]), row[5] if isinstance(row[5], int) else None)
                  for row in _safe(failures, "table_placements",
                                   lambda: ezdwg.raw.decode_table_placements(path), [])
                  if len(row) >= 6 and isinstance(row[0], int)]
    placed = place_rows(rows, placements, block_names, insert_names, record_to_sheet, model_name,
                        active_sheet, tables=table_rows)
    space_rows = {sheet: [(row["pos"], row["lines"]) for row in group]
                  for sheet, group in placed["by_sheet"].items()}
    block_rows = {name: [(row["pos"], row["lines"]) for row in group]
                  for name, group in placed["by_block"].items()}

    # An insert inside a block definition makes that block a child of the inserting one.
    children: dict[str, list[str]] = {}
    for handle, pos, name in inserts:
        parent = block_names.get(placements.get(handle, (0, 0))[1])
        if parent and name:
            children.setdefault(parent, []).append(name)

    # A dimension keeps its geometry and numbers in an anonymous block the dimension row names:
    # the pair at field 10 is (dimstyle handle, anonymous block handle), the way the library's
    # own dimension builder unpacks it. The numbers go to one line under the sheet; words
    # among them stay inscriptions.
    dim_seeds: dict[str, list] = {}
    for kind, inner in dim_rows:
        if not isinstance(inner, (list, tuple)) or len(inner) < 11:
            continue
        pair = inner[10]
        if not isinstance(pair, (list, tuple)) or len(pair) < 2 or not isinstance(pair[1], int):
            continue
        name = block_names.get(pair[1])
        space = space_of(int(inner[0])) if isinstance(inner[0], int) else ""
        # a dimension whose anonymous block is missing or unnamed keeps its own inscription; the
        # numbers it would have drawn are not text a person typed, so they are no loss of the answer
        if name and space:
            dim_seeds.setdefault(space, []).append(name)

    def sheet_entries(space: str, numbers: list[str]) -> list[list[str]]:
        """The direct inscriptions of a sheet, then the text of every block it inserts or
        its dimensions draw with, each block once per sheet, nested blocks following.
        The numbers of a dimension's anonymous block leave the inscriptions and gather in
        `numbers`; the words among them stay inscriptions."""
        direct = sorted(space_rows.get(space, []), key=lambda e: (-e[0][1], e[0][0]))
        out = [lines for _, lines in direct]
        # The inserts of this sheet, grouped once above; the queue is a deque: popping from
        # the head of a list shifts everything behind it, and the walk goes quadratic.
        seeds = [(pos, name, False) for pos, name in inserts_by_space.get(space, [])]
        seeds += [((0.0, 0.0), name, True) for name in dim_seeds.get(space, [])]
        seeds.sort(key=lambda e: (-e[0][1], e[0][0]))
        queue: deque = deque(seeds)
        visited: set[str] = set()
        while queue:
            pos, name, from_dims = queue.popleft()
            if not name or name in visited:
                continue
            visited.add(name)
            for _, lines in sorted(block_rows.get(name, []), key=lambda e: (-e[0][1], e[0][0])):
                for line in lines:
                    if from_dims and dimension_value(line):
                        if line not in numbers:
                            numbers.append(line)
                    else:
                        out.append([line])
            for child in children.get(name, []):
                queue.append(((0.0, 0.0), child, from_dims))
        return out

    # A table keeps its text in an anonymous *T block; its placement points at that block, and
    # the block handle may be absent (None) on a table that never resolved.
    table_space_rows: dict[str, list] = {}
    for space, names in placed["tables"].items():
        for name in names:
            if block_rows.get(name):
                table_space_rows.setdefault(space, []).append(
                    sorted(block_rows[name], key=lambda e: (-e[0][1], e[0][0])))

    received = (set(inserts_by_space) | set(space_rows) | set(dim_seeds)
                | set(table_space_rows) | set(content_per_space))
    sections = []
    for space in sheets_to_write(model_name, sheets, received):
        numbers: list[str] = []
        lines = [line for group in sheet_entries(space, numbers) for line in group]
        for entries in table_space_rows.get(space, []):
            lines.extend(line for _, group_lines in entries for line in group_lines)
        if numbers:
            lines.append("Dimensions: " + ", ".join(numbers))
        # A sheet of inscriptions, or of a drawing, is a page; a sheet of machine only is not.
        if lines or content_per_space.get(space, 0) > 0:
            sections.append({"name": space, "lines": lines})
    return {"sheets": sections, "layers": layer_names, "failed": failures,
            "text_lost": sorted(set(text_lost_of(failures)) | set(placed["lost"]))}


def main(version: str, *given: str) -> int:
    """The version stands first for ever: a worker of another one may give the rest in another way."""
    return _read(*given) if version == str(VERSION) else REPLACED


def _read(path: str, out: str, deadline_s: str, memory_mb: str, worker: str) -> int:
    # Windows keeps the number of a parent that is gone, and may put a launcher in between.
    parent = os.getppid() if sys.platform == "win32" else int(worker)
    if os.getppid() != parent:
        return ORPHANED
    try:
        import ezdwg  # noqa: F401
    except (ImportError, OSError) as exc:
        _write(out, {"error": f"{type(exc).__name__}: {exc}"})
        return NO_LIBRARY

    until = [time.monotonic() + float(deadline_s)]
    threading.Thread(target=_watch, args=(until, int(memory_mb), parent), daemon=True).start()
    try:
        found = extract(path)
    except BaseException as exc:  # a Rust panic arrives as pyo3's PanicException, which is not an
        # Exception; a drawing is somebody else's data, and whatever it holds, it is a refusal
        print(f"{path}: not read: {type(exc).__name__}: {exc}", file=sys.stderr)
        _write(out, {"error": f"{type(exc).__name__}: {exc}"[:300]})
        return BROKEN_FILE
    has_text = any(sheet["lines"] for sheet in found.get("sheets", []))
    action, why = loss_outcome(found.get("text_lost") or [], has_text)
    if action == "refuse":
        # no text at all and the text decoders stumbled: a broken file, not an empty one
        _write(out, {"error": "the drawing does not read: decoders failed: " + ", ".join(found.get("failed", []))})
        return BROKEN_FILE
    if why.startswith("partial:"):
        print(f"{path}: read with lost text: {why[len('partial:'):]}", file=sys.stderr)
    _write(out, found)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
