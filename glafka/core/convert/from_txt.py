"""Plain text: paragraphs, chapter headings and verse, guessed from the layout."""

import re
from pathlib import Path

from glafka.core.convert.document import Document, add, clean
from glafka.core.text import decode_text, fold

# Matched on folded text: no case, no accents, σ for ς
_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    "first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
    "πρωτο|δευτερο|τριτο|τεταρτο|πεμπτο|εκτο|εβδομο|ογδοο|ενατο|δεκατο"
)
_ROMAN = r"(?=[ivxlc])(?:c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_NUMBER = rf"(?:\d{{1,3}}|{_ROMAN})"
_WHICH = rf"(?:{_NUMBER}|{_WORDS}|the\s+(?:{_WORDS})|[α-ω]{{1,2}}['΄ʹ’]?)"
_ALONE = (
    "prologue|epilogue|introduction|preface|foreword|afterword|contents|appendix|"
    "προλογοσ|επιλογοσ|εισαγωγη|περιεχομενα|παραρτημα"
)
_HEADING = re.compile(
    rf"(?:chapter|κεφαλαιο)\s+{_WHICH}(?:\W.*)?"
    # "Part one of the plan" is prose: only punctuation may follow
    rf"|(?:part|book|μεροσ|βιβλιο)\s+{_WHICH}(?:\s*[.:–-].*)?"
    rf"|(?:{_ALONE})\W*"
)
_NUMBER_ALONE = re.compile(rf"{_NUMBER}\.?")
_PAGE_NUMBER = re.compile(r"\W*(\d{1,4})\W*")
_SENTENCE_END = re.compile(r"[.!?…:;»”\"'’)\]]\s*$")
_MAX_HEADING = 80
_WRAPPED = 100  # lines this short were wrapped by hand: a paragraph spans several


def read_txt(path: Path) -> Document:
    text = decode_text(path.read_bytes()).replace("\r\n", "\n").replace("\r", "\n")
    text = clean(text.replace("\f", "\n"))  # a form feed is a page break
    document = Document()
    body = None
    for block in _blocks(_without_page_numbers(text.expandtabs(4).split("\n"))):
        if is_heading(block):
            title = " ".join(line.strip() for line in block)
            body = document.add_chapter(title)
            add(body, "h2", title)
            continue
        if body is None:
            body = document.add_chapter("")
        paragraph = add(body, "p", block[0].strip())
        for line in block[1:]:  # verse, addresses: their line breaks matter
            add(paragraph, "br").tail = line.strip()
    return document


def _without_page_numbers(lines: list[str]) -> list[str]:
    """Text taken from a PDF or a scan has them on a line of their own; "1", "2" may also be
    chapters, but those don't come in the middle of a sentence."""
    text = [n for n, line in enumerate(lines) if line.strip()]
    found = []  # (line, number, line before, line after)
    for before, n, after in zip([None, *text], text, [*text[1:], None], strict=False):
        if number := _PAGE_NUMBER.fullmatch(lines[n].strip()):
            found.append((n, int(number[1]), before, after))
    pages = [
        (n, before, after)
        for i, (n, number, before, after) in enumerate(found)
        if any(
            0 < (other[1] - number) / (j - i) <= 2
            for j, other in enumerate(found[max(0, i - 2) : i + 3], max(0, i - 2))
            if j != i
        )
    ]

    def cut(before: int | None, after: int | None) -> bool:
        ends = before is None or after is None or _SENTENCE_END.search(lines[before])
        return not ends

    cuts = sum(cut(before, after) for _n, before, after in pages)
    if len(pages) < 4 or cuts < 0.3 * len(pages):
        return lines
    dropped: set[int] = set()
    for n, before, after in pages:
        # The sentence goes on; else the blank lines around the number still part paragraphs
        dropped |= set(range(before + 1, after)) if cut(before, after) else {n}
    return [line for n, line in enumerate(lines) if n not in dropped]


def is_heading(block: list[str]) -> bool:
    """A short block of its own: "CHAPTER I", maybe with the chapter's name under it."""
    if len(block) > 2 or sum(map(len, block)) > _MAX_HEADING:
        return False
    first = fold(block[0].strip())
    return bool(_HEADING.fullmatch(first) or (len(block) == 1 and _NUMBER_ALONE.fullmatch(first)))


def _blocks(lines: list[str]) -> list[list[str]]:
    """Paragraphs as lists of lines; lines wrapped only to fit a width are joined."""
    lengths = sorted(len(line.strip()) for line in lines if line.strip())
    if not lengths:
        return []
    width = lengths[int(len(lengths) * 0.9)]  # what most full lines reach
    groups: list[list[str]] = [[]]
    for line in lines:
        if line.strip():
            groups[-1].append(line)
        elif groups[-1]:
            groups.append([])
    groups = [g for g in groups if g]
    if width > _WRAPPED:  # not wrapped: every line is a paragraph
        return [[line] for group in groups for line in group]
    return [block for group in groups for block in _unwrap(group, width)]


def _unwrap(group: list[str], width: int) -> list[list[str]]:
    """One group between blank lines: indented first lines start paragraphs, short lines break."""
    indents = [len(line) - len(line.lstrip()) for line in group]
    # some lines indented, some not: the indented ones start a paragraph
    starts = {i for i, n in enumerate(indents) if n > min(indents)} if len(group) > 2 else set()
    if len(starts) > len(group) / 2:
        starts = set()  # mostly indented: a quotation or verse, not paragraph starts
    blocks: list[list[str]] = []
    joins = False
    for i, line in enumerate(group):
        line = line.strip()
        if i == 0 or i in starts:
            blocks.append([line])
        elif joins:
            blocks[-1][-1] += f" {line}"
        else:
            blocks[-1].append(line)
        joins = len(line) > width * 0.6
    return blocks
