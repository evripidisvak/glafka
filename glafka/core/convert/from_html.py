"""Web pages and Markdown: only elements e-readers show are kept, split at the headings."""

import codecs
import re
from pathlib import Path

import lxml.html
from lxml import etree

from glafka.core.convert.document import Document, add, append_text, clean
from glafka.core.errors import GlafkaError
from glafka.core.metadata.epub_writer import XHTML
from glafka.core.text import decode_declared, decode_text

_KEEP = set(
    "p div section article h1 h2 h3 h4 h5 h6 ul ol li dl dt dd blockquote pre hr table caption "
    "thead tbody tfoot tr th td figure figcaption a em strong b i u s sub sup small code kbd samp "
    "var br span q cite abbr del ins mark ruby rt rp".split()
)
_DROP = set(  # with everything in them; other unknown elements only lose their tags
    "head script style noscript template iframe object embed applet button select textarea "
    "input nav svg math audio video canvas map".split()
)
_ATTRIBUTES = {"id", "title", "lang", "dir", "colspan", "rowspan", "start"}
_WRAPPERS = {"div", "section", "article"}
_FLAT = set("p h1 h2 h3 h4 h5 h6 pre hr br".split())  # these never hold each other
_MAX_DEPTH = 100  # e-readers give up on deeper XHTML; tags below are dropped, the text stays
_PARSER_DEPTH = 2048  # libxml2 silently skips what is deeper
# Old pages open one per line and never close it: each is nested in the one before
_FONT = re.compile(r"</?(?:font|big|tt|nobr)\b[^<>]*>", re.I)
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([\w-]+)""", re.I)
_XML_DECLARATION = re.compile(r"^\s*<\?xml.*?\?>", re.S)
_DATA_URI = re.compile(r"data:image/[\w.+-]+;base64,(.*)", re.S | re.I)
# "title: x" lines between two "---" at the very top
_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(?:[\w-]+:.*\n|[ \t]+.*\n|- .*\n|\n)+?---[ \t]*\n")


def read_html(path: Path) -> Document:
    return _from_html(_decode(path.read_bytes()))


def read_markdown(path: Path) -> Document:
    try:
        import markdown
    except ImportError as e:
        raise GlafkaError("Converting Markdown needs the python3-markdown package") from e
    text = decode_text(path.read_bytes()).replace("\r\n", "\n")
    text = _FRONT_MATTER.sub("", text)
    return _from_html(markdown.markdown(text, extensions=["extra", "sane_lists"]))


def _decode(raw: bytes) -> str:
    """As the page declares; pages lie or don't say, so a wrong or missing charset is guessed."""
    declared = _META_CHARSET.search(raw[:4096])
    if declared and not raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return decode_declared(raw, declared.group(1).decode("ascii"))
    return decode_text(raw)


def _from_html(text: str) -> Document:
    text = _XML_DECLARATION.sub("", clean(text))  # lxml refuses str input that declares an encoding
    document = Document()
    if not text.strip():
        return document
    parser = lxml.html.HTMLParser(huge_tree=True)  # else what is 256 deep is skipped
    page = lxml.html.document_fromstring(_FONT.sub("", text), parser=parser)
    document.language = (page.get("lang") or "").strip() or None
    root = etree.Element(f"{{{XHTML}}}body")
    source = page.find("body")
    _copy(source if source is not None else page, root, document)
    _split(_unwrapped(root), document)
    return document


def _copy(source: etree._Element, target: etree._Element, document: Document) -> None:
    """Not recursive: unclosed tags nest deeper than Python's stack."""
    append_text(target, source.text)
    open_tags = [(source, target, iter(source), 0)]
    while open_tags:
        source, target, children, depth = open_tags[-1]
        child = next(children, None)
        if child is None:
            open_tags.pop()
            if open_tags:
                append_text(open_tags[-1][1], source.tail)
            continue
        if len(open_tags) > _PARSER_DEPTH - 10:
            raise ValueError("its tags are nested too deep")  # not half a book
        tag = child.tag.lower() if isinstance(child.tag, str) else None  # None: a comment
        if tag is None or tag in _DROP or tag == "img":
            if tag == "img":
                _image(child, target, document)
            append_text(target, child.tail)
            continue
        inner = target  # <font>, <center>, <o:p>: the text stays
        if tag in _KEEP and (depth < _MAX_DEPTH or tag in _FLAT):
            inner, depth = _copied(child, tag, target), depth + 1
        append_text(inner, child.text)
        open_tags.append((child, inner, iter(child), depth))


def _copied(source: etree._Element, tag: str, target: etree._Element) -> etree._Element:
    element = add(target, tag)
    for name, value in source.attrib.items():
        if name in _ATTRIBUTES or (tag, name) == ("a", "href"):
            element.set(name, clean(value))
    if tag == "a" and source.get("name") and not source.get("id"):
        element.set("id", clean(source.get("name")))
    return element


def _image(source: etree._Element, target: etree._Element, document: Document) -> None:
    """Only images inside the page itself: the library holds the file, not its folder."""
    embedded = _DATA_URI.fullmatch((source.get("src") or "").strip())
    name = document.add_image(embedded.group(1)) if embedded else None
    alt = clean(source.get("alt") or "")
    if name is None:
        document.missing_images += 1
        append_text(target, alt)
        return
    add(target, "img", src=f"../images/{name}", alt=alt)


def _unwrapped(body: etree._Element) -> etree._Element:
    """Inside <div id="page"><div class="content">…: headings are looked for at the top."""
    while len(body) == 1 and etree.QName(body[0]).localname in _WRAPPERS:
        if (body.text or "").strip() or (body[0].tail or "").strip():
            break
        body = body[0]
    return body


def _split(body: etree._Element, document: Document) -> None:
    """A chapter per heading of the highest level that occurs more than once."""
    levels = [_level(element) for element in body]
    split_at = next((n for n in (1, 2, 3) if levels.count(n) > 1), 1)
    chapter = None
    if (body.text or "").strip():
        chapter = document.add_chapter("")
        append_text(chapter, body.text)
    for element, level in zip(list(body), levels, strict=True):
        if level is not None and level <= split_at:
            chapter = document.add_chapter(_heading_text(element))
        elif chapter is None:
            chapter = document.add_chapter("")
        chapter.append(element)  # takes its tail along


def _level(element: etree._Element) -> int | None:
    """1 for <h1>, also when it comes first in a <section>."""
    name = etree.QName(element).localname
    if re.fullmatch("h[1-6]", name):
        return int(name[1])
    if name in _WRAPPERS and len(element) and not (element.text or "").strip():
        return _level(element[0])
    return None


def _heading_text(element: etree._Element) -> str:
    heading = next(e for e in element.iter() if re.fullmatch("h[1-6]", etree.QName(e).localname))
    return "".join(heading.itertext())
