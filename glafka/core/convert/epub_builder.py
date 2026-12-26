"""Write a Document as an EPUB 3, with an NCX as well: PocketBook and older readers use it."""

import uuid
import zipfile
from pathlib import Path
from urllib.parse import unquote

from lxml import etree

from glafka.core.convert.document import Document, add
from glafka.core.metadata import CoverImage
from glafka.core.metadata.epub_writer import (
    DC,
    OPF,
    XHTML,
    keep_end_tags,
    write_epub_metadata,
)
from glafka.core.models import Book
from glafka.core.optimize import needs_optimizing, optimize

_NCX = "http://www.daisy.org/z3986/2005/ncx/"
_OPS = "http://www.idpf.org/2007/ops"
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_CONTAINER = b"""<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
_CSS = b"""h1, h2, h3, h4 { text-align: center; margin: 1.5em 0 1em; page-break-after: avoid; }
p { margin: 0 0 0.6em; }
pre { white-space: pre-wrap; font-size: 0.85em; }
blockquote { margin: 1em 1.5em; }
img { max-width: 100%; }
table { border-collapse: collapse; }
th, td { border: 1px solid; padding: 0.2em 0.5em; }
.image, .center, .caption { text-align: center; }
.caption, .note { font-size: 0.85em; }
.subtitle { text-align: center; font-weight: bold; margin: 1em 0; }
.author { text-align: right; font-style: italic; }
.epigraph { margin-left: 30%; font-style: italic; }
.poem { margin: 1em 0 1em 2em; }
.stanza { margin-bottom: 1em; }
.verse { margin: 0; }
"""
_WEB = ("http://", "https://", "mailto:")


def build_epub(document: Document, book: Book, out: Path) -> None:
    names = [f"text/chapter-{n:03}.xhtml" for n in range(1, len(document.chapters) + 1)]
    titles = [c.title or book.title for c in document.chapters]
    language = book.language or document.language or _guess_language(document)
    _fix_links(document, names)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip")  # first, stored
        zf.writestr("META-INF/container.xml", _CONTAINER)
        identifier = f"urn:uuid:{uuid.uuid4()}"
        zf.writestr("OEBPS/content.opf", _package(document, names, book, language, identifier))
        zf.writestr("OEBPS/nav.xhtml", _nav(names, titles, language))
        zf.writestr("OEBPS/toc.ncx", _ncx(names, titles, book.title, identifier))
        zf.writestr("OEBPS/style.css", _CSS)
        for name, title, chapter in zip(names, titles, document.chapters, strict=True):
            page = _page(title, language, "../style.css")
            page.append(chapter.body)
            zf.writestr(f"OEBPS/{name}", _bytes(page))
        for name, (_type, data) in document.images.items():
            zf.writestr(zipfile.ZipInfo(f"OEBPS/images/{name}"), data)  # already compressed
    # Title, author, series, tags, description and cover: the same code as a save
    write_epub_metadata(out, book, cover=_library_cover(book) or document.cover)
    if needs_optimizing(out):  # e.g. a text file without chapter headings
        optimize(out)


def _library_cover(book: Book) -> CoverImage | None:
    try:
        data = Path(book.cover_path).read_bytes() if book.cover_path else b""
    except OSError:
        return None  # gone from the folder: convert without it
    if not data:
        return None
    return CoverImage("image/png" if data.startswith(b"\x89PNG") else "image/jpeg", data)


def _guess_language(document: Document) -> str:
    """EPUB requires one; "und" says unknown."""
    text = "".join(t for c in document.chapters[:5] for t in c.body.itertext())[:20000]
    letters = [c for c in text if c.isalpha()]
    greek = sum("\u0370" <= c <= "\u03ff" or "\u1f00" <= c <= "\u1fff" for c in letters)
    return "el" if greek > len(letters) / 2 else "und"


def _fix_links(document: Document, names: list[str]) -> None:
    """Links to an id go to the chapter that has it now; ones that lead nowhere are unlinked."""
    where: dict[str, str] = {}
    for name, chapter in zip(names, document.chapters, strict=True):
        for element in chapter.body.iter():
            if (element_id := element.get("id")) is None:
                continue
            if not element_id or element_id in where:
                del element.attrib["id"]  # ids must be unique
            else:
                where[element_id] = name.rpartition("/")[2]
    for chapter in document.chapters:
        for link in chapter.body.iter(f"{{{XHTML}}}a"):
            href = link.get("href")
            if href is None or href.lower().startswith(_WEB):
                continue
            target = unquote(href[1:]) if href.startswith("#") else None
            if target in where:
                link.set("href", f"{where[target]}#{target}")
            else:
                del link.attrib["href"]


def _package(
    document: Document, names: list[str], book: Book, language: str, identifier: str
) -> bytes:
    package = etree.Element(f"{{{OPF}}}package", nsmap={None: OPF}, version="3.0")
    package.set("unique-identifier", "book-id")
    metadata = etree.SubElement(package, f"{{{OPF}}}metadata", nsmap={"dc": DC})
    etree.SubElement(metadata, f"{{{DC}}}identifier", id="book-id").text = identifier
    etree.SubElement(metadata, f"{{{DC}}}title").text = book.title
    etree.SubElement(metadata, f"{{{DC}}}language").text = language
    manifest = etree.SubElement(package, f"{{{OPF}}}manifest")

    def item(item_id: str, href: str, media_type: str) -> etree._Element:
        element = etree.SubElement(manifest, f"{{{OPF}}}item", id=item_id, href=href)
        element.set("media-type", media_type)
        return element

    item("nav", "nav.xhtml", "application/xhtml+xml").set("properties", "nav")
    item("ncx", "toc.ncx", "application/x-dtbncx+xml")
    item("style", "style.css", "text/css")
    spine = etree.SubElement(package, f"{{{OPF}}}spine", toc="ncx")
    for n, name in enumerate(names, 1):
        item(f"chapter-{n}", name, "application/xhtml+xml")
        etree.SubElement(spine, f"{{{OPF}}}itemref", idref=f"chapter-{n}")
    for n, (name, (media_type, _data)) in enumerate(document.images.items(), 1):
        item(f"image-{n}", f"images/{name}", media_type)
    etree.indent(package)
    return _bytes(package)


def _page(title: str, language: str, css: str) -> etree._Element:
    html = etree.Element(f"{{{XHTML}}}html", nsmap={None: XHTML, "epub": _OPS})
    html.set("lang", language)
    html.set(_XML_LANG, language)
    head = add(html, "head")
    add(head, "title", title)
    add(head, "link", rel="stylesheet", type="text/css", href=css)
    return html


def _nav(names: list[str], titles: list[str], language: str) -> bytes:
    html = _page("Contents", language, "style.css")
    nav = add(add(html, "body"), "nav", id="toc")
    nav.set(f"{{{_OPS}}}type", "toc")
    items = add(nav, "ol")
    for name, title in zip(names, titles, strict=True):
        add(add(items, "li"), "a", title, href=name)
    return _bytes(html)


def _ncx(names: list[str], titles: list[str], book_title: str, identifier: str) -> bytes:
    def sub(parent: etree._Element, tag: str, **attributes: str) -> etree._Element:
        return etree.SubElement(parent, f"{{{_NCX}}}{tag}", **attributes)

    ncx = etree.Element(f"{{{_NCX}}}ncx", nsmap={None: _NCX}, version="2005-1")
    sub(sub(ncx, "head"), "meta", name="dtb:uid", content=identifier)
    sub(sub(ncx, "docTitle"), "text").text = book_title
    nav_map = sub(ncx, "navMap")
    for n, (name, title) in enumerate(zip(names, titles, strict=True), 1):
        point = sub(nav_map, "navPoint", id=f"point-{n}", playOrder=str(n))
        sub(sub(point, "navLabel"), "text").text = title
        sub(point, "content", src=name)
    return _bytes(ncx)


def _bytes(root: etree._Element) -> bytes:
    keep_end_tags(root)
    return etree.tostring(root, xml_declaration=True, encoding="utf-8")
