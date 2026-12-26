import contextlib
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from glafka.core.config import LEGACY_NAME, default_library_path
from glafka.core.convert import convert_to_epub, convertible_file
from glafka.core.db import Database
from glafka.core.device import RemoveResult, ScanResult, remove_from_device, scan_device
from glafka.core.errors import RECOVERABLE_ERRORS, GlafkaError, MetadataError, NotFoundError
from glafka.core.history import record
from glafka.core.importer import (
    ImportPlan,
    ImportResult,
    ImportSummary,
    ItemOutcome,
    ProgressCallback,
    RemoveOriginal,
    add_format,
    claim_book_dir,
    compute_sha256,
    import_calibre_library,
    import_file,
    import_files,
    plan_import,
    run_import,
    sanitize_component,
)
from glafka.core.mail import send_by_email
from glafka.core.metadata import CoverImage, Covers, ExtractedMetadata, as_covers, preferred
from glafka.core.metadata.epub import parse_epub
from glafka.core.metadata.epub_writer import write_epub_metadata
from glafka.core.metadata.pdf import parse_pdf
from glafka.core.models import (
    Book,
    BookFile,
    BookFilter,
    BookSort,
    Destination,
    DeviceCopy,
    EmailAccount,
    HistoryAction,
    HistoryEntry,
)
from glafka.core.optimize import needs_optimizing, optimize, oversized, split_verdict
from glafka.core.send import SendResult, choose_format, device_path, send_to_usb

log = logging.getLogger(__name__)


@dataclass
class FileSync:
    """A book after its files were brought in line with its metadata, and what went wrong."""

    book: Book | None
    problems: list[str] = field(default_factory=list)


@dataclass
class Converted:
    book: Book
    missing_images: int  # shown in the source, but not in its file
    guessed: bool = False  # from a PDF: paragraphs and chapters are a guess, worth a look


def _is_title_folder(folder_name: str, title_dir: str) -> bool:
    """'Title' or 'Title (2)': already named after this title."""
    return folder_name == title_dir or bool(
        re.fullmatch(rf"{re.escape(title_dir)} \(\d+\)", folder_name)
    )


class LibraryManager:
    """A library folder plus its index in the hidden <library>/.glafka/library.db."""

    def __init__(self, root_dir: Path, db: Database) -> None:
        self.root_dir = root_dir
        self.db = db

    @classmethod
    def open(cls, root_dir: Path | str) -> "LibraryManager":
        root = Path(root_dir).absolute()
        hidden_dir = root / ".glafka"
        legacy_dir = root / f".{LEGACY_NAME}"
        if legacy_dir.is_dir() and not hidden_dir.exists():
            legacy_dir.rename(hidden_dir)  # index from before the app was renamed
        hidden_dir.mkdir(parents=True, exist_ok=True)
        return cls(root, Database.open(hidden_dir / "library.db", root=root))

    @staticmethod
    def default_path() -> Path:
        return default_library_path()

    def close(self) -> None:
        self.db.close()

    def import_file(self, path: Path) -> ImportResult:
        return import_file(path, self.root_dir, self.db)

    def import_files(self, paths: Iterable[Path]) -> Iterator[ItemOutcome]:
        return import_files(paths, self.root_dir, self.db)

    def plan_import(self, paths: Iterable[Path]) -> ImportPlan:
        return plan_import(paths, self.root_dir, self.db)

    def run_import(
        self,
        plan: ImportPlan,
        remove_original: RemoveOriginal | None = None,
        optimize: bool = False,
    ) -> Iterator[ItemOutcome]:
        return run_import(plan, self.root_dir, self.db, remove_original, optimize)

    def import_calibre(self, calibre_root: Path, progress: ProgressCallback) -> ImportSummary:
        return import_calibre_library(calibre_root, self.root_dir, self.db, progress)

    def get_books(self, filt: BookFilter, sort: BookSort) -> list[Book]:
        return self.db.get_books(filt, sort)

    def get_book_by_id(self, book_id: str) -> Book | None:
        return self.db.get_book_by_id(book_id)

    def update_metadata(
        self,
        book_id: str,
        title: str,
        author: str,
        series: str | None,
        series_index: int | None,
        description: str | None,
        tags: list[str],
    ) -> None:
        title, author = title.strip(), author.strip() or "Unknown Author"
        if not title:
            raise GlafkaError("A book needs a title")
        self.db.update_book_metadata(
            book_id, title, author, series, series_index, description, tags
        )

    def sync_files(self, book_id: str) -> FileSync:
        """After a metadata save: write it into the book's EPUBs, rename its folder to match.

        Never raises for file trouble; the metadata is already saved, so problems are reported.
        """
        book = self.db.get_book_by_id(book_id)
        if book is None:
            return FileSync(None)  # deleted while this waited its turn
        problems = []
        for file in book.files:
            if file.format != "epub":
                continue
            path = Path(file.file_path)
            try:
                write_epub_metadata(path, book)
                self.db.update_file_content(file.id, compute_sha256(path), path.stat().st_size)
            except RECOVERABLE_ERRORS as e:
                log.warning("Could not write metadata into %s: %s", path, e)
                problems.append(f"{path.name} not updated ({e})")
        try:
            self._rename_to_match(book)
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not rename the folder of %s: %s", book.title, e)
            problems.append(f"folder not renamed ({e})")
        return FileSync(self.db.get_book_by_id(book_id), problems)

    def reload_metadata(self, book_id: str) -> FileSync:
        """Fill the details in again from the book's file, then sync files like a save.

        What the file says wins; whatever it doesn't say keeps its current value.
        """
        book = self.db.get_book_by_id(book_id)
        if book is None:
            raise NotFoundError(f"Book '{book_id}' not found")
        file = next((f for fmt in _READABLE for f in book.files if f.format == fmt), None)
        if file is None:
            have = ", ".join(f.format.upper() for f in book.files) or "no files"
            raise GlafkaError(f"Glafka can only read details from EPUB and PDF files ({have})")
        if not Path(file.file_path).is_file():
            raise NotFoundError(f"{Path(file.file_path).name} is missing from the library folder")
        meta = _read_file_metadata(Path(file.file_path), file.format)

        series, series_index = book.series, book.series_index
        if meta.series:
            series, series_index = meta.series, meta.series_index
        if series and series_index is not None:
            if self.db.check_series_index_conflict(book.id, series, series_index) is not None:
                series_index = None  # slot taken: keep the series, like an import
        self.update_metadata(
            book.id,
            meta.title.strip() or book.title,
            meta.primary_author() if meta.authors else book.author,
            series,
            series_index,
            meta.description or book.description,
            meta.tags or book.tags,
        )
        if meta.cover_image is not None:
            self._replace_cover(book, Path(file.file_path).parent, meta.cover_image)
        return self.sync_files(book.id)

    def set_cover(self, book_id: str, image: CoverImage | Covers) -> FileSync:
        """The image as cover, in the library and the book's EPUBs; saves never do this."""
        book = self.db.get_book_by_id(book_id)
        if book is None:
            raise NotFoundError(f"Book '{book_id}' not found")
        if not book.files:
            raise GlafkaError(f"'{book.title}' has no files")
        problems = []
        covers = as_covers(image)
        used = None  # what the first EPUB took: the library cover is that same file
        for file in book.files:
            if file.format != "epub":
                continue  # PDFs: readers show their first page
            path = Path(file.file_path)
            try:
                embedded = write_epub_metadata(path, book, cover=covers)  # each EPUB's own format
                self.db.update_file_content(file.id, compute_sha256(path), path.stat().st_size)
                used = used or embedded
            except RECOVERABLE_ERRORS as e:
                log.warning("Could not put the cover into %s: %s", path, e)
                problems.append(f"{path.name} not updated ({e})")
        book_dir = Path(book.files[0].file_path).parent
        if self._inside_library(book_dir):
            self._replace_cover(book, book_dir, used or preferred(covers))
        else:
            problems.append("the library cover was not changed: the book is outside the library")
        return FileSync(self.db.get_book_by_id(book_id), problems)

    def remove_cover(self, book_id: str) -> Book:
        """Back to the generated cover. Library only: the EPUB keeps its embedded image."""
        book = self.db.get_book_by_id(book_id)
        if book is None:
            raise NotFoundError(f"Book '{book_id}' not found")
        if book.cover_path:
            self.db.update_cover_path(book_id, None)  # index first, like delete_book
            cover = Path(book.cover_path)
            if self._inside_library(cover):
                cover.unlink(missing_ok=True)
        return self.db.get_book_by_id(book_id)

    def _replace_cover(self, book: Book, book_dir: Path, image: CoverImage) -> None:
        """Atomic swap; an unchanged cover is left alone (its thumbnail stays valid)."""
        old = Path(book.cover_path) if book.cover_path else None
        if old is not None and old.is_file() and old.read_bytes() == image.data:
            return
        if not self._inside_library(book_dir):
            return
        new = book_dir / f"cover.{'png' if 'png' in image.mime_type else 'jpg'}"
        tmp = book_dir / f".cover-{os.getpid()}.part"
        try:
            tmp.write_bytes(image.data)
            os.replace(tmp, new)
        finally:
            tmp.unlink(missing_ok=True)
        self.db.update_cover_path(book.id, str(new))
        if old is not None and old != new and self._inside_library(old):
            old.unlink(missing_ok=True)  # e.g. cover.png replaced by cover.jpg

    def _rename_to_match(self, book: Book) -> None:
        """Move the book to Author/Title (or 'Title (n)') for its current title and author."""
        paths = [Path(f.file_path) for f in book.files]
        if not paths or not all(self._inside_library(p) for p in paths):
            return  # only ever move files the library owns
        old_dir = paths[0].parent
        author_dir = sanitize_component(book.author)
        title_dir = sanitize_component(book.title)
        if old_dir.parent == self.root_dir / author_dir and _is_title_folder(
            old_dir.name, title_dir
        ):
            return

        new_dir = claim_book_dir(self.root_dir / author_dir, title_dir)
        moved: list[tuple[Path, Path]] = []
        try:
            new_paths = {}
            for file, old in zip(book.files, paths, strict=True):
                new = new_dir / f"{title_dir}.{file.format}"
                old.rename(new)
                moved.append((old, new))
                new_paths[file.id] = str(new)
            cover = book.cover_path
            if cover and Path(cover).is_file() and self._inside_library(Path(cover)):
                new_cover = new_dir / Path(cover).name
                Path(cover).rename(new_cover)
                moved.append((Path(cover), new_cover))
                cover = str(new_cover)
            self.db.move_book_files(book.id, new_paths, cover)
        except BaseException:
            for old, new in reversed(moved):  # put everything back where the index says it is
                with contextlib.suppress(OSError):
                    new.rename(old)
            self._remove_empty_folders(new_dir)
            raise
        self._remove_empty_folders(old_dir)

    def delete_book(self, book_id: str, remove: RemoveOriginal = Path.unlink) -> list[Path]:
        """Remove a book from the index, then its files, cover, and folders left empty.
        `remove` takes each file (the UI moves it to the Trash).

        Index first, so a file that can't be removed never leaves a broken entry behind.
        Only paths inside the library are touched; other files in the folder are kept.
        Returns the files that could not be removed.
        """
        book = self.db.get_book_by_id(book_id)
        if book is None:
            raise NotFoundError(f"Book '{book_id}' not found")
        self.db.delete_book(book_id)

        paths = [Path(f.file_path) for f in book.files]
        if book.cover_path:
            paths.append(Path(book.cover_path))
        leftovers = []
        folders = set()
        for path in paths:
            if not self._inside_library(path):
                log.warning("Not deleting %s: outside the library", path)
                continue
            try:
                if path.exists():
                    remove(path)
            except Exception as e:  # remover comes from the UI (GIO)
                log.warning("Could not delete %s: %s", path, e)
                leftovers.append(path)
            folders.add(path.parent)
        for folder in folders:
            self._remove_empty_folders(folder)
        return leftovers

    def remove_format(self, book_id: str, fmt: str, remove: RemoveOriginal) -> Book:
        """Drop one of a book's formats; `remove` takes the file. Nothing changes if it fails."""
        book = self.db.get_book_by_id(book_id)
        file = next((f for f in book.files if f.format == fmt), None) if book else None
        if book is None or file is None:
            raise NotFoundError(f"That book has no {fmt.upper()} file any more")
        if len(book.files) == 1:
            raise GlafkaError(f"It is the only file of '{book.title}'; delete the book instead")
        path = Path(file.file_path)
        try:
            self.db.delete_file(
                file.id,
                lambda: remove(path) if path.exists() and self._inside_library(path) else None,
            )
        except Exception as e:  # remover comes from the UI (GIO)
            raise GlafkaError(f"Could not remove {path.name}: {e}") from e
        return self.db.get_book_by_id(book_id)

    def _inside_library(self, path: Path) -> bool:
        # normpath: a stored "../" must not lead outside the library
        normalized = Path(os.path.normpath(path))
        return normalized != self.root_dir and normalized.is_relative_to(self.root_dir)

    def _remove_empty_folders(self, folder: Path) -> None:
        """Remove folder, then its parents, while empty; never the library root itself."""
        while self._inside_library(folder):
            try:
                folder.rmdir()  # only succeeds on an empty folder
            except OSError:
                return
            folder = folder.parent

    # Destinations

    def get_destinations(self) -> list[Destination]:
        return self.db.get_destinations()

    def add_destination(self, destination: Destination) -> None:
        self.db.add_destination(destination)

    def update_destination(self, destination: Destination) -> None:
        self.db.update_destination(destination)

    def delete_destination(self, destination_id: str) -> None:
        self.db.delete_destination(destination_id)

    def scan_device(self, destination: Destination, mount_root: Path) -> ScanResult:
        return scan_device(self.db, destination, mount_root)

    def remove_from_device(
        self, book_id: str, destination: Destination, mount_root: Path
    ) -> RemoveResult:
        return remove_from_device(self.db, book_id, destination, mount_root)

    def books_on_readers(self) -> set[str]:
        return self.db.books_on_readers()

    def device_copies(self, book_id: str) -> list[DeviceCopy]:
        return self.db.device_copies(book_id)

    def history(self, book_id: str | None = None) -> list[HistoryEntry]:
        """Newest first; one book's, or the whole library's."""
        return self.db.history(book_id)

    def emails_pending(self) -> set[tuple[str, str]]:
        return self.db.emails_pending()

    def optimize_book(self, book_id: str, remove_current: RemoveOriginal) -> Book:
        """Split the book's EPUB for e-readers; `remove_current` takes the file as it was
        (the UI moves it to the Trash). Nothing changes unless all of it works."""
        book = self.db.get_book_by_id(book_id)
        if book is None:
            raise NotFoundError(f"Book '{book_id}' not found")
        file = next((f for f in book.files if f.format == "epub"), None)
        if file is None or not self._inside_library(Path(file.file_path)):
            raise GlafkaError(f"'{book.title}' has no EPUB in the library")
        path = Path(file.file_path)
        if not needs_optimizing(path) or self.db.is_unsplittable(file.sha256):
            return book  # nothing to do, e.g. a second click queued behind the first
        optimized = path.with_name(f".{path.name}.optimized")
        trashed = False
        try:
            try:
                added = optimize(path, out=optimized)
            except MetadataError:
                self.db.mark_unsplittable(file.sha256)  # fails the same way every time
                raise
            if not added:
                self.db.mark_unsplittable(file.sha256)  # stop offering it
                raise GlafkaError(f"'{book.title}' has no text file Glafka can split")
            # recorded first: a busy database leaves file and record as they were
            sha256 = compute_sha256(optimized)
            self.db.update_file_content(file.id, sha256, optimized.stat().st_size)
            try:
                try:
                    remove_current(path)
                except Exception as e:  # remover comes from the UI (GIO)
                    raise GlafkaError(f"Could not move {path.name} to the Trash: {e}") from e
                trashed = True
                try:
                    os.replace(optimized, path)
                except OSError as e:  # keep the optimized copy: it is all that is left here
                    raise GlafkaError(
                        f"Could not put the optimized {path.name} in place ({e}). "
                        "The previous file is in the Trash: restore it from there."
                    ) from e
            except GlafkaError:
                self._unrecord(file)  # matches the file again (or the one in the Trash)
                raise
        finally:
            if not trashed:
                optimized.unlink(missing_ok=True)
        try:
            if needs_optimizing(path) and split_verdict(path) is False:
                self.db.mark_unsplittable(sha256)  # e.g. one table too big to cut
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not check %s again: %s", path, e)
        updated = self.db.get_book_by_id(book_id)
        if updated is None:
            raise NotFoundError(f"Book '{book_id}' vanished while optimizing")
        return updated

    def _unrecord(self, file: BookFile) -> None:
        try:
            self.db.update_file_content(file.id, file.sha256, file.file_size)
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not restore the record of %s: %s", file.file_path, e)

    def convert_book(self, book_id: str) -> Converted:
        """Make an EPUB from the book's text file or PDF, as another format of the same book."""
        book = self.db.get_book_by_id(book_id)
        if book is None:
            raise NotFoundError(f"Book '{book_id}' not found")
        if any(f.format == "epub" for f in book.files):
            raise GlafkaError(f"'{book.title}' already has an EPUB")
        file = convertible_file(book)
        if file is None or not self._inside_library(Path(file.file_path)):
            raise GlafkaError(f"'{book.title}' has no file Glafka can convert to EPUB")
        with tempfile.TemporaryDirectory(prefix="glafka-convert-") as tmp:
            out = Path(tmp) / "book.epub"
            document = convert_to_epub(Path(file.file_path), file.format, book, out)
            details = ExtractedMetadata(cover_image=document.cover)  # used if it has no cover
            result = add_format(book, out, "epub", compute_sha256(out), details, self.db)
        return Converted(result.book, document.missing_images, guessed=file.format == "pdf")

    def would_replace(self, book_id: str, destination: Destination) -> bool:
        """Whether a USB send replaces a copy already on that reader: one at the very path
        the send writes to (another format or an older name is left alone)."""
        book = self.db.get_book_by_id(book_id)
        file = choose_format(book, destination) if book else None
        if book is None or file is None or destination.kind != "usb":
            return False
        target = str(device_path(book, file.format, destination.books_folder))
        return any(
            c.destination_id == destination.id and c.path == target
            for c in self.db.device_copies(book_id)
        )

    def slow_size(self, file: BookFile) -> int:
        """Size of the text file that makes this EPUB slow on readers, or 0; files known to be
        unsplittable count as 0, so nothing keeps offering what can't be done."""
        if file.format != "epub" or self.db.is_unsplittable(file.sha256):
            return 0
        if not self._inside_library(Path(file.file_path)):
            return 0  # optimize_book won't touch it, so don't offer it
        return oversized(Path(file.file_path))

    def set_send_as_is(self, book_id: str) -> None:
        self.db.set_send_as_is(book_id)

    def sends_as_is(self, book_id: str) -> bool:
        return self.db.sends_as_is(book_id)

    def forget_email(self, destination: Destination, book_id: str) -> None:
        """Mark as Removed for an emailed book that never showed up on the reader."""
        self.db.clear_email_pending(book_id, destination.id)
        book = self.db.get_book_by_id(book_id)
        if book is not None:
            record(self.db, book, destination, HistoryAction.MARKED_REMOVED)

    def forget_device_copies(self, destination: Destination, book_id: str) -> None:
        """Mark as Removed: off that reader until the next scan says otherwise."""
        self.db.remove_device_copies(destination.id, book_id)
        book = self.db.get_book_by_id(book_id)
        if book is not None:
            record(self.db, book, destination, HistoryAction.MARKED_REMOVED)

    def send_to_usb(
        self, book_id: str, destination: Destination, mount_root: Path, replace: bool = False
    ) -> SendResult:
        return send_to_usb(self.db, book_id, destination, mount_root, replace)

    def send_by_email(
        self, book_id: str, destination: Destination, account: EmailAccount, password: str
    ) -> SendResult:
        return send_by_email(self.db, book_id, destination, account, password)

    def get_authors(self) -> list[str]:
        return self.db.get_authors()

    def get_series(self) -> list[str]:
        return self.db.get_series()

    def get_tags(self) -> list[str]:
        return self.db.get_tags()


_READABLE = ("epub", "pdf")  # preferred source of details, in this order


def _read_file_metadata(path: Path, fmt: str) -> ExtractedMetadata:
    """Only what the file itself says (an import also guesses from the file name)."""
    if fmt == "pdf":
        return parse_pdf(path)
    try:
        return parse_epub(path)
    except Exception as e:  # zip, XML or missing-file errors from a damaged EPUB
        raise MetadataError(f"Could not read {path.name}: {e}") from e
