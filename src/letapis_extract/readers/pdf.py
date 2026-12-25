"""PDF reader: a page with a text layer goes to the standard Docling pipeline, a page
without one goes to the model of the pictures reader — over the network,
the model server address being the service config's `model.url`.

The file is judged page by page (a mixed PDF is normal): consecutive pages of one
kind are read together, the text is assembled in the page order of the file. A
scanned page is drawn to a PNG and handed to the pictures reader, so the server and
its lock are the same single ones the service already has.

A picture on a page with a text layer becomes a figure: Docling says where it is, and
this reader cuts it out of the page and takes the words the document carries inside
it. Docling's own cutting would keep every page of the file drawn in memory until the
last one is read. What a model sees in the picture is the executor's second pass.

The reader reports its own
read deadline (`deadline_s`), because the service's single per-file number is shorter
than an honest reading of a long file.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby
from math import hypot
from pathlib import Path

from letapis_extract.readers.base import Figure, ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.pictures import PROBE_TIMEOUT_S, VLM_CALL_TIMEOUT_S

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
EXTENSIONS = [".pdf"]
# Non-space characters a page must carry to count as having a text layer; a cover with
# one line passes, a scan (0) and a stray artefact does not.
LAYER_MIN_CHARS = 20
# 200 dpi is what the scanned pages of the reference set were drawn at.
RENDER_DPI = 200
# A poster-sized page drawn at 200 dpi would be hundreds of megapixels; the model and
# the image loader both choke on that, and a longer side than this adds nothing to a read.
MAX_RENDER_SIDE_PX = 3500
# A picture below this share of its page is an icon or a logo: measured on 431 pictures
# of four documents, a limit in pixels let all but one of the icons through.
MIN_FIGURE_SHARE = 0.01
# A raster of this share is what the engine sends a file here for; the layout may still not call it a picture.
MIN_RASTER_SHARE = 0.02
# The same raster on this many pages is a backdrop or a letterhead, not a figure.
BACKDROP_PAGES = 3
# A raster with this share of its pixels in one narrow band of grey is an empty rectangle.
BLANK_PIXEL_SHARE = 0.985
# The long side a raster is drawn at to ask whether it is blank: at its own size 100 Mpix took 1 GB.
BLANK_SIDE_PX = 1000
# Text cut into strips (screens of a device, a line of a dialog) reaches 11-12; past this it is a rule.
MAX_RASTER_ASPECT = 20
# A raster this large under fewer words than this is a scan with a stamp on it, not a page of text.
STAMP_RASTER_SHARE = 0.8
STAMP_MAX_WORDS = 30
# What a picture drawn in lines is cut at; a raster that lies in the PDF finer keeps its own pixels.
FIGURE_DPI = 144
# A raster holding a smaller share of the figure does not set the size it is cut at.
MIN_SHARE_OF_FIGURE = 0.02
# A raster does not make its figure larger than this: the strong model is sent no more, only the file grows.
MAX_FIGURE_PIXELS = 3_686_400
# Unicode categories of a code that stands for no letter: control, private use, unassigned.
_NOT_A_LETTER = {"Cc", "Co", "Cn"}

# Deadline of one read, seconds: a base for a cold start (standard weights 24 s cold,
# model 10 s) plus a share per page. A layer page took up to 2.6 s on the standard pipeline.
BASE_S = 30.0
LAYER_PAGE_S = 6.0
# A scan page may take two model calls with a port probe each, one more probe, and its drawing.
DRAW_ROOM_S = 14.0
SCAN_PAGE_S = 2 * (VLM_CALL_TIMEOUT_S + PROBE_TIMEOUT_S) + PROBE_TIMEOUT_S + DRAW_ROOM_S
# This many scan pages unanswered in a row mean the model is not coping: the file is refused.
UNREAD_IN_A_ROW = 3
# A file may lose this share of its non-blank scan pages to a silent server, not more.
MAX_SILENT_SHARE = 0.25

# Pages of one read in Docling's pipeline at once: a buffer of one batch in front of the layout model.
STD_PAGES_IN_FLIGHT = 4

# The standard converter is built once: its layout weights load on the first convert.
_STD_CONVERTER = None


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    from letapis_extract.readers import pictures

    return ReaderManifest(
        name="pdf",
        extensions=list(EXTENSIONS),
        version=4,
        resource_class="heavy_vlm",
        spare=True,
        options={},
        content_rule="any",
        protocol_version=PROTOCOL_VERSION,
        # cv2 rides with the extra: TableFormer imports it at module scope, so
        # its absence must surface as unavailable-with-reason, not as a refusal
        # on every layer page at read time.
        requires=["cv2", "docling", "docling_parse", "pypdfium2"],
        build=build_reader,
        warm=warm,
        model={"model": pictures.MODEL_REPO, "runtime": "api"},
    )


def warm():
    """Land the runtime's modules in the startup thread; the pipeline and its
    weights still build on the first convert, as the RSS bound was measured."""
    from docling.datamodel import backend_options, base_models, pipeline_options  # noqa: F401
    from docling import document_converter  # noqa: F401
    import pypdfium2  # noqa: F401


def build_reader(
    max_file_bytes: int, std_converter_factory=None, scan_reader=None,
    model_url: str = "", model_name: str = "",
) -> "PdfReader":
    """The declaration's factory. Building is cheap: nothing heavy is loaded here.

    ``std_converter_factory`` and ``scan_reader`` are seams for probes; the service
    passes nothing and gets Docling's standard pipeline and the pictures reader,
    which calls the model server at ``model_url`` under the served ``model_name``.
    """
    return PdfReader(
        max_file_bytes=max_file_bytes,
        std_converter_factory=std_converter_factory,
        scan_reader=scan_reader,
        model_url=model_url,
        model_name=model_name,
    )


def pdf_deadline_s(layer_pages: int, scan_pages: int) -> float:
    """Seconds one read of a file with these page counts may take."""
    return BASE_S + layer_pages * LAYER_PAGE_S + scan_pages * SCAN_PAGE_S


def _get_std_converter():
    global _STD_CONVERTER
    if _STD_CONVERTER is None:
        from docling.datamodel.backend_options import ThreadedDoclingParseBackendOptions
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        # OCR off: a page here has a text layer; a scan never reaches this pipeline.
        options = PdfPipelineOptions(do_ocr=False, max_pages_in_flight=STD_PAGES_IN_FLIGHT)
        converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(
                    pipeline_options=options,
                    backend_options=ThreadedDoclingParseBackendOptions(max_concurrent_results=1),
                )
            }
        )
        # Build the pipeline and pull its weights now: a missing dependency or weight
        # file is the runtime failing, not the file, and must surface as such.
        converter.initialize_pipeline(InputFormat.PDF)
        _STD_CONVERTER = converter
    return _STD_CONVERTER


def page_has_layer(page) -> bool:
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range()
    finally:
        textpage.close()
    return len("".join(text.split())) >= LAYER_MIN_CHARS


def _kinds_of(document) -> list[bool]:
    kinds = []
    for index in range(len(document)):
        page = document[index]
        try:
            kinds.append(page_has_layer(page))
        finally:
            page.close()
    return kinds


def page_kinds(path: Path) -> list[bool]:
    """Per page of the file: True when it has a text layer, False when it is a scan."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        return _kinds_of(document)
    finally:
        document.close()


def render_scale(width_pt: float, height_pt: float) -> float:
    """Drawing scale of a page: 200 dpi, but never beyond the pixel cap of the long side."""
    return min(RENDER_DPI / 72, MAX_RENDER_SIDE_PX / max(width_pt, height_pt, 1.0))


def _to_pdf_frame(rect: tuple, rotation: int, width: float, height: float, origin: tuple) -> tuple:
    """A rect of the page as it is seen, in the frame PDFium keeps its text in: unturned
    and counted from the corner of the paper, not of the visible part."""
    left, bottom, right, top = rect
    if rotation == 90:
        left, bottom, right, top = height - top, left, height - bottom, right
    elif rotation == 180:
        left, bottom, right, top = width - right, height - top, width - left, height - bottom
    elif rotation == 270:
        left, bottom, right, top = bottom, width - right, top, width - left
    return left + origin[0], bottom + origin[1], right + origin[0], top + origin[1]


def _layer_words(page, rect: tuple) -> list[tuple[str, bool]]:
    """(word, named) of the text layer inside the rect (bottom-left origin, as seen).

    A word is not named when the font does not name a letter of it: PDFium answers a
    plain but wrong letter, and only its own mark tells the two apart."""
    import pypdfium2.raw as raw

    width, height = page.get_size()
    left, bottom, right, top = _to_pdf_frame(
        rect, page.get_rotation(), width, height, page.get_bbox()[:2]
    )
    words: list[tuple[str, bool]] = []
    word, named = "", True
    textpage = page.get_textpage()
    try:
        for index in range(textpage.count_chars()):
            char = chr(raw.FPDFText_GetUnicode(textpage.raw, index))
            if char == "\x02":  # how PDFium spells a hyphen that ends a line
                char = "-"
            inside = False
            if not char.isspace():
                x0, y0, x1, y1 = textpage.get_charbox(index)
                inside = left <= (x0 + x1) / 2 <= right and bottom <= (y0 + y1) / 2 <= top
            if inside:
                word += char
                named = named and raw.FPDFText_HasUnicodeMapError(textpage.raw, index) != 1
                continue
            words.append((word, named))
            word, named = "", True
    finally:
        textpage.close()
    words.append((word, named))
    return [(_whole(w), n) for w, n in words if w]


def _labels_in(page, rect: tuple) -> str:
    """The readable words of the text layer inside the rect."""
    return " ".join(filter(None, (_readable(word) for word, named in _layer_words(page, rect) if named)))


def _whole(word: str) -> str:
    """PDFium gives a character outside the basic plane as two halves."""
    return word.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _readable(word: str) -> str:
    """The word, or nothing when a code in it stands for no letter."""
    word = _whole(word)
    if "\ufffd" in word or any(unicodedata.category(c) in _NOT_A_LETTER for c in word):
        return ""
    return word


def _to_seen_frame(rect: tuple, rotation: int, width: float, height: float, origin: tuple) -> tuple:
    """The inverse of `_to_pdf_frame`: a rect of the paper as it is seen on the page."""
    left, bottom, right, top = (rect[0] - origin[0], rect[1] - origin[1],
                                rect[2] - origin[0], rect[3] - origin[1])
    if rotation == 90:
        return bottom, height - right, top, height - left
    if rotation == 180:
        return width - right, height - top, width - left, height - bottom
    if rotation == 270:
        return width - top, left, width - bottom, right
    return left, bottom, right, top


def _rasters(page) -> list:
    """(image object, box as seen, share of the page, digest) of every raster of a readable size.
    A raster whose data cannot be read is skipped alone, and costs the page no text."""
    import pypdfium2.raw as raw

    found = []
    try:
        width, height = page.get_size()
        for item in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=4):
            try:
                left, bottom, right, top = _to_seen_frame(
                    _page_bounds(item), page.get_rotation(), width, height, page.get_bbox()[:2]
                )
                left, bottom = max(left, 0.0), max(bottom, 0.0)
                right, top = min(right, width), min(top, height)
                if right <= left or top <= bottom:
                    continue
                share = (right - left) * (top - bottom) / (width * height)
                if share >= MIN_RASTER_SHARE:
                    found.append((item, (left, bottom, right, top), share, _digest(item)))
            except Exception as exc:
                log.warning("a raster of a page was not read: %s: %s", type(exc).__name__, exc)
    except Exception as exc:  # the list of objects breaks off: what was read stays
        log.warning("the rasters of a page were not read: %s: %s", type(exc).__name__, exc)
    return found


def _page_bounds(item) -> tuple:
    """Bounds on the page: PDFium counts an object inside a form in the frame of the form."""
    bounds = item.get_bounds()
    form = item.container
    while form is not None:
        bounds = form.get_matrix().on_rect(*bounds)
        form = form.container
    return bounds


def _digest(image) -> str:
    return hashlib.sha256(bytes(image.get_data())).hexdigest()


def _is_blank(image) -> bool:
    import pypdfium2 as pdfium
    from PIL import Image

    try:
        placed = image.get_matrix()
        side = max(abs(placed.a) + abs(placed.c), abs(placed.b) + abs(placed.d))
        image.set_matrix(pdfium.PdfMatrix(*placed.get()).scale(BLANK_SIDE_PX / side, BLANK_SIDE_PX / side))
        try:
            bitmap = image.get_bitmap(render=True, scale_to_original=False)
        finally:
            image.set_matrix(placed)  # the figure is cut from this same page
        picture = bitmap.to_pil()
        if "A" in picture.getbands():  # a drawing on a transparent ground is black all over without it
            picture = Image.alpha_composite(Image.new("RGBA", picture.size, "white"), picture.convert("RGBA"))
        histogram = picture.convert("L").histogram()
    except Exception:  # a raster PDFium cannot draw alone is kept: the page draws it
        return False
    band = max(sum(histogram[max(0, grey - 8):grey + 9]) for grey in range(0, 256, 4))
    return band > BLANK_PIXEL_SHARE * sum(histogram)


def _backdrops(document, kinds: list[bool]) -> set[str]:
    """Digests of the rasters that repeat over the pages with a layer."""
    pages: dict[str, set[int]] = {}
    for number, has_layer in enumerate(kinds, start=1):
        if not has_layer:
            continue
        page = document[number - 1]
        try:
            for *_, digest in _rasters(page):
                pages.setdefault(digest, set()).add(number)
        finally:
            page.close()
    return {digest for digest, numbers in pages.items() if len(numbers) >= BACKDROP_PAGES}


def _stamped_pages(document, kinds: list[bool]) -> set[int]:
    """Numbers of the pages that have a layer and are scans with a stamp all the same."""
    stamped = set()
    for number, has_layer in enumerate(kinds, start=1):
        if not has_layer:
            continue
        page = document[number - 1]
        try:
            if not any(share >= STAMP_RASTER_SHARE for _, _, share, _ in _rasters(page)):
                continue
            textpage = page.get_textpage()
            try:
                words = len(textpage.get_text_range().split())
            finally:
                textpage.close()
            if words < STAMP_MAX_WORDS:
                stamped.add(number)
        finally:
            page.close()
    return stamped


def _covered(box: tuple, others: list[tuple], grid: int = 20) -> float:
    """The share of the box that lies under the other boxes."""
    left, bottom, right, top = box
    hit = 0
    for i in range(grid):
        for j in range(grid):
            x = left + (i + 0.5) * (right - left) / grid
            y = bottom + (j + 0.5) * (top - bottom) / grid
            hit += any(a <= x <= c and b <= y <= d for a, b, c, d in others)
    return hit / grid / grid


def _own_scale(raster) -> float:
    """Pixels of the raster to a point of the page. Its bounds do not tell: they grow with
    a turn, and inside a form PDFium counts them in the frame of the form."""
    placed = raster.get_matrix()
    form = raster.container
    while form is not None:
        placed = placed.multiply(form.get_matrix())
        form = form.container
    width, height = raster.get_px_size()
    return max(width / hypot(placed.a, placed.b), height / hypot(placed.c, placed.d))


def _figure_scale(page, box: tuple) -> float:
    """The scale the figure is cut at: its finest raster keeps its own pixels, within the limits."""
    import pypdfium2.raw as raw

    left, bottom, right, top = box
    width, height = right - left, top - bottom
    side_limit = MAX_RENDER_SIDE_PX / max(width, height)
    own = 0.0
    try:
        page_size, turn, origin = page.get_size(), page.get_rotation(), page.get_bbox()[:2]
        for raster in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=4):
            try:
                a, b, c, d = _to_seen_frame(_page_bounds(raster), turn, *page_size, origin)
                shared = max(0.0, min(c, right) - max(a, left)) * max(0.0, min(d, top) - max(b, bottom))
                if shared > MIN_SHARE_OF_FIGURE * width * height:
                    own = max(own, _own_scale(raster))
            except Exception as exc:
                log.warning("a raster of a figure was not measured: %s: %s", type(exc).__name__, exc)
    except Exception as exc:  # the list of objects breaks off: the figure is cut by what was measured
        log.warning("the rasters of a figure were not measured: %s: %s", type(exc).__name__, exc)
    # PDFium rounds each side up, by less than a pixel.
    pixel_limit = (MAX_FIGURE_PIXELS / (width * height)) ** 0.5 - 1 / min(width, height)
    return max(min(FIGURE_DPI / 72, side_limit), min(own, side_limit, pixel_limit))


def _cut_box(page, box: tuple, index: int) -> Figure:
    """The rect of the page (as seen, bottom-left origin) as a figure with its words."""
    width, height = page.get_size()
    left, bottom, right, top = box
    image = page.render(
        scale=_figure_scale(page, box), crop=(left, bottom, width - right, height - top)
    ).to_pil().convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return Figure(index=index, png=buffer.getvalue(), md="", labels=_labels_in(page, box))


def _cut_missed_rasters(
    document, read, number: int, taken: list[tuple], backdrops: set[str], figures: list[Figure]
) -> None:
    """Rasters of the page the layout did not call pictures join `figures` and the document."""
    page = document[number - 1]
    try:
        for image, box, _, digest in _rasters(page):
            left, bottom, right, top = box
            sides = sorted((right - left, top - bottom))
            if sides[1] > MAX_RASTER_ASPECT * sides[0] or _covered(box, taken) > 0.5:
                continue
            if digest in backdrops or _is_blank(image):
                continue
            try:
                figure = _cut_box(page, box, len(figures) + 1)
                _place(read, number, box, figure)
            except Exception as exc:  # one raster never costs the page its other ones
                log.warning("a raster of page %d was not cut out: %s: %s",
                            number, type(exc).__name__, exc)
                continue
            figures.append(figure)
            taken.append(box)
    finally:
        page.close()


def _place(read, number: int, box: tuple, figure: Figure) -> None:
    """A picture item for the figure, after the last thing of its page."""
    from docling_core.types.doc import BoundingBox, ProvenanceItem

    where = ProvenanceItem(
        page_no=number, charspan=(0, 0),
        bbox=BoundingBox(l=box[0], t=box[3], r=box[2], b=box[1], coord_origin="BOTTOMLEFT"),
    )
    last = None
    for item, _ in read.iterate_items(with_groups=False, traverse_pictures=True):
        if item.prov and item.prov[0].page_no <= number:
            last = item
    while last is not None and last.parent is not None and last.parent.cref != read.body.self_ref:
        last = last.parent.resolve(read)
    if last is None:
        picture = read.add_picture(prov=where)
    else:
        picture = read.insert_picture(sibling=last, prov=where, after=True)
    _link(picture, figure, box)


def _keep_furniture(read, written: dict[str, list[tuple[list[int], int]]]) -> None:
    """A running head or foot is written once; a line is a repeat of a written one when it is
    the same or only its page number moved. `written`: line shape -> (numbers, page)."""
    from docling_core.types.doc import ContentLayer

    for item in getattr(read, "texts", ()):
        if item.content_layer != ContentLayer.FURNITURE or item.text.strip().isdigit():
            continue
        line = " ".join(item.text.split()).lower()
        numbers = [int(number) for number in re.findall(r"\d+", line)]
        page = item.prov[0].page_no if item.prov else 0
        earlier = written.setdefault(re.sub(r"\d+", "#", line), [])
        if any(_repeats(numbers, page, *other) for other in earlier):
            continue
        earlier.append((numbers, page))
        item.content_layer = ContentLayer.BODY


def _repeats(numbers: list[int], page: int, written: list[int], written_page: int) -> bool:
    moved = [number - other for number, other in zip(numbers, written) if number != other]
    return not moved or moved == [page - written_page]


def _drop_labelled_words(document, read, cut: list) -> None:
    """A text hung on a cut picture goes when the figure's labels have all its words; a
    word the labels lack keeps it, unless the font misreads that word. Captions and footnotes stay. `cut`: (picture, figure)."""
    doomed, misread, seen = [], {}, set()
    for picture, figure in cut:
        number = picture.prov[0].page_no
        if number not in misread:
            page = document[number - 1]
            try:
                words = _layer_words(page, (-1e6, -1e6, 1e6, 1e6))
            finally:
                page.close()
            misread[number] = ({word for word, named in words if not named}
                               - {word for word, named in words if named})
        unspoken = Counter(figure.labels.split())  # each word of the labels covers one in the text
        stay = {ref.cref for ref in (*picture.captions, *picture.footnotes)}
        under = list(picture.children)[::-1]
        while under:
            ref = under.pop()
            if ref.cref in stay or ref.cref in seen:
                continue
            seen.add(ref.cref)
            item = ref.resolve(read)
            # Deleting an item takes everything under it: a list or a group is walked, never deleted.
            if item.children:
                under.extend(item.children[::-1])
                continue
            if not hasattr(item, "text"):
                continue
            said = Counter(word for word in item.text.split()
                           if word not in misread[number] and any(c.isalnum() for c in word))
            if not said - unspoken:
                unspoken -= said
                doomed.append(item)
    if not doomed:
        return
    try:
        read.delete_items(node_items=doomed)
    except ValueError as exc:  # the words stay twice rather than the file being refused
        log.warning("labelled words were not taken out of the text: %s", exc)


def _keep_formulas(read) -> None:
    """A formula is not decoded here; its own words stand instead of a placeholder."""
    for item in getattr(read, "texts", ()):
        if item.label == "formula" and not item.text:
            item.text = item.orig


def _cut_figure(document, picture, index: int) -> Figure | None:
    """The picture Docling found, cut out of its page; None when it is only an icon."""
    box = _picture_box(document, picture)
    if box is None:
        return None
    page = document[picture.prov[0].page_no - 1]
    try:
        return _cut_box(page, box, index)
    finally:
        page.close()


def _picture_box(document, picture) -> tuple | None:
    if not picture.prov:
        return None
    place = picture.prov[0]
    page = document[place.page_no - 1]
    try:
        width, height = page.get_size()
    finally:
        page.close()
    box = place.bbox.to_bottom_left_origin(height)
    left, bottom = max(box.l, 0.0), max(box.b, 0.0)
    right, top = min(box.r, width), min(box.t, height)
    if right <= left or top <= bottom:
        return None
    if (right - left) * (top - bottom) < MIN_FIGURE_SHARE * width * height:
        return None
    return left, bottom, right, top


def _link(picture, figure: Figure, box: tuple) -> None:
    """Point the picture at its file, which is the link the serializer writes."""
    from docling_core.types.doc import ImageRef, Size

    width, height = (int.from_bytes(figure.png[at:at + 4], "big") for at in (16, 20))
    picture.image = ImageRef(
        mimetype="image/png",
        dpi=round(72 * width / (box[2] - box[0])),
        size=Size(width=width, height=height),
        uri=Path(f"fig_{figure.index}.png"),
    )


def _draw_page(document, index: int, target: Path) -> None:
    page = document[index]
    try:
        width, height = page.get_size()
        page.render(scale=render_scale(width, height)).to_pil().convert("RGB").save(target, "PNG")
    finally:
        page.close()


@dataclass
class _ScanTally:
    """What happened to the scan pages of one file, across its runs of pages."""

    answered: int = 0
    silent: int = 0
    in_a_row: int = 0
    unread: dict[int, str] = field(default_factory=dict)
    last_refusal: Refusal | None = None


class PdfReader:
    """read(path, workdir): one PDF -> markdown, page by page."""

    def __init__(self, max_file_bytes: int, std_converter_factory=None, scan_reader=None,
                 model_url: str = "", model_name: str = ""):
        self.max_file_bytes = max_file_bytes
        self._std_factory = std_converter_factory or _get_std_converter
        self._scan_reader = scan_reader
        self._model_url = model_url
        self._model_name = model_name

    def deadline_s(self, path: Path) -> float | None:
        """The read deadline for this file; None when its pages cannot be counted."""
        try:
            import pypdfium2 as pdfium

            document = pdfium.PdfDocument(str(path))
            try:
                kinds = _kinds_of(document)
                stamped = len(_stamped_pages(document, kinds))
            finally:
                document.close()
        except Exception:
            return None
        layer = sum(kinds) - stamped
        return pdf_deadline_s(layer_pages=layer, scan_pages=len(kinds) - layer)

    def _scans(self):
        if self._scan_reader is None:
            from letapis_extract.readers import pictures

            self._scan_reader = pictures.build_reader(
                max_file_bytes=self.max_file_bytes, model_url=self._model_url,
                model_name=self._model_name,
            )
        return self._scan_reader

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
            import pypdfium2 as pdfium

            document = pdfium.PdfDocument(str(path))
        except ImportError as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"pdf runtime unavailable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # a broken or locked file is the file's fault
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
        # One open for the whole read: the page kinds and every scanned page are drawn
        # from this handle.
        try:
            return self._read_open(path, document, workdir)
        finally:
            document.close()

    def _read_open(self, path: Path, document, workdir: Path) -> ResultFolder | Refusal:
        try:
            kinds = _kinds_of(document)
        except Exception as exc:
            return Refusal(code="corrupt_input", message=f"{type(exc).__name__}: {exc}")
        if not kinds:
            return Refusal(code="corrupt_input", message=f"{path.name}: no pages")

        parts: list[str] = []
        figures: list[Figure] = []
        tally = _ScanTally()
        stamped = _stamped_pages(document, kinds)
        backdrops = _backdrops(document, kinds)
        furniture: dict = {}
        pages = list(enumerate(kinds, start=1))
        # A stamped page is a run of its own, so the model's reading follows its layer.
        for (has_layer, stamp), group in groupby(
            pages, key=lambda item: (item[1], item[0] if item[0] in stamped else 0)
        ):
            numbers = [number for number, _ in group]
            if has_layer:
                outcome = self._read_layer(path, document, numbers[0], numbers[-1], figures,
                                           furniture, backdrops, stamped)
            else:
                outcome = self._read_scans(document, numbers, workdir, tally)
            if isinstance(outcome, Refusal):
                return outcome
            parts.extend(outcome)
            if stamp:
                parts.extend(self._read_stamp(document, stamp, workdir, tally))
        # A published file is not read again: pages lost to the server must be few,
        # and the model must have answered at least one scan of this file.
        if tally.silent and (
            not tally.answered
            or tally.silent > MAX_SILENT_SHARE * (tally.silent + tally.answered)
        ):
            return tally.last_refusal
        parts = [part for part in parts if part.strip()]
        if not parts:
            return Refusal(
                code="no_text", message=f"{path.name}: nothing to extract on any page"
            )
        return ResultFolder(
            markdown="\n\n".join(parts), figures=figures, pages_unread=tally.unread
        )

    def _read_stamp(self, document, number: int, workdir: Path, tally: _ScanTally) -> list[str]:
        """The model's reading of a stamped page. The page has a layer, so nothing here refuses
        the file or counts for the scan pages: a failure only names the page."""
        png = Path(workdir) / f"pdf_page_{number}.png"
        try:
            _draw_page(document, number - 1, png)
        except Exception as exc:
            log.warning("page %d was not drawn for the model: %s: %s", number, type(exc).__name__, exc)
            # A full disk or a lost work directory is the environment, not the page.
            tally.unread[number] = "needs_runtime_unavailable" if isinstance(exc, OSError) else "corrupt_input"
            png.unlink(missing_ok=True)
            return []
        try:
            scans = self._scans()
            outcome = scans.read(png, workdir)
            if isinstance(outcome, Refusal) and outcome.fault == "server":
                outcome = scans.read(png, workdir)
        except Exception as exc:
            log.warning("page %d was not read by the model: %s: %s", number, type(exc).__name__, exc)
            tally.unread[number] = "needs_runtime_unavailable"
            return []
        finally:
            png.unlink(missing_ok=True)
        if isinstance(outcome, Refusal):
            if outcome.code != "no_text":
                tally.unread[number] = "output_incomplete" if outcome.fault == "page" else outcome.code
            return []
        return [outcome.markdown]

    def _read_layer(
        self, path: Path, document, first: int, last: int, figures: list[Figure],
        furniture: dict | None = None, backdrops: set[str] = frozenset(),
        stamped: set[int] = frozenset(),
    ) -> list[str] | Refusal:
        """The text of the pages; their pictures join `figures`, numbered on from it."""
        # Building the converter is the runtime, never the file (as in pictures).
        try:
            converter = self._std_factory()
        except Exception as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"pdf runtime unavailable: {type(exc).__name__}: {exc}",
            )
        try:
            from docling_core.types.doc import ImageRefMode

            read = converter.convert(path, page_range=(first, last)).document
            _keep_furniture(read, {} if furniture is None else furniture)
            _keep_formulas(read)
            cut: list = []
            taken: dict[int, list[tuple]] = {}
            for picture in list(read.pictures):
                try:
                    figure = _cut_figure(document, picture, len(figures) + 1)
                except Exception as exc:  # one picture never costs the document its text
                    log.warning("%s: a picture of pages %d-%d was not cut out: %s: %s",
                                path.name, first, last, type(exc).__name__, exc)
                    continue
                if figure is not None:
                    box = _picture_box(document, picture)
                    figures.append(figure)
                    _link(picture, figure, box)
                    cut.append((picture, figure))
                    taken.setdefault(picture.prov[0].page_no, []).append(box)
            for number in range(first, last + 1):
                if number in stamped:  # the model reads the whole page
                    continue
                try:
                    _cut_missed_rasters(document, read, number, taken.get(number, []),
                                        backdrops, figures)
                except Exception as exc:
                    log.warning("%s: a raster of page %d was not cut out: %s: %s",
                                path.name, number, type(exc).__name__, exc)
            _drop_labelled_words(document, read, cut)
            return [read.export_to_markdown(image_mode=ImageRefMode.REFERENCED,
                                            traverse_pictures=True)]
        except (ImportError, OSError) as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"pdf runtime unavailable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            return Refusal(
                code="corrupt_input",
                message=f"pages {first}-{last}: {type(exc).__name__}: {exc}",
            )

    def _read_scans(
        self, document, numbers: list[int], workdir: Path, tally: _ScanTally
    ) -> list[str] | Refusal:
        texts: list[str] = []
        scans = self._scans()
        for number in numbers:
            png = Path(workdir) / f"pdf_page_{number}.png"
            try:
                _draw_page(document, number - 1, png)
            except Exception as exc:
                return Refusal(
                    code="corrupt_input",
                    message=f"page {number}: {type(exc).__name__}: {exc}",
                )
            try:
                outcome = scans.read(png, workdir)
                # Only a silent server is worth asking again: a cut answer comes back cut.
                if isinstance(outcome, Refusal) and outcome.fault == "server":
                    outcome = scans.read(png, workdir)
            finally:
                png.unlink(missing_ok=True)
            if isinstance(outcome, Refusal):
                if outcome.code == "no_text":  # a blank page says nothing about the model
                    continue
                if not outcome.fault:
                    return outcome
                if outcome.fault == "page":
                    tally.in_a_row = 0
                    tally.answered += 1
                    tally.unread[number] = "output_incomplete"
                    texts.append(f"page {number} was not read: the model's answer was cut off")
                    continue
                tally.in_a_row += 1
                if tally.in_a_row >= UNREAD_IN_A_ROW or not scans.server_answers():
                    return outcome
                tally.silent += 1
                tally.unread[number] = outcome.code
                tally.last_refusal = outcome
                texts.append(f"page {number} was not read: the model did not answer")
                continue
            tally.in_a_row = 0
            tally.answered += 1
            texts.append(outcome.markdown)
        return texts
