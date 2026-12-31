"""EPUB books: the text, the chapters of the author, and a refusal where a part cannot be read."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.readers.registry import acting_reader, build_routing, build_with, discover_manifests

REAL = Path(__file__).parents[1] / "fixtures" / "epub" / "testEPUB.epub"

CONTAINER = ('<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
             '<rootfile full-path="OPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')


def read(path: Path, workdir: Path) -> ResultFolder | Refusal:
    manifests = discover_manifests()
    name = acting_reader(build_routing(manifests), path.suffix)
    assert name, f"nobody reads {path.suffix}"
    manifest = next(item for item in manifests if item.name == name)
    return build_with(manifest, {"max_file_bytes": 10_000_000}, {}).read(path, workdir)


def page(body: str) -> str:
    return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'


def book(path: Path, parts: dict[str, str | bytes], contents: list[str], more: dict[str, str] | None = None) -> Path:
    """An EPUB 3 of these parts; `contents` are the list items of its table of contents."""
    items = "".join(f'<item id="i{n}" href="{name}" media-type="application/xhtml+xml"/>' for n, name in enumerate(parts))
    spine = "".join(f'<itemref idref="i{n}"/>' for n in range(len(parts)))
    nav = page('<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc"><ol>' + "".join(contents) + "</ol></nav>")
    opf = ('<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
           f'<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>{items}</manifest>'
           f"<spine>{spine}</spine></package>")
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("META-INF/container.xml", CONTAINER)
        package.writestr("OPS/book.opf", opf)
        package.writestr("OPS/nav.xhtml", nav)
        for name, body in {**parts, **(more or {})}.items():
            package.writestr(name if name.startswith("META-INF/") else f"OPS/{name}", body)
    return path


def encrypted(algorithm: str, uri: str) -> dict[str, str]:
    return {"META-INF/encryption.xml": (
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
        f'<enc:EncryptedData><enc:EncryptionMethod Algorithm="{algorithm}"/><enc:CipherData>'
        f'<enc:CipherReference URI="{uri}"/></enc:CipherData></enc:EncryptedData></encryption>')}


def lines_of(result: ResultFolder) -> list[tuple[str, int, str]]:
    rows = result.markdown.split("\n")
    return [(c["title"], c["level"], rows[c["line"] - 1]) for c in result.chapters]


def test_a_real_book_is_not_read_with_its_chapters(tmp_path: Path) -> None:
    result = read(REAL, tmp_path)
    assert isinstance(result, ResultFolder), result
    assert [c["title"] for c in result.chapters] == ["Cover Page", "Table of Contents", "Chapter 1", "Chapter 2"]
    first, second = (result.chapters[2]["line"], result.chapters[3]["line"])
    assert first < second
    assert all(c["level"] == 1 and c["page"] is None for c in result.chapters)


def test_a_chapter_stands_at_the_line_of_the_contents_and_not_of_its_heading(tmp_path: Path) -> None:
    """The printed contents of a book name every chapter before its heading does."""
    parts = {"one.xhtml": page("<table><tr><td>Storm &amp; calm</td></tr><tr><td>The port</td></tr></table>"
                               '<h2 id="a">Storm &amp; calm</h2><p>rain</p><h3 id="b">The port</h3><p>ropes</p>'),
             "two.xhtml": page("<p>Epilogue</p><p>sun</p>")}
    contents = ['<li><a href="one.xhtml#a">Storm &amp; calm</a><ol><li><a href="one.xhtml#b">The port</a></li></ol></li>',
                '<li><a href="two.xhtml">Epilogue</a></li>']
    result = read(book(tmp_path / "b.epub", parts, contents), tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert lines_of(result) == [("Storm & calm", 1, "## Storm & calm"), ("The port", 2, "### The port"),
                                ("Epilogue", 1, "Epilogue")]


@pytest.mark.parametrize("algorithm", ["http://www.w3.org/2001/04/xmlenc#aes256-cbc"])
def test_an_encrypted_part_is_left_out_without_a_word(tmp_path: Path, algorithm: str) -> None:
    parts = {"one.xhtml": page("<p>open</p>"), "two.xhtml": b"\x8f\x00\xff secret"}
    path = book(tmp_path / "b.epub", parts, [], encrypted(algorithm, "OPS/two.xhtml"))
    result = read(path, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input" and "protected" in result.message


def test_a_book_with_obfuscated_fonts_is_taken_for_a_protected_one(tmp_path: Path) -> None:
    path = book(tmp_path / "b.epub", {"one.xhtml": page("<p>open words</p>")}, [],
                encrypted("http://www.idpf.org/2008/embedding", "OPS/font.otf"))
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "open words" in result.markdown


@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_a_part_that_cannot_be_read_is_left_out_without_a_word(tmp_path: Path, damage: str) -> None:
    path = book(tmp_path / "b.epub", {"one.xhtml": page("<p>open</p>"), "two.xhtml": b"\x8f\x00\xff"}, [])
    if damage == "missing":
        with zipfile.ZipFile(path) as package:
            kept = [(item.filename, package.read(item)) for item in package.infolist() if item.filename != "OPS/two.xhtml"]
        with zipfile.ZipFile(path, "w") as package:
            for name, body in kept:
                package.writestr(name, body)
    result = read(path, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input" and "two.xhtml" in result.message


def test_a_broken_book_is_taken_for_a_fault_of_the_machine(tmp_path: Path) -> None:
    broken = tmp_path / "b.epub"
    broken.write_bytes(b"PK\x03\x04 and nothing of a book")
    result = read(broken, tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "corrupt_input"


def test_a_book_without_a_word_is_read_as_an_empty_one(tmp_path: Path) -> None:
    result = read(book(tmp_path / "b.epub", {"one.xhtml": page("")}, []), tmp_path / "work")
    assert isinstance(result, Refusal) and result.code == "no_text"


def test_a_broken_table_of_contents_loses_the_whole_book(tmp_path: Path) -> None:
    path = book(tmp_path / "b.epub", {"one.xhtml": page("<p>open words</p>")}, ["<li><a href="])
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "open words" in result.markdown and result.chapters is None and result.chapters_error


def test_a_table_of_contents_over_the_limit_is_cut_without_a_word(tmp_path: Path) -> None:
    contents = ['<li><a href="one.xhtml">open words</a></li>'] * 5001
    result = read(book(tmp_path / "b.epub", {"one.xhtml": page("<p>open words</p>")}, contents), tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert result.chapters is None and "5000" in result.chapters_error


def raw_book(path: Path, manifest: str, spine: str, files: dict[str, str | bytes]) -> Path:
    """An EPUB whose package says exactly this."""
    opf = (f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>{manifest}</manifest>'
           f"<spine>{spine}</spine></package>")
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("META-INF/container.xml", CONTAINER)
        package.writestr("OPS/book.opf", opf)
        for name, body in files.items():
            package.writestr(f"OPS/{name}", body)
    return path


def item(key: str, href: str, kind: str = "application/xhtml+xml", more: str = "") -> str:
    return f'<item id="{key}" href="{href}" media-type="{kind}" {more}/>'


def ref(key: str) -> str:
    return f'<itemref idref="{key}"/>'


JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"


@pytest.mark.parametrize(("declaration", "codec"), [
    ('<?xml version="1.0" encoding="windows-1251"?>', "windows-1251"),
    ('<meta http-equiv="Content-Type" content="text/html; charset=windows-1251"/>', "windows-1251"),
    ('<?xml version="1.0" encoding="iso-8859-1"?>', "iso-8859-1"),
])
def test_a_part_in_the_encoding_it_declares_loses_the_whole_book(tmp_path: Path, declaration: str, codec: str) -> None:
    word = "\u043a\u043e\u0440\u0430\u0431\u043b\u044c" if codec == "windows-1251" else "caf\u00e9"
    head = declaration if declaration.startswith("<?xml") else ""
    meta = "" if head else declaration
    body = f"{head}<html><head>{meta}</head><body><p>{word}</p></body></html>".encode(codec)
    result = read(book(tmp_path / "b.epub", {"one.xhtml": body}, []), tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert word in result.markdown


@pytest.mark.parametrize(("name", "kind"), [("cover.jpg", "image/jpeg"), ("plate.svg", "image/svg+xml")])
def test_a_picture_in_the_reading_order_loses_the_whole_book(tmp_path: Path, name: str, kind: str) -> None:
    path = raw_book(tmp_path / "b.epub", item("p", name, kind) + item("t", "one.xhtml"), ref("p") + ref("t"),
                    {name: JPEG, "one.xhtml": page("<p>open words</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert result.markdown == "open words"


def test_a_picture_that_falls_back_to_a_page_is_skipped_with_the_page(tmp_path: Path) -> None:
    path = raw_book(tmp_path / "b.epub",
                    item("p", "plate.svg", "image/svg+xml", 'fallback="t"') + item("t", "one.xhtml"), ref("p"),
                    {"plate.svg": JPEG, "one.xhtml": page("<p>words of the fallback</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "words of the fallback" in result.markdown


@pytest.mark.parametrize("broken", [ref("ghost"), ref("empty")])
def test_a_reference_to_nothing_loses_the_whole_book(tmp_path: Path, broken: str) -> None:
    """Every page of the book stands in the reading order, so no text hides behind the reference."""
    path = raw_book(tmp_path / "b.epub", item("t", "one.xhtml") + item("empty", ""), ref("t") + broken,
                    {"one.xhtml": page("<p>open words</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "open words" in result.markdown


def test_a_reference_to_nothing_hides_a_page_without_a_word(tmp_path: Path) -> None:
    path = raw_book(tmp_path / "b.epub", item("t", "one.xhtml") + item("u", "two.xhtml"), ref("t") + ref("ghost"),
                    {"one.xhtml": page("<p>open</p>"), "two.xhtml": page("<p>left out</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input" and "ghost" in result.message


def test_a_part_under_an_escaped_name_loses_the_whole_book(tmp_path: Path) -> None:
    path = raw_book(tmp_path / "b.epub", item("t", "one%20two.xhtml"), ref("t"), {"one%20two.xhtml": page("<p>open words</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "open words" in result.markdown


def test_a_utf8_name_the_archive_does_not_mark_loses_the_whole_book(tmp_path: Path) -> None:
    """Old archivers wrote such names without the mark: the bytes of an ascii name are swapped for them."""
    name = "\u0433\u043b.xhtml".encode()
    stand_in = b"x" * (len(name) - len(b".xhtml")) + b".xhtml"
    path = raw_book(tmp_path / "b.epub", item("t", "%D0%B3%D0%BB.xhtml"), ref("t"),
                    {stand_in.decode(): page("<p>open words</p>")})
    path.write_bytes(path.read_bytes().replace(b"OPS/" + stand_in, b"OPS/" + name))
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "open words" in result.markdown


def test_a_part_docling_cannot_convert_is_not_named(tmp_path: Path) -> None:
    deep = page("<div>" * 4000 + "lost words" + "</div>" * 4000)
    path = book(tmp_path / "b.epub", {"one.xhtml": page("<p>open</p>"), "two.xhtml": deep}, [])
    result = read(path, tmp_path / "work")
    assert isinstance(result, Refusal), result
    assert result.code == "corrupt_input" and "two.xhtml" in result.message


def test_contents_under_a_name_kept_escaped_are_lost(tmp_path: Path) -> None:
    nav = page('<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc"><ol>'
               '<li><a href="one%20two.xhtml">Harbour</a></li></ol></nav>')
    path = raw_book(tmp_path / "b.epub", item("n", "nav%2E.xhtml", more='properties="nav"') + item("t", "one%20two.xhtml"),
                    ref("t"), {"nav%2E.xhtml": nav, "one%20two.xhtml": page("<p>Harbour</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert lines_of(result) == [("Harbour", 1, "Harbour")]


def test_a_part_listed_twice_moves_the_chapters_after_it(tmp_path: Path) -> None:
    nav = page('<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc"><ol>'
               '<li><a href="one.xhtml">Cover</a></li><li><a href="two.xhtml">Harbour</a></li></ol></nav>')
    path = raw_book(tmp_path / "b.epub", item("n", "nav.xhtml", more='properties="nav"') + item("a", "one.xhtml")
                    + item("b", "two.xhtml"), ref("a") + ref("b") + ref("a"),
                    {"nav.xhtml": nav, "one.xhtml": page("<p>Cover</p><p>a</p><p>b</p>"),
                     "two.xhtml": page("<p>Harbour</p><p>ropes</p>")})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert lines_of(result) == [("Cover", 1, "Cover"), ("Harbour", 1, "Harbour")]


@pytest.mark.parametrize("known_by", ["its own list", "the guide"])
def test_contents_outside_the_reading_order_are_taken_for_a_lost_page(tmp_path: Path, known_by: str) -> None:
    """A reference to nothing and one page outside the order: the table of contents, no text of the book."""
    listed = '<ol><li><a href="one.xhtml">open words</a></li></ol>'
    body = (f'<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc">{listed}</nav>'
            if known_by == "its own list" else listed)
    path = raw_book(tmp_path / "b.epub", item("t", "one.xhtml") + item("c", "contents.xhtml"), ref("t") + ref("ghost"),
                    {"one.xhtml": page("<p>open words</p>"), "contents.xhtml": page(body)})
    if known_by == "the guide":
        with zipfile.ZipFile(path) as package:
            kept = {name: package.read(name) for name in package.namelist()}
        kept["OPS/book.opf"] = kept["OPS/book.opf"].replace(
            b"</spine>", b'</spine><guide><reference type="toc" href="contents.xhtml"/></guide>')
        with zipfile.ZipFile(path, "w") as package:
            for name, data in kept.items():
                package.writestr(name, data)
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert result.markdown == "open words"


def test_pictures_of_a_book_are_dropped_without_a_count(tmp_path: Path) -> None:
    path = raw_book(tmp_path / "b.epub", item("p", "cover.jpg", "image/jpeg") + item("t", "one.xhtml"),
                    ref("p") + ref("t"),
                    {"cover.jpg": JPEG, "one.xhtml": page('<p>open words</p><img src="a.png" alt=""/><img src="b.png"/>')})
    result = read(path, tmp_path / "work")
    assert isinstance(result, ResultFolder), result
    assert "<!--" not in result.markdown
    assert result.pictures_left == {0: 3}
