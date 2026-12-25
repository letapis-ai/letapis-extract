"""Build small PDFs for probes: a text-layer page, an image-only page, a mix.

The probes feed these files to the reader as input; nothing here touches the code
under test.
"""

from __future__ import annotations

from pathlib import Path


def text_page_pdf(text: str) -> bytes:
    """One page with a real text layer (Helvetica, `text` on one line)."""
    return drawn_page_pdf(f"BT /F1 18 Tf 40 700 Td ({text}) Tj ET")


def drawn_page_pdf(stream: str, page_keys: str = "") -> bytes:
    """One page drawn by `stream`. /F1 is Helvetica; /F2 has no table from its codes
    to characters, as a badly exported PDF does. `page_keys` adds to the page itself."""
    content = stream.encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] " + page_keys.encode()
        + b" /Contents 4 0 R /Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /Lost /Encoding /Identity-H "
        b"/DescendantFonts [7 0 R] >>",
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Lost /CIDSystemInfo "
        b"<< /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /DW 1000 >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, xref,
    )
    return bytes(out)


def bookmarked_pdf(pages: list[list[str]], marks: list[tuple[int, str, int | str | None]]) -> bytes:
    """Pages given by their lines, and bookmarks: (level from 1, title, target). The target is a page
    from 1, or the name of one ("p2") resolved by the file's name tree, or None — no target at all, or
    raw keys of the bookmark, "/A <<…>>"."""
    first_page, first_mark = 10, 10 + 2 * len(pages)
    objects = {
        2: "<< /Type /Pages /Count %d /Kids [%s] >>" % (
            len(pages), " ".join(f"{first_page + 2 * i} 0 R" for i in range(len(pages)))),
        3: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        4: "<< /Names [%s] >>" % " ".join(
            f"(p{i + 1}) [{first_page + 2 * i} 0 R /Fit]" for i in range(len(pages))),
        1: "<< /Type /Catalog /Pages 2 0 R /Outlines 5 0 R /Names << /Dests 4 0 R >> >>",
    }
    for i, lines in enumerate(pages):
        shown = " ".join(f"({line}) Tj 0 -20 Td" for line in lines)
        stream = f"BT /F1 12 Tf 40 700 Td {shown} ET" if lines else ""
        objects[first_page + 2 * i] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {first_page + 2 * i + 1} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>")
        objects[first_page + 2 * i + 1] = f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"
    parents, children = [], {5: []}
    for i, (level, _, _) in enumerate(marks):
        number = first_mark + i
        del parents[level - 1:]
        children.setdefault(parents[-1] if parents else 5, []).append(number)
        children[number] = []
        parents.append(number)
    links = {5: ""}
    for parent, numbers in children.items():
        for i, number in enumerate(numbers):
            links[number] = f"/Parent {parent} 0 R" + (f" /Next {numbers[i + 1]} 0 R" if numbers[i + 1:] else "")
    for number, below in children.items():
        ends = f" /First {below[0]} 0 R /Last {below[-1]} 0 R /Count {len(below)}" if below else ""
        mark = ""
        if number != 5:
            _, title, target = marks[number - first_mark]
            mark = f" /Title <{title.encode('utf-16-be', 'surrogatepass').hex().join(('feff', ''))}>"
            if isinstance(target, int):
                mark += f" /Dest [{first_page + 2 * (target - 1)} 0 R /Fit]"
            elif target:
                mark += f" {target}" if target.startswith("/") else f" /Dest ({target})"
        objects[number] = f"<< {links[number]}{ends}{mark} >>"
    out, offsets = bytearray(b"%PDF-1.4\n"), {}
    for number, body in sorted(objects.items()):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    size, xref = max(objects) + 1, len(out)
    out += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    for number in range(1, size):
        out += (f"{offsets[number]:010d} 00000 n \n" if number in offsets else "0000000000 65535 f \n").encode()
    out += f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def scan_page_pdf(path: Path, side: int = 300) -> None:
    """One page that is only a picture — no text layer at all."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (side, side), "white")
    ImageDraw.Draw(image).rectangle([20, 20, side - 20, 60], fill="black")
    image.save(path, "PDF")


def build_pdf(path: Path, pages: str, work: Path) -> Path:
    """`pages` is one letter per page: `T` text layer, `S` scan. Returns `path`."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument.new()
    for number, kind in enumerate(pages, start=1):
        part = work / f"part{number}.pdf"
        if kind == "T":
            part.write_bytes(text_page_pdf(f"Text layer page number {number} of the file"))
        elif kind == "S":
            scan_page_pdf(part)
        else:
            raise ValueError(kind)
        document.import_pages(pdfium.PdfDocument(str(part)))
    document.save(str(path))
    return path
