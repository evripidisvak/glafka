"""Text helpers: comparing titles, decoding text files, plain text from HTML descriptions."""

import codecs
import html
import re
import unicodedata
from html.parser import HTMLParser

_BLOCKS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr", "ul", "ol"}
_LOOKS_LIKE_HTML = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*\b[^<>]*>")  # "<p", not "< sign"


def fold(text: str) -> str:
    """For comparing and sorting: no case, no accents (Greek capitals drop them)."""
    if text.isascii():
        return text.lower()
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def same_name(a: str, b: str) -> bool:
    """The same but for case. Accents count (Πότε, Ποτέ), unless one is in capitals without any."""
    a, b = (unicodedata.normalize("NFC", text.strip()) for text in (a, b))
    if a.casefold() == b.casefold():
        return True
    bare = any(text.isupper() and fold(text) == text.casefold() for text in (a, b))
    return bare and fold(a) == fold(b)


def matches(query: str, *fields: str | None) -> bool:
    """Every word of the query is in one of the fields, whatever its case or accents."""
    text = "\n".join(fold(f) for f in fields if f)
    return all(word in text for word in fold(query).split())


def decode_text(raw: bytes) -> str:
    """A text file of unknown encoding: Unicode if it is valid, else the likeliest code page."""
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            return raw.decode(encoding, errors="replace")
    text, bad = _decoded(raw, "utf-8")
    if bad:
        good = sum(not c.isascii() for c in text) - bad
        if bad > good / 2:  # else UTF-8 with a stray byte, or cut off within a letter
            return raw.decode(_code_page(raw), errors="replace")
    return text


def decode_declared(raw: bytes, encoding: str) -> str:
    """As the file says it is encoded, read as browsers do; guessed when that doesn't fit."""
    if not raw.isascii() and not _decoded(raw, "utf-8")[1]:
        return raw.decode("utf-8-sig")  # by chance, other encodings are never valid UTF-8
    try:
        name = codecs.lookup(encoding).name
    except LookupError:
        return decode_text(raw)
    if name.startswith(("utf", "ucs")):  # UTF-16 can't be: its name was found as ASCII
        return decode_text(raw)
    if name == "iso8859-7" and _GREEK_WINDOWS.search(raw) and not _GREEK_ISO.search(raw):
        name = "cp1253"
    text, bad = _decoded(raw, _AS_WINDOWS.get(name, name))
    high = sum(byte > 0x7F for byte in raw)
    return decode_text(raw) if bad > high / 100 else text


def _decoded(raw: bytes, encoding: str) -> tuple[str, int]:
    """With \ufffd for what doesn't fit, and how often that was."""
    try:
        return raw.decode(encoding), 0
    except UnicodeDecodeError:
        text = raw.decode(encoding, errors="replace")
        return text, text.count("\ufffd") - raw.decode(encoding, errors="ignore").count("\ufffd")


# Saved on Windows under the older name: the same letters, plus “ ” ’ – …
_AS_WINDOWS = {"ascii": "cp1252", "iso8859-1": "cp1252", "iso8859-9": "cp1254"}
# Only Ά and ¶ differ. Windows: its own quotes, or 0xA2 (Ά, else ’) starting a sentence
_GREEK_WINDOWS = re.compile(rb"[\x80-\x9f]|(?:^|[.!;>\xab\n]\s*)\xa2[\xe1-\xfe]")
_GREEK_ISO = re.compile(rb"\xb6[\xe1-\xfe]")


_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _code_page(raw: bytes) -> str:
    """Accented Latin letters stand alone; Greek and Cyrillic come as whole words."""
    high = re.findall(rb"[\x80-\xff]+", raw)
    letters = sum(map(len, high))
    if sum(len(run) for run in high if len(run) > 1) < letters / 2:
        return "cp1252"
    # ά έ ή ί: common in Greek; the same bytes are rare capitals in Cyrillic
    accented = len(re.findall(rb"[\xdc-\xdf]", raw))
    return "cp1253" if accented > letters / 50 else "cp1251"


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)  # &amp; and &#8217; become characters
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "br":
            self.parts.append("\n")
        elif tag in _BLOCKS:
            self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCKS:
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(re.sub(r"\s+", " ", data))  # HTML whitespace collapses


def text_to_html(text: str) -> str:
    """Typed text to store as a description: `html_to_text` must not take its "<b>" for a tag."""
    if not _LOOKS_LIKE_HTML.search(text):
        return text
    return "<p>" + html.escape(text, quote=False).replace("\n", "<br>") + "</p>"


def html_to_text(text: str) -> str:
    """Readable plain text; text without tags is returned as it is."""
    if not _LOOKS_LIKE_HTML.search(text):
        return text
    collector = _TextCollector()
    collector.feed(text)
    collector.close()
    joined = "".join(collector.parts)
    lines = [line.strip() for line in joined.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
