"""docling_office reader: xlsx, xlsm, pptx and docx through Docling's native input.

The manifest declares what this reader covers, because extensions are the
source of truth for the ext→reader map.

.xlsm rides the same path: Docling reads it as InputFormat.XLSX, and the macro
part is never executed or read — the output carries sheets and comments only.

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
from pathlib import Path
from types import SimpleNamespace

from letapis_extract.readers.base import Figure, ReaderManifest, Refusal, ResultFolder

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="docling_office",
        extensions=[".xlsx", ".xlsm", ".pptx", ".docx"],
        # version 4: index.md links its pictures; the bump makes the engine
        # re-read documents read before the links existed.
        version=4,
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
    from docling.document_converter import DocumentConverter
    from docling_core.transforms.serializer.markdown import MarkdownParams
    from docling_core.transforms.serializer.markdown_excel import (
        MsExcelMarkdownDocSerializer,
    )
    from docling_core.types.doc import ContentLayer, GroupLabel, ImageRefMode

    return SimpleNamespace(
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
        if path.suffix.lower() not in declared:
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
            result = converter.convert(path)
            _shape_notes(result.document, loaded)
            # Figures first: extracting one leaves its link for the serializer.
            figures, lost = _extract_figures(result.document)
            markdown = _to_markdown(result.document, path.suffix.lower(), loaded)
        except (ImportError, OSError) as exc:
            # Module loading and I/O are the environment wherever they surface,
            # including deep inside convert() — as in the sibling readers.
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"docling runtime unavailable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # docling's exception hierarchy is not the contract
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
        return ResultFolder(markdown=markdown, figures=figures, pictures_left=lost)


#: What a speaker note is marked with: the note is the author's words, but not
#: the words on the slide, and a search has to tell them apart.
SPEAKER_NOTE_MARK = "## Speaker notes"


def _resolved(ref, document):
    resolve = getattr(ref, "resolve", None)
    return resolve(document) if resolve is not None else ref


def _shape_notes(document, loaded) -> None:
    """Keep in NOTES what a person wrote; move a tool's marks to a layer no export reads."""
    for item in document.texts:
        if item.content_layer != loaded.content_layer.NOTES:
            continue
        label = getattr(_resolved(item.parent, document), "label", None)
        if label is loaded.group_label.COMMENT_SECTION:
            continue
        if label is loaded.group_label.CHAPTER:
            item.text = f"{SPEAKER_NOTE_MARK}\n\n{item.text}"
            continue
        item.content_layer = loaded.content_layer.INVISIBLE

    for group in document.groups:
        if group.label is loaded.group_label.SHEET and not group.children:
            group.content_layer = loaded.content_layer.INVISIBLE


def _to_markdown(document, suffix: str, loaded) -> str:
    """Only the Excel serializer prints sheet names, and only NOTES carries comments."""
    layers = {loaded.content_layer.BODY, loaded.content_layer.NOTES}
    if suffix in (".xlsx", ".xlsm"):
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
