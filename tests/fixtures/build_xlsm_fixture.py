"""Build tests/fixtures/macro_book.xlsm — a minimal genuine macro-enabled workbook.

Why a built fixture and not a renamed .xlsx: what makes a book macro-enabled is a
formal package feature — the macroEnabled workbook content type plus a vbaProject
part with its relationship — and a renamed .xlsx is not evidence. The
vbaProject.bin here is a structurally valid empty OLE container (root entry, no
streams): the boundary is «macros are not executed and not read», so the reader
must never touch it, and its bytes must stay out of the output.

The comment rides the legacy mechanism (comments1.xml + a VML shape), the same one
the proven corpus file xlsx_comments.xlsx carries; openpyxl reads comments from it.

Run:  python3 build_xlsm_fixture.py   (writes macro_book.xlsm next to itself)
Deterministic: every zip entry carries a fixed 1980-01-01 timestamp, so the bytes
are reproducible from this script alone.
"""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path

SHEET_NAME = "MacroSheet"
COMMENT_REF = "A1"
COMMENT_TEXT = "The macro book probe comment"
COMMENT_AUTHOR = "Fixture Reviewer"
CELL_TEXT = "Revenue"
CELL_NUMBER = "42"

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
_VBA_REL_TYPE = "http://schemas.microsoft.com/office/2006/relationships/vbaProject"
_MACRO_CT = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"


def _ole_root_only() -> bytes:
    """A structurally valid OLE v3 container: header, one FAT sector, root entry.

    Sector 0 is the header and the FAT at once (the DIFAT names it), sector 1 is
    the directory; the root storage has no children, so no stream table exists.
    """
    sector = 512
    header = bytearray(sector)
    header[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # magic
    struct.pack_into("<H", header, 24, 0x003E)  # minor version
    struct.pack_into("<H", header, 26, 0x0003)  # major version 3 -> 512-byte sectors
    struct.pack_into("<H", header, 28, 0xFFFE)  # little-endian byte order
    struct.pack_into("<H", header, 30, 9)  # sector shift: 2**9 = 512
    struct.pack_into("<H", header, 32, 6)  # mini sector shift: 2**6 = 64
    struct.pack_into("<I", header, 40, 0)  # directory sectors (always 0 in v3)
    struct.pack_into("<I", header, 44, 1)  # FAT sectors: one, at sector 0
    struct.pack_into("<I", header, 48, 1)  # directory starts at sector 1
    struct.pack_into("<I", header, 56, 0x1000)  # mini stream cutoff 4096
    struct.pack_into("<I", header, 60, 0xFFFFFFFE)  # no mini FAT
    struct.pack_into("<I", header, 64, 0)
    struct.pack_into("<I", header, 68, 0xFFFFFFFE)  # no DIFAT sector
    struct.pack_into("<I", header, 72, 0)
    struct.pack_into("<I", header, 76, 0)  # DIFAT[0]: the FAT lives in sector 0

    fat = bytearray(sector)
    struct.pack_into("<I", fat, 0, 0xFFFFFFFD)  # sector 0 is a FAT sector
    struct.pack_into("<I", fat, 4, 0xFFFFFFFE)  # directory: end of chain
    for index in range(2, 128):
        struct.pack_into("<I", fat, index * 4, 0xFFFFFFFF)  # free

    directory = bytearray(sector)
    name = "Root Entry".encode("utf-16-le") + b"\x00\x00"
    directory[0:len(name)] = name
    struct.pack_into("<H", directory, 64, len(name))  # name length in bytes
    directory[66] = 5  # object type: root storage
    directory[67] = 1  # black
    for offset in (68, 72, 76):
        struct.pack_into("<I", directory, offset, 0xFFFFFFFF)  # no siblings/child
    struct.pack_into("<I", directory, 116, 0xFFFFFFFE)  # no mini stream
    struct.pack_into("<Q", directory, 120, 0)  # size 0
    return bytes(header) + bytes(fat) + bytes(directory)


def _parts() -> dict[str, bytes]:
    content_types = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{_NS_CT}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>'
        '<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_MACRO_CT}"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        '<Override PartName="/xl/comments1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.comments+xml"/>'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        "</Types>"
    )
    root_rels = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_DOC_REL}/officeDocument" Target="xl/workbook.xml"/>'
        f'<Relationship Id="rId2" Type="{_NS_REL}/core-properties" Target="docProps/core.xml"/>'
        f'<Relationship Id="rId3" Type="{_NS_REL}/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )
    workbook = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_DOC_REL}">'
        f'<sheets><sheet name="{SHEET_NAME}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    workbook_rels = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_DOC_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_NS_DOC_REL}/styles" Target="styles.xml"/>'
        f'<Relationship Id="rId3" Type="{_NS_DOC_REL}/sharedStrings" Target="sharedStrings.xml"/>'
        f'<Relationship Id="rId4" Type="{_VBA_REL_TYPE}" Target="vbaProject.bin"/>'
        "</Relationships>"
    )
    sheet = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{_NS_MAIN}">'
        f'<sheetData><row r="1"><c r="{COMMENT_REF}" t="s"><v>0</v></c></row>'
        f'<row r="2"><c r="B2"><v>{CELL_NUMBER}</v></c></row></sheetData>'
        "</worksheet>"
    )
    shared_strings = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="{_NS_MAIN}" count="1" uniqueCount="1">'
        f"<si><t>{CELL_TEXT}</t></si></sst>"
    )
    comments = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<comments xmlns="{_NS_MAIN}">'
        f"<authors><author>{COMMENT_AUTHOR}</author></authors>"
        f'<commentList><comment ref="{COMMENT_REF}" authorId="0">'
        f"<text><t>{COMMENT_TEXT}</t></text></comment></commentList>"
        "</comments>"
    )
    vml = (
        '<xml xmlns:v="urn:schemas-microsoft-com:vml"'
        ' xmlns:o="urn:schemas-microsoft-com:office:office"'
        ' xmlns:x="urn:schemas-microsoft-com:office:excel">'
        ' <o:shapelayout v:ext="edit"><o:idmap v:ext="edit" data="1"/></o:shapelayout>'
        ' <v:shapetype id="_x0000_t202" coordsize="21600,21600" o:spt="202"'
        ' path="m,l,21600r21600,l21600,xe"><v:stroke joinstyle="miter"/>'
        ' <v:path gradientshapeok="t" o:connecttype="rect"/></v:shapetype>'
        ' <v:shape id="_x0000_s1026" type="#_x0000_t202"'
        " style='position:absolute;margin-left:59pt;margin-top:2pt;width:108pt;"
        "height:59pt;z-index:1;visibility:hidden' fillcolor=\"#ffffe1\">"
        f'<v:textbox><div style="text-align:left">{COMMENT_TEXT}</div></v:textbox>'
        '<x:ClientData ObjectType="Note"><x:MoveWithCells/><x:SizeWithCells/>'
        "<x:Anchor>1, 1, 1, 1, 6, 3</x:Anchor><x:AutoFill>False</x:AutoFill>"
        f"<x:Row>0</x:Row><x:Column>0</x:Column></x:ClientData></v:shape>"
        "</xml>"
    )
    sheet_rels = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_DOC_REL}/vmlDrawing" Target="../drawings/vmlDrawing1.vml"/>'
        f'<Relationship Id="rId2" Type="{_NS_DOC_REL}/comments" Target="../comments1.xml"/>'
        "</Relationships>"
    )
    styles = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{_NS_MAIN}">'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        "</styleSheet>"
    )
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties'
        ' xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:dcterms="http://purl.org/dc/terms/"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<dc:title>Macro book fixture</dc:title>"
        "<dc:creator>letapis-extract fixtures</dc:creator>"
        "<cp:lastModifiedBy>letapis-extract fixtures</cp:lastModifiedBy>"
        '<dcterms:created xsi:type="dcterms:W3CDTF">1980-01-01T00:00:00Z</dcterms:created>'
        '<dcterms:modified xsi:type="dcterms:W3CDTF">1980-01-01T00:00:00Z</dcterms:modified>'
        "</cp:coreProperties>"
    )
    app = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>letapis-extract fixture builder</Application>"
        "</Properties>"
    )
    return {
        "[Content_Types].xml": content_types.encode("utf-8"),
        "_rels/.rels": root_rels.encode("utf-8"),
        "xl/workbook.xml": workbook.encode("utf-8"),
        "xl/_rels/workbook.xml.rels": workbook_rels.encode("utf-8"),
        "xl/worksheets/sheet1.xml": sheet.encode("utf-8"),
        "xl/worksheets/_rels/sheet1.xml.rels": sheet_rels.encode("utf-8"),
        "xl/sharedStrings.xml": shared_strings.encode("utf-8"),
        "xl/comments1.xml": comments.encode("utf-8"),
        "xl/drawings/vmlDrawing1.vml": vml.encode("utf-8"),
        "xl/styles.xml": styles.encode("utf-8"),
        "xl/vbaProject.bin": _ole_root_only(),
        "docProps/core.xml": core.encode("utf-8"),
        "docProps/app.xml": app.encode("utf-8"),
    }


def build(path: Path) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in _parts().items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, data)


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "macro_book.xlsm"
    build(out)
    print(f"{out} {out.stat().st_size} bytes")