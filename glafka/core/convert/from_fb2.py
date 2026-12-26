"""FictionBook 2: XML with sections, verse, notes and its images inside."""

import re
from html import escape
from html.entities import html5
from pathlib import Path

from lxml import etree

from glafka.core.convert.document import Document, add, append_text, clean
from glafka.core.metadata import CoverImage
from glafka.core.text import decode_declared, decode_text

# Books come from anywhere: no entities, no network; many are slightly broken XML
_PARSER = etree.XMLParser(
    resolve_entities=False, load_dtd=False, no_network=True, huge_tree=True, recover=True
)
_DECLARATION = re.compile(r"""^\s*<\?xml(?:[^>]*?encoding\s*=\s*["']([\w.-]+)["'])?[^>]*\?>""")
_SURROGATE = re.compile(r"&#(?:x[dD][89a-fA-F][0-9a-fA-F]{2}|5[5-7]\d{3});")  # breaks lxml
_ENTITY = re.compile(r"&(?!(?:amp|lt|gt|quot|apos);)([A-Za-z][A-Za-z0-9]*);")  # not in XML
_INLINE = {
    "strong": "strong",
    "emphasis": "em",
    "strikethrough": "del",
    "sub": "sub",
    "sup": "sup",
    "code": "code",
    "style": "span",
    "a": "a",
}
_BLOCKS = {  # FB2 element -> (XHTML element, class)
    "p": ("p", None),
    "v": ("p", "verse"),
    "subtitle": ("p", "subtitle"),
    "text-author": ("p", "author"),
    "date": ("p", "author"),
    "epigraph": ("blockquote", "epigraph"),
    "cite": ("blockquote", None),
    "annotation": ("blockquote", None),
    "poem": ("div", "poem"),
    "stanza": ("div", "stanza"),
    "section": ("div", None),
    "table": ("table", None),
    "tr": ("tr", None),
    "th": ("th", None),
    "td": ("td", None),
}


def read_fb2(path: Path) -> Document:
    root = etree.fromstring(_decode(path.read_bytes()).encode(), _PARSER)
    if root is None:
        raise ValueError("it is not an FB2 file")
    return _Reader(root).document


def _decode(raw: bytes) -> str:
    """Decoded here, not by the parser: it gives up at the first byte that doesn't fit."""
    declared = _DECLARATION.match(raw[:200].decode("latin-1"))
    named = declared.group(1) if declared else None
    text = decode_declared(raw, named) if named else decode_text(raw)
    text = _SURROGATE.sub("", _DECLARATION.sub("", text.removeprefix("\ufeff")))
    return clean(_ENTITY.sub(_character, text))


def _character(entity: re.Match) -> str:
    """&nbsp; &mdash;: the parser would drop them. Unknown ones stay as text."""
    return escape(html5.get(f"{entity[1]};", entity[0]))


class _Reader:
    def __init__(self, root: etree._Element) -> None:
        self.document = Document()
        self._binaries = {b.get("id"): b.text or "" for b in root.iterfind("{*}binary")}
        self._names: dict[str, str | None] = {}  # binary id -> name in the EPUB
        self.document.language = (root.findtext(".//{*}title-info/{*}lang") or "").strip() or None
        self._read_cover(root)
        for body in root.iterfind("{*}body"):
            if body.get("name"):  # notes, comments: one chapter, links point into it
                self._fill(self.document.add_chapter(_title(body) or "Notes"), body, 1)
            else:
                self._body(body)

    def _read_cover(self, root: etree._Element) -> None:
        image = root.find(".//{*}title-info/{*}coverpage/{*}image")
        name = self._image_name(image) if image is not None else None
        if name is not None:
            media_type, data = self.document.images[name]
            if media_type != "image/gif":  # a cover is JPEG or PNG
                del self.document.images[name]  # stored once, as the cover
                self._names.clear()
                self.document.cover = CoverImage(media_type, data)

    def _body(self, body: etree._Element) -> None:
        """Its own title and epigraphs first, then a chapter per section."""
        front = [e for e in body if _name(e) not in ("section", None)]
        if front:
            page = self.document.add_chapter(_title(body))
            for element in front:
                self._block(page, element, 1)
        chapter = None
        for section in body.iterfind("{*}section"):
            if chapter is not None and not _title(section):
                add(chapter, "hr")  # an untitled section is a break, not a chapter
                self._fill(chapter, section, 2)
            else:
                chapter = self._section(section, 2)

    def _section(self, section: etree._Element, level: int) -> etree._Element:
        """Titled sections inside ("Part One" holds chapters) become chapters of their own.
        Returns the last chapter: what follows without a title goes on there."""
        chapter = self.document.add_chapter(_title(section))
        if section.get("id"):
            chapter.set("id", section.get("id"))
        nested = any(_title(s) for s in section.iterfind("{*}section"))
        last = chapter
        for child in section:
            if nested and _name(child) == "section":
                last = self._section(child, level + 1)
            else:
                self._block(last, child, level)
        return last

    def _fill(self, target: etree._Element, source: etree._Element, level: int) -> None:
        for child in source:
            self._block(target, child, level)

    def _block(self, target: etree._Element, source: etree._Element, level: int) -> None:
        name = _name(source)
        if name is None:
            return
        if name == "title":
            heading = add(target, f"h{min(level, 6)}")
            for i, line in enumerate(source.iterfind("{*}p")):
                if i:
                    add(heading, "br")
                self._inline(heading, line)
        elif name == "image":
            self._image(add(target, "p", **{"class": "image"}), source)
        elif name == "empty-line":
            add(target, "p", "\u00a0")
        elif name in _BLOCKS:
            tag, css = _BLOCKS[name]
            element = add(target, tag)
            if css:
                element.set("class", css)
            for attribute in ("id", "colspan", "rowspan"):
                if source.get(attribute):
                    element.set(attribute, source.get(attribute))
            if tag in ("p", "th", "td"):
                self._inline(element, source)
            else:
                self._fill(element, source, level + 1)
        else:
            self._inline(add(target, "p"), source)  # unknown: keep its text

    def _inline(self, target: etree._Element, source: etree._Element) -> None:
        append_text(target, source.text)
        for child in source:
            name = _name(child)
            if name == "image":
                self._image(target, child)
            elif name in _INLINE:
                element = add(target, _INLINE[name])
                if name == "a" and _href(child):
                    element.set("href", _href(child))
                self._inline(element, child)
            elif name is not None:
                self._inline(target, child)
            append_text(target, child.tail)

    def _image(self, target: etree._Element, source: etree._Element) -> None:
        name = self._image_name(source)
        if name is None:
            self.document.missing_images += 1
        else:
            add(target, "img", src=f"../images/{name}", alt=source.get("alt", ""))

    def _image_name(self, image: etree._Element) -> str | None:
        """Each picture is stored once, however often it is shown."""
        key = _href(image).removeprefix("#")
        if key not in self._names:
            data = self._binaries.get(key)
            self._names[key] = self.document.add_image(data) if data else None
        return self._names[key]


def _name(element: etree._Element) -> str | None:
    """None for comments and processing instructions."""
    return re.split("[}:]", element.tag)[-1] if isinstance(element.tag, str) else None


def _href(element: etree._Element) -> str:
    """Its prefix is xlink: or l:, sometimes left undeclared."""
    return next(
        (v for k, v in element.attrib.items() if k.endswith(("}href", ":href", "href"))), ""
    )


def _title(section: etree._Element) -> str:
    title = section.find("{*}title")
    if title is None:
        return ""
    return " ".join("".join(p.itertext()) for p in title.iterfind("{*}p"))
