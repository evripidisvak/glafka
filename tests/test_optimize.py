"""Splitting oversized EPUB text files. Books are built here, in memory, to a known shape."""

import re
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from glafka.core.errors import GlafkaError, MetadataError
from glafka.core.optimize import LIMIT, needs_optimizing, optimize, oversized, splittable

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

    assert needs_optimizing(book) and not splittable(book)  # still too big, but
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

    assert outcome.optimized == 0 and outcome.optimize_error is None
    with pytest.raises(GlafkaError, match="split"):
        library.optimize_book(book.id, trashed.append)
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
    assert plan.slow == [] and not splittable(whole)  # too big, but nothing to cut
    [outcome] = list(library.run_import(plan, removed.append, optimize=True))

    assert removed == [whole]  # optimizing could not help, so the usual rule applies
    file = outcome.results[0].book.files[0]
    assert library.slow_size(file) == 0  # tried while importing, found uncuttable, recorded


def test_once_found_unsplittable_a_file_is_no_longer_flagged(tmp_path, library):
    whole = make_book(tmp_path / "whole.epub", big_body=f"<p>{PARA * 200}</p>")
    [outcome] = list(library.run_import(library.plan_import([whole])))
    book = outcome.results[0].book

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
