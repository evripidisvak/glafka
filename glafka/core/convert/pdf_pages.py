"""The pages of a PDF as lines of text and regions to keep as pictures.

poppler-utils again (see metadata/pdf.py): `pdftohtml -xml` has the place, font and size of every
piece of text, `pdftoppm` draws. Units are pdftohtml's: 1/108 inch.
"""

import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

from lxml import etree

from glafka.core.convert.document import clean
from glafka.core.errors import GlafkaError
from glafka.core.text import fold

_TIMEOUT = 300  # seconds, per poppler run
_WORKERS = 4  # poppler processes at a time
_UNITS = 108  # per inch
_INK_DPI = 24  # enough to see where something is drawn
_INK_SCALE = _INK_DPI / _UNITS
_MONO = re.compile(
    r"mono|courier|consol|typewriter|inconsolata|menlo|cmtt|letter ?gothic|(?:^|\+)[a-z]{2}tt\d",
    re.I,
)
_LIGATURES = {ord(c): s for c, s in zip("ﬀﬁﬂﬃﬄﬅﬆ", "ff fi fl ffi ffl st st".split(), strict=True)}
_PRIVATE = re.compile("[\ue000-\uf8ff\ufffd]")  # glyphs without a character, e.g. ornaments
MARKER = re.compile(r"(?:[•▪■◦●○‣⁃∙·–—*-]|\(?(?:\d{1,3}|[a-zα-ω]|[ivx]{1,4})[.)])\s*", re.I)
PAGE_NUMBER = re.compile(r"[\s.·…_]*(\d{1,4}|[ivxlc]{1,7})\s*", re.I)


@dataclass
class Run:
    text: str
    left: float
    right: float
    top: float
    bottom: float
    size: int
    mono: bool
    bold: bool = False
    italic: bool = False
    raised: bool = False  # a note number
    link: str | None = None


@dataclass
class Line:
    page: int
    runs: list[Run]
    alone: bool = False  # never joined with its neighbours, e.g. a line of the printed contents

    @property
    def main(self) -> Run:
        return max(self.runs, key=lambda r: len(r.text))

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.runs)

    @property
    def left(self) -> float:
        return self.runs[0].left

    @property
    def right(self) -> float:
        return self.runs[-1].right

    @property
    def top(self) -> float:
        return self.main.top

    @property
    def bottom(self) -> float:
        return self.main.bottom

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def size(self) -> int:
        return self.main.size

    @property
    def mono(self) -> bool:
        return all(r.mono for r in self.runs if r.text.strip())

    @property
    def bold(self) -> bool:
        return all(r.bold for r in self.runs if r.text.strip())


@dataclass
class Picture:
    page: int
    left: float
    top: float
    right: float
    bottom: float
    table: bool = False
    alt: str = ""  # the words in it

    def holds(self, line: Line) -> bool:
        return (
            self.top - 3 <= line.middle <= self.bottom + 3
            and self.left - 9 <= (line.left + line.right) / 2 <= self.right + 9
        )


@dataclass
class Page:
    number: int
    width: float
    height: float
    lines: list[Line] = field(default_factory=list)
    pictures: list[Picture] = field(default_factory=list)
    running: list[Line] = field(default_factory=list)  # headers and footers, taken out
    listing: bool = False  # the printed contents are here


@dataclass
class Bookmark:
    page: int
    depth: int
    title: str


def read_pages(path: Path) -> tuple[list[Page], list[Bookmark]]:
    xml = _poppler(["pdftohtml", "-xml", "-i", "-noroundcoord", "-stdout", str(path)])
    root = etree.fromstring(xml, etree.XMLParser(recover=True, huge_tree=True))
    if root is None:
        raise GlafkaError(f"Could not read {path.name}: it is not a PDF")
    mono = _monospaced(root)
    fonts = {
        f.get("id"): (int(_number(f, "size")), f.get("id") in mono) for f in root.iter("fontspec")
    }
    pages = []
    for element in root.iter("page"):
        number, width, height = (_number(element, name) for name in ("number", "width", "height"))
        page = Page(int(number), width, height)
        for text in element.iter("text"):
            _add_text(page, text, fonts)
        pages.append(page)
    bookmarks: list[Bookmark] = []
    for outline in root.findall("outline"):
        _read_outline(outline, 0, bookmarks)
    return pages, bookmarks


def _number(element: etree._Element, name: str) -> float:
    """0 for nonsense from a damaged file."""
    try:
        value = float(element.get(name, 0))
    except ValueError:
        return 0
    return value if 0 <= value < 100_000 else 0  # not "nan" either


def _monospaced(root: etree._Element) -> set[str]:
    """Fonts where every letter is as wide as the next, whatever they are called."""
    widths: dict[str, list[float]] = {}
    for text in root.iter("text"):
        letters = "".join(text.itertext())
        if len(letters) >= 4:
            widths.setdefault(text.get("font"), []).append(_number(text, "width") / len(letters))
    mono = set()
    for font in root.iter("fontspec"):
        found = sorted(widths.get(font.get("id"), []))
        named = _MONO.search(font.get("family", ""))
        middle = found[len(found) // 2] if found else 0
        even = sum(abs(width - middle) < 0.02 * middle for width in found)
        if named or (len(found) >= 8 and even > 0.9 * len(found)):
            mono.add(font.get("id"))
    return mono


def _poppler(args: list[str]) -> bytes:
    if shutil.which(args[0]) is None:
        raise GlafkaError("Converting a PDF needs poppler-utils, which is not installed")
    try:
        result = subprocess.run(args, capture_output=True, timeout=_TIMEOUT, check=False)
    except subprocess.TimeoutExpired as e:
        raise GlafkaError("The PDF takes too long to read") from e
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace")
        if "password" in message.lower():
            raise GlafkaError("The PDF is protected with a password")
        if "not allowed" in message or "copy-protection" in message.lower():
            raise GlafkaError("The PDF does not allow its text to be copied")
        first = next(iter(message.strip().splitlines()), "unknown error")
        raise GlafkaError(f"The PDF could not be read: {first[:200]}")
    return result.stdout


def _read_outline(outline: etree._Element, depth: int, into: list[Bookmark]) -> None:
    for child in outline:
        if child.tag == "outline":
            _read_outline(child, depth + 1, into)
        elif child.tag == "item" and child.get("page", "").isdecimal():
            title = " ".join(tidy("".join(child.itertext())).split())
            if title:
                into.append(Bookmark(int(child.get("page")), depth, title))


def tidy(text: str) -> str:
    text = clean(text).translate(_LIGATURES).replace("\u00a0", " ")
    return _PRIVATE.sub("", text)


def _add_text(page: Page, element: etree._Element, fonts: dict[str, tuple[int, bool]]) -> None:
    text = tidy("".join(element.itertext()))
    if not text.strip():
        return
    size, mono = fonts.get(element.get("font"), (0, False))
    left, top = _number(element, "left"), _number(element, "top")
    link = next((a.get("href") for a in element.iter("a")), None)
    run = Run(
        text=text,
        left=left,
        right=left + _number(element, "width"),
        top=top,
        bottom=top + _number(element, "height"),
        size=size,
        mono=mono,
        bold=element.find(".//b") is not None,
        italic=element.find(".//i") is not None,
        link=link if link and link.startswith(("http://", "https://", "mailto:")) else None,
    )
    if not page.lines or not _continues(page.lines[-1], run):
        page.lines.append(Line(page.number, [run]))
        return
    line = page.lines[-1]
    last, gap = line.runs[-1], run.left - line.runs[-1].right
    if run.mono and last.mono and gap > size:  # aligned columns in code
        last.text += " " * max(1, round(gap / _character(run)))
    elif gap > size * 0.12 and not last.text.endswith(" ") and not run.text.startswith(" "):
        last.text += " "
    big = max(line.size, size)
    if size <= big * 0.8 and run.bottom < line.bottom - big * 0.1 and len(text.strip()) <= 3:
        run.raised = True
    line.runs.append(run)


def _continues(line: Line, run: Run) -> bool:
    """Whether `run` is on the same line, and close enough not to be another column."""
    last = line.runs[-1]
    if last.size >= run.size * 1.8 and len(last.text.strip()) <= 2:  # a drop cap
        return last.top <= run.top + run.size and run.top < last.bottom and run.left >= last.left
    height = max(line.bottom - line.top, run.bottom - run.top)
    if abs((run.top + run.bottom) / 2 - line.middle) > height * 0.45:
        return False
    gap = run.left - last.right
    if run.mono and last.mono:
        return gap > -run.size
    before = line.text.strip()
    numbered = MARKER.fullmatch(before) or (last.bold and re.fullmatch(r"[\d.]+", before))
    reach = 4 if numbered else 1
    return -0.5 * run.size < gap < reach * max(run.size, last.size)


def _character(run: Run) -> float:
    return max(1.0, (run.right - run.left) / len(run.text))


# Headers and footers


def drop_running_lines(pages: list[Page]) -> None:
    """Page numbers, and titles repeated at the top or bottom of the pages."""
    sizes = Counter(line.size for page in pages for line in page.lines)
    text_size = sizes.most_common(1)[0][0] if sizes else 0
    edges = [
        (page, where, line)
        for page in pages
        for where, line in _edge_lines(page)
        if line.size < 1.15 * text_size  # else a heading: "Chapter 3" on page 3
    ]
    numbers = Counter(n - page.number for page, _where, line in edges for n in _numbers(line))
    offset, times = numbers.most_common(1)[0] if numbers else (0, 0)

    def spot(where: str, line: Line, shift: int = 0) -> tuple[str, int, int]:
        return where, round(line.middle / 4) + shift, line.size

    def without_number(page: Page, line: Line) -> str | None:
        """The rest of a line with the right page number on it; None without one."""
        if times >= 3 and page.number + offset in _numbers(line):
            return re.sub(
                rf"^\W*{page.number + offset}\b|\b{page.number + offset}\W*$", "", line.text
            )
        return "" if _ROMAN.fullmatch(line.text) else None

    titles: dict[tuple[str, str], set[int]] = {}
    for page, where, line in edges:
        text = without_number(page, line) or line.text
        titles.setdefault((where, _letters(text)), set()).add(page.number)
    known = {
        id(line)
        for page, where, line in edges
        if without_number(page, line) is not None or len(titles[where, _letters(line.text)]) >= 3
    }
    every = Counter(spot(where, line) for _page, where, line in edges)
    sure = Counter(spot(where, line) for _page, where, line in edges if id(line) in known)

    def is_running(where: str, line: Line) -> bool:
        """At a place where most lines are known ones: the text of a page may end there too."""
        near = [spot(where, line, shift) for shift in (-1, 0, 1)]
        times = sum(sure[place] for place in near)
        return times >= 3 and times > 0.5 * sum(every[place] for place in near)

    for page, where, line in edges:  # also e.g. the title of a short chapter, seen once
        if is_running(where, line):
            page.lines.remove(line)
            page.running.append(line)


_ROMAN = re.compile(r"\W*[ivxlc]{1,7}\W*", re.I)


def _edge_lines(page: Page) -> list[tuple[str, Line]]:
    """The first and the last row of the page, when near its top or bottom."""
    if not page.lines:
        return []
    first = min(page.lines, key=lambda x: x.middle)
    last = max(page.lines, key=lambda x: x.middle)
    return [
        (where, line)
        for where, edge, near in (
            ("top", first, first.middle < 0.2 * page.height),
            ("bottom", last, last.middle > 0.8 * page.height),
        )
        if near
        for line in page.lines
        if abs(line.middle - edge.middle) < 0.6 * (edge.bottom - edge.top)
    ]


def _numbers(line: Line) -> set[int]:
    found = re.findall(r"^\W*(\d{1,4})\b|\b(\d{1,4})\W*$", line.text)
    return {int(a or b) for a, b in found}


def _letters(text: str) -> str:
    return re.sub(r"\W+", "", text).casefold()


# Tables and columns

_CONTENTS_ROW = re.compile(r".*?\w.*?(?:(?:[.…·_]\s*){3,}|\s{8,})(?:\d{1,4}|[ivxlc]{1,7})\s*", re.I)


_CONTENTS_TITLE = re.compile(r"\W*(?:(?:table of )?contents|(?:πινακασ )?περιεχομεν(?:α|ων))\W*")


def find_contents(pages: list[Page]) -> None:
    """The printed contents: under their heading, or at the front with little else on the page.
    Elsewhere a column of rising numbers is a table, and must not get lost."""
    going_on = False
    for page in pages:
        rows = _rows(page.lines)
        numbers = [_page_number(row) for row in rows]
        named = [n for n in numbers if n is not None]
        dotted = sum(_is_dotted(row) for row in rows)
        # Dots leave little doubt, also with headings and long titles in between
        most = len(named) > (0.25 if dotted > 0.5 * len(named) else 0.6) * len(rows)
        titled = any(_CONTENTS_TITLE.fullmatch(fold(line.text)) for line in page.lines)
        at_front = page.number <= max(3, 0.15 * len(pages)) and len(named) >= 5
        likely = at_front and most and max(named) <= 1.2 * len(pages) + 30
        page.listing = bool(named) and (titled or likely or (going_on and most))
        going_on = page.listing


def _is_dotted(row: list[Line]) -> bool:
    return bool(_CONTENTS_ROW.fullmatch(" ".join(line.text for line in row)))


def _page_number(row: list[Line]) -> int | None:
    """At the end of a row, after dots or a wide gap; 0 for a roman one."""
    if _is_dotted(row) or (len(row) > 1 and PAGE_NUMBER.fullmatch(row[-1].text)):
        digits = re.search(r"\d+", row[-1].text.split()[-1])
        return int(digits[0]) if digits else 0
    return None


def find_tables(page: Page) -> None:
    """Text side by side is a table (kept as a picture), the printed contents, or columns."""
    margin = max((line.right for line in page.lines), default=0)
    for row in _rows(page.lines):
        if _is_stretched(row) and row[-1].right > margin - 2 * row[-1].size:
            _join(page, row)
    columns = False
    for band in _side_by_side(page.lines):
        rows = _rows(band)
        high = max(x.middle for x in band) - min(x.middle for x in band)
        if high < 0.9 * max(x.bottom - x.top for x in band) or all(x.mono for x in band):
            continue  # one row, e.g. a fraction or a numbered formula
        if _is_contents(rows, page.listing):
            for row in rows:
                _join(page, row)
                row[0].alone = True
        elif not _is_columns(page, band):
            table = _around(page.number, band)
            table.table = True
            page.pictures.append(table)
            page.lines = [line for line in page.lines if line not in band]
        else:
            columns = True
    for line in page.lines:
        line.alone |= bool(_CONTENTS_ROW.fullmatch(line.text))
    if not columns:  # the PDF may have them in any order
        page.lines = [line for row in _rows(page.lines) for line in row]


def _is_stretched(row: list[Line]) -> bool:
    """Words pushed apart to fill the line (justified verse): even gaps, not columns."""
    gaps = [b.left - a.right for a, b in pairwise(row)]
    words = all(len(line.text.split()) == 1 for line in row)
    return len(gaps) >= 2 and words and max(gaps) < 1.3 * min(gaps) + 2


def _is_contents(rows: list[list[Line]], listing: bool) -> bool:
    """Dots up to the page number, or, where the contents are, numbers that go up."""
    dotted = sum(map(_is_dotted, rows))
    if dotted >= max(2, 0.5 * len(rows)):
        return True
    found = [PAGE_NUMBER.fullmatch(row[-1].text) for row in rows if len(row) > 1]
    numbers = [int(match[1]) for match in found if match and match[1].isdecimal()]
    rising = all(a <= b for a, b in pairwise(numbers))
    return (
        listing
        and rising
        and len(numbers) >= max(5, 0.5 * len(rows))
        and numbers[-1] > numbers[0] + 5
    )


def _join(page: Page, row: list[Line]) -> None:
    first = row[0]
    for other in row[1:]:
        first.runs[-1].text = first.runs[-1].text.rstrip() + " "
        first.runs.extend(other.runs)
        page.lines.remove(other)


def _side_by_side(lines: list[Line]) -> list[list[Line]]:
    """Runs of lines, top to bottom, that have others next to them."""

    def beside(a: Line, b: Line) -> bool:
        overlap = min(a.bottom, b.bottom) - max(a.top, b.top)
        apart = a.right <= b.left or b.right <= a.left
        return apart and overlap > 0.5 * min(a.bottom - a.top, b.bottom - b.top)

    ordered = sorted(lines, key=lambda line: line.top)
    paired = [
        a for a in ordered if any(a is not b and beside(a, b) for b in _near(ordered, a.middle))
    ]
    full = 0.7 * (
        max((x.right for x in lines), default=0) - min((x.left for x in lines), default=0)
    )
    bands: list[list[Line]] = []
    closed = True
    for line in ordered:
        if line not in paired:
            closed |= line.right - line.left > full  # running text between two tables
            continue
        reach = 2.5 * (line.bottom - line.top)
        if closed or line.top - max(other.bottom for other in bands[-1]) > reach:
            bands.append([])
        bands[-1].append(line)
        closed = False
    for band in bands:  # with the lines in between, e.g. the second line of one cell
        top, bottom = min(x.top for x in band), max(x.bottom for x in band)
        band.extend(x for x in ordered if x not in band and top < x.middle < bottom)
    return bands


def _near(lines: list[Line], middle: float) -> Iterable[Line]:
    return (line for line in lines if line.top <= middle <= line.bottom)


def _rows(band: list[Line]) -> list[list[Line]]:
    rows: list[list[Line]] = []
    for line in sorted(band, key=lambda x: x.middle):
        if rows and line.middle - rows[-1][0].middle < 0.5 * (line.bottom - line.top):
            rows[-1].append(line)
        else:
            rows.append([line])
    return [sorted(row, key=lambda x: x.left) for row in rows]


def has_columns(pages: list[Page]) -> bool:
    """Whether the text runs in two columns on most pages."""
    full = [page for page in pages if len(page.lines) >= 20]
    return sum(map(_has_gutter, full)) > 0.5 * len(full)


def _has_gutter(page: Page) -> bool:
    left, right = min(x.left for x in page.lines), max(x.right for x in page.lines)
    width, middle = right - left, (left + right) / 2
    sides = [
        [x for x in page.lines if x.right < middle + 0.05 * width],
        [x for x in page.lines if x.left > middle - 0.05 * width],
    ]
    return sum(map(len, sides)) > 0.7 * len(page.lines) and all(
        sum(x.right - x.left > 0.3 * width for x in side) >= 8 for side in sides
    )


def _is_columns(page: Page, band: list[Line]) -> bool:
    """Two or three columns of running text or index: the PDF has them one after the other,
    a table row by row. Or a list set in columns."""
    if sum(line.text.lstrip()[:1] in "•▪■◦●" for line in band) >= 0.7 * len(band):
        return True
    columns: list[list[Line]] = []
    for line in sorted(band, key=lambda x: x.left):
        home = next((c for c in columns if line.left < max(x.right for x in c) - 5), None)
        if home is None:
            columns.append([line])
        else:
            home.append(line)
    if not 2 <= len(columns) <= 3 or min(map(len, columns)) < 6:
        return False
    where = {id(line): n for n, column in enumerate(columns) for line in column}
    order = [where[id(line)] for line in page.lines if id(line) in where]
    return sum(a != b for a, b in pairwise(order)) <= len(columns) + 1


def _around(number: int, lines: list[Line]) -> Picture:
    ordered = [line for row in _rows(lines) for line in row]
    return Picture(
        number,
        min(x.left for x in lines),
        min(x.top for x in lines),
        max(x.right for x in lines),
        max(x.bottom for x in lines),
        alt=" ".join(" ".join(x.text for x in ordered).split())[:1000],
    )


# Images and drawings


def find_figures(path: Path, pages: list[Page]) -> None:
    """Whatever is drawn on a page and isn't its text: photos, screenshots, diagrams."""
    with tempfile.TemporaryDirectory(prefix="glafka-pdf-") as tmp:
        step = max(1, -(-len(pages) // _WORKERS))
        with ThreadPoolExecutor(_WORKERS) as pool:
            list(
                pool.map(
                    lambda first: _draw(path, tmp, first, step), range(1, len(pages) + 1, step)
                )
            )
        drawn = {int(f.stem.rpartition("-")[2]): f for f in Path(tmp).glob("*.pgm")}
        for page in pages:
            if page.number in drawn:
                _find_figures(page, drawn[page.number].read_bytes())


def _draw(path: Path, folder: str, first: int, count: int) -> None:
    args = ["pdftoppm", "-gray", "-hide-annotations", "-r", str(_INK_DPI)]
    args += ["-f", str(first), "-l", str(first + count - 1)]
    _poppler([*args, "--", str(path), f"{folder}/{first}"])


def _find_figures(page: Page, pgm: bytes) -> None:
    header = re.match(rb"P5\s+(\d+)\s+(\d+)\s+255\s", pgm)
    if header is None:
        return
    width, height = int(header[1]), int(header[2])
    pixels = pgm[header.end() :]
    paper = Counter(pixels).most_common(1)[0][0]
    ink = bytearray(pixels.translate(bytes(abs(v - paper) > 12 for v in range(256))))

    def cover(left: float, top: float, right: float, bottom: float) -> None:
        x0, x1 = max(0, int(left * _INK_SCALE) - 1), min(width, int(right * _INK_SCALE) + 2)
        for y in range(max(0, int(top * _INK_SCALE)), min(height, int(bottom * _INK_SCALE) + 2)):
            ink[y * width + x0 : y * width + x1] = bytes(max(0, x1 - x0))

    for line in page.lines:
        cover(line.left, min(r.top for r in line.runs), line.right, line.bottom)
    for line in page.running:  # with the rule next to it, and all up to the edge of the page
        if line.middle < page.height / 2:
            cover(0, 0, page.width, line.bottom + 13)
        else:
            cover(0, line.top - 13, page.width, page.height)

    bands: list[list[int]] = []  # top, bottom, left, right, in pixels
    for y in range(height):
        row = bytes(ink[y * width : (y + 1) * width])
        if not any(row):
            continue
        left, right = width - len(row.lstrip(b"\0")), len(row.rstrip(b"\0"))
        if bands and y - bands[-1][1] <= 4:
            band = bands[-1]
            band[1], band[2], band[3] = y + 1, min(band[2], left), max(band[3], right)
        else:
            bands.append([y, y + 1, left, right])

    figures: list[Picture] = []
    for top, bottom, left, right in bands:
        if bottom - top <= 2:
            continue  # a rule
        part = Picture(page.number, *(v / _INK_SCALE for v in (left, top, right, bottom)))
        last = figures[-1] if figures else None
        if last and not any(last.bottom - 5 < x.middle < part.top + 5 for x in page.lines):
            last.left, last.right = min(last.left, part.left), max(last.right, part.right)
            last.bottom = part.bottom  # white space inside one figure
        else:
            figures.append(part)
    for figure in figures:
        wide, high = figure.right - figure.left, figure.bottom - figure.top
        inside = [x for x in page.lines if figure.holds(x)]
        text = sum((x.right - x.left) * (x.bottom - x.top) for x in inside)
        if wide < 45 or high < 45 or text > 0.3 * wide * high or any(x.mono for x in inside):
            continue  # an icon, a frame around text, or shaded code
        if inside:
            words = _around(page.number, inside)
            figure.alt = words.alt
            figure.left, figure.right = min(figure.left, words.left), max(figure.right, words.right)
            figure.top, figure.bottom = min(figure.top, words.top), max(figure.bottom, words.bottom)
        page.lines = [x for x in page.lines if x not in inside]
        page.pictures.append(figure)


def add_margins(page: Page, margin: float = 6) -> None:
    """Some air around each picture, but nothing of the text next to it."""
    for picture in page.pictures:
        across = [x for x in page.lines if x.right > picture.left and x.left < picture.right]
        above = max((x.bottom for x in across if x.middle < picture.top), default=0)
        below = min((x.top for x in across if x.middle > picture.bottom), default=page.height)
        picture.top = max(picture.top - margin, min(above, picture.top))
        picture.bottom = min(picture.bottom + margin, max(below, picture.top + 1))
        picture.left = max(0, picture.left - margin)
        picture.right = min(page.width, picture.right + margin)


def render(path: Path, pictures: list[Picture]) -> list[bytes | None]:
    """Each region as PNG, or as JPEG when that is much smaller (photos)."""
    with ThreadPoolExecutor(_WORKERS) as pool:
        try:
            return list(pool.map(lambda picture: _render(path, picture), pictures))
        except RuntimeError as e:  # no new threads while Python shuts down
            raise GlafkaError("Stopped, as Glafka is closing") from e


def _render(path: Path, picture: Picture) -> bytes | None:
    wide = max(1, picture.right - picture.left)
    dpi = min(200, round(1400 * _UNITS / wide))
    args = ["pdftoppm", "-singlefile", "-hide-annotations", "-r", str(dpi)]
    args += ["-f", str(picture.page), "-l", str(picture.page)]
    for option, value in (
        ("-x", picture.left),
        ("-y", picture.top),
        ("-W", wide),
        ("-H", picture.bottom - picture.top),
    ):
        args += [option, str(round(value * dpi / _UNITS))]
    try:
        png = _poppler([*args, "-png", "--", str(path)])
        if len(png) < 200_000:
            return png or None
        jpeg = _poppler([*args, "-jpeg", "-jpegopt", "quality=85", "--", str(path)])
        return jpeg if len(jpeg) < len(png) / 2 else png
    except GlafkaError:
        return None
