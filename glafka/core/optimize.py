"""Split an EPUB's oversized text files: readers parse a whole file on each open.
Only the split files, the links into them, the manifest and the spine change."""

import codecs
import copy
import logging
import posixpath
import re
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote, unquote

from lxml import etree

from glafka.core.errors import MetadataError
from glafka.core.metadata.epub import find_opf_path, resolve_href
from glafka.core.metadata.epub_writer import VOID, refuse_drm, rewrite_zip

log = logging.getLogger(__name__)

LIMIT = 260 * 1024  # Calibre's split size: "most EPUB readers cannot handle large file sizes"
_SOFT, _HARD = 180 * 1024, 230 * 1024  # cut at a section or page start after _SOFT, by _HARD
_MARGIN = 8 * 1024  # every part repeats <head>, the wrappers and the XML declaration

XHTML = "http://www.w3.org/1999/xhtml"
OPF = "http://www.idpf.org/2007/opf"
OPS = "http://www.idpf.org/2007/ops"
XLINK = "http://www.w3.org/1999/xlink"
_TEXT_TYPES = ("application/xhtml+xml", "text/html")
_LINKING_TYPES = (*_TEXT_TYPES, "application/x-dtbncx+xml")
# Elements whose children may land in different files; others (p, table, ul) stay whole
_WRAPPERS = {"body", "div", "section", "article", "main"}
_BLOCKS = _WRAPPERS | {
    "address", "aside", "blockquote", "details", "dl", "fieldset", "figure", "footer",
    "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "nav", "ol",
    "p", "pre", "table", "ul",
}  # fmt: skip
_STARTS = {"h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_TAG = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<[^<>]+>", re.S)  # links live in tags only
_XML_ENCODING = re.compile(rb"""^\s*<\?xml[^>]*?\bencoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_LINK_ATTR = re.compile(r"""(\s(?:[\w.-]+:)?(?:href|src)\s*=\s*)(["'])(.*?)\2""", re.S)
# Recomputed per file; other manifest properties are copied as they are
_CONTENT_PROPERTIES = {"svg", "mathml", "scripted"}
# How damaged EPUBs fail while being read: none of them may stop an import
_UNREADABLE = (
    MetadataError,
    OSError,
    KeyError,
    EOFError,
    RuntimeError,  # e.g. a password-protected entry
    NotImplementedError,  # e.g. an unknown compression
    zipfile.BadZipFile,
    zlib.error,
    etree.XMLSyntaxError,
    UnicodeDecodeError,
)
# Text files come from anywhere: no entities, no DTDs, no network; books can be huge
_PARSER = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, huge_tree=True)


def oversized(epub: Path) -> int:
    """Size of the largest text file over LIMIT, or 0: none, unreadable, or DRM."""
    try:
        with zipfile.ZipFile(epub) as zf:
            try:
                refuse_drm(zf)
            except MetadataError:
                return 0
            sizes = {info.filename: info.file_size for info in zf.infolist()}
            docs = [name for name, _item in _spine_documents(zf, find_opf_path(zf))]
    except _UNREADABLE:
        return 0
    largest = max((sizes.get(name, 0) for name in docs), default=0)
    return largest if largest > LIMIT else 0


def needs_optimizing(epub: Path) -> bool:
    return oversized(epub) > 0


def split_verdict(epub: Path) -> bool | None:
    """Dry run of optimize(): True splits, False never will, None unknown (could not read)."""
    try:
        with zipfile.ZipFile(epub) as zin:
            refuse_drm(zin)
            plan = _planned(zin)
            if not plan.parts:
                return False
            plan.files()  # relinking can fail too (e.g. a chapter not in UTF-8)
            return True
    except OSError:
        return None  # e.g. a flaky USB stick: says nothing about the book
    except _UNREADABLE:
        return False


def optimize(epub: Path, out: Path | None = None) -> int:
    """Split oversized text files, over `epub` or into `out`; returns how many files it added.
    0 means nothing could be split and nothing was written. MetadataError if it mustn't."""
    try:
        with zipfile.ZipFile(epub) as zin:
            refuse_drm(zin)
            plan = _planned(zin)
            if not plan.parts:
                return 0
            replace, add = plan.files()
            rewrite_zip(zin, epub, replace, add, out=out, compress_added=True)
            return len(add)
    except (
        KeyError,
        EOFError,
        RuntimeError,
        NotImplementedError,
        zipfile.BadZipFile,
        zlib.error,
        etree.XMLSyntaxError,
        UnicodeDecodeError,
    ) as e:
        raise MetadataError(f"Could not optimize {epub.name}: {e}") from e


def _planned(zin: zipfile.ZipFile) -> "_Plan":
    opf_name = find_opf_path(zin)
    plan = _Plan(zin, opf_name)
    for name, item in _spine_documents(zin, opf_name):
        try:
            size = zin.getinfo(name).file_size
        except KeyError:
            log.warning("%s is listed but not in the EPUB; skipped", name)
            continue
        if size > LIMIT:
            plan.split(name, item)
    return plan


def _spine_documents(zf: zipfile.ZipFile, opf_name: str) -> list[tuple[str, etree._Element]]:
    """(zip name, manifest item) of each text file in reading order. Left out: the nav page,
    and files with read-along audio (media overlays point into them; not relinked)."""
    package = etree.fromstring(zf.read(opf_name), _PARSER)
    opf_dir = posixpath.dirname(opf_name)
    items = {i.get("id"): i for i in package.iter(f"{{{OPF}}}item")}
    docs = []
    for ref in package.iter(f"{{{OPF}}}itemref"):
        item = items.get(ref.get("idref"))
        if item is None or item.get("media-type") not in _TEXT_TYPES or not item.get("href"):
            continue
        if "nav" in (item.get("properties") or "").split() or item.get("media-overlay"):
            continue
        docs.append((resolve_href(opf_dir, item.get("href")), item))
    return docs


class _Plan:
    """Collects the split files and the id -> file moves, then rewrites every link once."""

    def __init__(self, zin: zipfile.ZipFile, opf_name: str) -> None:
        self.zin = zin
        self.opf_name = opf_name
        self.names = set(zin.namelist())
        self.parts: dict[str, list[tuple[str, etree._Element]]] = {}  # doc -> [(name, html)]
        self.moves: dict[str, dict[str, str]] = {}  # doc -> {id: file it is in now}
        self.items: dict[str, etree._Element] = {}  # doc -> its manifest item
        self.doctypes: dict[str, str | None] = {}
        self.new_ids: list[str] = []  # manifest ids given to the new files

    def split(self, name: str, item: etree._Element) -> None:
        """Plans one chapter; one that can't be read or cut safely stays whole."""
        try:
            tree = etree.fromstring(self.zin.read(name), _PARSER).getroottree()
        except etree.XMLSyntaxError as e:
            log.warning("Leaving %s whole: %s", name, e)
            return
        # declared in the file's own header, which the parts can't keep; &nbsp; from a
        # public header like XHTML 1.1's is fine: every part repeats that header
        dtd = tree.docinfo.internalDTD
        if dtd is not None and next(dtd.iterentities(), None) is not None:
            log.warning("Leaving %s whole: it defines its own entities", name)
            return
        htmls = _split_document(tree.getroot())
        if len(htmls) < 2:
            return  # nothing to cut between (one huge paragraph, or text right in <body>)
        names = [name] + [self._new_name(name, n) for n in range(2, len(htmls) + 1)]
        try:
            _check_same_text(tree.getroot(), htmls, name)
        except MetadataError as e:
            log.warning("%s", e)
            return  # this chapter stays whole; the others may still be split
        moves: dict[str, str] = {}
        for part_name, html in zip(names, htmls, strict=True):
            for el in html.iter():
                if not isinstance(el.tag, str):
                    continue
                # <a name> anchors: link targets in older EPUBs, like ids
                for anchor in (el.get("id"), el.get("name") if _local(el) == "a" else None):
                    if anchor is not None:
                        moves.setdefault(anchor, part_name)
        self.parts[name] = list(zip(names, htmls, strict=True))
        self.moves[name] = moves
        self.items[name] = item
        self.doctypes[name] = tree.docinfo.doctype or None

    def _new_name(self, name: str, n: int) -> str:
        folder, slash, base = name.rpartition("/")  # a dot in a folder name is no extension
        stem, dot, ext = base.rpartition(".")
        stem, ext = (stem, dot + ext) if dot and stem else (base, "")
        candidate, k = f"{folder}{slash}{stem}_split{n:03d}{ext}", 1
        while candidate in self.names:
            k += 1
            candidate = f"{folder}{slash}{stem}_split{n:03d}_{k}{ext}"
        self.names.add(candidate)
        return candidate

    def files(self) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """(entries to replace, entries to add)."""
        replace: dict[str, bytes] = {}
        add: dict[str, bytes] = {}
        for doc, parts in self.parts.items():
            for part_name, html in parts:
                self._relink_tree(html, doc, part_name)
                data = _serialize(html, self.doctypes[doc])
                if part_name == doc:
                    replace[doc] = data
                else:
                    add[part_name] = data
        package = etree.fromstring(self.zin.read(self.opf_name), _PARSER)
        opf_dir = posixpath.dirname(self.opf_name)
        existing = set(self.zin.namelist())
        for item in package.iter(f"{{{OPF}}}item"):
            name = resolve_href(opf_dir, item.get("href") or "")
            if item.get("media-type") in _LINKING_TYPES and name not in self.parts:
                if name in existing:
                    text, encoding = _decode(self.zin.read(name))
                    relinked = self._relink_text(text, name)
                    if relinked != text:
                        replace[name] = relinked.encode(encoding)
        opf, encoding = _decode(self.zin.read(self.opf_name))
        opf = self._grow_package(opf)
        self._check_listed(opf)
        replace[self.opf_name] = self._relink_text(opf, self.opf_name).encode(encoding)
        return replace, add

    def _check_listed(self, opf: str) -> None:
        """Every new file in the manifest and the spine, or nothing is written."""
        package = etree.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", opf).encode(), _PARSER)
        manifest = {i.get("id") for i in package.iter(f"{{{OPF}}}item")}
        spine = {r.get("idref") for r in package.iter(f"{{{OPF}}}itemref")}
        if any(i not in manifest or i not in spine for i in self.new_ids):
            raise MetadataError("The package document did not take the new files")

    def _target(self, value: str, here: str, doc: str | None) -> str | None:
        """New link text for `value` written in file `here`, or None to keep it.
        `doc` is the file `here` was split from, for links within it (#id only)."""
        if _SCHEME.match(value):
            return None
        path, sep, frag = value.partition("#")
        if not sep or not frag:
            return None  # whole file: the first part keeps the name
        if path:
            joined = posixpath.join(posixpath.dirname(here), unquote(path))
            target = posixpath.normpath(joined).lstrip("/")  # "/OEBPS/x": from the zip's root
        elif doc is not None:
            target = doc
        else:
            return None
        moved = self.moves.get(target)
        dest = moved.get(unquote(frag)) if moved else None
        if dest is None:
            return None
        if not path:
            if dest == here:
                return None
            return f"{quote(posixpath.basename(dest))}#{frag}"
        if dest == target:
            return None
        folder, slash, last = path.rpartition("/")
        base = posixpath.basename(target)
        suffix = posixpath.basename(dest)[len(base.rpartition(".")[0] if "." in base else base) :]
        stem = last.rpartition(".")[0] if "." in last else last
        return f"{folder}{slash}{stem}{suffix}#{frag}"

    def _relink_tree(self, html: etree._Element, doc: str, here: str) -> None:
        for el in html.iter():
            if not isinstance(el.tag, str):
                continue
            for attr in ("href", "src", f"{{{XLINK}}}href"):
                value = el.get(attr)
                if value:
                    new = self._target(value, here, doc)
                    if new is not None:
                        el.set(attr, new)

    def _relink_text(self, text: str, here: str) -> str:
        """Rewrites href/src attributes in place; the rest of the file keeps its bytes."""

        def sub(m: re.Match[str]) -> str:
            value = m.group(3)
            if "&" in value:
                return m.group(0)  # escaped value: leave it rather than mis-decode it
            new = self._target(value, here, None)
            return m.group(0) if new is None else f"{m.group(1)}{m.group(2)}{new}{m.group(2)}"

        def in_tag(m: re.Match[str]) -> str:  # text like a code sample is never a link
            tag = m.group(0)
            return tag if tag.startswith(("<!--", "<![CDATA[")) else _LINK_ATTR.sub(sub, tag)

        return _TAG.sub(in_tag, text)

    def _grow_package(self, opf: str) -> str:
        """Manifest items and spine entries for the new files, right after their original."""
        taken = set(re.findall(r"""\bid\s*=\s*["']([^"']+)""", opf))
        opf_dir = posixpath.dirname(self.opf_name)
        for doc, parts in self.parts.items():
            item_id = self.items[doc].get("id")
            item = _find_tag(opf, "item", "id", item_id)
            ref = _find_tag(opf, "itemref", "idref", item_id)
            if item is None or ref is None:
                raise MetadataError(f"Package document does not list {doc} plainly")
            ref_text = ref.group(0)
            prefix = item.group("prefix")
            media = self.items[doc].get("media-type")
            original = (self.items[doc].get("properties") or "").split()
            linear = re.search(r"""\blinear\s*=\s*(["'])(.*?)\1""", ref_text)
            new_items, new_refs = [], []
            for n, (part_name, html) in enumerate(parts[1:], start=2):
                new_id, k = f"{item_id}_split{n:03d}", 1
                while new_id in taken:
                    k += 1
                    new_id = f"{item_id}_split{n:03d}_{k}"
                taken.add(new_id)
                self.new_ids.append(new_id)
                href = quote(posixpath.relpath(part_name, opf_dir or "."))
                props = " ".join(_properties(original, html))
                new_items.append(
                    f'<{prefix}item id="{new_id}" href="{href}" media-type="{media}"'
                    + (f' properties="{props}"' if props else "")
                    + " />"
                )
                new_refs.append(
                    f'<{prefix}itemref idref="{new_id}"'
                    + (f' linear="{linear.group(2)}"' if linear else "")
                    + " />"
                )
            first = _with_properties(item.group(0), _properties(original, parts[0][1]), original)
            opf = opf[: item.start()] + first + opf[item.end() :]
            # each edit searches afresh: earlier edits moved the offsets
            opf = _insert_after(opf, _find_tag(opf, "item", "id", item_id), new_items)
            opf = _insert_after(opf, _find_tag(opf, "itemref", "idref", item_id), new_refs)
        return opf


def _split_document(root: etree._Element) -> list[etree._Element]:
    """The document as several <html> trees, cut between blocks; [] if it can't be cut."""
    head = root.find(f"{{{XHTML}}}head")
    body = root.find(f"{{{XHTML}}}body")
    if body is None or not _splittable(body, is_body=True):
        return []
    hard = min(_HARD, LIMIT - (_size(head) if head is not None else 0) - _MARGIN)
    if hard < 32 * 1024:
        return []  # the head alone fills a part: splitting can't help
    soft = min(_SOFT, hard - 50 * 1024) if hard > 100 * 1024 else hard // 2
    leaves: list[tuple[tuple[etree._Element, ...], etree._Element]] = []
    _collect(body, (), leaves, hard)
    groups = _group(leaves, soft, hard)
    if len(groups) < 2:
        return []
    last_leaf: dict[etree._Element, int] = {}
    for i, (chain, _leaf) in enumerate(leaves):
        for wrapper in chain:
            last_leaf[wrapper] = i
    opened: set[etree._Element] = set()
    htmls, index = [], 0
    for g, group in enumerate(groups):
        html = etree.Element(root.tag, attrib=dict(root.attrib), nsmap=root.nsmap)
        html.text = root.text
        if head is not None:
            html.append(copy.deepcopy(head))
        new_body = etree.SubElement(html, body.tag, attrib=dict(body.attrib))
        new_body.text = body.text if g == 0 else None
        new_body.tail = body.tail
        stack: list[tuple[etree._Element, etree._Element]] = []  # (original, its copy here)
        for chain, leaf in group:
            k = 0
            while k < len(stack) and k < len(chain) and stack[k][0] is chain[k]:
                k += 1
            del stack[k:]
            parent = stack[-1][1] if stack else new_body
            for wrapper in chain[k:]:
                twin = etree.SubElement(parent, wrapper.tag, attrib=dict(wrapper.attrib))
                if wrapper not in opened:  # its leading whitespace, once
                    twin.text = wrapper.text
                    opened.add(wrapper)
                stack.append((wrapper, twin))
                parent = twin
            parent.append(copy.deepcopy(leaf))
            for wrapper, twin in stack:
                if last_leaf[wrapper] == index:
                    twin.tail = wrapper.tail
            index += 1
        htmls.append(html)
    return htmls


def _local(el: etree._Element) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _splittable(el: etree._Element, is_body: bool = False) -> bool:
    """Blocks only, no loose text between them: cutting between children changes nothing."""
    if not is_body and _local(el) not in _WRAPPERS:
        return False
    if (el.text or "").strip() or any((child.tail or "").strip() for child in el):
        return False
    return all(
        not isinstance(child.tag, str)  # comment
        or _local(child) in _BLOCKS
        or etree.QName(child).namespace not in (None, XHTML)  # a drawing or formula
        or (len(child) == 0 and not (child.text or "").strip())  # e.g. a page-break marker
        for child in el
    )


def _size(el: etree._Element) -> int:
    return len(etree.tostring(el, encoding="utf-8"))


def _collect(
    node: etree._Element,
    chain: tuple[etree._Element, ...],
    out: list[tuple[tuple[etree._Element, ...], etree._Element]],
    hard: int,
) -> None:
    """The pieces to group: children, or the children of a child too big to keep whole."""
    for child in node:
        if isinstance(child.tag, str) and _size(child) > hard and _splittable(child):
            _collect(child, (*chain, child), out, hard)
        else:
            out.append((chain, child))


def _starts_section(el: etree._Element) -> bool:
    if not isinstance(el.tag, str):
        return False
    if _local(el) in _STARTS:
        return True
    return any(
        isinstance(e.tag, str)
        and (
            "pagebreak" in (e.get(f"{{{OPS}}}type") or "").split()
            or e.get("role") == "doc-pagebreak"
        )
        for e in el.iter()
    )


def _group(
    leaves: list[tuple[tuple[etree._Element, ...], etree._Element]],
    soft: int,
    hard: int,
) -> list[list[tuple[tuple[etree._Element, ...], etree._Element]]]:
    groups, current, size = [], [], 0
    for chain, leaf in leaves:
        n = _size(leaf)
        if current and (size + n > hard or (size >= soft and _starts_section(leaf))):
            groups.append(current)
            current, size = [], 0
        current.append((chain, leaf))
        size += n
    groups.append(current)
    return groups


def _text(root: etree._Element) -> str:
    """Body text without any whitespace: cuts between blocks may add or drop some."""
    body = root.find(f"{{{XHTML}}}body")
    return "".join("".join(body.itertext()).split()) if body is not None else ""


def _check_same_text(root: etree._Element, htmls: list[etree._Element], name: str) -> None:
    if "".join(_text(h) for h in htmls) != _text(root):
        raise MetadataError(f"Splitting {name} would change its text; left unchanged")


def _decode(data: bytes) -> tuple[str, str]:
    """Text and the encoding to write it back in: byte-order mark, XML declaration, else UTF-8."""
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig"), "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16"), "utf-16"
    declared = _XML_ENCODING.match(data)
    encoding = declared.group(1).decode("ascii") if declared else "utf-8"
    try:
        return data.decode(encoding), encoding
    except LookupError as e:
        raise MetadataError(f"Unknown encoding {encoding}") from e


def _serialize(html: etree._Element, doctype: str | None) -> bytes:
    for meta in html.iter(f"{{{XHTML}}}meta"):  # parts are written as UTF-8: say so
        if meta.get("charset") is not None:
            meta.set("charset", "UTF-8")
        if "charset=" in (meta.get("content") or "").lower():
            meta.set("content", re.sub(r"(?i)charset=[^;]*", "charset=UTF-8", meta.get("content")))
    for el in html.iter():
        if isinstance(el.tag, str) and el.text is None and len(el) == 0 and _local(el) not in VOID:
            el.text = ""  # <span></span>, never <span/>: HTML parsers misread the short form
    return etree.tostring(html, xml_declaration=True, encoding="UTF-8", doctype=doctype)


def _properties(original: list[str], html: etree._Element) -> list[str]:
    found = {
        "svg": html.find(".//{http://www.w3.org/2000/svg}svg") is not None,
        "mathml": html.find(".//{http://www.w3.org/1998/Math/MathML}math") is not None,
        "scripted": html.find(f".//{{{XHTML}}}script") is not None
        or html.find(f".//{{{XHTML}}}form") is not None,
    }
    kept = [p for p in original if p not in _CONTENT_PROPERTIES]
    return kept + [p for p in ("svg", "mathml", "scripted") if found[p]]


def _with_properties(tag: str, props: list[str], original: list[str]) -> str:
    if props == original:
        return tag
    value = " ".join(props)
    attr = re.search(r"""\sproperties\s*=\s*(["']).*?\1""", tag)
    if attr:
        new = f' properties="{value}"' if value else ""
        return tag[: attr.start()] + new + tag[attr.end() :]
    end = tag.rfind("/>") if tag.rstrip().endswith("/>") else tag.find(">")
    return tag[:end].rstrip() + f' properties="{value}" ' + tag[end:]


def _find_tag(opf: str, tag: str, attr: str, value: str | None) -> re.Match[str] | None:
    if value is None:
        return None
    pattern = (
        rf"<(?P<prefix>(?:[\w.-]+:)?){tag}\b[^>]*?\b{attr}\s*=\s*([\"']){re.escape(value)}\2"
        rf"[^>]*?(?:/>|>\s*</(?P=prefix){tag}\s*>)"
    )
    # same length, comments blanked: a commented-out entry must not be the one found
    masked = re.sub(r"<!--.*?-->", lambda m: " " * len(m.group(0)), opf, flags=re.S)
    return re.search(pattern, masked, re.S)


def _insert_after(text: str, match: re.Match[str] | None, lines: list[str]) -> str:
    if not lines:
        return text
    if match is None:
        raise MetadataError("Package document changed while optimizing")
    line_start = text.rfind("\n", 0, match.start()) + 1
    indent = re.match(r"[ \t]*", text[line_start:]).group(0)
    added = "".join(f"\n{indent}{line}" for line in lines)
    return text[: match.end()] + added + text[match.end() :]
