"""What every reader produces: chapters of clean XHTML, and the images they show."""

import base64
import binascii
import re
from dataclasses import dataclass, field

from lxml import etree

from glafka.core.metadata import CoverImage
from glafka.core.metadata.epub_writer import XHTML

_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_IMAGE_TYPES = {
    b"\xff\xd8\xff": ("image/jpeg", "jpg"),
    b"\x89PNG": ("image/png", "png"),
    b"GIF8": ("image/gif", "gif"),
}


@dataclass
class Chapter:
    title: str  # for the contents; "" for text before the first heading
    body: etree._Element  # <body>

    def set_title(self, title: str) -> None:
        self.title = short_title(title)


@dataclass
class Document:
    chapters: list[Chapter] = field(default_factory=list)
    images: dict[str, tuple[str, bytes]] = field(default_factory=dict)  # name -> (type, data)
    language: str | None = None
    cover: CoverImage | None = None
    missing_images: int = 0  # shown in the source, but not in its file

    def add_chapter(self, title: str) -> etree._Element:
        """The new chapter's body, to be filled."""
        body = etree.Element(f"{{{XHTML}}}body", nsmap={None: XHTML})
        self.chapters.append(Chapter(short_title(title), body))
        return body

    def add_image(self, encoded: str) -> str | None:
        """The same for a base64 image."""
        try:
            data = base64.b64decode("".join(encoded.split()))
        except (binascii.Error, ValueError):
            return None
        return self.add_image_data(data)

    def add_image_data(self, data: bytes) -> str | None:
        """Keep an image; its name in the EPUB, or None if readers can't show it."""
        kind = next((t for magic, t in _IMAGE_TYPES.items() if data.startswith(magic)), None)
        if kind is None:
            return None
        name = f"image-{len(self.images) + 1:03}.{kind[1]}"
        self.images[name] = (kind[0], data)
        return name

    def has_content(self) -> bool:
        return bool(self.images) or any(
            text.strip() for c in self.chapters for text in c.body.itertext()
        )


def add(parent: etree._Element, tag: str, text: str = "", **attributes: str) -> etree._Element:
    element = etree.SubElement(parent, f"{{{XHTML}}}{tag}", **attributes)
    if text:
        element.text = clean(text)
    return element


def append_text(parent: etree._Element, text: str | None) -> None:
    """After whatever the parent holds so far."""
    if not text:
        return
    text = clean(text)
    if len(parent):
        parent[-1].tail = (parent[-1].tail or "") + text
    else:
        parent.text = (parent.text or "") + text


def clean(text: str) -> str:
    """Without the control characters XML can't hold."""
    return _NOT_XML.sub("", text)


def short_title(text: str) -> str:
    text = " ".join(clean(text).split())
    return text if len(text) <= 120 else text[:119].rstrip() + "…"
