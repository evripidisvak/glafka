"""Splitting oversized EPUB text files. Books are built here, in memory, to a known shape."""

import re
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from glafka.core.errors import GlafkaError, MetadataError
from glafka.core.optimize import LIMIT, needs_optimizing, optimize, oversized, split_verdict

XHTML = "http://www.w3.org/1999/xhtml"
OPF = "{http://www.idpf.org/2007/opf}"
PARA = "Λόγια " * 160  # about 1.8 KB of Greek per paragraph


def page(body: str, title: str = "Chapter") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="{XHTML}" xmlns:epub="http://www.idpf.org/2007/ops" lang="el">\n'
        f'<head><title>{title}</title><link href="style.css" rel="stylesheet"/></head>\n'
        f"<body>\n{body}\n</body>\n</html>\n"
    )


def paragraphs(count: int, start: int = 1) -> str:
    out = []
    for n in range(start, start + count):
        if n % 50 == 0:
            out.append(f'<h2 id="h{n}">Part {n}</h2>')
        if n % 20 == 0:
            out.append(f'<span epub:type="pagebreak" id="page{n}" role="doc-pagebreak"></span>')
        out.append(f'<p id="p{n}" class="text">{n}: {PARA}</p>')
    return "\n".join(out)


BIG = "Text/the book.xhtml"  # a space, so links and the manifest need encoding


def make_book(path, big_body=None, encryption=None, extra=None, svg_at=None, title=None):
    """cover, a big chapter, a small one that links into the big one, nav, NCX, CSS, a font."""
    big_body = big_body or f'<section id="main">\n{paragraphs(400)}\n</section>'
    if svg_at:
        big_body = big_body.replace(
            f'<p id="p{svg_at}"',
            f'<svg xmlns="http://www.w3.org/2000/svg" id="art"></svg><p id="p{svg_at}"',
        )
    big_body = big_body.replace(
        '<p id="p3" class="text">',
        '<p id="p3" class="text"><a href="#p380">ahead</a> <a href="the%20book.xhtml#p390">'
        'by name</a> <a href="https://example.org/#p1">out</a> <span class="x"></span>',
    )
    svg_prop = ' properties="svg"' if svg_at else ""
    files = {
        "mimetype": b"application/epub+zip",
        "META-INF/container.xml": (
            b'<?xml version="1.0"?><container version="1.0" '
            b'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            b'<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            b"</rootfiles></container>"
        ),
        "OEBPS/content.opf": f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:1234</dc:identifier>
    <dc:title>{title or path.stem}</dc:title>
    <dc:language>el</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="small" href="Text/small.xhtml" media-type="application/xhtml+xml"/>
    <item id="big" href="Text/the%20book.xhtml" media-type="application/xhtml+xml"{svg_prop}/>
    <item id="css" href="Text/style.css" media-type="text/css"/>
    <item id="font" href="font.otf" media-type="font/otf"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="small"/>
    <itemref idref="big"/>
  </spine>
  <guide><reference type="text" href="Text/the%20book.xhtml#p395" title="Late"/></guide>
</package>""".encode(),
        "OEBPS/nav.xhtml": page(
            '<nav epub:type="toc"><ol>'
            '<li><a href="Text/the%20book.xhtml">Start</a></li>'
            '<li><a href="Text/the%20book.xhtml#h350">Late heading</a></li>'
            '<li><a href="Text/small.xhtml#s1">Small</a></li></ol></nav>',
            "Contents",
        ).encode(),
        "OEBPS/toc.ncx": (
            b'<?xml version="1.0"?>'
            b'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            b'<navMap><navPoint id="n1" playOrder="1"><navLabel><text>Late</text></navLabel>'
            b'<content src="Text/the%20book.xhtml#h300"/></navPoint></navMap></ncx>'
        ),
        "OEBPS/Text/small.xhtml": page(
            '<p id="s1"><a href="the%20book.xhtml#p399">to the end</a></p>'
        ).encode(),
        f"OEBPS/{BIG}": page(big_body).encode(),
        "OEBPS/Text/style.css": b"p { margin: 0 }",
        "OEBPS/font.otf": bytes(range(256)) * 40,
    }
    if encryption:
        files["META-INF/encryption.xml"] = (
            '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
            f'<enc:EncryptionMethod Algorithm="{encryption}"/>'
            '<enc:CipherData><enc:CipherReference URI="OEBPS/font.otf"/></enc:CipherData>'
            "</enc:EncryptedData></encryption>"
        ).encode()
    files.update(extra or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), files.pop("mimetype"))
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def spine(zf):
    package = etree.fromstring(zf.read("OEBPS/content.opf"))
    items = {i.get("id"): i for i in package.iter(OPF + "item")}
    return [items[r.get("idref")] for r in package.iter(OPF + "itemref")]


def body_text(data):
    body = etree.fromstring(data).find(f"{{{XHTML}}}body")
    return " ".join("".join(body.itertext()).split())


def parts_of(zf):
    from urllib.parse import unquote

    return [
        "OEBPS/" + unquote(i.get("href"))
        for i in spine(zf)
        if unquote(i.get("href")).startswith("Text/the book")
    ]


def ids_in(zf, name):
    return {e.get("id") for e in etree.fromstring(zf.read(name)).iter() if e.get("id")}


def test_finds_the_big_chapter_and_nothing_else(tmp_path):
    big = make_book(tmp_path / "big.epub")
    small = make_book(tmp_path / "small.epub", big_body=paragraphs(20))

    assert oversized(big) > LIMIT and needs_optimizing(big)
    assert oversized(small) == 0 and not needs_optimizing(small)
    (tmp_path / "junk.epub").write_bytes(b"not a zip")
    assert not needs_optimizing(tmp_path / "junk.epub")


def test_splits_into_readable_parts_keeping_text_order_and_ids(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as before:
        original = before.read(f"OEBPS/{BIG}")
        original_ids = ids_in(before, f"OEBPS/{BIG}")

    added = optimize(book)

    with zipfile.ZipFile(book) as zf:
        names = parts_of(zf)
        assert added == len(names) - 1 >= 2
        assert names[0] == f"OEBPS/{BIG}"  # the first part keeps the name
        assert [i.get("href") for i in spine(zf)][0] == "Text/small.xhtml"
        assert all(zf.getinfo(n).file_size < LIMIT for n in names)
        assert " ".join(body_text(zf.read(n)) for n in names) == body_text(original)
        assert set().union(*(ids_in(zf, n) for n in names)) == original_ids
        assert zf.infolist()[0].filename == "mimetype" and zf.infolist()[0].compress_type == 0
        assert all(zf.getinfo(n).compress_type == zipfile.ZIP_DEFLATED for n in names[1:])
    assert not needs_optimizing(book)
    assert optimize(book) == 0  # nothing left to do


def test_cuts_prefer_headings_and_page_breaks(tmp_path):
    book = make_book(tmp_path / "b.epub")
    optimize(book)

    with zipfile.ZipFile(book) as zf:
        for name in parts_of(zf)[1:]:
            first = etree.fromstring(zf.read(name)).find(f".//{{{XHTML}}}section")[0]
            assert first.tag == f"{{{XHTML}}}h2" or "pagebreak" in (
                first.get("{http://www.idpf.org/2007/ops}type") or ""
            )


def test_every_link_into_a_moved_paragraph_follows_it(tmp_path):
    book = make_book(tmp_path / "b.epub")
    optimize(book)

    with zipfile.ZipFile(book) as zf:
        where = {}
        for name in parts_of(zf):
            for i in ids_in(zf, name):
                where.setdefault(i, name.removeprefix("OEBPS/Text/"))

        def target(href):
            return href.replace("%20", " ")

        nav = zf.read("OEBPS/nav.xhtml").decode()
        assert 'href="Text/the%20book.xhtml"' in nav  # whole book: start, unchanged
        assert (
            re.search(r'href="Text/(the%20book[^"#]*)#h350"', nav).group(1).replace("%20", " ")
            == where["h350"]
        )
        ncx = zf.read("OEBPS/toc.ncx").decode()
        assert target(re.search(r'src="Text/([^"#]+)#h300"', ncx).group(1)) == where["h300"]
        small = zf.read("OEBPS/Text/small.xhtml").decode()
        assert target(re.search(r'href="([^"#]+)#p399"', small).group(1)) == where["p399"]
        opf = zf.read("OEBPS/content.opf").decode()
        assert target(re.search(r'href="Text/([^"#]+)#p395"', opf).group(1)) == where["p395"]
        first = zf.read(f"OEBPS/{BIG}").decode()
        same_doc = re.search(r'<a href="([^"#]+)#p380">', first).group(1)
        by_name = re.search(r'<a href="([^"#]+)#p390">', first).group(1)
        assert target(same_doc) == where["p380"] != "the book.xhtml"
        assert target(by_name) == where["p390"]
        assert 'href="https://example.org/#p1"' in first  # other sites untouched


def test_only_the_split_files_links_manifest_and_spine_change(tmp_path):
    book = make_book(tmp_path / "b.epub", encryption="http://www.idpf.org/2008/embedding")
    with zipfile.ZipFile(book) as zf:
        before = {n: zf.read(n) for n in zf.namelist()}
        metadata = etree.tostring(etree.fromstring(before["OEBPS/content.opf"])[0])

    optimize(book)

    with zipfile.ZipFile(book) as zf:
        changed = {n for n in before if zf.read(n) != before[n]}
        assert changed == {
            f"OEBPS/{BIG}", "OEBPS/content.opf", "OEBPS/nav.xhtml", "OEBPS/toc.ncx",
            "OEBPS/Text/small.xhtml",
        }  # fmt: skip
        assert etree.tostring(etree.fromstring(zf.read("OEBPS/content.opf"))[0]) == metadata
        part = zf.read(f"OEBPS/{BIG}").decode()
        assert '<span class="x"></span>' in part  # empty elements keep their end tag


def test_drm_books_are_left_alone(tmp_path):
    book = make_book(tmp_path / "b.epub", encryption="http://www.w3.org/2001/04/xmlenc#aes128-cbc")
    before = book.read_bytes()

    assert not needs_optimizing(book)
    with pytest.raises(MetadataError, match="DRM"):
        optimize(book)
    assert book.read_bytes() == before


def test_nested_wrappers_are_opened_up(tmp_path):
    body = f'<div class="frame"><div class="story">\n{paragraphs(400)}\n</div></div>'
    book = make_book(tmp_path / "b.epub", big_body=body)

    assert optimize(book) >= 2

    with zipfile.ZipFile(book) as zf:
        for name in parts_of(zf):
            story = etree.fromstring(zf.read(name)).find(f".//{{{XHTML}}}div[@class='story']")
            assert story is not None and story.getparent().get("class") == "frame"


@pytest.mark.parametrize(
    "body",
    [
        f"<p>{PARA * 200}</p>",  # one huge paragraph
        f"<div>loose text {paragraphs(300)}</div>",  # text between blocks: can't cut safely
    ],
)
def test_nothing_written_when_it_cannot_be_cut(tmp_path, body):
    book = make_book(tmp_path / "b.epub", big_body=body)
    before = book.read_bytes()

    assert needs_optimizing(book) and not cuttable(book)  # still too big, but
    assert optimize(book) == 0
    assert book.read_bytes() == before


def test_out_leaves_the_original_as_it_was(tmp_path):
    book = make_book(tmp_path / "b.epub")
    before = book.read_bytes()

    optimize(book, out=tmp_path / "optimized.epub")

    assert book.read_bytes() == before
    assert not needs_optimizing(tmp_path / "optimized.epub")


def test_svg_property_goes_with_the_drawing(tmp_path):
    book = make_book(tmp_path / "b.epub", svg_at=390)
    optimize(book)

    with zipfile.ZipFile(book) as zf:
        flagged = [i.get("href") for i in spine(zf) if "svg" in (i.get("properties") or "")]
        holder = [n for n in parts_of(zf) if b"<svg" in zf.read(n)]
    assert len(flagged) == 1 and "OEBPS/" + flagged[0].replace("%20", " ") == holder[0]


# In the library: import, the never-trash rule, optimizing a book already there


@pytest.fixture
def library(tmp_path):
    from glafka.core.library import LibraryManager

    return LibraryManager.open(tmp_path / "Library")


def test_import_lists_slow_books_and_optimizes_the_library_copy_only(tmp_path, library):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    slow = make_book(downloads / "slow.epub")
    quick = make_book(downloads / "quick.epub", big_body=paragraphs(20))
    as_bought = slow.read_bytes()

    plan = library.plan_import([downloads])
    assert plan.slow == [slow]

    [first, second] = list(library.run_import(plan, optimize=True))

    assert (first.path, first.optimized, second.optimized) == (quick, 0, 1)
    book = library.get_book_by_id(second.results[0].book.id)
    copy = Path(book.files[0].file_path)
    assert not needs_optimizing(copy) and slow.read_bytes() == as_bought
    assert book.files[0].sha256 == compute(copy)
    assert library.plan_import([downloads]).slow == []  # already in the library: not listed
    [again] = [o for o in library.run_import(library.plan_import([slow]))]
    assert again.results[0].status.name == "ALREADY_IN_LIBRARY"  # known by its as-bought hash


def test_a_slow_original_is_never_moved_to_the_trash(tmp_path, library):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    slow = make_book(downloads / "slow.epub")
    quick = make_book(downloads / "quick.epub", big_body=paragraphs(20))
    removed = []

    for optimize_it in (True, False, True):  # optimized, declined, then a re-import
        list(library.run_import(library.plan_import([slow, quick]), removed.append, optimize_it))

    assert set(removed) == {quick} and slow.exists()  # fake Trash: quick goes each time


def test_calibre_books_are_listed_and_optimized_too(tmp_path, library):
    from test_importer import make_calibre_book

    calibre = tmp_path / "Calibre"
    calibre.mkdir()
    (calibre / "metadata.db").write_bytes(b"")
    data = make_book(tmp_path / "c.epub").read_bytes()
    book_dir = make_calibre_book(calibre, "Iida Turpeinen", "Έμβια όντα", {"epub": data})

    plan = library.plan_import([calibre])
    assert plan.slow == [book_dir]
    [outcome] = list(library.run_import(plan, optimize=True))

    assert outcome.optimized == 1
    assert (book_dir / "Έμβια όντα - Iida Turpeinen.epub").read_bytes() == data  # Calibre's


def test_optimizing_a_book_puts_its_current_file_aside_first(tmp_path, library):
    [outcome] = list(library.run_import(library.plan_import([make_book(tmp_path / "s.epub")])))
    book = outcome.results[0].book
    path = Path(book.files[0].file_path)
    before = path.read_bytes()
    trashed = []

    def trash(p):
        trashed.append(p.read_bytes())
        p.unlink()

    updated = library.optimize_book(book.id, trash)

    assert trashed == [before] and not needs_optimizing(path)
    assert updated.files[0].sha256 == compute(path) != book.files[0].sha256
    assert not list(path.parent.glob(".*"))  # no temporary file left


def test_optimizing_changes_nothing_if_the_trash_refuses(tmp_path, library):
    [outcome] = list(library.run_import(library.plan_import([make_book(tmp_path / "s.epub")])))
    book = outcome.results[0].book
    path = Path(book.files[0].file_path)
    before = path.read_bytes()

    def refuse(_p):
        raise OSError("no trash on this drive")

    with pytest.raises(GlafkaError, match="Trash"):
        library.optimize_book(book.id, refuse)

    assert path.read_bytes() == before and not list(path.parent.glob(".*"))
    assert library.get_book_by_id(book.id).files[0].sha256 == book.files[0].sha256


def test_a_book_that_cannot_be_split_is_not_touched(tmp_path, library):
    whole = make_book(tmp_path / "w.epub", big_body=f"<p>{PARA * 200}</p>")
    [outcome] = list(library.run_import(library.plan_import([whole]), optimize=True))
    book = outcome.results[0].book
    trashed = []

    assert outcome.optimized == 0 and "split" in outcome.optimize_error  # listed, then reported
    assert library.optimize_book(book.id, trashed.append).files == book.files  # known: no-op
    assert trashed == []


def test_send_as_is_is_remembered_per_book_and_goes_with_it(tmp_path, library):
    [outcome] = list(library.run_import(library.plan_import([make_book(tmp_path / "s.epub")])))
    book_id = outcome.results[0].book.id

    assert not library.sends_as_is(book_id)
    library.set_send_as_is(book_id)
    library.set_send_as_is(book_id)  # twice is fine
    assert library.sends_as_is(book_id)
    library.delete_book(book_id)
    assert not library.sends_as_is(book_id)


def compute(path):
    from glafka.core.importer import compute_sha256

    return compute_sha256(path)


def test_blocks_written_without_whitespace_between_them_still_split(tmp_path):
    words = PARA.strip()  # no whitespace at all between one paragraph and the next
    body = "<section>" + "".join(f'<p id="p{n}">{n}{words}</p>' for n in range(400)) + "</section>"
    book = make_book(tmp_path / "b.epub", big_body=body)

    assert optimize(book) >= 2
    assert not needs_optimizing(book)


def test_drawings_and_formulas_between_paragraphs_do_not_block_splitting(tmp_path):
    drawing = '<svg xmlns="http://www.w3.org/2000/svg" width="10"><rect width="5"/></svg>'
    formula = '<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>'
    body = paragraphs(400).replace('<p id="p100"', drawing + '<p id="p100"')
    body = body.replace('<p id="p300"', formula + '<p id="p300"')
    book = make_book(tmp_path / "b.epub", big_body=f"<section>{body}</section>")

    assert optimize(book) >= 2

    with zipfile.ZipFile(book) as zf:
        props = {i.get("href"): (i.get("properties") or "") for i in spine(zf)}
    assert sum("svg" in p for p in props.values()) == 1
    assert sum("mathml" in p for p in props.values()) == 1


def test_a_whole_paragraph_book_is_not_offered_at_import_and_may_go_to_the_trash(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>")
    removed = []

    plan = library.plan_import([whole])
    assert plan.slow == [whole] and not cuttable(whole)  # quick check lists it; can't cut
    [outcome] = list(library.run_import(plan, removed.append, optimize=True))

    assert outcome.optimize_error and outcome.optimized == 0  # summary: could not optimize
    assert removed == [whole]  # optimizing could not help, so the usual rule applies
    file = outcome.results[0].book.files[0]
    assert library.slow_size(file) == 0  # tried while importing, found uncuttable, recorded


def test_once_found_unsplittable_a_file_is_no_longer_flagged(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>")
    book = library.import_file(whole).book  # no plan, like a book from before 0.4.0
    assert library.slow_size(book.files[0]) > 0

    with pytest.raises(GlafkaError, match="split"):
        library.optimize_book(book.id, lambda _p: None)

    assert library.slow_size(library.get_book_by_id(book.id).files[0]) == 0


def test_files_with_read_along_audio_are_left_alone(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/content.opf"] = files["OEBPS/content.opf"].replace(
        b'id="big" href', b'id="big" media-overlay="smil" href'
    )
    with zipfile.ZipFile(book, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), files.pop("mimetype"))
        for name, data in files.items():
            zf.writestr(name, data, zipfile.ZIP_DEFLATED)

    assert not needs_optimizing(book)
    assert optimize(book) == 0


# Review fixes (PR #6)


def test_old_style_name_anchors_follow_their_paragraph(tmp_path):
    body = paragraphs(400).replace('<p id="p390"', '<a name="old390"></a><p id="p390"')
    book = make_book(tmp_path / "b.epub", big_body=f"<section>{body}</section>")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/toc.ncx"] = files["OEBPS/toc.ncx"].replace(b"#h300", b"#old390")
    rebuild(book, files)

    optimize(book)

    with zipfile.ZipFile(book) as zf:
        target = re.search(r'src="Text/([^"#]+)#old390"', zf.read("OEBPS/toc.ncx").decode())
        holder = next(n for n in parts_of(zf) if b'name="old390"' in zf.read(n))
    assert "OEBPS/Text/" + target.group(1).replace("%20", " ") == holder != f"OEBPS/{BIG}"


def test_a_big_head_still_gives_parts_under_the_limit(tmp_path):
    style = "<style>" + ".c { color: red }\n" * 6000 + "</style>"  # about 108 KB
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files[f"OEBPS/{BIG}"] = files[f"OEBPS/{BIG}"].replace(b"</head>", style.encode() + b"</head>")
    rebuild(book, files)

    optimize(book)

    assert not needs_optimizing(book)


def test_the_dry_run_covers_relinking_too(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/small.xhtml"] = files["OEBPS/Text/small.xhtml"].replace(
        b"to the end",
        b"to the \xe9nd",  # says UTF-8, isn't
    )
    rebuild(book, files)

    assert needs_optimizing(book) and not cuttable(book)
    with pytest.raises(MetadataError):
        optimize(book)


def test_uncuttable_books_are_known_from_the_import_on(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>")

    [outcome] = list(library.run_import(library.plan_import([whole])))  # Don't Optimize
    book = outcome.results[0].book
    assert library.slow_size(book.files[0]) > 0  # offered once, like a book from before 0.4.0

    with pytest.raises(GlafkaError, match="split"):
        library.optimize_book(book.id, lambda p: p.unlink())
    assert library.slow_size(library.get_book_by_id(book.id).files[0]) == 0


def test_a_book_still_slow_after_optimizing_is_not_offered_again(tmp_path, library):
    body = f"<section>{paragraphs(300)}<p id='huge'>{PARA * 180}</p></section>"
    [outcome] = list(
        library.run_import(library.plan_import([make_book(tmp_path / "s.epub", big_body=body)]))
    )
    book = library.optimize_book(outcome.results[0].book.id, lambda p: p.unlink())

    assert needs_optimizing(Path(book.files[0].file_path))  # the huge paragraph is still big
    assert library.slow_size(book.files[0]) == 0  # but nothing more can be done


def test_a_failing_optimize_is_remembered(tmp_path, library):
    book_path = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book_path) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/small.xhtml"] = files["OEBPS/Text/small.xhtml"].replace(
        b"to the end",
        b"to the \xe9nd",  # says UTF-8, isn't
    )
    rebuild(book_path, files)
    book = library.import_file(book_path).book  # no plan: nothing checked yet

    with pytest.raises(MetadataError):
        library.optimize_book(book.id, lambda p: p.unlink())

    assert library.slow_size(library.get_book_by_id(book.id).files[0]) == 0


def test_optimizing_an_optimized_book_is_quietly_nothing(tmp_path, library):
    [outcome] = list(library.run_import(library.plan_import([make_book(tmp_path / "s.epub")])))
    book_id = outcome.results[0].book.id
    first = library.optimize_book(book_id, lambda p: p.unlink())
    trashed = []

    again = library.optimize_book(book_id, trashed.append)  # e.g. a double click

    assert trashed == [] and again.files[0].sha256 == first.files[0].sha256


def test_the_imported_book_shows_its_optimized_file(tmp_path, library):
    [outcome] = list(
        library.run_import(library.plan_import([make_book(tmp_path / "s.epub")]), optimize=True)
    )
    file = outcome.results[0].book.files[0]

    assert file.file_size == Path(file.file_path).stat().st_size
    assert file.sha256 == compute(Path(file.file_path))


def test_each_slow_file_gets_one_dry_run(tmp_path, library, monkeypatch):
    import glafka.core.importer as importer

    calls = []
    real = importer.split_verdict
    monkeypatch.setattr(importer, "split_verdict", lambda p: calls.append(p) or real(p))
    slow = make_book(tmp_path / "slow.epub")

    plan = library.plan_import([slow])
    list(library.run_import(plan, lambda p: None))  # move on, Don't Optimize

    assert calls == []  # neither the search nor Don't Optimize runs a dry run


def rebuild(book, files):
    with zipfile.ZipFile(book, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), files.pop("mimetype"))
        for name, data in files.items():
            zf.writestr(name, data, zipfile.ZIP_DEFLATED)


# Second review round (PR #6)


def broken_epubs(folder):
    no_opf = folder / "no-opf.epub"
    with zipfile.ZipFile(no_opf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
    garbled = make_book(folder / "garbled.epub", title="Garbled")
    data = bytearray(garbled.read_bytes())
    start = data.find(b"Text/the book.xhtml") + 200  # inside the big chapter's compressed data
    data[start : start + 400] = bytes(400)
    garbled.write_bytes(bytes(data))
    return no_opf, garbled


def test_broken_epubs_are_never_slow_and_never_stop_an_import(tmp_path, library):
    drop = tmp_path / "drop"
    drop.mkdir()
    no_opf, garbled = broken_epubs(drop)
    good = make_book(drop / "good.epub", big_body=paragraphs(20), title="Good One")

    assert not needs_optimizing(no_opf)
    assert needs_optimizing(garbled) and not cuttable(garbled)  # sizes fine, text unreadable
    plan = library.plan_import([drop])  # used to raise for the file with no OPF
    outcomes = list(library.run_import(plan, optimize=True))

    assert plan.files == sorted([no_opf, garbled, good])
    assert plan.slow == [garbled]  # the quick check only reads sizes
    assert any(o.path == good and o.results for o in outcomes)
    assert next(o for o in outcomes if o.path == garbled).optimize_error  # reported, not fatal


def test_a_failure_after_importing_one_book_does_not_stop_the_rest(tmp_path, library, monkeypatch):
    import sqlite3

    first = make_book(tmp_path / "first.epub", title="First")
    second = make_book(tmp_path / "second.epub", title="Second")
    real = library.db.update_file_content
    calls = []

    def locked_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(library.db, "update_file_content", locked_once)

    outcomes = list(library.run_import(library.plan_import([first, second]), optimize=True))

    assert [o.path for o in outcomes] == [first, second]
    assert outcomes[0].optimized == 0 and "locked" in outcomes[0].optimize_error
    copy = Path(outcomes[0].results[0].book.files[0].file_path)
    assert needs_optimizing(copy)  # not swapped: file and database still agree
    assert outcomes[1].optimized == 1


def test_svg_and_absolute_links_follow_too(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/small.xhtml"] = files["OEBPS/Text/small.xhtml"].replace(
        b"</body>",
        b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
        b'<a xlink:href="the%20book.xhtml#p391"><text>fig</text></a></svg>'
        b'<p><a href="/OEBPS/Text/the%20book.xhtml#p392">abs</a></p></body>',
    )
    rebuild(book, files)

    optimize(book)

    with zipfile.ZipFile(book) as zf:
        small = zf.read("OEBPS/Text/small.xhtml").decode()
        holder = {i: n.removeprefix("OEBPS/Text/") for n in parts_of(zf) for i in ids_in(zf, n)}
    svg = re.search(r'xlink:href="([^"#]+)#p391"', small).group(1).replace("%20", " ")
    absolute = re.search(r'href="/OEBPS/Text/([^"#]+)#p392"', small).group(1).replace("%20", " ")
    assert svg == holder["p391"] != "the book.xhtml" and absolute == holder["p392"]


def test_a_text_file_without_extension_in_a_dotted_folder(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Te.xt/chapter"] = files.pop(f"OEBPS/{BIG}").replace(
        b"the%20book.xhtml#", b"chapter#"
    )
    for name in ("OEBPS/content.opf", "OEBPS/nav.xhtml", "OEBPS/toc.ncx"):
        files[name] = files[name].replace(b"Text/the%20book.xhtml", b"Te.xt/chapter")
    files["OEBPS/Text/small.xhtml"] = files["OEBPS/Text/small.xhtml"].replace(
        b"the%20book.xhtml", b"../Te.xt/chapter"
    )
    rebuild(book, files)

    optimize(book)

    with zipfile.ZipFile(book) as zf:
        names = zf.namelist()
        ncx = zf.read("OEBPS/toc.ncx").decode()
    assert "OEBPS/Te.xt/chapter_split002" in names
    assert not [n for n in names if "_split" in n and not n.startswith("OEBPS/Te.xt/chapter_")]
    assert re.search(r'src="Te\.xt/(chapter_split\d+)#h300"', ncx)


def test_a_queued_second_optimize_changes_nothing_quietly(tmp_path, library):
    body = f"<section>{paragraphs(300)}<p id='huge'>{PARA * 180}</p></section>"
    path = make_book(tmp_path / "s.epub", big_body=body)
    [outcome] = list(library.run_import(library.plan_import([path])))
    first = library.optimize_book(outcome.results[0].book.id, lambda p: p.unlink())
    trashed = []

    again = library.optimize_book(first.id, trashed.append)  # still big, known uncuttable

    assert trashed == [] and again.files[0].sha256 == first.files[0].sha256


def test_one_chapter_that_fails_the_check_does_not_block_the_others(tmp_path, monkeypatch):
    import glafka.core.optimize as opt

    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/second.xhtml"] = page(f"<section>{paragraphs(300, 1000)}</section>").encode()
    files["OEBPS/content.opf"] = (
        files["OEBPS/content.opf"]
        .replace(
            b'<item id="css"',
            b'<item id="second" href="Text/second.xhtml" media-type="application/xhtml+xml"/>\n'
            b'    <item id="css"',
        )
        .replace(b'<itemref idref="big"/>', b'<itemref idref="big"/><itemref idref="second"/>')
    )
    rebuild(book, files)
    real = opt._check_same_text

    def odd_first(root, htmls, name):
        if name.endswith("the book.xhtml"):
            raise MetadataError(f"Splitting {name} would change its text; left unchanged")
        real(root, htmls, name)

    monkeypatch.setattr(opt, "_check_same_text", odd_first)

    assert optimize(book) >= 2
    with zipfile.ZipFile(book) as zf:
        assert any(n.startswith("OEBPS/Text/second_split") for n in zf.namelist())
        assert not any(n.startswith("OEBPS/Text/the book_split") for n in zf.namelist())


def test_a_calibre_folder_is_listed_by_the_epub_that_gets_imported(tmp_path, library):
    from test_importer import make_calibre_book

    calibre = tmp_path / "Calibre"
    calibre.mkdir()
    (calibre / "metadata.db").write_bytes(b"")
    slow = make_book(tmp_path / "z.epub").read_bytes()
    book_dir = make_calibre_book(calibre, "Iida Turpeinen", "Έμβια όντα", {"epub": slow})
    small = make_book(tmp_path / "s.epub", big_body=paragraphs(20)).read_bytes()
    (book_dir / "aa-first.epub").write_bytes(small)  # sorts first, so it is the one imported

    assert library.plan_import([calibre]).slow == []  # only the first EPUB is imported
    (book_dir / "aa-first.epub").rename(book_dir / "aa-first.txt")
    (book_dir / "Έμβια όντα - Iida Turpeinen.epub").rename(book_dir / "Book.EPUB")
    assert library.plan_import([calibre]).slow == [book_dir]  # capitals count too


# Third review round (PR #6)


def test_would_replace_only_the_copy_at_the_path_a_send_writes(tmp_path, library):
    from glafka.core.models import Destination, DeviceCopy
    from glafka.core.send import device_path

    usb = Destination(id="usb", name="Era Lite", volume_uuid="1A2B", books_folder="Books")
    library.add_destination(usb)
    book = library.import_file(make_book(tmp_path / "s.epub", title="Slow")).book

    assert not library.would_replace(book.id, usb)
    library.db.add_device_copy(DeviceCopy("usb", book.id, "Books/Elsewhere/old name.epub"))
    assert not library.would_replace(book.id, usb)  # a send writes somewhere else
    library.db.add_device_copy(DeviceCopy("usb", book.id, str(device_path(book, "epub", "Books"))))
    assert library.would_replace(book.id, usb)


def test_a_chapter_with_its_own_entities_stays_whole(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files[f"OEBPS/{BIG}"] = (
        files[f"OEBPS/{BIG}"]
        .replace(b"<!DOCTYPE html>", b'<!DOCTYPE html [<!ENTITY pub "Ikaros">]>')
        .replace(b'<p id="p5" class="text">', b'<p id="p5" class="text">&pub; ')
    )
    rebuild(book, files)
    before = book.read_bytes()

    assert optimize(book) == 0 and book.read_bytes() == before


def test_a_commented_out_spine_entry_does_not_catch_the_parts(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/content.opf"] = files["OEBPS/content.opf"].replace(
        b"<spine", b'<!-- <itemref idref="big"/> -->\n  <spine'
    )
    rebuild(book, files)

    added = optimize(book)

    with zipfile.ZipFile(book) as zf:
        assert len(spine(zf)) == 2 + added  # every part is in the real spine


def test_if_the_swap_fails_the_optimized_file_is_kept(tmp_path, library, monkeypatch):
    import glafka.core.library as library_module

    book = library.import_file(make_book(tmp_path / "s.epub")).book
    path = Path(book.files[0].file_path)
    real = library_module.os.replace

    def broken(src, dst):
        if str(src).endswith(".optimized"):
            raise OSError("read-only file system")
        return real(src, dst)

    monkeypatch.setattr(library_module.os, "replace", broken)

    with pytest.raises(GlafkaError, match="restore it from there"):
        library.optimize_book(book.id, lambda p: p.unlink())
    assert path.with_name(f".{path.name}.optimized").exists()
    assert library.get_book_by_id(book.id).files[0].sha256 == book.files[0].sha256


def test_a_missing_or_broken_chapter_does_not_block_the_others(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/second.xhtml"] = page(f"<section>{paragraphs(300, 1000)}</section>").encode()
    files["OEBPS/content.opf"] = (
        files["OEBPS/content.opf"]
        .replace(
            b'<item id="css"',
            b'<item id="second" href="Text/second.xhtml" media-type="application/xhtml+xml"/>\n'
            b'    <item id="gone" href="Text/gone.xhtml" media-type="application/xhtml+xml"/>\n'
            b'    <item id="css"',
        )
        .replace(
            b'<itemref idref="big"/>',
            b'<itemref idref="gone"/><itemref idref="big"/><itemref idref="second"/>',
        )
    )
    files[f"OEBPS/{BIG}"] = files[f"OEBPS/{BIG}"].replace(b"</section>", b"")  # not well-formed
    rebuild(book, files)

    assert optimize(book) >= 2
    with zipfile.ZipFile(book) as zf:
        assert any(n.startswith("OEBPS/Text/second_split") for n in zf.namelist())


def test_every_result_of_an_optimized_calibre_book_shows_the_new_file(tmp_path, library):
    from test_importer import make_calibre_book

    calibre = tmp_path / "Calibre"
    calibre.mkdir()
    (calibre / "metadata.db").write_bytes(b"")
    slow = make_book(tmp_path / "c.epub").read_bytes()
    make_calibre_book(calibre, "Iida Turpeinen", "Έμβια όντα", {"epub": slow, "pdf": b"%PDF-1.4"})

    [outcome] = list(library.run_import(library.plan_import([calibre]), optimize=True))

    current = library.get_book_by_id(outcome.results[0].book.id).files
    assert len(outcome.results) == 2 and all(r.book.files == current for r in outcome.results)


# Fourth review round (PR #6)


def test_a_read_error_is_not_cannot_split(tmp_path, monkeypatch):
    import glafka.core.optimize as opt

    book = make_book(tmp_path / "b.epub")
    assert opt.split_verdict(book) is True
    assert (
        opt.split_verdict(make_book(tmp_path / "w.epub", big_body=f"<p>{PARA * 200}</p>")) is False
    )

    def flaky(*_a, **_k):
        raise OSError("Input/output error")

    monkeypatch.setattr(opt.zipfile, "ZipFile", flaky)
    assert opt.split_verdict(book) is None  # unknown: try another time


def test_dont_optimize_never_marks_a_book_on_a_read_error(tmp_path, library, monkeypatch):
    import glafka.core.importer as importer

    slow = make_book(tmp_path / "slow.epub")
    monkeypatch.setattr(importer, "split_verdict", lambda _p: None)  # the copy can't be read now

    [outcome] = list(library.run_import(library.plan_import([slow])))

    assert library.slow_size(outcome.results[0].book.files[0]) > 0  # still offered later
    assert outcome.optimize_error is None  # nothing was asked to be optimized


def test_a_file_outside_the_library_is_not_offered(tmp_path, library):
    import shutil

    book = library.import_file(make_book(tmp_path / "s.epub")).book
    outside = tmp_path / "elsewhere.epub"
    shutil.copy(book.files[0].file_path, outside)
    library.db.move_book_files(book.id, {book.files[0].id: str(outside)}, book.cover_path)

    file = library.get_book_by_id(book.id).files[0]
    assert Path(file.file_path).resolve() == outside and library.slow_size(file) == 0


def test_a_re_dropped_original_goes_only_if_the_library_cannot_use_it(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>", title="Whole")
    slow = make_book(tmp_path / "slow.epub", title="Slow")
    list(library.run_import(library.plan_import([whole, slow]), optimize=True))
    removed = []

    outcomes = list(library.run_import(library.plan_import([whole, slow]), removed.append))

    assert removed == [whole]  # identical copy that can never be optimized: may go
    kept = next(o for o in outcomes if o.path == slow)
    assert kept.kept_as_bought and slow.exists()  # optimized in the library: told, kept


def test_an_unreadable_calibre_folder_fails_alone(tmp_path, library):
    import os

    from test_importer import make_calibre_book

    calibre = tmp_path / "Calibre"
    calibre.mkdir()
    (calibre / "metadata.db").write_bytes(b"")
    good = make_calibre_book(
        calibre, "A", "Good", {"epub": make_book(tmp_path / "g.epub").read_bytes()}
    )
    locked = make_calibre_book(calibre, "B", "Locked", {"epub": b"x"})
    os.chmod(locked, 0o311)  # can be entered, not listed
    try:
        plan = library.plan_import([calibre])
        outcomes = list(library.run_import(plan))
    finally:
        os.chmod(locked, 0o755)

    assert good in plan.calibre_books and locked in plan.calibre_books
    assert next(o for o in outcomes if o.path == good).results
    assert next(o for o in outcomes if o.path == locked).error


def test_a_busy_database_leaves_the_book_as_it_was(tmp_path, library, monkeypatch):
    import sqlite3

    book = library.import_file(make_book(tmp_path / "s.epub")).book
    real = library.db.update_file_content
    calls = []

    def locked_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(library.db, "update_file_content", locked_once)
    trashed = []

    with pytest.raises(sqlite3.OperationalError):
        library.optimize_book(book.id, trashed.append)

    path = Path(book.files[0].file_path)
    assert trashed == [] and needs_optimizing(path) and not list(path.parent.glob(".*"))
    library.optimize_book(book.id, lambda p: p.unlink())  # and it works the next time
    assert not needs_optimizing(path)


def test_a_known_uncuttable_file_is_not_listed_again(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>")
    [outcome] = list(library.run_import(library.plan_import([whole]), optimize=True))
    library.delete_book(outcome.results[0].book.id)

    assert library.plan_import([whole]).slow == []


def test_dont_optimize_reports_no_optimize_failure(tmp_path, library, monkeypatch):
    import sqlite3

    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>", title="Whole")
    other = make_book(tmp_path / "other.epub", big_body=paragraphs(20), title="Other")

    def locked(_sha):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(library.db, "mark_unsplittable", locked)

    outcomes = list(library.run_import(library.plan_import([whole, other])))  # Don't Optimize

    assert [o.path for o in outcomes] == [whole, other]
    assert all(o.optimize_error is None for o in outcomes)


def cuttable(epub):
    return split_verdict(epub) is True


# Fifth review round (PR #6)


def test_nbsp_from_the_xhtml_11_header_does_not_stop_splitting(tmp_path):
    header = (
        b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        b'"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
    )
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files[f"OEBPS/{BIG}"] = (
        files[f"OEBPS/{BIG}"]
        .replace(b"<!DOCTYPE html>", header)
        .replace(b'<p id="p390" class="text">', b'<p id="p390" class="text">a&nbsp;b ')
    )
    rebuild(book, files)

    assert optimize(book) >= 2

    with zipfile.ZipFile(book) as zf:
        holder = next(zf.read(n) for n in parts_of(zf) if b'id="p390"' in zf.read(n))
    assert b"a&nbsp;b" in holder and b"XHTML 1.1" in holder  # header kept, so it still means it


def test_a_file_that_cannot_be_fingerprinted_is_left_off_the_list(tmp_path, library, monkeypatch):
    import glafka.core.importer as importer

    slow = make_book(tmp_path / "slow.epub")

    def unreadable(_path):
        raise PermissionError("Permission denied")

    monkeypatch.setattr(importer, "compute_sha256", unreadable)

    plan = library.plan_import([slow])  # used to stop the whole search

    assert plan.files == [slow] and plan.slow == []


def test_optimize_skips_files_known_to_be_uncuttable(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>", title="Whole")
    [first] = list(library.run_import(library.plan_import([whole]), optimize=True))
    library.delete_book(first.results[0].book.id)
    slow = make_book(tmp_path / "slow.epub", title="Slow")

    outcomes = list(library.run_import(library.plan_import([whole, slow]), optimize=True))

    assert next(o for o in outcomes if o.path == whole).optimize_error is None  # not tried
    assert next(o for o in outcomes if o.path == slow).optimized == 1


# Medium round (PR #6)


def test_dont_optimize_lets_move_to_trash_work_as_usual(tmp_path, library):
    slow = make_book(tmp_path / "slow.epub")
    removed = []

    [outcome] = list(library.run_import(library.plan_import([slow]), removed.append))

    assert removed == [slow] and not outcome.kept_as_bought  # the library copy is as bought


def test_a_failed_optimize_lets_move_to_trash_work_as_usual(tmp_path, library, monkeypatch):
    import sqlite3

    slow = make_book(tmp_path / "slow.epub")

    def locked(*_a):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(library.db, "update_file_content", locked)
    removed = []

    [outcome] = list(library.run_import(library.plan_import([slow]), removed.append, True))

    assert removed == [slow] and outcome.optimize_error and not outcome.kept_as_bought


def test_utf16_and_declared_encodings_are_read_and_written_back(tmp_path):
    book = make_book(tmp_path / "b.epub")
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/small.xhtml"] = files["OEBPS/Text/small.xhtml"].decode().encode("utf-16")
    files["OEBPS/toc.ncx"] = (
        files["OEBPS/toc.ncx"]
        .replace(b'<?xml version="1.0"?>', b'<?xml version="1.0" encoding="windows-1252"?>')
        .replace(b"<text>Late</text>", "<text>Café</text>".encode("cp1252"))
    )
    rebuild(book, files)

    assert optimize(book) >= 2

    with zipfile.ZipFile(book) as zf:
        small = zf.read("OEBPS/Text/small.xhtml")
        ncx = zf.read("OEBPS/toc.ncx")
    assert small.startswith((b"\xff\xfe", b"\xfe\xff"))  # still UTF-16
    assert re.search(r'href="the%20book_split\d+\.xhtml#p399"', small.decode("utf-16"))
    assert "Café".encode("cp1252") in ncx and re.search(rb"the%20book_split\d+\.xhtml#h300", ncx)


def test_parts_declare_the_utf8_they_are_written_in(tmp_path):
    words = "café " * 160
    body = "<section>" + "".join(f'<p id="p{n}">{n} {words}</p>' for n in range(400)) + "</section>"
    book = make_book(tmp_path / "b.epub", big_body=body)
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    chapter = (
        files[f"OEBPS/{BIG}"]
        .decode()
        .replace('encoding="UTF-8"', 'encoding="iso-8859-1"')
        .replace(
            "<head>",
            '<head><meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"/>',
        )
    )
    files[f"OEBPS/{BIG}"] = chapter.encode("latin-1")
    rebuild(book, files)

    optimize(book)

    with zipfile.ZipFile(book) as zf:
        for name in parts_of(zf):
            data = zf.read(name)
            assert b"charset=UTF-8" in data and b"iso-8859-1" not in data
            assert "café".encode() in data  # really UTF-8


def test_code_samples_that_look_like_links_are_left_alone(tmp_path):
    book = make_book(tmp_path / "b.epub")
    sample = b'<pre>&lt;a href="the%20book.xhtml#p399"&gt;</pre>'
    with zipfile.ZipFile(book) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    files["OEBPS/Text/small.xhtml"] = files["OEBPS/Text/small.xhtml"].replace(
        b"</body>", sample + b"</body>"
    )
    rebuild(book, files)

    optimize(book)

    with zipfile.ZipFile(book) as zf:
        small = zf.read("OEBPS/Text/small.xhtml")
    assert sample in small  # text, not a link
    assert re.search(rb'<a href="the%20book_split\d+\.xhtml#p399"', small)  # the real link moved
