import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from glafka.core.convert import convertible_file
from glafka.core.metadata import MAX_SERIES_INDEX
from glafka.core.models import Book, BookFile, Destination
from glafka.core.text import html_to_text, text_to_html
from glafka.ui.book_card import framed_picture, generated_cover, load_texture
from glafka.ui.book_object import BookObject


class Edits(NamedTuple):
    """The fields as they are now, in the form they are saved."""

    book_id: str
    title: str
    author: str
    series: str | None
    series_index: int | None
    description: str | None
    tags: list[str]


@dataclass
class ReaderStatus:
    """One row of "On Your Readers"; the window decides the words and the action."""

    destination_id: str
    title: str
    detail: str
    action: tuple[str, str] | None = None  # ("delete" | "forget" | "forget-email", label)
    icon: str | None = None


class DetailsPane:
    """Side panel showing and editing one book's metadata."""

    def __init__(
        self,
        on_save: Callable[[Edits], None],
        on_unsaved: Callable[[Edits], None],  # another book is shown, or none: don't lose them
        on_close: Callable[[], None],
        on_delete: Callable[[str], None],
        on_send: Callable[[str, str], None],  # (book id, destination id)
        on_reload: Callable[[str], None],
        on_reader_action: Callable[[str, str, str], None],  # (book id, destination id, action)
        on_set_cover: Callable[[str], None],
        on_remove_cover: Callable[[str], None],
        on_generated_cover: Callable[[str], None],
        on_optimize: Callable[[str], None],
        on_convert: Callable[[str], None],
        on_file_action: Callable[[str, str, str], None],  # (book id, format, action)
        slow_size: Callable[[BookFile], int],  # > 0: e-readers open this file slowly
        is_converting: Callable[[str], bool],  # book id
    ) -> None:
        self._on_save = on_save
        self._on_unsaved = on_unsaved
        self._on_optimize = on_optimize
        self._on_convert = on_convert
        self._on_file_action = on_file_action
        self._slow_size = slow_size
        self._is_converting = is_converting
        self._on_send = on_send
        self._on_reader_action = on_reader_action
        actions = Gio.SimpleActionGroup()
        for name, callback in (
            ("set-cover", on_set_cover),
            ("remove-cover", on_remove_cover),
            ("generated-cover", on_generated_cover),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect(
                "activate",
                lambda _a, _p, cb=callback: (
                    cb(self.current_book.book.id) if self.current_book else None
                ),
            )
            actions.add_action(action)
        for name in ("open", "show-in-files", "remove"):
            action = Gio.SimpleAction.new(f"file-{name}", GLib.VariantType.new("s"))
            action.connect("activate", lambda _a, fmt, n=name: self._file_action(fmt, n))
            actions.add_action(action)
        self._remove_cover_action = actions.lookup_action("remove-cover")
        self.current_book: BookObject | None = None
        self._shown_description = ""  # as displayed: plain text even if stored as HTML
        self._filling = False  # set_book is writing the fields, nobody is typing
        self._changed_handler: int | None = None  # on current_book's "changed"
        self._cover_key: tuple | None = None  # what the cover on show was drawn from

        self.container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            width_request=340,
            css_classes=["view", "background"],
        )
        self.container.insert_action_group("pane", actions)
        escape = Gtk.ShortcutController()
        escape.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.KeyvalTrigger.new(Gdk.KEY_Escape, Gdk.ModifierType(0)),
                Gtk.CallbackAction.new(lambda *_args: on_close() or True),
            )
        )
        self.container.add_controller(escape)

        # Header: Save on the left, Close on the right; no window buttons in this sub-header
        header = Adw.HeaderBar(
            show_title=True,
            show_back_button=False,  # narrow window: Close is the way back
            show_start_title_buttons=False,
            show_end_title_buttons=False,
            title_widget=Adw.WindowTitle(title="Book Details", subtitle=""),
        )
        self._save_btn = Gtk.Button(label="Save", css_classes=["suggested-action"], sensitive=False)
        self._save_btn.connect("clicked", lambda _btn: self.save())
        header.pack_start(self._save_btn)
        close_btn = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Close Details")
        close_btn.connect("clicked", lambda _btn: on_close())
        header.pack_end(close_btn)
        self.container.append(header)

        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            margin_start=16,
            margin_end=16,
            margin_top=16,
            margin_bottom=24,
        )

        self.cover_slot = Gtk.Box(halign=Gtk.Align.CENTER)  # real cover or a generated one
        cover_menu = Gio.Menu()
        cover_menu.append("Set Cover…", "pane.set-cover")
        cover_menu.append("Use Generated Cover", "pane.generated-cover")
        cover_menu.append("Remove Cover", "pane.remove-cover")
        cover_button = Gtk.MenuButton(
            icon_name="document-edit-symbolic",
            menu_model=cover_menu,
            tooltip_text="Change Cover",
            halign=Gtk.Align.END,
            valign=Gtk.Align.END,
            margin_end=6,
            margin_bottom=6,
            css_classes=["osd", "circular"],
        )
        cover_overlay = Gtk.Overlay(child=self.cover_slot, halign=Gtk.Align.CENTER)
        cover_overlay.add_overlay(cover_button)
        content.append(cover_overlay)

        # One button per destination available now; see set_send_targets
        self._send_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER
        )
        content.append(self._send_box)

        # Where the book is: one row per reader; see set_reader_status
        self._status_group = Adw.PreferencesGroup(title="On Your Readers", visible=False)
        self._status_rows: list[Adw.ActionRow] = []
        content.append(self._status_group)

        # This book's history, folded; see set_history
        self._history_group = Adw.PreferencesGroup(visible=False)
        self._history_row = Adw.ExpanderRow(title="History", use_markup=False)
        self._history_group.add(self._history_row)
        self._history_children: list[Adw.ActionRow] = []
        content.append(self._history_group)

        meta_group = Adw.PreferencesGroup(title="Metadata")
        self.title_entry = Adw.EntryRow(title="Title")
        self.author_entry = Adw.EntryRow(title="Author")
        self.series_entry = Adw.EntryRow(title="Series")
        self.series_index_spin = Gtk.SpinButton(
            adjustment=Gtk.Adjustment(
                lower=0, upper=MAX_SERIES_INDEX, step_increment=1, page_increment=5
            ),
            width_chars=4,
            max_width_chars=4,
            climb_rate=1,
            digits=0,
            valign=Gtk.Align.CENTER,
        )
        series_index_row = Adw.ActionRow(title="Series Index", subtitle="0 for none")
        series_index_row.add_suffix(self.series_index_spin)
        self.tags_entry = Adw.EntryRow(title="Tags (comma separated)")
        for row in (
            self.title_entry,
            self.author_entry,
            self.series_entry,
            series_index_row,
            self.tags_entry,
        ):
            meta_group.add(row)
        content.append(meta_group)

        desc_group = Adw.PreferencesGroup(title="Description")
        self.description_view = Gtk.TextView(
            wrap_mode=Gtk.WrapMode.WORD,
            height_request=100,
            top_margin=8,
            bottom_margin=8,
            left_margin=8,
            right_margin=8,
            css_classes=["card"],
        )
        desc_group.add(self.description_view)
        content.append(desc_group)

        formats_group = Adw.PreferencesGroup(title="Files &amp; Formats")
        self.formats_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"]
        )
        formats_group.add(self.formats_list)
        content.append(formats_group)

        for field in (self.title_entry, self.author_entry, self.series_entry, self.tags_entry):
            field.connect("changed", self._on_edited)
        self.series_index_spin.connect("changed", self._on_edited)  # typed, not only stepped
        self.description_view.get_buffer().connect("changed", self._on_edited)

        reload_btn = Gtk.Button(
            label="Reload Details from File",
            halign=Gtk.Align.CENTER,
            margin_top=8,
            css_classes=["pill"],
            tooltip_text="Read title, author, series, description, tags and cover from the file",
        )
        reload_btn.connect(
            "clicked",
            lambda _btn: on_reload(self.current_book.book.id) if self.current_book else None,
        )
        content.append(reload_btn)

        delete_btn = Gtk.Button(
            label="Delete Book",
            halign=Gtk.Align.CENTER,
            margin_top=8,
            css_classes=["destructive-action", "pill"],
        )
        delete_btn.connect(
            "clicked",
            lambda _btn: on_delete(self.current_book.book.id) if self.current_book else None,
        )
        content.append(delete_btn)

        scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=content
        )
        self.container.append(scroll)

    def set_send_targets(self, destinations: list[Destination]) -> None:
        """USB destinations plugged in right now, and email ones. The verb says the route."""
        while (child := self._send_box.get_first_child()) is not None:
            self._send_box.remove(child)
        for destination in destinations:
            if destination.kind == "email":
                label, icon, tip = (
                    f"Email to {destination.name}",
                    "mail-send-symbolic",
                    destination.email,
                )
            else:
                label, icon = f"Copy to {destination.name}", "media-removable-symbolic"
                tip = f"Over USB, into “{destination.books_folder}”"
            button = Gtk.Button(
                child=Adw.ButtonContent(label=label, icon_name=icon),
                tooltip_text=tip,
                css_classes=["pill"],  # plain: Save is the one suggested action
            )
            button.connect("clicked", lambda _b, rid=destination.id: self._send(rid))
            self._send_box.append(button)

    def _send(self, destination_id: str) -> None:
        if self.current_book is not None:
            self._on_send(self.current_book.book.id, destination_id)

    def set_reader_status(self, rows: list[ReaderStatus]) -> None:
        for row in self._status_rows:
            self._status_group.remove(row)
        self._status_rows.clear()
        for status in rows:
            row = Adw.ActionRow(title=status.title, subtitle=status.detail, use_markup=False)
            if status.icon:
                row.add_prefix(Gtk.Image(icon_name=status.icon))
            if status.action is not None:
                action, label = status.action
                button = Gtk.Button(
                    label=label,
                    valign=Gtk.Align.CENTER,
                    css_classes=["destructive-action"] if action == "delete" else [],
                )
                button.connect(
                    "clicked",
                    lambda _b, d=status.destination_id, a=action: self._reader_action(d, a),
                )
                row.add_suffix(button)
            self._status_group.add(row)
            self._status_rows.append(row)
        self._status_group.set_visible(bool(rows))

    def set_history(self, rows: list[tuple[str, str, str]]) -> None:
        """(what happened, when, icon), newest first."""
        for row in self._history_children:
            self._history_row.remove(row)
        self._history_children.clear()
        for title, subtitle, icon in rows:
            row = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False)
            row.add_prefix(Gtk.Image(icon_name=icon))
            self._history_row.add_row(row)
            self._history_children.append(row)
        if rows:
            latest, when, _icon = rows[0]
            self._history_row.set_subtitle(f"Last: {latest}, {when}")
        self._history_group.set_visible(bool(rows))

    def _reader_action(self, destination_id: str, action: str) -> None:
        if self.current_book is not None:
            self._on_reader_action(self.current_book.book.id, destination_id, action)

    def set_book(self, book_obj: BookObject | None) -> None:
        shown = self.current_book
        if shown is not None and (book_obj is None or book_obj.book.id != shown.book.id):
            if self.has_unsaved_edits():
                self._on_unsaved(self.edits())
        if self._changed_handler is not None:  # stop following the previous book
            self.current_book.disconnect(self._changed_handler)
            self._changed_handler = None
        self.current_book = book_obj
        if book_obj is None:
            self._save_btn.set_sensitive(False)
            return
        self._changed_handler = book_obj.connect("changed", self._on_book_changed)
        book = book_obj.book
        self._remove_cover_action.set_enabled(bool(book.cover_path))
        self._cover_key = None
        self._show_cover(book)
        self._shown_description = html_to_text(book.description or "")
        self._fill(_saved(book))
        self._show_files(book)

    def _fill(self, edits: Edits) -> None:
        self._filling = True
        self.title_entry.set_text(edits.title)
        self.author_entry.set_text(edits.author)
        self.series_entry.set_text(edits.series or "")
        self.series_index_spin.set_value(edits.series_index or 0)
        self.tags_entry.set_text(", ".join(edits.tags))
        self.description_view.get_buffer().set_text(html_to_text(edits.description or ""))
        self._filling = False
        self._on_edited()

    def restore(self, edits: Edits) -> None:
        """Back to the edits left unsaved when another book was opened."""
        if self.current_book is not None and self.current_book.book.id == edits.book_id:
            self._fill(edits)

    def discard_edits(self) -> None:
        """The book is going away, or its edits were given up."""
        if self.current_book is not None:
            self._fill(_saved(self.current_book.book))

    def has_unsaved_edits(self) -> bool:
        return self.current_book is not None and _comparable(self.edits()) != _comparable(
            _saved(self.current_book.book)
        )

    def _on_edited(self, *_args: object) -> None:
        if not self._filling:
            self._save_btn.set_sensitive(
                self.has_unsaved_edits() and bool(self.title_entry.get_text().strip())
            )

    def refresh_files(self) -> None:
        """A conversion started or ended."""
        if self.current_book is not None:
            self._show_files(self.current_book.book)

    def _show_files(self, book: Book) -> None:
        """One row per format, opened by a click; what else can be done with it on the right."""
        self.formats_list.remove_all()
        convertible = convertible_file(book)
        for file in book.files:
            slow = self._slow_size(file) > 0
            size = GLib.format_size(file.file_size)
            missing = not os.path.exists(file.file_path)
            note = " · missing from the library folder" if missing else ""
            row = Adw.ActionRow(
                title=file.format.upper(),
                subtitle=f"{size} · opens slowly on e-readers" if slow else f"{size}{note}",
                activatable=not missing,
                tooltip_text=None if missing else "Open",
            )
            row.connect("activated", lambda _r, f=file.format: self._run_file_action("open", f))
            if slow:
                button = Gtk.Button(
                    label="Optimize",
                    valign=Gtk.Align.CENTER,
                    tooltip_text="Split its text into smaller files, so e-readers open it quickly",
                )
                button.connect("clicked", lambda _b, book_id=book.id: self._on_optimize(book_id))
                row.add_suffix(button)
            if file is convertible and not missing and self._is_converting(book.id):
                row.set_subtitle("Converting to EPUB…")
                row.add_suffix(Adw.Spinner(valign=Gtk.Align.CENTER))
            elif file is convertible and not missing:
                tip = "Add an EPUB made from this file; the file itself stays"
                if file.format == "pdf":
                    tip += ". Works best for books in a single column"
                button = Gtk.Button(
                    label="Convert to EPUB", valign=Gtk.Align.CENTER, tooltip_text=tip
                )
                button.connect("clicked", lambda _b, book_id=book.id: self._on_convert(book_id))
                row.add_suffix(button)
            menu = Gio.Menu()
            if not missing:
                menu.append("Open", f"pane.file-open::{file.format}")
                menu.append("Show in Files", f"pane.file-show-in-files::{file.format}")
            if len(book.files) > 1:
                menu.append("Remove…", f"pane.file-remove::{file.format}")
            if menu.get_n_items():
                row.add_suffix(
                    Gtk.MenuButton(
                        icon_name="view-more-symbolic",
                        menu_model=menu,
                        valign=Gtk.Align.CENTER,
                        tooltip_text=f"More for {file.format.upper()}",
                        css_classes=["flat"],
                    )
                )
            self.formats_list.append(row)

    def _file_action(self, fmt: GLib.Variant, action: str) -> None:
        self._run_file_action(action, fmt.get_string())

    def _run_file_action(self, action: str, fmt: str) -> None:
        if self.current_book is not None:
            self._on_file_action(self.current_book.book.id, fmt, action)

    def _on_book_changed(self, book_obj: BookObject) -> None:
        """A save, reload or file sync updated the book. Fields are not refilled:
        they may hold edits not saved yet (a file sync can finish seconds later)."""
        self._show_cover(book_obj.book)
        self._show_files(book_obj.book)  # sizes change with syncs and optimizing
        self._remove_cover_action.set_enabled(bool(book_obj.book.cover_path))
        self._shown_description = html_to_text(book_obj.book.description or "")
        self._on_edited()  # saved now, or the saved values moved under the edits

    def _show_cover(self, book: Book) -> None:
        try:  # a new image saved as the same cover.jpg must redraw too
            mtime = os.stat(book.cover_path).st_mtime_ns if book.cover_path else None
        except OSError:
            mtime = None
        key = (book.cover_path, mtime, book.title, book.author)  # generated: title and author
        if key == self._cover_key:
            return  # e.g. only the series changed: keep the image already decoded
        self._cover_key = key
        while (child := self.cover_slot.get_first_child()) is not None:
            self.cover_slot.remove(child)
        texture = load_texture(book.cover_path)
        if texture is not None:
            # The tiles' portrait frame: any image shape is cropped, never stretched
            cover: Gtk.Widget = framed_picture(texture, 168, 240, ["card"])
        else:
            cover = generated_cover(book, 168, 240)
            cover.add_css_class("card")
        self.cover_slot.append(cover)

    def save(self) -> None:
        if self.current_book is not None:
            self._on_save(self.edits())

    def edits(self) -> Edits:
        """What Save would store. Only while a book is shown."""
        book = self.current_book.book
        series = self.series_entry.get_text().strip() or None
        # The text: the spin button takes a typed number only when the field is left.
        # 0 = no index; saving 0 would collide across index-less books.
        typed = self.series_index_spin.get_text().strip()
        index = int(typed) if typed.isdecimal() else int(self.series_index_spin.get_value())
        buffer = self.description_view.get_buffer()
        text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        if text == self._shown_description:
            description = book.description  # untouched: keep its HTML
        else:
            description = text_to_html(text) if text.strip() else None
        return Edits(
            book.id,
            self.title_entry.get_text().strip(),
            self.author_entry.get_text().strip() or "Unknown Author",
            series,
            min(index, MAX_SERIES_INDEX) if series is not None and index > 0 else None,
            description,
            [t.strip() for t in self.tags_entry.get_text().split(",") if t.strip()],
        )


def _saved(book: Book) -> Edits:
    return Edits(
        book.id,
        book.title,
        book.author,
        book.series,
        book.series_index,
        book.description,
        book.tags,
    )


def _comparable(edits: Edits) -> tuple:
    """As Save would store both: stored values may have spaces, or an index without a series.
    Tags have no order, and keep their first spelling."""
    series = (edits.series or "").strip()
    tags = sorted({t.strip().casefold() for tag in edits.tags for t in tag.split(",") if t.strip()})
    return (
        edits.title.strip(),
        edits.author.strip() or "Unknown Author",
        series,
        min(edits.series_index or 0, MAX_SERIES_INDEX) if series else 0,
        edits.description or None,
        tags,
    )
