"""Convert TXT, HTML, Markdown, FB2 and simple PDFs to EPUB, without Calibre.

A reader per format turns the file into a Document; `epub_builder` writes the EPUB. Another
backend (e.g. ebook-convert for MOBI and difficult PDFs) would plug in at `convert_to_epub`.
"""

from collections.abc import Callable
from pathlib import Path

from lxml import etree

from glafka.core.convert.document import Document
from glafka.core.convert.epub_builder import build_epub
from glafka.core.convert.from_fb2 import read_fb2
from glafka.core.convert.from_html import read_html, read_markdown
from glafka.core.convert.from_pdf import read_pdf
from glafka.core.convert.from_txt import read_txt
from glafka.core.errors import GlafkaError
from glafka.core.models import Book, BookFile

# Best source first, for a book that has several
_READERS: dict[str, Callable[[Path], Document]] = {
    "fb2": read_fb2,
    "html": read_html,
    "md": read_markdown,
    "txt": read_txt,
    "pdf": read_pdf,
}


def convertible_file(book: Book) -> BookFile | None:
    """The file an EPUB can be made from; None if there is none, or it has an EPUB already."""
    by_format = {f.format: f for f in book.files}
    if "epub" in by_format:
        return None
    return next((by_format[fmt] for fmt in _READERS if fmt in by_format), None)


def convert_to_epub(source: Path, fmt: str, book: Book, out: Path) -> Document:
    """Write `out` with the book's details and cover; the source is only read."""
    try:
        document = _READERS[fmt](source)
        if not document.has_content():
            raise GlafkaError(f"{source.name} has no text")
        build_epub(document, book, out)
    except (etree.LxmlError, ValueError, LookupError, RecursionError) as e:  # damaged file
        raise GlafkaError(f"Could not convert {source.name}: {e}") from e
    return document
