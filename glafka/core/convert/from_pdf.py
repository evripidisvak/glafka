"""PDF: paragraphs, headings and chapters, guessed from the place and size of each line.

For books with real text in one column. Images, diagrams and tables are kept as pictures of that
part of the page. Scans and columned pages are refused: the result would not be readable.
"""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from itertools import groupby, pairwise
from pathlib import Path

from lxml import etree

from glafka.core.convert.document import Document, add, append_text
from glafka.core.convert.from_txt import is_heading
from glafka.core.convert.pdf_pages import (
    MARKER,
    Bookmark,
    Line,
    Page,
    Picture,
    Run,
    add_margins,
    drop_running_lines,
    find_contents,
    find_figures,
    find_tables,
    has_columns,
    read_pages,
    render,
)
from glafka.core.errors import GlafkaError
from glafka.core.metadata.pdf import render_first_page

_CAPTION = re.compile(
    r"(?:figure|fig\.|table|listing|example|εικόνα|εικ\.|σχήμα|πίνακας)\s*[\dA-Z]+[-.\d]*\b", re.I
)
_BULLET = re.compile(r"[•▪■◦●○‣⁃∙]|[·–—*-]\s")
_NUMBERED = re.compile(r"\(?(?:\d{1,3}|[a-zα-ω])[.)]\s")
_END = re.compile(r"[.!?…:;·»”\"'’)\]]\s*$")  # a paragraph may end after this
_SPEECH = re.compile(r"[«“„\"—–]|-\s?\w")
_HYPHENS = "-\u2010\u00ad"
_LETTERS = r"[^\W\d_]+"
_WORD = re.compile(rf"{_LETTERS}(?:[-\u2010]{_LETTERS})*")
_FEW_WORDS = 80  # on a cover or a title page
_MAX_HEADING = 200
_JOIN, _BREAK, _NEW = range(3)  # how a line follows the one before


@dataclass
class _Paragraph:
    element: etree._Element
    first: Line
    last: Line
    runs: list[Run] = field(default_factory=list)
    right: float = 0  # the longest line so far, from the margin
    inner: float | None = None  # where the second line starts, from the margin


def read_pdf(path: Path) -> Document:
    pages, bookmarks = read_pages(path)
    empty = sum(sum(len(line.text) for line in page.lines) < 20 for page in pages)
    if empty > 0.8 * len(pages):
        raise GlafkaError("The PDF has no text, only pictures of its pages (a scan)")
    drop_running_lines(pages)
    if has_columns(pages):
        raise GlafkaError("The PDF's text is in columns; Glafka can only convert a single column")
    find_figures(path, pages)
    find_contents(pages)
    for page in pages:
        find_tables(page)
        add_margins(page)
    document = Document()
    if len(pages) > 3 and _is_title_page(pages):
        document.cover = render_first_page(path)
        pages = pages[1:]
    builder = _Builder(document, pages, bookmarks)
    builder.build()
    pictures = [picture for picture, _box in builder.pictures]
    for (picture, box), data in zip(builder.pictures, render(path, pictures), strict=True):
        name = document.add_image_data(data) if data else None
        if name is None:
            document.missing_images += 1
            box.getparent().remove(box)
        else:
            add(box, "img", src=f"../images/{name}", alt=picture.alt)
    return document


def _is_title_page(pages: list[Page]) -> bool:
    """The first page has few words, and none of the book's text: that can start half way down."""
    lines = pages[0].lines
    if sum(len(line.text.split()) for line in lines) >= _FEW_WORDS:
        return False
    if any(is_heading([line.text.strip()]) for line in lines):
        return False
    size, width = _text_size(pages), _usual(_text_width(page) for page in pages[1:])
    full = [x for x in lines if x.size == size and x.right - x.left > 0.8 * width]
    return not any(0 < b.bottom - a.bottom < 2.5 * size for a in full for b in lines)


def _text_size(pages: list[Page]) -> int:
    sizes: Counter[int] = Counter()
    for page in pages:
        for line in page.lines:
            sizes[line.size] += 0 if line.mono else len(line.text)
    return max(1, sizes.most_common(1)[0][0]) if sizes else 1


def _text_width(page: Page) -> float:
    return max((x.right for x in page.lines), default=0) - min(
        (x.left for x in page.lines), default=0
    )


class _Builder:
    """Goes through the lines in reading order and keeps the paragraph being filled."""

    def __init__(self, document: Document, pages: list[Page], bookmarks: list[Bookmark]) -> None:
        self.document = document
        self.pictures: list[tuple[Picture, etree._Element]] = []
        self.items = {page.number: _in_order(page) for page in pages}
        self.pages = pages
        lines = [line for page in pages for line in page.lines]
        _undo_typescript(lines)
        self.size = _text_size(pages)
        self.listings = {page.number for page in pages if page.listing}
        self.margins = self._find_margins()
        self.width = _usual(
            max(x.right for x in page.lines) - self.margins[page.number]
            for page in pages
            if len(page.lines) >= 10
        ) or max((x.right - self.margins[x.page] for x in lines), default=0)
        pairs = [(a, b) for page in pages for a, b in pairwise(page.lines) if a.size == b.size]
        pairs = [(a, b) for a, b in pairs if a.size == self.size and b.bottom > a.bottom]
        self.pitch = _usual(b.bottom - a.bottom for a, b in pairs) or 1.3 * self.size
        close = [(a, b) for a, b in pairs if b.bottom - a.bottom < 1.3 * self.pitch]
        steps = [self._indent(b) - self._indent(a) for a, b in close]
        steps = [step for step in steps if step > 0.6 * self.size]
        self.indented = len(steps) > len(pairs) - len(close)  # new paragraphs: an indent, not a gap
        self.step = _usual(steps)
        full = [x for x in lines if self._room(x) < 0.15 * self.width]
        self.justified = sum(self._room(x) < 4 for x in full) > 0.6 * len(full)
        self.words = Counter(
            w.casefold().replace("\u2010", "-") for x in lines for w in _WORD.findall(x.text)
        )
        self.headings = {
            id(line): level
            for page in pages
            for n, line in enumerate(page.lines)
            if (level := self._heading_level(page.lines, n))
        }
        self.starts = self._chapters_from(bookmarks) or self._chapters_by_look()
        self.body: etree._Element | None = None
        self.open: _Paragraph | None = None  # main text; captions and notes don't interrupt it
        self.aside: _Paragraph | None = None  # a caption or a note
        self.code: list[Line] = []

    # Measures

    def _find_margins(self) -> dict[int, float]:
        """Where the lines of each page start: left and right pages differ."""
        own = {}
        for page in self.pages:
            lefts = Counter(round(x.left) for x in page.lines if x.size == self.size and not x.mono)
            most = max(lefts.values(), default=0)
            own[page.number] = min(
                (x for x, times in lefts.items() if times >= 0.25 * most), default=0
            )
        margins = {}
        for page in self.pages:
            alike = _usual(own[n] for n in own if n % 2 == page.number % 2 and own[n])
            lefts = [x.left for x in page.lines]
            outside = lefts and min(lefts) < alike - 3
            touched = any(abs(x - alike) < 3 for x in lefts)
            # A page of dialogue only: all its lines are indented
            margins[page.number] = alike if touched or not outside else own[page.number]
        return margins

    def _indent(self, line: Line) -> float:
        return line.left - self.margins[line.page]

    def _room(self, line: Line) -> float:
        """Free space after the line."""
        return self.width - (line.right - self.margins[line.page])

    def _centered(self, line: Line) -> bool:
        before, after = self._indent(line), self._room(line)
        return before > 2 * self.size and abs(before - after) < 0.04 * self.width

    # Headings and chapters

    def _heading_level(self, lines: list[Line], n: int) -> int | None:
        line, text = lines[n], lines[n].text.strip()
        if line.mono or line.alone or len(text) > _MAX_HEADING or not re.search(r"\w", text):
            return None
        if _CAPTION.match(text) or MARKER.match(text) and not line.bold:
            return None
        if line.size >= 1.15 * self.size:
            return 1 if line.size >= 1.8 * self.size else 2 if line.size >= 1.35 * self.size else 3
        above = lines[n - 1] if n and lines[n - 1].bottom < line.bottom else None
        below = lines[n + 1] if n + 1 < len(lines) and lines[n + 1].bottom > line.bottom else None
        if above is not None and line.bottom - above.bottom < 1.15 * self.pitch:
            return None
        if self._room(line) < 0.15 * self.width:
            return None
        if is_heading([text]) and (below is None or below.bottom - line.bottom > 1.15 * self.pitch):
            return 2
        return 4 if line.bold and below is not None and text[-1] not in ".,;" else None

    def _chapters_from(self, bookmarks: list[Bookmark]) -> dict[int, str]:
        """id of the first line or picture of a chapter -> its title."""
        starts: dict[int, str] = {}
        depth = _chapter_depth(bookmarks)
        for mark in bookmarks:
            items = self.items.get(mark.page)
            if not items:
                continue
            lines = [item for item in items if isinstance(item, Line)]
            found = _find_title(lines, mark.title)
            for line in found:
                self.headings.setdefault(id(line), min(mark.depth + 1, 4))
            if mark.depth <= depth:
                first = found[0] if found else items[0]
                n = next((n for n, x in enumerate(lines) if x is first), 0)
                if found and n and is_heading([lines[n - 1].text.strip()]):
                    first = lines[n - 1]  # "Chapter 2", above its name
                starts.setdefault(id(first), mark.title)
        return starts if len(starts) > 1 else {}

    def _chapters_by_look(self) -> dict[int, str]:
        """Without bookmarks: at "Chapter 1", else at the largest headings there are several of.
        The titles are read from the headings once the chapter is complete."""
        found = [line for page in self.pages for line in page.lines if id(line) in self.headings]
        named = [line for line in found if is_heading([line.text.strip()])]
        if len(named) >= 2:
            return dict.fromkeys(map(id, named), "")
        firsts = found[:1] + [b for a, b in pairwise(found) if not _same_heading(a, b)]
        for size in sorted({line.size for line in firsts}, reverse=True):
            same = [line for line in firsts if line.size == size]
            if len(same) >= 3 and size > self.size:
                return dict.fromkeys(map(id, same), "")
        return {}

    # Building

    def build(self) -> None:
        for page in self.pages:
            items = self.items[page.number]
            notes = self._notes(page)
            for n, item in enumerate(items):
                if id(item) in self.starts:
                    self._close()
                    self.body = self.document.add_chapter(self.starts[id(item)])
                if isinstance(item, Picture):
                    self._close_code()
                    self.aside = self._end(self.aside)
                    self.pictures.append((item, self._element("p", "image")))
                elif id(item) in self.headings:
                    self._add_heading(item, self.headings[id(item)])
                elif item.mono and not self._is_wrapped_code(item):
                    self._add_code(item)
                else:
                    self._close_code()
                    beside = items[max(0, n - 1) : n + 2]
                    if self._is_caption(item, beside) or self._continues_caption(item):
                        self._add_aside(item, "caption")
                    elif id(item) in notes:
                        self._add_aside(item, "note")
                    else:
                        self.aside = self._end(self.aside)
                        self.open = self._add_line(self.open, item, None)
            self.aside = self._end(self.aside)
        self._close()
        self._drop_printed_contents()
        for chapter in self.document.chapters:
            if not chapter.title:
                chapter.set_title(" ".join(_opening_headings(chapter.body)))

    def _notes(self, page: Page) -> set[int]:
        """Small text under the last line of the main text: footnotes."""
        notes: set[int] = set()
        for line in reversed(page.lines):
            if line.size > 0.9 * self.size or line.mono:
                return notes
            notes.add(id(line))
        return set()

    def _is_caption(self, line: Line, beside: list[Line | Picture]) -> bool:
        """ "Figure 1" next to a picture or in its own style, not a sentence that starts so."""
        if not _CAPTION.match(line.text.strip()):
            return False
        own_style = line.size != self.size or line.main.italic or line.main.bold
        return own_style or any(isinstance(item, Picture) for item in beside)

    def _continues_caption(self, line: Line) -> bool:
        caption = self.aside
        if caption is None or caption.element.get("class") != "caption":
            return False
        a, b = caption.last.main, line.main
        same_style = (a.size, a.italic, a.bold) == (b.size, b.italic, b.bold)
        return same_style and self._follows(caption, line) != _NEW

    def _is_wrapped_code(self, line: Line) -> bool:
        """The end of a sentence that happens to be all code."""
        before = self.open
        if before is None or self.code or before.last.page != line.page:
            return False
        near = 0 < line.bottom - before.last.bottom < 1.2 * self.pitch
        return near and not before.last.mono and not self._ended(before, line)

    def _element(self, tag: str, kind: str | None = None) -> etree._Element:
        if self.body is None:
            self.body = self.document.add_chapter("")
        return add(self.body, tag, **({"class": kind} if kind else {}))

    def _add_heading(self, line: Line, level: int) -> None:
        self._close_code()
        self.aside = self._end(self.aside)
        before = self.open
        plain = Run(" ".join(line.text.split()), 0, 0, 0, 0, 0, False)
        if (
            before is not None
            and _heading(before.element)
            and _same_heading(before.last, line)
            and id(line) not in self.starts
        ):
            before.last = line
            before.runs.append(replace(plain, text=f" {plain.text}"))
        else:
            self._close()
            self.open = _Paragraph(self._element(f"h{level}"), line, line, [plain])

    def _add_aside(self, line: Line, kind: str) -> None:
        if self.aside is not None and self.aside.element.get("class") != kind:
            self.aside = self._end(self.aside)
        if self._is_caption(line, []) and kind == "caption":
            self.aside = self._end(self.aside)
        self.aside = self._add_line(self.aside, line, kind)

    def _add_line(self, paragraph: _Paragraph | None, line: Line, kind: str | None) -> _Paragraph:
        how = self._follows(paragraph, line) if paragraph else _NEW
        if paragraph is None or how == _NEW:
            self._end(paragraph)
            kind = "contents" if line.alone and line.page in self.listings else kind
            paragraph = _Paragraph(self._element("p", kind), line, line)
        elif how == _BREAK:
            paragraph.runs.append(Run("\n", 0, 0, 0, 0, 0, False))
        elif not self._join_word(paragraph, line):
            paragraph.runs[-1] = replace(paragraph.runs[-1], text=f"{paragraph.runs[-1].text} ")
        if paragraph.inner is None and paragraph.first is not line:
            paragraph.inner = self._indent(line)
        paragraph.runs += line.runs
        paragraph.right = max(paragraph.right, line.right - self.margins[line.page])
        paragraph.last = line
        return paragraph

    def _follows(self, paragraph: _Paragraph, line: Line) -> int:
        last, text = paragraph.last, line.text.lstrip()
        if _heading(paragraph.element) or line.alone or last.alone or _BULLET.match(text):
            return _NEW
        if abs(line.size - last.size) > 1:
            return _NEW
        below = last.page == line.page and line.bottom > last.bottom
        pitch = self.pitch * line.size / self.size
        if below and line.bottom - last.bottom > 1.3 * pitch:
            return _NEW
        ended = self._ended(paragraph, line)
        indent, before = self._indent(line), self._indent(last)
        step = 0.6 * self.size
        if _NUMBERED.match(text) and (ended or abs(indent - before) > 3):
            return _NEW
        if self._centered(line) and abs(indent - before) > 3:
            return _NEW
        if MARKER.match(paragraph.first.text.lstrip()):  # a list item
            if paragraph.inner is None and indent > before + 3:
                return _JOIN
            if paragraph.inner is not None and abs(indent - paragraph.inner) > 3:
                return _NEW
        elif indent > before + step:
            return _NEW if self.indented or ended else _JOIN  # else a hanging indent
        elif indent < before - step and paragraph.first is not last:
            return _NEW
        if last.page != line.page and _END.search(last.text) and _SPEECH.match(text):
            return _NEW
        if self.indented and paragraph.first is last and indent > step:
            # A paragraph of one line, maybe a full one, then another first line
            if ended or (abs(indent - self.step) < 3 and _END.search(last.text)):
                return _NEW
        if not ended:
            return _JOIN
        return _NEW if _END.search(last.text) or not below else _BREAK

    def _ended(self, paragraph: _Paragraph, line: Line) -> bool:
        """The last line stops where the next word would still have fitted."""
        last = paragraph.last
        if last.text.rstrip()[-1] in _HYPHENS:
            return False
        width = self.width
        right = max(paragraph.right, line.right - self.margins[line.page])
        if self._indent(last) > self.size and self._indent(line) > self.size:
            width = min(width, right)  # a quotation: narrower on both sides
        room = width - (last.right - self.margins[last.page])
        word = len(line.text.split(None, 1)[0]) * (line.right - line.left) / len(line.text)
        return room > word + (self.size if self.justified else 0.15 * self.width)

    def _join_word(self, paragraph: _Paragraph, line: Line) -> bool:
        """A word split over two lines; its hyphen stays only when the book spells it so."""
        run = paragraph.runs[-1]
        text = run.text.rstrip()
        after = re.match(_LETTERS, line.text.lstrip())
        before = re.search(rf"({_LETTERS})[{_HYPHENS}]$", text)
        if before is None or after is None:
            return bool(before) or text.endswith(("—", "/")) or line.text.startswith("—")
        whole, parts = before[1] + after[0], f"{before[1]}-{after[0]}"
        if after[0][0].isupper() and not before[1].isupper():
            hyphen = True
        else:
            hyphen = self.words[parts.casefold()] > self.words[whole.casefold()]
        paragraph.runs[-1] = replace(run, text=text if hyphen else text[:-1])
        return True

    def _add_code(self, line: Line) -> None:
        self.aside = self._end(self.aside)
        last = self.code[-1] if self.code else None
        if last and last.page == line.page and line.bottom - last.bottom > 3 * self.pitch:
            self._close_code()
        if not self.code:
            self.open = self._end(self.open)
        self.code.append(line)

    def _close_code(self) -> None:
        if not self.code:
            return
        left = min(map(self._indent, self.code))
        text = ""
        for before, line in pairwise([None, *self.code]):
            if before is not None:
                far = line.bottom - before.bottom > 1.6 * self.pitch
                text += "\n\n" if far and before.page == line.page else "\n"
            run = line.runs[0]
            character = (run.right - run.left) / len(run.text) or 1
            text += " " * round((self._indent(line) - left) / character) + line.text.rstrip()
        self._element("pre").text = text
        self.code = []

    def _end(self, paragraph: _Paragraph | None) -> None:
        """Write the text collected for a paragraph into its element."""
        if paragraph is None:
            return
        element = paragraph.element
        alone = paragraph.first is paragraph.last and not _heading(element)
        if alone and element.get("class") is None and self._centered(paragraph.first):
            element.set("class", "center")
        space = True
        for style, group in groupby(paragraph.runs, key=_style):
            text = re.sub(r"[^\S\n]+", " ", "".join(run.text for run in group))
            if space and text.startswith(" "):
                text = text[1:]
            space = text.endswith((" ", "\n")) if text else space
            target = element
            if text.strip():
                for tag, attributes in style:
                    target = add(target, tag, **dict(attributes))
            for n, part in enumerate(text.split("\n")):
                if n:
                    add(target, "br")
                append_text(target, part)

    def _close(self) -> None:
        self._close_code()
        self.open = self._end(self.open)
        self.aside = self._end(self.aside)

    def _drop_printed_contents(self) -> None:
        """Its page numbers mean nothing in an EPUB, which has its own contents."""
        chapters = self.document.chapters
        if len(chapters) < 3:
            return
        for chapter in chapters:
            items = list(chapter.body)
            rows = [n for n, e in enumerate(items) if e.get("class") == "contents"]
            if len(rows) < 5:
                continue
            first, last = rows[0], rows[-1]
            if len(rows) > 0.5 * (last - first):  # with the odd row that looks different
                while first and _heading(items[first - 1]) and last - first < len(items):
                    first -= 1
                    if re.search("contents|περιεχ", "".join(items[first].itertext()), re.I):
                        break
                for element in items[first : last + 1]:
                    if len("".join(element.itertext())) < _MAX_HEADING:  # never running text
                        chapter.body.remove(element)
        self.document.chapters = [c for c in chapters if len(c.body)]


def _in_order(page: Page) -> list[Line | Picture]:
    items: list[Line | Picture] = list(page.lines)
    for picture in sorted(page.pictures, key=lambda p: p.top):
        middle = (picture.top + picture.bottom) / 2
        place = next(
            (n for n, x in enumerate(items) if isinstance(x, Line) and x.middle > middle),
            len(items),
        )
        items.insert(place, picture)
    return items


def _undo_typescript(lines: list[Line]) -> None:
    """A book set in a typewriter font has no code to keep apart."""
    letters = sum(len(line.text) for line in lines)
    if sum(len(line.text) for line in lines if line.mono) > 0.6 * letters:
        for line in lines:
            for run in line.runs:
                run.mono = False


def _usual(values: Iterable[float]) -> float:
    """The most common value, counting ones within a unit as the same; 0 if there are none."""
    counts = Counter(round(v) for v in values)
    return counts.most_common(1)[0][0] if counts else 0


def _chapter_depth(bookmarks: list[Bookmark]) -> int:
    """How deep chapters are: under the book's title, or under "Part One", for some."""
    depth = 0
    while depth < 2:
        above = {mark.page for mark in bookmarks if mark.depth <= depth}
        below = [mark for mark in bookmarks if mark.depth == depth + 1]
        named = sum(is_heading([mark.title]) for mark in below)
        if not below or (len(above) >= 3 and named < 2):
            break
        depth += 1
    return depth


def _find_title(lines: list[Line], title: str) -> list[Line]:
    """The lines a bookmark names; "2.1 Lists" for "Lists", or a title over several lines."""

    def letters(text: str) -> str:
        return re.sub(r"\W+", "", text).casefold()

    wanted = letters(title)
    for n in range(len(lines)):
        for count in range(1, 5):
            text = letters("".join(line.text for line in lines[n : n + count]))
            if wanted and text.endswith(wanted) and len(text) <= len(wanted) + 6:
                return lines[n : n + count]
    return []


def _same_heading(a: Line, b: Line) -> bool:
    """One heading over two lines."""
    near = 0 < b.bottom - a.bottom < 1.8 * (b.bottom - b.top)
    return a.page == b.page and a.size == b.size and a.bold == b.bold and near


def _heading(element: etree._Element) -> bool:
    return etree.QName(element).localname in ("h1", "h2", "h3", "h4")


def _opening_headings(body: etree._Element) -> list[str]:
    texts = []
    for element in body:
        if not _heading(element):
            break
        texts.append("".join(element.itertext()))
    return texts


def _style(run: Run) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """The tags around a piece of text, outermost first."""
    if run.text == "\n":
        return ()
    tags = [("a", (("href", run.link),))] if run.link else []
    for tag, wanted in (
        ("strong", run.bold),
        ("em", run.italic),
        ("code", run.mono),
        ("sup", run.raised),
    ):
        if wanted:
            tags.append((tag, ()))
    return tuple(tags)
