"""docling_office reader: Microsoft Office, LibreOffice and Apple files through Docling's native input.

The manifest declares what this reader covers, because extensions are the
source of truth for the ext→reader map.

The files with macros ride the same path, Docling reads them as the ones without:
the macro part is never executed or read.

The boundary between environment and file lives in one place: read() runs the
environment half (every import plus the converter build) inside one try —
anything raised there is needs_runtime_unavailable — and the file half
(convert, serialize, figures) inside another — a parse error there is
corrupt_input, while ImportError/OSError staying needs_runtime_unavailable
wherever they surface, as in the sibling readers. The file half imports
nothing of its own.
"""

from __future__ import annotations

import io
import logging
import re
import zipfile
from functools import partial
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

from letapis_extract.readers.base import Figure, ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.docling_tall_tables import repair, tall_table_refusal
from letapis_extract.readers.zipped_document import as_presentation, has_a_password, with_list_headers

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1

MICROSOFT = [".xlsx", ".xlsm", ".pptx", ".pptm", ".ppsx", ".docx", ".docm"]
LIBREOFFICE = [".odt", ".ods", ".odp"]
APPLE = [".pages", ".numbers", ".key"]
SPREADSHEETS = (".xlsx", ".xlsm", ".ods", ".numbers")


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="docling_office",
        extensions=[*MICROSOFT, *LIBREOFFICE, *APPLE],
        # version 5: footnotes, page headers and footers are in the text; the bump makes the
        # engine read again the documents read without them.
        version=5,
        resource_class="light",
        options={},
        content_rule="any",
        protocol_version=PROTOCOL_VERSION,
        requires=["docling"],
        build=build_reader,
        warm=warm,
    )


def build_reader(
    max_file_bytes: int, model_url: str = "", model_name: str = "",
    converter_factory=None,
) -> "DoclingOfficeReader":
    """The declaration's factory: the service calls it with its numbers.

    ``model_url``/``model_name`` are the model server's address and served
    name; an office reader has no model and ignores both. ``converter_factory``
    is a seam for probes; the service passes nothing and gets the real Docling
    converter.
    """
    return DoclingOfficeReader(
        max_file_bytes=max_file_bytes, converter_factory=converter_factory
    )


def _load_runtime():
    """Every third-party import this reader makes, gathered in one place.

    The file phase binds symbols from the returned namespace and performs no
    imports of its own, so a partially initialized module can never surface
    there as a verdict on the file.
    """
    import odfdo  # noqa: F401  Docling keeps quiet about its absence until the first .odt
    from docling.backend.iwork import archives
    from docling.backend.utils.archive_limits import (
        ArchiveLimitError,
        ArchiveLimits,
        check_archive_limits,
    )
    from docling.datamodel.backend_options import MsWordBackendOptions
    from docling.document_converter import DocumentConverter
    from docling_core.transforms.serializer.markdown import MarkdownParams
    from docling_core.transforms.serializer.markdown_excel import (
        MsExcelMarkdownDocSerializer,
    )
    from docling_core.types.doc import ContentLayer, DocItemLabel, GroupLabel, ImageRefMode

    docling = version("docling-slim")
    limits = ArchiveLimits.from_options(MsWordBackendOptions())
    repair(archives, docling)
    return SimpleNamespace(
        docling=docling,
        # Docling checks the unpacked size of a Word file and not of an OpenDocument one.
        check_unpacked_size=partial(check_archive_limits, limits=limits),
        unpacked_limits=limits,
        too_much_unpacked=ArchiveLimitError,
        item_label=DocItemLabel,
        document_converter=DocumentConverter,
        markdown_params=MarkdownParams,
        excel_serializer=MsExcelMarkdownDocSerializer,
        content_layer=ContentLayer,
        group_label=GroupLabel,
        image_links=ImageRefMode.REFERENCED,
    )


def _default_environment():
    """The environment half of read(): imports, then the converter."""
    loaded = _load_runtime()
    return loaded, loaded.document_converter()


def warm():
    """Run the environment half in the startup thread: every import this
    reader needs is already in sys.modules before any pool thread exists.

    The set covers every declared format, including the Excel serializer the
    light formats never touch: a partially broken install must surface at
    startup, as an unavailable reader with a reason, not mid-read.
    """
    _load_runtime()


class DoclingOfficeReader:
    """read(path, workdir): office documents through Docling. Embedded pictures
    are extracted into figures — fig_N.png bytes with md left empty; the executor's
    second pass fills fig_N.md with the pictures reader's text, so
    this reader never needs to know the pictures reader's name."""

    def __init__(self, max_file_bytes: int, converter_factory=None):
        self.max_file_bytes = max_file_bytes
        self._environment = converter_factory or _default_environment

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        declared = manifest().extensions
        suffix = path.suffix.lower()
        if suffix not in declared:
            return Refusal(
                code="unsupported_ext",
                message=f"reader declares {declared}, got {path.suffix!r}",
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
            # Environment: the runtime is missing or broken, never the file.
            loaded, converter = self._environment()
        except Exception as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"docling runtime unavailable: {type(exc).__name__}: {exc}",
            )
        try:
            # File: convert and serialize this document with the bound symbols.
            source = path
            if suffix == ".ppsx" or (suffix not in MICROSOFT and zipfile.is_zipfile(path)):
                source = _looked_into(path, Path(workdir), suffix, loaded)
                if isinstance(source, Refusal):
                    return source
            result = converter.convert(source)
            if suffix in APPLE:
                rows = (table.data.num_rows for table in result.document.tables)
                if unsure := tall_table_refusal(rows, loaded.docling):
                    return unsure
            _shape_notes(result.document, loaded, suffix)
            _shape_furniture(result.document, loaded)
            # Figures first: extracting one leaves its link for the serializer.
            figures, lost = _extract_figures(result.document)
            markdown = _to_markdown(result.document, suffix, loaded)
        except (ImportError, OSError) as exc:
            # Module loading and I/O are the environment wherever they surface,
            # including deep inside convert() — as in the sibling readers.
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"docling runtime unavailable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # docling's exception hierarchy is not the contract
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
        if suffix not in MICROSOFT and not (markdown.strip() or figures or lost):
            return Refusal(code="no_text", message=f"{path.name}: the document is empty")
        return ResultFolder(markdown=markdown, figures=figures, pictures_left=lost)


def _looked_into(path: Path, workdir: Path, suffix: str, loaded) -> Path | Refusal:
    """The file for Docling, or why it is not worth opening. The sizes come first: they stand in
    the list of the archive, and nothing is unpacked before they are known to be sane."""
    with zipfile.ZipFile(path) as package:
        try:
            loaded.check_unpacked_size(package)
        except loaded.too_much_unpacked:
            return Refusal(code="too_big", message=_what_is_too_big(package.infolist(), loaded.unpacked_limits))
        if has_a_password(package):
            return Refusal(code="corrupt_input", message=f"{path.name}: protected by a password")
        if suffix == ".ppsx":
            return as_presentation(package, path, workdir)
        return with_list_headers(package, path, workdir) if suffix in LIBREOFFICE else path


def _what_is_too_big(parts: list[zipfile.ZipInfo], limits) -> str:
    """In words of our own: Docling names its setting max_file_bytes, and ours of that name is another one."""
    megabyte = 2**20
    largest = max(parts, key=lambda part: part.file_size)
    total = sum(part.file_size for part in parts)
    if largest.file_size > limits.max_file_bytes:
        return (f"{largest.filename} inside the document unpacks to {largest.file_size / megabyte:.0f} MB, "
                f"the limit is {limits.max_file_bytes // megabyte} MB")
    if total > limits.max_total_bytes:
        return (f"the document unpacks to {total / megabyte:.0f} MB, "
                f"the limit is {limits.max_total_bytes // megabyte} MB")
    return f"the document has {len(parts)} parts, the limit is {limits.max_member_count}"


#: What a speaker note is marked with: the note is the author's words, but not
#: the words on the slide, and a search has to tell them apart.
SPEAKER_NOTE_MARK = "Speaker notes"


def _resolved(ref, document):
    resolve = getattr(ref, "resolve", None)
    return resolve(document) if resolve is not None else ref


#: How Docling opens the text of a comment, whichever program it came from.
COMMENT_MARK = "[author:"


def _ancestors(node, document) -> list:
    """The nodes above, the nearest first."""
    above = []
    while getattr(node, "parent", None) is not None:
        node = _resolved(node.parent, document)
        above.append(node)
    return above


def _shape_notes(document, loaded, suffix: str) -> None:
    """Keep in NOTES what a person wrote; move a tool's marks to a layer no export reads."""
    marked = set()
    for item in list(document.texts):
        if item.content_layer != loaded.content_layer.NOTES:
            continue
        above = _ancestors(item, document)
        labels = [getattr(node, "label", None) for node in above]
        if loaded.group_label.COMMENT_SECTION in labels:
            continue
        if suffix == ".pages" or suffix == ".key" and item.text.startswith(COMMENT_MARK):
            continue  # its comments lie outside any comment section
        if loaded.group_label.CHAPTER not in labels:
            item.content_layer = loaded.content_layer.INVISIBLE
            continue
        # A bullet or a paragraph with a link lies in a group of its own under the slide.
        depth = labels.index(loaded.group_label.CHAPTER)
        slide, first = above[depth], above[depth - 1] if depth else item
        if slide.self_ref not in marked:
            marked.add(slide.self_ref)
            document.insert_heading(
                first, SPEAKER_NOTE_MARK, level=1, after=False,
                content_layer=loaded.content_layer.NOTES,
            )

    for group in document.groups:
        if suffix == ".ods" and group.name.startswith(ODS_SHEET):
            group.label, group.name = loaded.group_label.SHEET, group.name.removeprefix(ODS_SHEET)
        if group.label is loaded.group_label.SHEET and not group.children:
            group.content_layer = loaded.content_layer.INVISIBLE


#: Docling names the sheets of an .ods this way, under a label the Excel serializer does not print.
ODS_SHEET = "sheet: "
#: The number of a page or of a slide: up to four digits, alone or set off by a tab. A longer one
#: is the number of the document itself.
_PAGE_NUMBER = r"\d{1,4}"
_PAGE_NUMBER_BY_A_TAB = re.compile(rf"^{_PAGE_NUMBER}\s*\t\s*|\s*\t\s*{_PAGE_NUMBER}$")
_NOTHING_BUT_A_PAGE_NUMBER = re.compile(rf"\W*({_PAGE_NUMBER})?\W*")


def _without_page_number(said: str) -> str:
    """What a page header says on every page alike; nothing when it only numbers the pages."""
    said = _PAGE_NUMBER_BY_A_TAB.sub("", said)
    return "" if _NOTHING_BUT_A_PAGE_NUMBER.fullmatch(said) else said


def _shape_furniture(document, loaded) -> None:
    """Move to NOTES, which is printed, what stands around the pages: every footnote, and a page
    header or footer once however many sections or slides repeat it. Only the furniture is moved:
    words the author hid lie among it in a layer of their own."""
    furniture = loaded.content_layer.FURNITURE
    containers = (loaded.group_label.SECTION, loaded.group_label.CHAPTER, loaded.group_label.UNSPECIFIED)
    printed: set[str] = set()

    def show(node) -> None:
        if node.content_layer == furniture:
            node.content_layer = loaded.content_layer.NOTES
        for child in node.children:
            show(_resolved(child, document))

    def words(node) -> str:
        if node.content_layer != furniture:
            return ""
        data = getattr(node, "data", None)
        own = " ".join(cell.text for cell in data.table_cells) if data else getattr(node, "text", "")
        return " ".join([own, *(words(_resolved(child, document)) for child in node.children)]).strip()

    def visit(node) -> None:
        if node.content_layer == furniture and getattr(node, "label", None) not in containers:
            if not _is_footnote(node, document, loaded):
                said = _without_page_number(words(node))
                if not said or said in printed:
                    return
                printed.add(said)
            show(node)
            return
        if node.content_layer == furniture:
            node.content_layer = loaded.content_layer.NOTES
        for child in node.children:
            visit(_resolved(child, document))

    visit(document.body)


def _is_footnote(node, document, loaded) -> bool:
    """A footnote of several runs is a group, and only its runs carry the label."""
    if getattr(node, "label", None) == loaded.item_label.FOOTNOTE:
        return True
    return any(_is_footnote(_resolved(child, document), document, loaded) for child in node.children)


def _to_markdown(document, suffix: str, loaded) -> str:
    """Only the Excel serializer prints sheet names, and only NOTES carries comments."""
    layers = {loaded.content_layer.BODY, loaded.content_layer.NOTES}
    if suffix in SPREADSHEETS:
        return loaded.excel_serializer(
            doc=document,
            params=loaded.markdown_params(layers=layers, image_mode=loaded.image_links),
        ).serialize().text
    return document.export_to_markdown(
        included_content_layers=layers, image_mode=loaded.image_links
    )


def _extract_figures(document) -> tuple[list[Figure], dict[int, int]]:
    """Embedded pictures as fig_N.png bytes; fig_N.md starts empty — the pictures
    reader (found by routing on .png, without its name) fills the text in the
    executor's second pass. A picture that cannot be read is counted by its page, not fatal.
    An extracted picture is left pointing at its file, which is the link index.md gets."""
    figures: list[Figure] = []
    lost: dict[int, int] = {}
    for picture in getattr(document, "pictures", None) or []:
        if picture.image is None and getattr(getattr(picture, "meta", None), "tabular_chart", None):
            continue  # a chart drawn from numbers: it has no image, and the numbers are in the text
        try:
            pil_image = picture.image.pil_image
            buffer = io.BytesIO()
            pil_image.save(buffer, format="PNG")
            png = buffer.getvalue()
        except Exception as exc:  # one unreadable picture does not fail the whole document
            page = picture.prov[0].page_no if getattr(picture, "prov", None) else 0
            lost[page] = lost.get(page, 0) + 1
            log.warning("a picture was not taken: %s: %s", type(exc).__name__, exc)
            continue
        figures.append(Figure(index=len(figures) + 1, png=png, md=""))
        picture.image.uri = Path(f"fig_{len(figures)}.png")
    return figures, lost
