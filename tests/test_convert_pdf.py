import shutil
import subprocess
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from lxml import etree
from test_convert import chapters, check, contents, make_book

from glafka.core.convert import convert_to_epub, convertible_file
from glafka.core.convert.document import Document
from glafka.core.errors import GlafkaError
from glafka.core.library import LibraryManager
from glafka.core.models import BookFile

pytestmark = pytest.mark.skipif(
    shutil.which("pdftohtml") is None or shutil.which("pdftoppm") is None,
    reason="poppler-utils not installed",
)

WIDTH, HEIGHT, LEFT, RIGHT = 400, 600, 50, 350
FONTS = {"F": "Helvetica", "B": "Helvetica-Bold", "I": "Helvetica-Oblique", "C": "Courier"}
WORDS = "some words that fill the line of this page until it is really quite full".split()


@dataclass
class Pdf:
    """A small PDF: text by position, boxes, bookmarks."""

    pages: list[list[str]] = field(default_factory=list)
    bookmarks: list[tuple[str, int]] = field(default_factory=list)
    y: float = 0

    def page(self, y: float = 540) -> "Pdf":
        self.pages.append([])
        self.y = y
        return self

    def at(self, x: float, y: float, text: str, font: str = "F", size: float = 10) -> "Pdf":
        text = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        self.pages[-1].append(f"BT /{font} {size} Tf {x} {y} Td ({text}) Tj ET")
        return self

    def line(self, text: str, x: float = LEFT, full: bool = True, **style) -> "Pdf":
        """The next line; `full` spreads it to the right margin, as justified text is."""
        if full:
            size = style.get("size", 10)
            stretch = (RIGHT - x) / _width(text, size) * 100
            self.pages[-1].append(f"{stretch:.3f} Tz")
        self.at(x, self.y, text, **style)
        if full:
            self.pages[-1].append("100 Tz")
        self.y -= 14
        return self

    def gap(self, points: float = 14) -> "Pdf":
        self.y -= points
        return self

    def draw(self, operators: str) -> "Pdf":
        self.pages[-1].append(operators)
        return self

    def save(self, path: Path) -> Path:
        count = len(self.pages)
        first = 3 + len(FONTS)
        fonts = " ".join(f"/{k} {3 + n} 0 R" for n, k in enumerate(FONTS))
        kids = " ".join(f"{first + 2 * n} 0 R" for n in range(count))
        outline = first + 2 * count
        marks = len(self.bookmarks)
        catalog = "<< /Type /Catalog /Pages 2 0 R"
        catalog += f" /Outlines {outline} 0 R >>" if marks else " >>"
        objects = [catalog.encode(), f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode()]
        for name in FONTS.values():
            font = f"<< /Type /Font /Subtype /Type1 /BaseFont /{name} /Encoding /WinAnsiEncoding >>"
            objects.append(font.encode())
        for n, operators in enumerate(self.pages):
            data = zlib.compress("\n".join(operators).encode("cp1252"))
            objects.append(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {WIDTH} {HEIGHT}] "
                f"/Resources << /Font << {fonts} >> >> "
                f"/Contents {first + 2 * n + 1} 0 R >>".encode()
            )
            head = f"<< /Length {len(data)} /Filter /FlateDecode >>\nstream\n".encode()
            objects.append(head + data + b"\nendstream")
        if marks:
            ends = f"/First {outline + 1} 0 R /Last {outline + marks} 0 R"
            objects.append(f"<< {ends} /Count {marks} >>".encode())
        for n, (title, page) in enumerate(self.bookmarks, 1):
            links = f" /Prev {outline + n - 1} 0 R" if n > 1 else ""
            links += f" /Next {outline + n + 1} 0 R" if n < marks else ""
            target = f"[{first + 2 * (page - 1)} 0 R /Fit]"
            objects.append(
                f"<< /Title ({title}) /Parent {outline} 0 R /Dest {target}{links} >>".encode()
            )
        out, offsets = b"%PDF-1.4\n", []
        for number, body in enumerate(objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
        out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        out += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
        path.write_bytes(out + b"startxref\n%d\n%%%%EOF\n" % xref)
        return path


def _width(text: str, size: float) -> float:
    narrow, wide = "iljtfrI.,;:'|!()[] -", "mwMW"
    units = sum(0.28 if c in narrow else 0.85 if c in wide else 0.55 for c in text)
    return units * size


def prose(pdf: Pdf, lines: int, start: str = "Running") -> Pdf:
    """Full lines, no two alike."""
    for n in range(lines):
        words = WORDS[n % 5 :] + WORDS[: n % 5]
        pdf.line(f"{start} {'abcdefghijklmnopqrstuvwxyz'[n % 26]} {' '.join(words[:9])}")
    return pdf


def convert(tmp_path: Path, pdf: Pdf) -> tuple[list[str], Document, Path]:
    source, out = pdf.save(tmp_path / "book.pdf"), tmp_path / "out.epub"
    document = convert_to_epub(source, "pdf", make_book(), out)
    check(out)
    return chapters(out), document, out


def paragraphs(document: Document, tag: str = "p") -> list[str]:
    found = [e for c in document.chapters for e in c.body if etree.QName(e).localname == tag]
    return ["".join(e.itertext()) for e in found]


# Paragraphs


def test_lines_become_paragraphs_by_their_indent(tmp_path):
    pdf = Pdf().page()
    for n in range(4):
        pdf.line(f"First line of paragraph {n} which goes on to the very end", x=65)
        pdf.line("and a second line that also fills the whole width of it")
        pdf.line("and stops here.", full=False)

    _, document, _ = convert(tmp_path, pdf)

    assert len(paragraphs(document)) == 4
    assert paragraphs(document)[0] == (
        "First line of paragraph 0 which goes on to the very end "
        "and a second line that also fills the whole width of it and stops here."
    )


def test_dialogue_of_lines_that_just_fit(tmp_path):
    """One-line paragraphs, all indented: a full line hid that the next one is new."""
    pdf = Pdf().page()
    for n in range(4):
        pdf.line(f"Some prose in paragraph {n} which goes on to the very end", x=65)
        pdf.line("and a second line that also fills the whole width of it.")
        pdf.line(f"“Is it number {n} that you have been waiting for so long?”", x=65)
        pdf.line("“It is indeed the one that I have been waiting for now!”", x=65)

    _, document, _ = convert(tmp_path, pdf)

    assert len(paragraphs(document)) == 12


def test_lines_become_paragraphs_by_the_gap_between_them(tmp_path):
    pdf = Pdf().page()
    for _ in range(4):
        prose(pdf, 3).gap()

    _, document, _ = convert(tmp_path, pdf)

    assert len(paragraphs(document)) == 4


def test_words_split_over_two_lines_are_joined(tmp_path):
    pdf = Pdf().page()
    prose(pdf, 6)
    pdf.line("The well-known author wrote about conver-")
    pdf.line("sion of books, being a rather well-")
    pdf.line("known expert in this field of study.")

    _, document, _ = convert(tmp_path, pdf)

    text = " ".join(paragraphs(document))
    assert "about conversion of books" in text
    assert "rather well-known expert" in text  # the book spells it with a hyphen


def test_a_paragraph_goes_on_across_pages_without_headers_and_page_numbers(tmp_path):
    pdf = Pdf()
    for n in range(1, 7):
        pdf.page().at(150, 575, "The Title of the Book", size=8).at(198, 25, str(n), size=8)
        prose(pdf, 30, f"Page{n}")

    _, document, _ = convert(tmp_path, pdf)

    text = " ".join(paragraphs(document))
    assert len(paragraphs(document)) == 1
    assert "The Title of the Book" not in text
    assert all(f"Page{n} a" in text for n in range(1, 7))


def test_the_last_line_of_a_page_is_not_a_footer(tmp_path):
    """Three alike were enough to drop whatever stood there on every page."""
    pdf = Pdf()
    for n in range(1, 11):
        prose(pdf.page(), 32, f"Page{n}")
        pdf.line("The same words again and again" if n < 4 else f"The real end of page {n} here")

    _, document, _ = convert(tmp_path, pdf)

    text = " ".join(paragraphs(document))
    assert all(f"The real end of page {n} here" in text for n in range(4, 11))


def test_a_footnote_does_not_split_the_paragraph_above_it(tmp_path):
    pdf = Pdf().page()
    prose(pdf, 30, "One").at(LEFT, 60, "1 A note in small print.", size=7)
    prose(pdf.page(), 20, "Two")

    bodies, document, _ = convert(tmp_path, pdf)

    assert len(paragraphs(document)) == 2
    assert '<p class="note">1 A note in small print.</p>' in bodies[0]


def test_lists_verse_and_styles(tmp_path):
    pdf = Pdf().page()
    prose(pdf, 8).gap()
    pdf.line("• The first item of the list, which is long enough for", x=60)
    pdf.line("a second line under it.", x=68, full=False)
    pdf.line("• The second item.", x=60, full=False).gap()
    pdf.line("How doth the little crocodile", full=False)
    pdf.line("Improve his shining tail", full=False)
    pdf.gap().line("All in italics here.", full=False, font="I")

    bodies, document, _ = convert(tmp_path, pdf)

    assert "• The second item." in paragraphs(document)
    assert "<p>How doth the little crocodile<br/>Improve his shining tail</p>" in bodies[0]
    assert "<p><em>All in italics here.</em></p>" in bodies[0]


# Chapters


def test_chapters_from_the_bookmarks(tmp_path):
    pdf = Pdf(bookmarks=[("The Beginning", 1), ("The Middle", 2), ("The End", 2)])
    pdf.page().line("The Beginning", full=False, size=20).gap()
    prose(pdf, 5, "One")
    pdf.page().line("CHAPTER 2", full=False, size=12).line("The Middle", full=False, size=20).gap()
    prose(pdf, 5, "Two").gap().line("The End", full=False, size=20).gap()
    prose(pdf, 5, "Three")

    bodies, _, epub = convert(tmp_path, pdf)

    assert contents(epub) == ["The Beginning", "The Middle", "The End"]
    assert "CHAPTER 2" in bodies[1]  # not left at the end of the one before
    assert "Two a" in bodies[1] and "Three a" not in bodies[1]  # the next starts mid-page


@pytest.mark.parametrize("titles", [["Chapter 1", "Chapter 2", "Chapter 3"], ["Up", "Down", "Out"]])
def test_chapters_without_bookmarks(tmp_path, titles):
    pdf = Pdf()
    for title in titles:
        pdf.page().line(title, full=False, size=18).gap()
        prose(pdf, 10)

    _, _, epub = convert(tmp_path, pdf)

    assert contents(epub) == titles


def test_the_printed_contents_go_but_the_preface_stays(tmp_path):
    """The preface was in the same bookmark, and was dropped with them."""
    pdf = Pdf(bookmarks=[("Preface", 1), ("One", 2), ("Two", 3)])
    pdf.page().line("Preface", full=False, size=18).gap()
    prose(pdf, 6, "Preface").gap().line("Contents", full=False, size=18)
    for n in range(8):
        pdf.line(f"Section {n} . . . . . . . . . . . . . . . . . . . {n + 3}", full=False)
    for title in ("One", "Two"):
        pdf.page().line(title, full=False, size=18).gap()
        prose(pdf, 10)

    bodies, _, epub = convert(tmp_path, pdf)

    assert contents(epub) == ["Preface", "One", "Two"]
    assert "Preface a" in bodies[0]
    assert "Section" not in bodies[0]


def test_a_title_page_becomes_the_cover(tmp_path):
    pdf = Pdf().page(400).line("My Book", full=False, size=30)
    for n in range(4):
        prose(pdf.page(), 20, f"Page{n}")

    bodies, document, _ = convert(tmp_path, pdf)

    assert document.cover is not None
    assert "My Book" not in bodies[0]


# Code, tables, drawings


def test_code_keeps_its_lines_and_indentation(tmp_path):
    pdf = Pdf().page()
    prose(pdf, 8).gap()
    pdf.line("def f(x):", full=False, font="C").line("return x", x=74, full=False, font="C")
    pdf.gap().line("f(1)", full=False, font="C").gap()
    prose(pdf, 8)

    _, document, _ = convert(tmp_path, pdf)

    assert paragraphs(document, "pre") == ["def f(x):\n    return x\n\nf(1)"]


def test_a_table_is_kept_as_a_picture_and_the_text_around_it_as_text(tmp_path):
    """Rising numbers looked like the printed contents, which took the prose along."""
    pdf = Pdf(bookmarks=[("One", 1), ("Two", 2), ("Three", 3)])
    for n in range(3):
        prose(pdf.page(), 6, f"Before{n}").gap()
        for name, value in (("Jack", 11), ("Queen", 12), ("King", 13)):
            pdf.at(60, pdf.y, name).at(180, pdf.y, str(value)).gap()
        prose(pdf.gap(), 6, f"After{n}")

    bodies, document, _ = convert(tmp_path, pdf)

    assert len(document.images) == 3
    assert all(kind == "image/png" for kind, _data in document.images.values())
    assert 'alt="Jack 11 Queen 12 King 13"' in bodies[1]
    assert "Before1 a" in bodies[1] and "After1 a" in bodies[1]


def test_a_drawing_is_kept_with_its_labels_and_caption(tmp_path):
    pdf = Pdf().page()
    prose(pdf, 6)
    pdf.draw("0.5 g 80 300 200 100 re f 0 g").at(150, 345, "Label")
    pdf.y = 285
    pdf.line("Figure 1. A grey box", x=120, full=False).gap()
    prose(pdf, 6, "After")

    bodies, document, _ = convert(tmp_path, pdf)

    assert len(document.images) == 1
    assert 'alt="Label"' in bodies[0]
    assert '<p class="caption">Figure 1. A grey box</p>' in bodies[0]
    assert bodies[0].index("<img") < bodies[0].index("Figure 1") < bodies[0].index("After a")


def test_text_in_a_frame_stays_text(tmp_path):
    pdf = Pdf().page()
    prose(pdf, 6).gap(20)
    pdf.draw(f"0.5 w 45 {pdf.y - 80} 310 100 re S")
    prose(pdf, 6, "Framed")

    _, document, _ = convert(tmp_path, pdf)

    assert not document.images
    assert "Framed a" in " ".join(paragraphs(document))


def test_a_picture_that_cannot_be_drawn_is_counted(tmp_path, monkeypatch):
    monkeypatch.setattr("glafka.core.convert.pdf_pages._render", lambda *_args: None)
    pdf = prose(Pdf().page(), 6).draw("0.5 g 80 200 200 100 re f 0 g")

    _, document, _ = convert(tmp_path, pdf)

    assert (document.missing_images, document.images) == (1, {})


# What can't be converted


def test_scans_are_refused(tmp_path):
    pdf = Pdf()
    for _ in range(3):
        pdf.page().draw("0.5 g 20 20 360 560 re f")
    with pytest.raises(GlafkaError, match="a scan"):
        convert(tmp_path, pdf)


def test_text_in_columns_is_refused(tmp_path):
    pdf = Pdf()
    for _ in range(3):
        pdf.page()
        for x in (40, 215):
            for n in range(30):
                pdf.at(x, 540 - 14 * n, f"Column text line {n} goes on here")
    with pytest.raises(GlafkaError, match="in columns"):
        convert(tmp_path, pdf)


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Command Line Error: Incorrect password", "protected with a password"),
        ("Copying of text from this document is not allowed.", "does not allow its text"),
        ("Syntax Error: Couldn't read xref table", "could not be read: Syntax Error"),
    ],
)
def test_poppler_errors_say_why(tmp_path, monkeypatch, message, reason):
    failed = subprocess.CompletedProcess([], 1, b"", message.encode())
    monkeypatch.setattr("glafka.core.convert.pdf_pages.subprocess.run", lambda *_a, **_k: failed)
    with pytest.raises(GlafkaError, match=reason):
        convert(tmp_path, prose(Pdf().page(), 5))


def test_nonsense_numbers_from_a_damaged_file(tmp_path, monkeypatch):
    real = subprocess.run

    def damaged(args, **options):
        result = real(args, **options)
        if args[0] == "pdftohtml":
            result.stdout = result.stdout.replace(b'width="', b'width="x', 3)
            result.stdout = result.stdout.replace(b'top="', b'top="nan" was="', 2)
        return result

    monkeypatch.setattr("glafka.core.convert.pdf_pages.subprocess.run", damaged)
    _, document, _ = convert(tmp_path, prose(Pdf().page(), 10))
    assert "Running j" in " ".join(paragraphs(document))


def test_missing_poppler_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr("glafka.core.convert.pdf_pages.shutil.which", lambda _name: None)
    with pytest.raises(GlafkaError, match="needs poppler-utils"):
        convert(tmp_path, prose(Pdf().page(), 5))


# In the library


def test_a_text_file_is_preferred_to_a_pdf():
    files = [
        BookFile(id=f, book_id="b", format=f, file_path=f"/b.{f}", file_size=1, sha256=f)
        for f in ("pdf", "txt")
    ]
    assert convertible_file(make_book(files=files)).format == "txt"
    assert convertible_file(make_book(files=files[:1])).format == "pdf"


def test_convert_a_pdf_in_the_library(tmp_path):
    library = LibraryManager.open(tmp_path / "library")
    pdf = Pdf()
    for n in range(4):
        prose(pdf.page(), 20, f"Page{n}")
    book = library.import_file(pdf.save(tmp_path / "Ann Author - A Book.pdf")).book
    before = Path(book.files[0].file_path).read_bytes()

    converted = library.convert_book(book.id)

    assert sorted(f.format for f in converted.book.files) == ["epub", "pdf"]
    assert converted.guessed
    pdf_file = next(f for f in converted.book.files if f.format == "pdf")
    assert Path(pdf_file.file_path).read_bytes() == before


@pytest.mark.parametrize(
    "numbers", [(1827, 1830, 1832, 1878, 1897, 1913), (10, 20, 30, 40, 50, 60)]
)
def test_a_table_of_rising_numbers_is_not_the_printed_contents(tmp_path, numbers):
    """It was deleted, without a picture or a message."""
    pdf = Pdf(bookmarks=[("One", 1), ("Two", 2), ("Three", 3), ("Four", 4)])
    for n in range(4):
        prose(pdf.page(), 6, f"Before{n}").gap()
        for number in numbers if n == 1 else ():
            pdf.at(60, pdf.y, "Some treaty").at(260, pdf.y, str(number)).gap()
        prose(pdf.gap(), 6, f"After{n}")

    bodies, document, _ = convert(tmp_path, pdf)

    assert len(document.images) == 1
    assert f"Some treaty {numbers[-1]}" in bodies[1]  # its alt text


def test_a_list_with_dots_inside_a_chapter_stays(tmp_path):
    pdf = Pdf(bookmarks=[("One", 1), ("Two", 2), ("Three", 3), ("Four", 4)])
    for n in range(4):
        prose(pdf.page(), 6, f"Before{n}").gap()
        for price in range(6) if n == 3 else ():
            pdf.line(f"Dish {price} . . . . . . . . . . . . . {price + 5}", full=False)
        prose(pdf.gap(), 6, f"After{n}")

    bodies, _, _ = convert(tmp_path, pdf)

    assert all(f"Dish {price}" in bodies[3] for price in range(6))


def test_printed_contents_without_dots_under_their_heading_go(tmp_path):
    pdf = Pdf(bookmarks=[("Contents", 1), ("One", 2), ("Two", 3), ("Three", 4)])
    pdf.page().line("Contents", full=False, size=18).gap()
    for n in range(8):
        pdf.at(60, pdf.y, f"Section {n}").at(260, pdf.y, str(3 + 4 * n)).gap()
    for title in ("One", "Two", "Three"):
        pdf.page().line(title, full=False, size=18).gap()
        prose(pdf, 20)

    bodies, document, _ = convert(tmp_path, pdf)

    assert not document.images
    assert "Section" not in " ".join(bodies)


@pytest.mark.parametrize("title", ["Chapter 1", None])
def test_a_first_page_with_the_start_of_the_story_is_not_a_cover(tmp_path, title):
    pdf = Pdf().page(300)
    if title:
        pdf.line(title, full=False, size=18).gap()
    pdf.line("It was the opening sentence of the whole story and")
    pdf.line("nobody should ever lose it.", full=False)
    for n in range(5):
        prose(pdf.page(), 20, f"Page{n}")

    bodies, document, _ = convert(tmp_path, pdf)

    assert "It was the opening sentence" in bodies[0]
    assert document.cover is None
