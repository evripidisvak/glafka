"""What an import did: one line for the toast, and the files that need a look in a dialog."""

from dataclasses import dataclass, field

from gi.repository import Adw, Gtk

from glafka.core.importer import ImportStatus, ItemOutcome

_Notes = list[tuple[str, str]]  # (file name, what happened)


@dataclass
class ImportTally:
    total: int
    done: int = 0
    imported: int = 0
    added: int = 0
    new_book_ids: set[str] = field(default_factory=set)  # a Calibre book's 2nd format isn't "added"
    failed: _Notes = field(default_factory=list)
    skipped: _Notes = field(default_factory=list)
    not_optimized: _Notes = field(default_factory=list)  # imported as they were
    originals_kept: _Notes = field(default_factory=list)  # to be moved, but the Trash refused
    originals_trashed: int = 0
    optimized: int = 0
    kept_as_bought: int = 0  # meant to be moved; their library copy is optimized

    def add(self, outcome: ItemOutcome) -> None:
        name = outcome.path.name
        self.done += 1
        if outcome.error is not None:
            self.failed.append((name, outcome.error))
        if outcome.original_removed:
            self.originals_trashed += 1
        elif outcome.removal_error is not None:
            self.originals_kept.append((name, outcome.removal_error))
        self.optimized += outcome.optimized
        if outcome.optimize_error is not None:
            self.not_optimized.append((name, outcome.optimize_error))
        if outcome.kept_as_bought:
            self.kept_as_bought += 1
        for result in outcome.results:
            title = result.book.title
            match result.status:
                case ImportStatus.IMPORTED:
                    self.imported += 1
                    self.new_book_ids.add(result.book.id)
                case ImportStatus.FORMAT_ADDED:
                    if result.book.id not in self.new_book_ids:
                        self.added += 1
                case ImportStatus.FORMAT_EXISTS:
                    fmt = result.format.upper()
                    self.skipped.append((name, f"'{title}' (already in library as {fmt})"))
                case ImportStatus.ALREADY_IN_LIBRARY:
                    self.skipped.append((name, f"'{title}' (already in library)"))

    def summary(self, cancelled: bool, error: Exception | None) -> str:
        """One toast line, e.g. "Imported 2 book(s), skipped 'X' (already in library)"."""
        parts = []
        if self.failed:  # first: a long toast is cut off at the end
            parts.append(f"{len(self.failed)} failed")
        if self.imported:
            parts.append(f"imported {self.imported} book(s)")
        if self.added:
            parts.append(f"added {self.added} format(s) to existing books")
        if len(self.skipped) == 1:
            parts.append(f"skipped {self.skipped[0][1]}")
        elif self.skipped:
            parts.append(f"skipped {len(self.skipped)} already in library")
        if self.originals_trashed:
            parts.append(f"moved {self.originals_trashed} original(s) to the Trash")
        if self.originals_kept:
            count = len(self.originals_kept)
            parts.append(f"{count} original(s) kept: could not move to the Trash")
        if self.optimized:
            parts.append(f"optimized {self.optimized} for e-readers")
        if self.not_optimized:
            parts.append(f"{len(self.not_optimized)} could not be optimized")
        if self.kept_as_bought:
            parts.append(f"kept {self.kept_as_bought} original(s) as bought")
        text = ", ".join(parts)

        if error is not None:
            prefix = f"Import stopped by an unexpected error ({error})"
        elif cancelled and self.done < self.total:
            prefix = f"Import cancelled after {self.done} of {self.total}"
        else:
            return text[:1].upper() + text[1:]
        return f"{prefix}: {text}" if text else prefix

    def has_problems(self) -> bool:
        return bool(self.failed or self.not_optimized or self.originals_kept)

    def has_details(self) -> bool:
        """More to say than the toast does."""
        return self.has_problems() or len(self.skipped) > 1


def show_import_report(parent: Gtk.Widget, tally: ImportTally) -> None:
    page = Adw.PreferencesPage()
    for title, notes in (
        ("Could Not Be Imported", tally.failed),
        ("Could Not Be Optimized", tally.not_optimized),
        ("Originals Left in Place", tally.originals_kept),
        ("Skipped", tally.skipped),
    ):
        if not notes:
            continue
        group = Adw.PreferencesGroup(title=title)
        for name, what in notes:
            group.add(
                Adw.ActionRow(
                    title=name,
                    subtitle=what[:1].upper() + what[1:],
                    use_markup=False,
                    subtitle_lines=0,
                    subtitle_selectable=True,
                )
            )
        page.add(group)
    view = Adw.ToolbarView(content=page)
    view.add_top_bar(Adw.HeaderBar())
    Adw.Dialog(title="Import Report", child=view, content_width=520, content_height=480).present(
        parent
    )
