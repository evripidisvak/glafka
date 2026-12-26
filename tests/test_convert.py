import base64
import posixpath
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from glafka.core.convert import convert_to_epub, convertible_file
from glafka.core.convert.from_txt import read_txt
from glafka.core.errors import GlafkaError
from glafka.core.importer import ImportStatus
from glafka.core.library import LibraryManager
from glafka.core.metadata.epub import parse_epub
from glafka.core.models import Book, BookFile
from glafka.core.optimize import LIMIT

PNG = base64.b64encode(b"\x89PNG not really").decode()
JPEG = base64.b64encode(b"\xff\xd8\xff not really").decode()


def make_book(**changes) -> Book:
    fields = dict(id="b", title="Dune", author="Frank Herbert", series="Dune", series_index=1)
    return Book(**{**fields, "tags": ["Classic"], **changes})


def convert(tmp_path: Path, name: str, content: str | bytes, book: Book | None = None):
    """(the EPUB, the Document), checked: every file well-formed, listed, and links resolved."""
    source = tmp_path / name
    source.write_bytes(content if isinstance(content, bytes) else content.encode())
    out = tmp_path / "out.epub"
    document = convert_to_epub(source, source.suffix[1:], book or make_book(), out)
    check(out)
    return out, document


def check(epub: Path) -> None:
    with zipfile.ZipFile(epub) as zf:
        assert zf.testzip() is None
        first = zf.infolist()[0]
        assert (first.filename, first.compress_type) == ("mimetype", zipfile.ZIP_STORED)
        trees = {
            n: etree.fromstring(zf.read(n))
            for n in zf.namelist()
            if n.endswith((".xhtml", ".opf", ".ncx", ".xml"))
        }
        package = trees["OEBPS/content.opf"]
        listed = {f"OEBPS/{i.get('href')}" for i in package.iterfind(".//{*}item")}
        assert listed == {n for n in zf.namelist() if n.startswith("OEBPS/")} - {
            "OEBPS/content.opf"
        }
        items = {i.get("id") for i in package.iterfind(".//{*}item")}
        assert {r.get("idref") for r in package.iterfind(".//{*}itemref")} <= items
        assert package.findtext(".//{*}language")
        ids = {
            n: [e.get("id") for e in t.iter() if e.get("id") is not None] for n, t in trees.items()
        }
        for name, tree in trees.items():
            assert len(ids[name]) == len(set(ids[name]))
            if not name.startswith("OEBPS/") or name.endswith(".opf"):
                continue
            for element in tree.iter():
                link = element.get("href") or element.get("src")
                if not link or link.startswith(("http", "mailto")):
                    continue
                path, _, fragment = link.partition("#")
                target = posixpath.normpath(posixpath.join(posixpath.dirname(name), path))
                target = target if path else name
                assert target in zf.namelist(), link
                assert not fragment or fragment in ids[target], link


def contents(epub: Path) -> list[str]:
    with zipfile.ZipFile(epub) as zf:
        return [a.text for a in etree.fromstring(zf.read("OEBPS/nav.xhtml")).iterfind(".//{*}a")]


def chapters(epub: Path) -> list[str]:
    """Each chapter's <body>, as markup without the namespace."""
    with zipfile.ZipFile(epub) as zf:
        names = sorted(n for n in zf.namelist() if "/text/" in n)
        bodies = [etree.fromstring(zf.read(n)).find("{*}body") for n in names]
    return [
        etree.tostring(b, encoding="unicode", with_tail=False)
        .replace(' xmlns="http://www.w3.org/1999/xhtml"', "")
        .replace(' xmlns:epub="http://www.idpf.org/2007/ops"', "")
        for b in bodies
    ]


FB2_START = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"><body><section>'
)

# Plain text

WRAPPED = """CHAPTER I.
Down the Rabbit-Hole

Alice was beginning to get very tired of sitting by her sister on the
bank, and of having nothing to do: once or twice she had peeped into
the book her sister was reading.

So she was considering in her own mind, as well as she could, for the
hot day made her feel very sleepy and stupid.

    How doth the little crocodile
    Improve his shining tail,

CHAPTER II.
The Pool of Tears

"Curiouser and curiouser!" cried Alice; she was so much surprised that
for the moment she quite forgot how to speak good English.
"""


def test_wrapped_text_becomes_paragraphs_and_chapters(tmp_path):
    epub, _ = convert(tmp_path, "a.txt", WRAPPED)

    assert contents(epub) == ["CHAPTER I. Down the Rabbit-Hole", "CHAPTER II. The Pool of Tears"]
    first = chapters(epub)[0]
    assert first.count("<p>") == 3
    assert "sister on the bank, and of having" in first  # lines joined
    assert "little crocodile<br/>Improve his" in first  # verse keeps its lines


def test_book_details_and_cover_go_into_the_epub(tmp_path):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff cover")
    book = make_book(cover_path=str(cover), description="Sand.")

    epub, _ = convert(tmp_path, "a.txt", "Text.", book)

    meta = parse_epub(epub)
    assert (meta.title, meta.authors, meta.series) == ("Dune", ["Frank Herbert"], "Dune")
    assert (meta.series_index, meta.tags, meta.description) == (1, ["Classic"], "Sand.")
    assert meta.cover_image.data == b"\xff\xd8\xff cover"


def test_one_paragraph_per_line(tmp_path):
    line = "A long line that was never wrapped, as word processors save them. " * 3
    epub, _ = convert(tmp_path, "a.txt", f"{line}\n{line}\n{line}\n")

    assert chapters(epub)[0].count("<p>") == 3


def test_indented_first_lines_start_paragraphs(tmp_path):
    width = "word " * 13
    text = f"  First {width}\n{width}\n{width}\n  Second {width}\n{width}\n{width}\n"

    assert chapters(convert(tmp_path, "a.txt", text)[0])[0].count("<p>") == 2


@pytest.mark.parametrize(
    "heading",
    ["CHAPTER I", "Chapter 12: The Storm", "Chapter One", "ΚΕΦΑΛΑΙΟ Α΄", "Κεφάλαιο Πρώτο",
     "ΜΕΡΟΣ ΔΕΥΤΕΡΟ", "Part Two", "Prologue", "Πρόλογος", "XIV", "7."],
)  # fmt: skip
def test_chapter_headings(tmp_path, heading):
    path = tmp_path / "a.txt"
    path.write_text(f"Before.\n\n{heading}\n\nAfter it comes some text.\n")

    assert [c.title for c in read_txt(path).chapters] == ["", heading]


@pytest.mark.parametrize(
    "prose",
    ["Part of the problem was that he knew.", "Part one of the plan had failed.", "Civil.",
     "Book lovers rejoiced.", "I went home.", "Contents of the box were unknown."],
)  # fmt: skip
def test_prose_is_not_a_heading(tmp_path, prose):
    path = tmp_path / "a.txt"
    path.write_text(f"Before.\n\n{prose}\n\nAfter.\n")

    assert len(read_txt(path).chapters) == 1


def test_greek_code_page_and_language(tmp_path):
    text = "Καλημέρα σας, αυτή είναι μια μικρή ιστορία για έναν άνθρωπο."
    epub, _ = convert(tmp_path, "a.txt", text.encode("cp1253"))

    assert text in chapters(epub)[0]
    assert parse_epub(epub).language == "el"


def test_huge_text_without_chapters_is_split_for_readers(tmp_path):
    paragraph = "Some words that fill a paragraph of this very long book. " * 8
    epub, _ = convert(tmp_path, "a.txt", f"{paragraph}\n\n" * 1500)

    with zipfile.ZipFile(epub) as zf:
        sizes = [i.file_size for i in zf.infolist() if i.filename.endswith(".xhtml")]
    assert len(sizes) > 3 and max(sizes) <= LIMIT


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("a.txt", "one\ntwo\x00\x01 three"),
        ("a.html", "<p>one two\x00\x01 three</p>"),
        ("a.fb2", FB2_START + "<p>one two\x00\x01 three</p></section></body></FictionBook>"),
    ],
)
def test_control_characters_do_not_break_the_epub(tmp_path, name, content):
    assert "two three" in chapters(convert(tmp_path, name, content)[0])[0]


def test_form_feeds_are_page_breaks(tmp_path):
    epub, _ = convert(tmp_path, "a.txt", "Before.\n\x0cCHAPTER II\n\nAfter.")

    assert contents(epub) == ["Dune", "CHAPTER II"]


@pytest.mark.parametrize(("name", "content"), [("a.txt", " \n\n"), ("a.html", ""), ("a.md", "\n")])
def test_empty_files_are_refused(tmp_path, name, content):
    with pytest.raises(GlafkaError, match="no text"):
        convert(tmp_path, name, content)


# HTML and Markdown

PAGE = f"""<!DOCTYPE html><html lang="el"><head><title>T</title><style>p {{}}</style></head>
<body onload="x()"><div id="page"><h1>Book</h1><p>Intro <a href="#two">to two</a>.
<h2 id="one">One</h2><p class="x">Text<br>break <font color=red>red</font> <script>bad()</script>
<img src="data:image/png;base64,{PNG}" alt="A"><img src="map.png" alt="A map"></p>
<h2 id="two">Two</h2><p><a href="other.html">elsewhere</a> <a href="https://x.org/">web</a>
<a href="javascript:x()">js</a> <a name="old">old</a><a href="#old">to old</a></p></div>"""


def test_html_is_cleaned_split_and_relinked(tmp_path):
    epub, document = convert(tmp_path, "a.html", PAGE)

    assert contents(epub) == ["Book", "One", "Two"]
    text = "".join(chapters(epub))
    assert "script" not in text and "bad()" not in text and "onload" not in text
    assert '<a href="chapter-003.xhtml#two">to two</a>' in text
    assert "<a>elsewhere</a>" in text and "<a>js</a>" in text
    assert '<a href="https://x.org/">web</a>' in text
    assert "red" in text and "A map" in text
    assert document.missing_images == 1
    assert list(document.images.values()) == [("image/png", b"\x89PNG not really")]
    assert parse_epub(epub).language == "el"


def test_html_encodings(tmp_path):
    greek = "<meta charset=windows-1253><p>Καλημέρα".encode("cp1253")
    assert "Καλημέρα" in chapters(convert(tmp_path, "a.html", greek)[0])[0]
    declared = '<?xml version="1.0" encoding="utf-8"?><html><body><p>Καλημέρα</p></body></html>'
    assert "Καλημέρα" in chapters(convert(tmp_path, "b.html", declared)[0])[0]


def test_sections_with_headings_are_chapters(tmp_path):
    page = "<main><section><h2>A</h2><p>a</p></section><section><h2>B</h2><p>b</p></section></main>"

    assert contents(convert(tmp_path, "a.html", page)[0]) == ["A", "B"]


def test_markdown(tmp_path):
    pytest.importorskip("markdown")
    text = (
        "---\ntitle: X\n---\n# One\n\nSome *text*[^1].\n\n```\na < b\n```\n\n# Two\n\n[^1]: Note.\n"
    )
    epub, _ = convert(tmp_path, "a.md", text)

    assert contents(epub) == ["One", "Two"]
    first, second = chapters(epub)
    assert "title: X" not in first
    assert "<em>text</em>" in first and "a &lt; b" in first
    assert "Note." in second


# FB2

FB2 = f"""<?xml version="1.0" encoding="windows-1251"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
<description><title-info><lang>ru</lang><coverpage><image l:href="#c.jpg"/></coverpage></title-info></description>
<body><title><p>Книга</p></title><epigraph><p>E</p><text-author>Who</text-author></epigraph>
<section><title><p>Part One</p></title>
<section id="s1"><title><p>First</p><p>Line</p></title><p>Text<a l:href="#n1" type="note">[1]</a></p>
<image l:href="#p.png"/><image l:href="#gone.png"/><empty-line/>
<poem><stanza><v>verse a</v><v>verse b</v></stanza></poem></section>
<section><title><p>Second</p></title><p><strong>Bold</strong> <emphasis>it</emphasis></p></section>
</section>
<section><p>No title here</p></section></body>
<body name="notes"><title><p>Notes</p></title><section id="n1"><title><p>1</p></title><p>A note</p></section></body>
<binary id="c.jpg" content-type="image/jpeg">{JPEG}</binary>
<binary id="p.png" content-type="image/png">{PNG}</binary>
</FictionBook>"""  # noqa: E501


def test_fb2(tmp_path):
    epub, document = convert(tmp_path, "a.fb2", FB2.encode("cp1251"))

    assert contents(epub) == ["Книга", "Part One", "First Line", "Second", "Notes"]
    text = chapters(epub)
    assert '<a href="chapter-005.xhtml#n1">[1]</a>' in text[2]
    assert "First<br/>Line" in text[2]
    assert '<p class="verse">verse a</p>' in text[2]
    assert '<img src="../images/image-001.png" alt=""/>' in text[2]
    assert "<strong>Bold</strong> <em>it</em>" in text[3]
    assert "No title here" in text[3]  # goes on after a break, not as a nameless chapter
    assert document.missing_images == 1
    assert parse_epub(epub).cover_image.data == b"\xff\xd8\xff not really"
    assert parse_epub(epub).language == "ru"


def test_broken_fb2_is_reported(tmp_path):
    with pytest.raises(GlafkaError):
        convert(tmp_path, "a.fb2", b"\x00\x01 nothing like XML")


@pytest.mark.parametrize(
    "damage",
    [
        "A &nbsp;&mdash; B",
        "A & B",
        "<o:p>A</o:p> B",
        "<p>A <strong>B</p>",
        "A B\xff",
        "A&#xD800; B",
    ],
)
def test_slightly_broken_fb2_keeps_its_text(tmp_path, damage):
    raw = f"{FB2_START}<p>{damage}</p><p>The end.</p></section></body></FictionBook>"

    text = "".join(chapters(convert(tmp_path, "a.fb2", raw.encode("latin-1"))[0]))

    assert "A" in text and "B" in text and "The end." in text


# In the library


@pytest.fixture
def library(tmp_path):
    return LibraryManager.open(tmp_path / "Books")


def test_convert_book_adds_the_epub_next_to_the_original(tmp_path, library):
    source = tmp_path / "Lewis Carroll - Alice.txt"
    source.write_text(WRAPPED)
    imported = library.import_file(source).book

    book = library.convert_book(imported.id).book

    assert [f.format for f in book.files] == ["epub", "txt"]
    epub, txt = (Path(f.file_path) for f in book.files)
    assert (epub.parent, epub.name) == (txt.parent, "Alice.epub")
    assert txt.read_text() == WRAPPED
    assert parse_epub(epub).authors == ["Lewis Carroll"]
    check(epub)
    with pytest.raises(GlafkaError, match="already"):
        library.convert_book(book.id)
    # the text file is still recognised, and the EPUB can go again
    assert library.import_file(source).status is ImportStatus.ALREADY_IN_LIBRARY
    assert [f.format for f in library.remove_format(book.id, "epub", Path.unlink).files] == ["txt"]
    assert library.convert_book(book.id).book.files[0].format == "epub"


def test_convert_book_takes_the_fb2_cover_and_never_overwrites(tmp_path, library):
    source = tmp_path / "X - Y.fb2"
    source.write_bytes(FB2.encode("cp1251"))
    imported = library.import_file(source).book
    stray = Path(imported.files[0].file_path).with_suffix(".epub")
    stray.write_text("not in the index")

    with pytest.raises(FileExistsError):
        library.convert_book(imported.id)
    assert stray.read_text() == "not in the index"
    stray.unlink()

    converted = library.convert_book(imported.id)
    assert converted.missing_images == 1
    assert Path(converted.book.cover_path).read_bytes() == b"\xff\xd8\xff not really"


def test_what_can_be_converted():
    def with_files(*formats):
        return make_book(files=[BookFile(f, "b", f, f"/x.{f}", 1, f) for f in formats])

    assert convertible_file(with_files("pdf", "txt", "fb2")).format == "fb2"
    assert convertible_file(with_files("txt", "epub")) is None
    assert convertible_file(with_files("mobi", "pdf")).format == "pdf"
    assert convertible_file(with_files("mobi", "azw3")) is None


def test_html_that_never_closes_its_tags_is_kept_whole(tmp_path):
    """The parser stops at 256 levels without a word."""
    fonts = "\n".join(f"<font size=2>line {n} <br>" for n in range(3000))
    boxes = "\n".join(f"<div><i>box {n}" for n in range(400))
    page = f"<html><body>{fonts}{boxes}<p>The end.</p></body></html>"

    epub, _ = convert(tmp_path, "a.html", page.encode())

    text = " ".join(chapters(epub))
    assert "line 2999" in text and "box 399" in text and "The end." in text


def test_html_nested_beyond_the_parser_is_refused(tmp_path):
    page = "<html><body>" + "<div>text " * 5000 + "</body></html>"
    with pytest.raises(GlafkaError, match="nested too deep"):
        convert(tmp_path, "a.html", page.encode())


def test_html_inside_a_form_is_kept(tmp_path):
    page = b"<body><form><p>The book.</p><input value=x><button>Go</button></form></body>"
    epub, _ = convert(tmp_path, "a.html", page)
    assert "The book." in chapters(epub)[0]
    assert "Go" not in chapters(epub)[0]


def test_html_with_an_older_encoding_label(tmp_path):
    page = '<meta charset="iso-8859-1"><p>“It’s here” – he left…</p>'.encode("cp1252")
    epub, _ = convert(tmp_path, "a.html", page)
    assert "“It’s here” – he left…" in chapters(epub)[0]


def test_fb2_named_entities_become_their_characters(tmp_path):
    fb2 = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"><body><section>'
        "<p>word&nbsp;word &mdash; a &lt; b &amp; &nosuch; end</p>"
        "</section></body></FictionBook>"
    )
    epub, _ = convert(tmp_path, "a.fb2", fb2.encode())
    assert "word\xa0word — a &lt; b &amp; &amp;nosuch; end" in chapters(epub)[0]


def test_txt_page_numbers_are_not_chapters(tmp_path):
    """Text taken from a PDF: every page became a chapter, often within a sentence."""
    pages = [
        f"Page {n} starts here and has several lines of text\nthat all go on for quite a while and"
        f"\n\n{n}\n\n"
        for n in range(12, 30)
    ]
    epub, document = convert(tmp_path, "a.txt", "".join(pages).encode())

    assert len(document.chapters) == 1
    assert "quite a while and Page 13 starts here" in " ".join(chapters(epub)[0].split())


def test_txt_numbers_alone_are_still_chapters(tmp_path):
    text = "".join(f"{n}\n\nThis is what chapter {n} says, and it ends.\n\n" for n in range(1, 9))
    _, document = convert(tmp_path, "a.txt", text.encode())
    assert len(document.chapters) == 8
