import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk

from glafka import APP_ID, __version__
from glafka.core.config import AppConfig
from glafka.core.convert import convertible_file
from glafka.core.device import RemoveResult, ScanResult
from glafka.core.errors import RECOVERABLE_ERRORS
from glafka.core.grouping import GroupBy, group_books, sort_key
from glafka.core.importer import FILE_EXTENSIONS, ImportPlan, ImportStatus, ItemOutcome
from glafka.core.library import Converted, FileSync, LibraryManager
from glafka.core.models import (
    Book,
    BookFile,
    BookFilter,
    BookSort,
    Destination,
    DeviceCopy,
    HistoryAction,
)
from glafka.core.optimize import oversized
from glafka.core.send import SendResult, SendStatus, choose_format
from glafka.core.text import matches
from glafka.ui import cover_image, shortcuts
from glafka.ui.book_card import create_book_card, create_book_row
from glafka.ui.book_object import Badge, BookObject
from glafka.ui.details_pane import DetailsPane, Edits, ReaderStatus
from glafka.ui.drives import DriveMonitor
from glafka.ui.group_view import GroupView
from glafka.ui.history_view import HistoryView, describe, details
from glafka.ui.import_report import ImportTally, show_import_report
from glafka.ui.job_progress import JobProgress
from glafka.ui.preferences import (
    DestinationSettings,
    choose_library_folder,
    show_preferences_dialog,
)
from glafka.ui.secrets import lookup_password
from glafka.ui.style import EMAILED_ICON, READER_ICON, TAG_ICON
from glafka.ui.thumbnails import thumbnails
from glafka.ui.trash import can_trash, move_to_trash
from glafka.ui.worker import Job, LibraryWorker

log = logging.getLogger(__name__)

# Sort menu choices (by, descending) -> BookSort
SORTS = {
    ("title", False): BookSort.TITLE_ASC,
    ("title", True): BookSort.TITLE_DESC,
    ("author", False): BookSort.AUTHOR_ASC,
    ("author", True): BookSort.AUTHOR_DESC,
    ("date", False): BookSort.DATE_ADDED_ASC,
    ("date", True): BookSort.DATE_ADDED_DESC,
}
# Categories with a fixed order of their own: the sort menu is disabled there
FIXED_ORDER = {
    "Recently Added": "Recently Added is always newest first",
    "History": "History is always newest first",
    "Series": "Series are in reading order",
}

# Categories shown as sections with a header per group, not as one grid
GROUPED_CATEGORIES = {"Authors": GroupBy.AUTHOR, "Series": GroupBy.SERIES, "Tags": GroupBy.TAG}

# Said on an empty page, by category
EMPTY_CATEGORIES = {
    "Series": ("No Series Yet", "Books with a series in their details show up here, in order."),
    "Tags": ("No Tags Yet", "Books with tags in their details show up here."),
}

CATEGORIES = [
    ("All Books", "accessories-dictionary-symbolic"),
    ("Recently Added", "document-new-symbolic"),
    ("Authors", "avatar-default-symbolic"),
    ("Series", "media-playlist-consecutive-symbolic"),
    ("Tags", TAG_ICON),
    ("On Reader", READER_ICON),
    ("History", "document-open-recent-symbolic"),
]


def _cmp(a: object, b: object) -> int:
    return (a > b) - (a < b)  # type: ignore[operator]


BuildWidget = Callable[[BookObject], Gtk.Widget]  # create_book_card or create_book_row


def _fill(holder: Gtk.Box, book_obj: BookObject, build: BuildWidget) -> None:
    while (child := holder.get_first_child()) is not None:
        holder.remove(child)
    holder.append(build(book_obj))


class Window(Adw.ApplicationWindow):
    def __init__(self, **kwargs: object) -> None:
        config = AppConfig.load()
        width, height = config.window_size or (1120, 760)
        super().__init__(title="Glafka", default_width=width, default_height=height, **kwargs)
        self.set_size_request(440, 294)  # the header bar just fits; breakpoints need a minimum
        if config.maximized:
            self.maximize()
        self.library: LibraryManager | None = None
        self.store = Gio.ListStore(item_type=BookObject)
        self.toast_overlay = Adw.ToastOverlay()
        self._search_text = ""
        self._sort = config.sort
        self._list_view = config.list_view
        if self._sort not in SORTS.values():
            self._sort = BookSort.TITLE_ASC
        self._category = ""  # set when the first row is selected
        # Tile -> (bound book, its "changed" handler); disconnected on unbind as tiles recycle
        self._card_handlers: dict[Gtk.ListItem, tuple[BookObject, int]] = {}
        # (title, detail) shown instead of the grid while the library can't be used
        self._error: tuple[str, str] | None = None
        self._on_reader_ids: set[str] = set()  # on a USB reader at its last check
        self._emails_pending: set[tuple[str, str]] = set()  # (book, destination) not found since
        self._badges: dict[str, Badge] = {}  # book id -> its one badge
        self._scanned_mounts: set[str] = set()  # plugged-in destinations already scanned
        self._pending_sends: set[Job] = set()
        self._destinations: list[Destination] = []
        self._emails_in_flight: set[tuple[str, str]] = set()  # (book id, destination id)
        self.worker = LibraryWorker()
        self._import_job: Job | None = None
        self._import_asking = False  # the optimize dialog is open: an import is on its way
        self._slow_sizes: dict[tuple[str, str], int] = {}  # (file id, sha256): no zip per redraw
        self._closing = False
        self._asking_to_close = False
        self._unsaved: dict[str, tuple[Edits, Adw.Toast]] = {}  # book id -> edits left behind
        self._lasting_toasts: set[Adw.Toast] = set()  # up until the user answers or closes them
        # Book id -> what to do once converted; a second click must not queue another
        self._converting: dict[str, list[Callable[[], None]]] = {}
        self.connect("close-request", self._on_close_request)
        self._setup_ui()

    def _setup_ui(self) -> None:
        is_first_run = not AppConfig.exists()
        config = AppConfig.load()
        if is_first_run:
            try:
                config.save()
            except OSError as e:
                log.warning("Could not save config: %s", e)

        self._root_split = root_split = Adw.NavigationSplitView(
            min_sidebar_width=220, max_sidebar_width=260, show_content=True
        )
        root_split.set_sidebar(self._build_sidebar())

        # Content: header, then grid with the details pane overlaid on the right
        content_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self._search_entry = search_entry = Gtk.SearchEntry(
            placeholder_text="Search title, author, series...", width_request=280
        )
        header.set_title_widget(search_entry)
        add_menu = Gio.Menu()
        add_menu.append("Add Folder or Calibre Library…", "win.add-folder")
        add_btn = Adw.SplitButton(
            icon_name="list-add-symbolic",
            tooltip_text="Add Books",
            dropdown_tooltip="More Ways to Add",
            menu_model=add_menu,
        )
        header.pack_start(add_btn)
        menu = Gio.Menu()
        menu.append("Preferences", "win.preferences")
        if shortcuts.available():
            menu.append("Keyboard Shortcuts", "win.shortcuts")
        menu.append("About Glafka", "win.about")
        header.pack_end(
            Gtk.MenuButton(
                icon_name="open-menu-symbolic",
                menu_model=menu,
                primary=True,
                tooltip_text="Main Menu",
            )
        )
        self._sort_button = Gtk.MenuButton(menu_model=self._build_sort_menu())
        header.pack_end(self._sort_button)
        self._view_button = Gtk.Button()
        self._view_button.connect("clicked", lambda _btn: self._set_list_view(not self._list_view))
        header.pack_end(self._view_button)
        content_view.add_top_bar(header)

        self._filter = Gtk.CustomFilter.new(self._filter_func)
        self._filter_model = Gtk.FilterListModel(model=self.store, filter=self._filter)
        self._sorter = Gtk.CustomSorter.new(self._sort_func)
        sort_model = Gtk.SortListModel(model=self._filter_model, sorter=self._sorter)
        # No autoselect: the details pane is open exactly while a book is selected
        selection = Gtk.SingleSelection(model=sort_model, autoselect=False, can_unselect=True)
        self._selection = selection

        self._overlay_split = Adw.OverlaySplitView(
            sidebar_position=Gtk.PackType.END,
            min_sidebar_width=340,
            max_sidebar_width=380,
            show_sidebar=False,
            pin_sidebar=True,  # resizing the window never opens or closes it
        )
        self._details = DetailsPane(
            on_save=self._save_edits,
            on_unsaved=self._keep_unsaved,
            on_close=lambda: self._overlay_split.set_show_sidebar(False),
            on_delete=self._confirm_delete,
            on_send=self._send,
            on_reload=self._confirm_reload,
            on_reader_action=self._on_reader_action,
            on_set_cover=self._choose_cover,
            on_remove_cover=self._remove_cover,
            on_generated_cover=self._use_generated_cover,
            on_optimize=self._confirm_optimize,
            on_convert=self._convert,
            on_file_action=self._on_file_action,
            slow_size=self._slow_size,
            is_converting=lambda book_id: book_id in self._converting,
        )
        self._overlay_split.set_sidebar(self._details.container)
        self.drive_monitor = DriveMonitor(on_change=self._on_destinations_changed)

        grid_view = Gtk.GridView(
            model=selection,
            factory=self._book_factory(create_book_card),
            min_columns=2,
            max_columns=8,
            css_classes=["book-grid"],  # its padding scrolls; a margin would cut the covers off
        )
        grid_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, child=grid_view, vexpand=True
        )
        # Same selection model as the grid: switching views keeps the selected book
        list_view = Gtk.ListView(
            model=selection, factory=self._book_factory(create_book_row), show_separators=True
        )
        list_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, child=list_view, vexpand=True
        )

        # Grid, empty state, or error state
        self._view_stack = Gtk.Stack()
        empty_page = Adw.StatusPage(
            icon_name="accessories-dictionary-symbolic",
            title="No Books in Library",
            description=(
                "Add EPUB or PDF files, a folder, or an existing Calibre library. "
                "You can also drop them here."
            ),
        )
        empty_add_btn = Gtk.Button(label="Add Books", css_classes=["suggested-action", "pill"])
        empty_folder_btn = Gtk.Button(label="Add Folder…", css_classes=["pill"])
        empty_buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        empty_buttons.append(empty_add_btn)
        empty_buttons.append(empty_folder_btn)
        empty_page.set_child(empty_buttons)
        self._error_page = Adw.StatusPage(icon_name="dialog-error-symbolic")
        choose_btn = Gtk.Button(
            label="Choose Library Folder…",
            halign=Gtk.Align.CENTER,
            css_classes=["suggested-action", "pill"],
        )
        choose_btn.connect(
            "clicked", lambda _btn: choose_library_folder(self, self._switch_library)
        )
        self._error_page.set_child(choose_btn)
        self._no_results_page = no_results_page = Adw.StatusPage(
            icon_name="edit-find-symbolic",
            title="No Matching Books",
            description="No books match the search or this category.",
        )
        self._group_view = GroupView(on_activate=self._show_details)
        self._history_view = HistoryView(on_activate=self._open_book)
        self._regroup_pending = False
        self._view_stack.add_named(empty_page, "empty")
        self._view_stack.add_named(grid_scroll, "grid")
        self._view_stack.add_named(list_scroll, "list")
        self._view_stack.add_named(self._group_view.widget, "groups")
        self._view_stack.add_named(no_results_page, "no-results")
        self._view_stack.add_named(self._history_view.widget, "history")
        self._view_stack.add_named(self._error_page, "error")
        self._add_buttons = (add_btn, empty_add_btn, empty_folder_btn)

        self._progress = JobProgress(on_cancel=self._cancel_import)
        self._view_stack.set_vexpand(True)
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main_box.append(self._progress.widget)
        main_box.append(self._view_stack)
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_drop)
        main_box.add_controller(drop_target)
        self._overlay_split.set_content(main_box)
        content_view.set_content(self._overlay_split)
        root_split.set_content(Adw.NavigationPage(title="Books", child=content_view))
        self.toast_overlay.set_child(root_split)
        self.set_content(self.toast_overlay)
        self._add_breakpoints()

        # Signals
        selection.connect("notify::selected-item", self._on_selection_changed)
        self._overlay_split.connect("notify::show-sidebar", self._on_details_visibility_changed)
        search_entry.connect("search-changed", self._on_search_changed)
        search_entry.connect("stop-search", self._on_search_stopped)  # Escape
        search_entry.set_key_capture_widget(root_split)  # not the window: dialogs are in there
        # Typed elsewhere: take the focus, or Escape would not reach the entry
        search_entry.connect("search-started", lambda entry: entry.grab_focus())
        self._sidebar_list.connect("row-selected", self._on_category_selected)
        self._sidebar_list.connect(  # narrow window: from the list of categories to the books
            "row-activated", lambda *_args: root_split.set_show_content(True)
        )
        if (first_row := self._sidebar_list.get_row_at_index(0)) is not None:
            self._sidebar_list.select_row(first_row)

        add_btn.connect("clicked", lambda _btn: self.open_import_dialog())
        empty_add_btn.connect("clicked", lambda _btn: self.open_import_dialog())
        empty_folder_btn.connect("clicked", lambda _btn: self.open_folder_dialog())

        for name, callback in (
            ("add-books", self.open_import_dialog),
            ("add-folder", self.open_folder_dialog),
            ("search", self._search_entry.grab_focus),
            ("save-details", self._save_details),
            ("preferences", self.open_preferences),
            ("shortcuts", self.open_shortcuts),
            ("about", self.open_about),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _param, cb=callback: cb())
            self.add_action(action)

        self._filter_model.connect("items-changed", lambda *_args: self._update_view())
        self._set_list_view(self._list_view, save=False)
        self.store.connect("items-changed", lambda *_args: self._schedule_regroup())
        self._open_library(config.library_path)

        if is_first_run:
            GLib.idle_add(self._first_run_prompt)

    def _add_breakpoints(self) -> None:
        """Narrower: details slide over the books; narrower still: categories on their own page."""
        medium = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 860sp"))
        small = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 620sp"))
        for point in (medium, small):  # only the last one that fits applies
            point.add_setter(self._overlay_split, "collapsed", True)
            self.add_breakpoint(point)
        small.add_setter(self._root_split, "collapsed", True)
        small.add_setter(self._search_entry, "width-request", 100)

    def _build_sidebar(self) -> Adw.NavigationPage:
        sidebar_view = Adw.ToolbarView()
        sidebar_view.add_top_bar(Adw.HeaderBar(show_end_title_buttons=False))
        self._sidebar_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.SINGLE, css_classes=["navigation-sidebar"]
        )
        for title, icon in CATEGORIES:
            row = Adw.ActionRow(title=title, activatable=True)
            row.add_prefix(Gtk.Image(icon_name=icon))
            self._sidebar_list.append(row)
        sidebar_view.set_content(
            Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=self._sidebar_list)
        )
        return Adw.NavigationPage(title="Glafka", child=sidebar_view)

    # Model callbacks

    def _filter_func(self, item: BookObject, *_args: object) -> bool:
        book = item.book
        if self._search_text and not matches(
            self._search_text, book.title, book.author, book.series
        ):
            return False
        if self._category == "On Reader":
            return book.id in self._on_reader_ids
        return True

    def _sort_func(self, a: BookObject, b: BookObject, *_args: object) -> int:
        x, y = a.book, b.book
        match self._category:
            case "Recently Added":
                return _cmp(y.created_at, x.created_at)
            case _:
                key, reverse = sort_key(self._sort)
                order = _cmp(key(x), key(y))
                return -order if reverse else order

    def _book_factory(self, build: BuildWidget) -> Gtk.SignalListItemFactory:
        """Tiles or rows for the flat views; each redraws itself when its book changes."""
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_factory_setup)
        factory.connect("bind", self._on_factory_bind, build)
        factory.connect("unbind", self._on_factory_unbind)
        return factory

    def _on_factory_setup(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        item.set_child(Gtk.Box(orientation=Gtk.Orientation.VERTICAL))

    def _on_factory_bind(
        self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem, build: BuildWidget
    ) -> None:
        book_obj = item.get_item()
        holder = item.get_child()
        _fill(holder, book_obj, build)
        item.set_accessible_label(f"{book_obj.book.title}, {book_obj.book.author}")
        handler_id = book_obj.connect("changed", lambda obj: _fill(holder, obj, build))
        self._card_handlers[item] = (book_obj, handler_id)

    def _on_factory_unbind(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        entry = self._card_handlers.pop(item, None)
        if entry is not None:
            book_obj, handler_id = entry
            book_obj.disconnect(handler_id)

    # UI events

    def _on_selection_changed(self, selection: Gtk.SingleSelection, _pspec: object) -> None:
        item = selection.get_selected_item()
        self._show_in_pane(item)
        self._overlay_split.set_show_sidebar(item is not None)

    def _on_details_visibility_changed(self, split: Adw.OverlaySplitView, _pspec: object) -> None:
        if not split.get_show_sidebar():
            # However the pane closed (button, click outside), unselect: the same tile can reopen it
            self._selection.set_selected(Gtk.INVALID_LIST_POSITION)
            self._show_in_pane(None)  # grouped views have no selection; edits must not get lost

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_text = entry.get_text()
        self._filter.changed(Gtk.FilterChange.DIFFERENT)
        self._schedule_regroup()
        self._refresh_history()
        self._update_view()  # still nothing found: the list doesn't change, the page's text does

    def _on_search_stopped(self, entry: Gtk.SearchEntry) -> None:
        entry.set_text("")
        self._view_stack.child_focus(Gtk.DirectionType.TAB_FORWARD)

    def _on_category_selected(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        # Resizing the window can select the same row again: that must not close the details
        if isinstance(row, Adw.ActionRow) and row.get_title() != self._category:
            self._category = row.get_title()
            self._update_sort_button()
            self._view_button.set_sensitive(self._category != "History")  # no grid/list there
            self._refresh_history()
            self._overlay_split.set_show_sidebar(False)  # the shown book may not be in this view
            self._filter.changed(Gtk.FilterChange.DIFFERENT)
            self._sorter.changed(Gtk.SorterChange.DIFFERENT)
            self._regroup()

    # Sort menu

    def _build_sort_menu(self) -> Gio.Menu:
        by, descending = next(k for k, v in SORTS.items() if v is self._sort)
        self._sort_by = Gio.SimpleAction.new_stateful(
            "sort-by", GLib.VariantType.new("s"), GLib.Variant.new_string(by)
        )
        self._sort_order = Gio.SimpleAction.new_stateful(
            "sort-order",
            GLib.VariantType.new("s"),
            GLib.Variant.new_string("desc" if descending else "asc"),
        )
        for action in (self._sort_by, self._sort_order):
            action.connect("change-state", self._on_sort_changed)
            self.add_action(action)

        by_section = Gio.Menu()
        by_section.append("Title", "win.sort-by::title")
        by_section.append("Author", "win.sort-by::author")
        by_section.append("Date Added", "win.sort-by::date")
        order_section = Gio.Menu()
        order_section.append("Ascending", "win.sort-order::asc")
        order_section.append("Descending", "win.sort-order::desc")
        menu = Gio.Menu()
        menu.append_section("Sort By", by_section)
        menu.append_section(None, order_section)
        return menu

    def _on_sort_changed(self, action: Gio.SimpleAction, value: GLib.Variant) -> None:
        action.set_state(value)
        by = self._sort_by.get_state().get_string()
        descending = self._sort_order.get_state().get_string() == "desc"
        self._sort = SORTS[(by, descending)]
        self._update_sort_button()
        self._sorter.changed(Gtk.SorterChange.DIFFERENT)
        self._schedule_regroup()
        config = AppConfig.load()
        config.sort = self._sort
        try:
            config.save()
        except OSError as e:
            log.warning("Could not save the sort order: %s", e)

    def _set_list_view(self, list_view: bool, save: bool = True) -> None:
        self._list_view = list_view
        self._group_view.set_list_mode(list_view)
        self._view_button.set_icon_name("view-grid-symbolic" if list_view else "view-list-symbolic")
        self._view_button.set_tooltip_text("Grid View" if list_view else "List View")
        self._update_view()
        if not save:
            return
        config = AppConfig.load()
        config.list_view = list_view
        try:
            config.save()
        except OSError as e:
            log.warning("Could not save the view mode: %s", e)

    def _update_sort_button(self) -> None:
        fixed = FIXED_ORDER.get(self._category)
        descending = self._sort_order.get_state().get_string() == "desc"
        self._sort_button.set_icon_name(
            "view-sort-descending-symbolic" if descending else "view-sort-ascending-symbolic"
        )
        self._sort_button.set_sensitive(fixed is None)
        self._sort_button.set_tooltip_text(fixed or "Sort")

    # Grouped categories

    def _schedule_regroup(self) -> None:
        """Coalesce bursts (an import adds books one by one) into one rebuild."""
        if self._category in GROUPED_CATEGORIES and not self._regroup_pending:
            self._regroup_pending = True
            GLib.idle_add(self._regroup)

    def _regroup(self) -> bool:
        self._regroup_pending = False
        group_by = GROUPED_CATEGORIES.get(self._category)
        if group_by is not None:
            objects = [self.store.get_item(i) for i in range(self.store.get_n_items())]
            visible = {o.book.id: o for o in objects if self._filter_func(o)}
            groups = group_books([o.book for o in visible.values()], group_by, self._sort)
            self._group_view.set_groups(
                [(g.name, [visible[b.id] for b in g.books]) for g in groups]
            )
        self._update_view()
        return GLib.SOURCE_REMOVE

    def _show_details(self, book_obj: BookObject) -> None:
        self._show_in_pane(book_obj)
        self._overlay_split.set_show_sidebar(True)

    def _show_in_pane(self, book_obj: BookObject | None) -> None:
        shown = self._details.current_book
        same = shown is not None and book_obj is not None and shown.book.id == book_obj.book.id
        typed = self._details.edits() if same and self._details.has_unsaved_edits() else None
        if typed is None or shown is not book_obj:
            self._details.set_book(book_obj)
        if typed is not None and shown is not book_obj:  # another object for the same book
            self._details.restore(typed)
        if book_obj is not None and (left := self._unsaved.pop(book_obj.book.id, None)):
            edits, toast = left
            toast.dismiss()
            self._details.restore(edits)
        self._update_reader_status()

    def _keep_unsaved(self, edits: Edits, reason: str = "") -> None:
        """Another book was opened over unsaved edits: offer to save them, or to go back."""

        def save() -> None:
            if failed := self._try_save(edits):  # e.g. a series index taken: offer them again
                self._keep_unsaved(edits, failed)

        def dismissed(toast: Adw.Toast) -> None:
            if self._unsaved.get(edits.book_id, (None, None))[1] is toast:
                del self._unsaved[edits.book_id]

        text = f"Unsaved changes to '{edits.title}'"
        toast = self._action_toast(f"{text}: {reason}" if reason else text, "Save", save)
        toast.connect("dismissed", dismissed)
        self._unsaved[edits.book_id] = (edits, toast)

    def _save_edits(self, edits: Edits) -> bool:
        reason = self._try_save(edits)
        if reason:
            self.toast(f"Failed to save: {reason}")
        return not reason

    def _try_save(self, edits: Edits) -> str:
        """Why it failed; "" when saved."""
        if self.library is None:
            return "no library is open"
        try:
            self.library.update_metadata(*edits)
        except RECOVERABLE_ERRORS as e:
            log.error("Failed to update metadata: %s", e)
            return str(e) or type(e).__name__

        updated = self.library.get_book_by_id(edits.book_id)
        if updated is not None:
            self._refresh_book(updated)
        self.toast(f"Saved changes for '{edits.title}'")
        self._sync_files(edits.book_id)
        return ""

    def _sync_files(self, book_id: str) -> None:
        """Write the saved metadata into the book's files and rename its folder, on the worker.

        May run seconds later (behind an import); only problems are reported.
        """
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.sync_files(book_id)],
            on_item=lambda sync: self._on_files_synced(job, sync),
            on_done=lambda error: self._on_sync_failed(job, error) if error else None,
            must_finish=True,  # saved is saved, also when the window closes right after
        )

    def _on_files_synced(self, job: Job, sync: FileSync) -> None:
        if not self._is_current(job):
            return
        if sync.book is not None:
            self._refresh_book(sync.book)  # new paths after a rename, new size after a rewrite
        if sync.problems:
            title = sync.book.title if sync.book else "the book"
            self.toast(f"Saved '{title}', but: {'; '.join(sync.problems)}")

    def _on_sync_failed(self, job: Job, error: Exception) -> None:
        if self._is_current(job):
            self.toast(f"Saved, but updating the book's files failed: {error}")

    def _confirm_reload(self, book_id: str) -> None:
        position = self._store_position(book_id)
        if position is None or self.library is None:
            return
        book = self.store.get_item(position).book
        source = next((f for fmt in ("epub", "pdf") for f in book.files if f.format == fmt), None)
        if source is None:
            self.toast("Glafka can only read details from EPUB and PDF files")
            return
        dialog = Adw.AlertDialog(
            heading=f"Reload “{book.title}” from Its File?",
            body=(
                f"What the {source.format.upper()} file says replaces the title, author, series, "
                "description, tags and cover shown here. Details the file doesn't have stay. "
                "Unsaved changes in the details pane are lost."
            ),
            default_response="cancel",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("reload", "Reload")
        dialog.set_response_appearance("reload", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect(
            "response",
            lambda _d, response: self._reload_book(book_id) if response == "reload" else None,
        )
        dialog.present(self)

    def _reload_book(self, book_id: str) -> None:
        """Read the book's details from its file, on the worker (PDF covers take a moment)."""
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.reload_metadata(book_id)],
            on_item=lambda sync: self._on_reloaded(job, sync),
            on_done=lambda error: self._on_reload_failed(job, error) if error else None,
        )

    def _on_reloaded(self, job: Job, sync: FileSync) -> None:
        if not self._is_current(job) or sync.book is None:
            return
        shown = self._details.current_book
        if shown is not None and shown.book.id == sync.book.id:
            # Before the grid: a search may not match the new title, which closes the pane
            shown.update(sync.book)  # grouped views may show another object for the same book
            self._details.set_book(shown)  # a reload refills every field, not just the cover
        self._refresh_book(sync.book)
        self._update_reader_status()
        text = f"Reloaded '{sync.book.title}' from its file"
        self.toast(f"{text}, but: {'; '.join(sync.problems)}" if sync.problems else text)

    def _on_reload_failed(self, job: Job, error: Exception) -> None:
        if self._is_current(job):
            self.toast(f"Could not reload the details: {error}")

    def _store_position(self, book_id: str) -> int | None:
        for i in range(self.store.get_n_items()):
            if self.store.get_item(i).book.id == book_id:
                return i
        return None

    def _confirm_delete(self, book_id: str) -> None:
        position = self._store_position(book_id)
        if position is None:
            return
        book = self.store.get_item(position).book
        formats = ", ".join(f.format.upper() for f in book.files) or "no files"
        to_trash = all(can_trash(p) for f in book.files if (p := Path(f.file_path)).exists())
        dialog = Adw.AlertDialog(
            heading=f"Delete “{book.title}”?",
            body=(
                f"Its files ({formats}) and cover go to the Trash."
                if to_trash
                else f"Its files ({formats}) and cover are deleted permanently: "
                "the library's drive has no Trash."
            ),
            default_response="cancel",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect(
            "response",
            lambda _d, response: (
                self._delete_book(book_id, to_trash) if response == "delete" else None
            ),
        )
        dialog.present(self)

    def _delete_book(self, book_id: str, to_trash: bool) -> None:
        if self.library is None:
            return
        position = self._store_position(book_id)
        title = self.store.get_item(position).book.title if position is not None else book_id
        try:
            leftovers = self.library.delete_book(
                book_id, move_to_trash if to_trash else Path.unlink
            )
        except RECOVERABLE_ERRORS as e:
            log.error("Failed to delete %s: %s", book_id, e)
            self.toast(f"Could not delete '{title}': {e}")
            return
        shown = self._details.current_book
        if shown is not None and shown.book.id == book_id:
            self._details.discard_edits()
            self._overlay_split.set_show_sidebar(False)  # grouped views have no selection to drop
        if position is not None:
            self.store.remove(position)
        self._refresh_history()  # its entries stay, without a link to the book
        if leftovers:
            names = ", ".join(p.name for p in leftovers)
            self.toast(f"Deleted '{title}', but could not remove: {names}")
        else:
            self.toast(f"Deleted '{title}'")

    def _refresh_book(self, book: Book) -> None:
        """Show new data for a book already in the grid (redraws its tile, re-sorts)."""
        for i in range(self.store.get_n_items()):
            book_obj = self.store.get_item(i)
            if book_obj.book.id == book.id:
                book_obj.update(book)
                # Same object: no redraw, but filter/sort re-evaluate the item
                self.store.splice(i, 1, [book_obj])
                return

    # Actions

    def toast(self, text: str) -> None:
        toast = Adw.Toast(title=text, use_markup=False)
        if self._lasting_toasts:  # else it waits, maybe for ever; the lasting one comes back
            toast.set_priority(Adw.ToastPriority.HIGH)
        self.toast_overlay.add_toast(toast)

    def reload_books(self) -> None:
        if self.library is None:
            return
        try:
            books = self.library.get_books(BookFilter(), BookSort.TITLE_ASC)
        except RECOVERABLE_ERRORS as e:
            log.error("Failed to load books: %s", e)
            self._error = ("Could Not Load Books", f"{self.library.root_dir}\n\n{e}")
            books = []
        else:
            self._error = None
        self._load_badges()
        badges = self._badges
        self.store.splice(
            0, self.store.get_n_items(), [BookObject(b, badges.get(b.id)) for b in books]
        )
        self._update_view()

    def _update_view(self) -> None:
        """Error page, empty state or grid, from the current state."""
        if self._error is not None:
            title, detail = self._error
            self._error_page.set_title(title)
            self._error_page.set_description(GLib.markup_escape_text(detail))
            page = "error"
        elif self._category == "History":
            page = "history"  # history outlives books: shown even with an empty library
        elif self.store.get_n_items() == 0:
            page = "empty"
        elif self._category in GROUPED_CATEGORIES:
            page = "groups" if self._group_view.has_groups() else "no-results"
        else:
            flat = "list" if self._list_view else "grid"
            page = flat if self._filter_model.get_n_items() else "no-results"
        if page == "no-results":
            self._describe_no_results()
        self._view_stack.set_visible_child_name(page)
        for button in self._add_buttons:
            button.set_sensitive(self.library is not None)

    def _describe_no_results(self) -> None:
        page = self._no_results_page
        page.set_icon_name("edit-find-symbolic")
        query = self._search_text.strip()
        if query:
            page.set_title(f"No Results for “{query}”")
            page.set_description("Try another title, author or series, or fewer words.")
        elif self._category in EMPTY_CATEGORIES:
            title, description = EMPTY_CATEGORIES[self._category]
            page.set_icon_name(dict(CATEGORIES)[self._category])
            page.set_title(title)
            page.set_description(description)
        elif self._category == "On Reader":
            has_usb = any(d.kind == "usb" for d in self._destinations)
            page.set_icon_name("media-removable-symbolic")
            page.set_title("No Books on Your Reader")
            page.set_description(
                "Plug in your reader to check which of your books are on it."
                if has_usb
                else "Add your reader in Preferences, Sending, then plug it in."
            )
        else:
            page.set_title("No Books Here")
            page.set_description(None)

    def _save_details(self) -> None:
        if self._overlay_split.get_show_sidebar():
            self._details.save()

    # Covers

    def _choose_cover(self, book_id: str) -> None:
        images = Gtk.FileFilter(name="Images")
        images.add_pixbuf_formats()  # exactly what GdkPixbuf can read here (JPEG, PNG, WebP, ...)
        filters = Gio.ListStore(item_type=Gtk.FileFilter)
        filters.append(images)
        dialog = Gtk.FileDialog(title="Choose a Cover Image", filters=filters)

        def chosen(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                file = dialog.open_finish(result)
            except GLib.Error:
                return  # cancelled
            if file is not None and file.get_path():
                self._set_cover(book_id, file.get_path())

        dialog.open(self, None, chosen)

    def _set_cover(self, book_id: str, path: str) -> None:
        """Decoding a big photo takes a moment: on the worker, then back here to ask or apply."""
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda _library: [cover_image.load(path)],
            on_item=lambda pixbuf: self._on_cover_loaded(job, book_id, pixbuf),
            on_done=lambda error: self._on_image_failed(job, error) if error else None,
        )

    def _on_cover_loaded(self, job: Job, book_id: str, pixbuf: GdkPixbuf.Pixbuf) -> None:
        if not self._is_current(job):
            return
        if cover_image.is_wide(pixbuf):
            self._ask_how_to_fit(book_id, pixbuf)
        else:
            self._apply_cover(book_id, lambda: pixbuf)

    def _on_image_failed(self, job: Job, error: Exception) -> None:
        if self._is_current(job):
            self.toast(f"Could not use that image: {error}")

    def _ask_how_to_fit(self, book_id: str, pixbuf: GdkPixbuf.Pixbuf) -> None:
        """A wide image: crop it, fit it on a book-shaped cover, or keep it, with previews."""
        small = cover_image.fit_height(pixbuf, 360)  # previews only; the full one comes later
        previews = Gtk.Box(spacing=18, halign=Gtk.Align.CENTER)
        for label, preview in (("Crop", cover_image.crop(small)), ("Fit", cover_image.fit(small))):
            texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(cover_image.preview_png(preview)))
            column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            column.append(Gtk.Picture(paintable=texture, can_shrink=False, css_classes=["card"]))
            column.append(Gtk.Label(label=label, css_classes=["caption"]))
            previews.append(column)
        dialog = Adw.AlertDialog(
            heading="Wide Image",
            body="Book covers are taller than they are wide. How should this image fit?",
            extra_child=previews,
            default_response="fit",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("as-is", "Use as Is")
        dialog.add_response("crop", "Crop")
        dialog.add_response("fit", "Fit")
        dialog.set_response_appearance("fit", Adw.ResponseAppearance.SUGGESTED)
        makers = {
            "as-is": lambda: pixbuf,
            "crop": lambda: cover_image.crop(pixbuf),
            "fit": lambda: cover_image.fit(pixbuf),
        }

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response in makers:
                self._apply_cover(book_id, makers[response])

        dialog.connect("response", on_response)
        dialog.present(self)

    def _use_generated_cover(self, book_id: str) -> None:
        """The generated cover as an image, so the reader shows it; later edits don't follow."""
        position = self._store_position(book_id)
        if position is None:
            return
        book = self.store.get_item(position).book
        shown = self._details.current_book
        if (
            shown is not None
            and shown.book.id == book_id
            and (
                self._details.title_entry.get_text().strip() != book.title
                or self._details.author_entry.get_text().strip() != book.author
            )
        ):
            self.toast("Save your changes first: the cover shows the saved title and author")
            return
        family = cover_image.ui_font()  # GTK settings: main thread only
        self._apply_cover(book_id, lambda: cover_image.generated(book, family))

    def _apply_cover(self, book_id: str, make: Callable[[], GdkPixbuf.Pixbuf]) -> None:
        """`make` runs on the worker: cropping, drawing and encoding never block the window."""
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.set_cover(book_id, cover_image.LazyCovers(make()))],
            on_item=lambda sync: self._on_cover_set(job, sync),
            on_done=lambda error: self._on_cover_failed(job, error) if error else None,
            must_finish=True,
        )

    def _on_cover_set(self, job: Job, sync: FileSync) -> None:
        if not self._is_current(job) or sync.book is None:
            return
        self._refresh_book(sync.book)  # tile and details pane follow "changed"
        text = f"New cover for '{sync.book.title}'"
        self.toast(f"{text}, but: {'; '.join(sync.problems)}" if sync.problems else text)

    def _on_cover_failed(self, job: Job, error: Exception) -> None:
        if self._is_current(job):
            self.toast(f"Could not set the cover: {error}")

    def _remove_cover(self, book_id: str) -> None:
        """On the worker, like Set Cover and file syncs: they run in the order asked."""
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.remove_cover(book_id)],
            on_item=lambda book: self._on_cover_removed(job, book),
            on_done=lambda error: self._on_remove_failed(job, error) if error else None,
            must_finish=True,  # as Set Cover: else the cover set before it comes back
        )

    def _on_remove_failed(self, job: Job, error: Exception) -> None:
        if self._is_current(job):
            self.toast(f"Could not remove the cover: {error}")

    def _on_cover_removed(self, job: Job, book: Book) -> None:
        if self._is_current(job):
            self._refresh_book(book)
            self.toast(f"'{book.title}' has a generated cover now")

    def open_import_dialog(self) -> None:
        ebook_filter = Gtk.FileFilter(name="Ebooks")
        for extension in FILE_EXTENSIONS:
            ebook_filter.add_suffix(extension)  # in capitals too, unlike a pattern
        filters = Gio.ListStore(item_type=Gtk.FileFilter)
        filters.append(ebook_filter)
        dialog = Gtk.FileDialog(title="Select Ebooks", filters=filters)
        dialog.open_multiple(self, None, self._on_import_files_chosen)

    def _on_import_files_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # cancelled
        paths = [Path(p) for i in range(files.get_n_items()) if (p := files.get_item(i).get_path())]
        self.import_paths(paths)

    def open_folder_dialog(self) -> None:
        dialog = Gtk.FileDialog(title="Select Folders or a Calibre Library")
        dialog.select_multiple_folders(self, None, self._on_folders_chosen)

    def _on_folders_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            folders = dialog.select_multiple_folders_finish(result)
        except GLib.Error:
            return  # cancelled
        paths = [
            Path(p) for i in range(folders.get_n_items()) if (p := folders.get_item(i).get_path())
        ]
        self.import_paths(paths)

    def _on_drop(self, _target: Gtk.DropTarget, files: Gdk.FileList, _x: float, _y: float) -> bool:
        paths = [Path(p) for f in files.get_files() if (p := f.get_path())]
        if self.library is None or not paths:
            return False
        self.import_paths(paths)
        return True

    def import_paths(self, paths: list[Path]) -> None:
        """Import files and folders on the worker: first find the ebooks, then import them."""
        if self.library is None or not paths:
            return
        if self._import_job is not None or self._import_asking:
            self.toast("Wait for the current import to finish")
            return
        plans: list[ImportPlan] = []
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.plan_import(paths)],
            on_item=plans.append,
            on_done=lambda error: self._on_scan_done(job, plans, error),
        )
        self._import_job = job
        self._progress.show_message("Looking for ebooks…")

    def _on_scan_done(self, job: Job, plans: list[ImportPlan], error: Exception | None) -> None:
        if self._import_job is job:
            self._import_job = None
        if self._closing:
            return
        if not self._is_current(job) or job.cancelled or error is not None or not plans:
            self._progress.hide()
            if error is not None:
                self.toast(f"Could not look for ebooks: {error}")
            return
        plan = plans[0]
        if not plan.items:
            self._progress.hide()
            self.toast("No ebooks found")
            return
        if plan.slow:
            self._progress.hide()
            self._import_asking = True
            self._ask_optimize(plan)
            return
        self._start_import(plan)

    def _ask_optimize(self, plan: ImportPlan) -> None:
        """Say which books will be optimized before anything is imported."""
        slow = len(plan.slow)
        names = [p.stem if p.is_file() else p.name for p in plan.slow[:5]]
        listing = "\n".join(f"• {name}" for name in names)
        if slow > len(names):
            listing += f"\n…and {slow - len(names)} more"
        if slow == 1:
            heading = "Optimize for E-Readers?"
            body = (
                "This book opens slowly on e-readers. Glafka can fix the copy in your library. "
                "Your original file is not changed."
            )
        else:
            heading = f"Optimize {slow} Books for E-Readers?"
            body = (
                "These open slowly on e-readers. Glafka can fix the copies in your library. "
                "Your original files are not changed."
            )
        if len(plan.items) > 1:  # say which, when there are others
            body += f"\n\n{listing}"
        dialog = Adw.AlertDialog(
            heading=heading,
            body=body,
            default_response="optimize",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("plain", "Don't Optimize")  # still imports
        dialog.add_response("optimize", "Optimize")
        dialog.set_response_appearance("optimize", Adw.ResponseAppearance.SUGGESTED)

        root = self.library.root_dir if self.library is not None else None

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            self._import_asking = False
            # into the library it was planned for, not one opened meanwhile
            if response != "cancel" and self.library is not None and self.library.root_dir == root:
                self._start_import(plan, optimize=response == "optimize")

        dialog.connect("response", on_response)
        dialog.present(self)

    def _start_import(self, plan: ImportPlan, optimize: bool = False) -> None:
        """Tiles appear as each item finishes, then one summary toast."""
        assert self.library is not None
        items = plan.items
        tally = ImportTally(total=len(items))
        remove_original = move_to_trash if AppConfig.load().move_imported_files else None
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: library.run_import(plan, remove_original, optimize),
            on_item=lambda outcome: self._on_import_item(job, items, tally, outcome),
            on_done=lambda error: self._on_import_done(job, tally, error),
        )
        self._import_job = job
        self._progress.show(0, len(items), items[0].name)

    def _on_import_item(
        self, job: Job, items: list[Path], tally: ImportTally, outcome: ItemOutcome
    ) -> None:
        if not self._is_current(job):
            return  # window closing, or another library opened since the job started
        tally.add(outcome)
        for result in outcome.results:
            if result.status is ImportStatus.IMPORTED:
                self.store.append(BookObject(result.book))
            elif result.status is ImportStatus.FORMAT_ADDED:
                self._refresh_book(result.book)  # same book: update its tile, don't add one
        if tally.done < tally.total and not job.cancelled:
            self._progress.show(tally.done, tally.total, items[tally.done].name)

    def _on_import_done(self, job: Job, tally: ImportTally, error: Exception | None) -> None:
        if self._import_job is job:
            self._import_job = None
        if self._closing:
            return
        self._progress.hide()
        self._slow_sizes.clear()  # files found uncuttable while importing
        if not self._is_current(job) or not (summary := tally.summary(job.cancelled, error)):
            return
        if tally.has_details():
            self._action_toast(
                summary,
                "Details",
                lambda: show_import_report(self, tally),
                stays=tally.has_problems(),
            )
        else:
            self.toast(summary)

    def _is_current(self, job: Job) -> bool:
        return not self._closing and self.library is not None and self.library.root_dir == job.root

    def _cancel_import(self) -> None:
        if self._import_job is not None:
            self._import_job.cancel()

    def _on_close_request(self, _window: Adw.ApplicationWindow) -> bool:
        return not self._ready_to_close()  # True: stay open

    def request_close(self) -> None:
        """Quit. Not close(): with a dialog open, that only closes the dialog."""
        if self._ready_to_close():
            self.destroy()

    def _ready_to_close(self) -> bool:
        """Stops the background work, unless there are edits to ask about first."""
        unsaved = [edits for edits, _toast in self._unsaved.values()]
        if self._details.has_unsaved_edits():
            unsaved.append(self._details.edits())
        if unsaved:
            self._ask_before_closing(unsaved)
            return False
        self._stop_work()
        return True

    def _stop_work(self) -> None:
        self._closing = True
        self._save_window_state()
        self.worker.shutdown()  # current file finishes; nothing after it
        thumbnails().shutdown()

    def _ask_before_closing(self, unsaved: list[Edits]) -> None:
        if self._asking_to_close:
            return
        self._asking_to_close = True
        titles = ", ".join(f"“{e.title}”" for e in unsaved)
        dialog = Adw.AlertDialog(
            heading="Save Changes?",
            body=f"The details of {titles} have changes that are not saved.",
            default_response="save",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("discard", "Discard")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            self._asking_to_close = False
            if response == "cancel":
                return
            if response == "save" and not all([self._save_edits(e) for e in unsaved]):
                return  # a toast says what is wrong
            self._forget_edits()
            self._stop_work()  # answered: never ask again
            self.destroy()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _forget_edits(self) -> None:
        self._details.discard_edits()
        for _edits, toast in list(self._unsaved.values()):
            toast.dismiss()
        self._unsaved.clear()

    def _save_window_state(self) -> None:
        if AppConfig.is_damaged():
            return  # not worth replacing it: the user may be about to repair it
        config = AppConfig.load()
        config.maximized = self.is_maximized()
        config.window_size = self.get_default_size()  # the size it has when not maximized
        try:
            config.save()
        except OSError as e:
            log.warning("Could not save the window size: %s", e)

    def open_shortcuts(self) -> None:
        if shortcuts.available():
            shortcuts.show_shortcuts(self)

    def open_preferences(self) -> None:
        destinations = None
        if self.library is not None:
            destinations = DestinationSettings(
                get=self.library.get_destinations,
                add=self._add_destination,
                update=self._update_destination,
                remove=self._remove_destination,
                drives=self.drive_monitor.removable_drives,
            )
        show_preferences_dialog(self, self._switch_library, destinations)

    # Destinations

    def _load_destinations(self) -> None:
        destinations: list[Destination] = []
        if self.library is not None:
            try:
                destinations = self.library.get_destinations()
            except RECOVERABLE_ERRORS as e:
                log.warning("Could not load destinations: %s", e)
        self._destinations = destinations
        self.drive_monitor.set_destinations(destinations)

    def _add_destination(self, destination: Destination) -> None:
        if self.library is not None:
            self.library.add_destination(destination)
            self._load_destinations()

    def _update_destination(self, destination: Destination) -> None:
        if self.library is not None:
            self.library.update_destination(destination)
            self._load_destinations()  # buttons in the details pane show the new name

    def _remove_destination(self, destination_id: str) -> None:
        if self.library is not None:
            self.library.delete_destination(destination_id)
            self._load_destinations()
            self._refresh_on_reader()  # its badges went with it

    def _on_destinations_changed(self) -> None:
        """Drives come and go (signals arrive in bursts); scan each reader once per plug-in."""
        connected = self.drive_monitor.connected()
        email = [r for r in self._destinations if r.kind == "email"]
        self._details.set_send_targets([c.destination for c in connected] + email)
        for drive in connected:
            if drive.destination.id not in self._scanned_mounts:
                self._scan(drive.destination, drive.root)
        self._scanned_mounts = {c.destination.id for c in connected}
        self._update_reader_status()

    # What is on the readers

    def _scan(self, destination: Destination, root: Path) -> None:
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.scan_device(destination, root)],
            on_item=lambda result: self._on_scanned(job, destination, result),
            on_done=lambda error: self._on_reader_job_done(job, destination, error),
        )
        self._pending_sends.add(job)  # Eject waits for it

    def _on_scanned(self, job: Job, destination: Destination, result: ScanResult) -> None:
        if not self._is_current(job):
            return
        self._load_destinations()  # its "last checked" changed
        self._refresh_on_reader()
        count = len(result.book_ids)
        found = f"{count} of your books are" if count != 1 else "1 of your books is"
        self.toast(
            f"Checked {destination.name}: {found if count else 'none of your books are'} on it"
        )

    def _on_reader_job_done(
        self, job: Job, destination: Destination, error: Exception | None
    ) -> None:
        self._pending_sends.discard(job)
        if error is not None and self._is_current(job):
            self.toast(f"Could not read {destination.name}: {error}")

    def _refresh_on_reader(self) -> None:
        """Badges, the On Reader list and the details pane, from the index."""
        if self.library is None or not self._load_badges():
            return
        for i in range(self.store.get_n_items()):
            book_obj = self.store.get_item(i)
            badge = self._badges.get(book_obj.book.id)
            if book_obj.badge is not badge:
                book_obj.badge = badge
                book_obj.emit("changed")  # flat views redraw the tile
        if self._category == "On Reader":
            self._filter.changed(Gtk.FilterChange.DIFFERENT)
        self._schedule_regroup()
        self._update_reader_status()
        self._refresh_history()

    def _load_badges(self) -> bool:
        try:
            self._on_reader_ids = self.library.books_on_readers()
            self._emails_pending = self.library.emails_pending()
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not load which books are on readers: %s", e)
            return False
        self._badges = {book_id: Badge.EMAILED for book_id, _ in self._emails_pending}
        self._badges.update(dict.fromkeys(self._on_reader_ids, Badge.READER))  # reader wins
        return True

    def _refresh_history(self) -> None:
        """Rebuild the History page, only while it is showing."""
        if self._category != "History" or self.library is None:
            return
        try:
            entries = self.library.history()
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not load the history: %s", e)
            return
        books = {
            o.book.id: o.book
            for o in (self.store.get_item(i) for i in range(self.store.get_n_items()))
        }
        self._history_view.set_entries(entries, books, self._destinations, self._search_text)

    def _open_book(self, book_id: str) -> None:
        position = self._store_position(book_id)
        if position is not None:
            self._show_details(self.store.get_item(position))

    def _update_reader_status(self) -> None:
        shown = self._details.current_book
        if shown is None or self.library is None:
            self._details.set_reader_status([])
            return
        book_id = shown.book.id
        try:
            copies = self.library.device_copies(book_id)
            history = self.library.history(book_id)
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not load where '%s' is: %s", shown.book.title, e)
            return
        connected = {c.destination.id for c in self.drive_monitor.connected()}
        rows = []
        for dest in self._destinations:
            if dest.kind == "usb":
                rows.append(_usb_status(dest, copies, dest.id in connected))
                continue
            sent = next(
                (
                    e
                    for e in history
                    if e.destination_id == dest.id and e.action == HistoryAction.SENT
                ),
                None,
            )
            if sent is not None:
                waiting = (
                    self._badges.get(book_id) is Badge.EMAILED
                    and (book_id, dest.id) in self._emails_pending
                )
                rows.append(
                    ReaderStatus(
                        dest.id,
                        f"Emailed to {dest.name}",
                        _when(sent.at) + (", not seen on a reader yet" if waiting else ""),
                        ("forget-email", "Mark as Removed") if waiting else None,
                        EMAILED_ICON if waiting else "mail-send-symbolic",  # as in History
                    )
                )
        self._details.set_reader_status(rows)
        self._details.set_history(
            [(describe(e)[0], details(e, with_date=True), describe(e)[1]) for e in history]
        )

    def _on_reader_action(self, book_id: str, destination_id: str, action: str) -> None:
        dest = next((d for d in self._destinations if d.id == destination_id), None)
        if self.library is None or dest is None:
            return
        if action == "forget":
            try:
                self.library.forget_device_copies(dest, book_id)
            except RECOVERABLE_ERRORS as e:
                self.toast(f"Could not change it: {e}")
                return
            self._refresh_on_reader()
            self.toast(f"Marked as removed from {dest.name}")
        elif action == "forget-email":
            try:
                self.library.forget_email(dest, book_id)
            except RECOVERABLE_ERRORS as e:
                self.toast(f"Could not change it: {e}")
                return
            self._refresh_on_reader()
            self.toast(f"No longer waiting for '{dest.name}' to deliver it")
        elif action == "delete":
            self._confirm_remove_from_reader(book_id, dest)

    def _confirm_remove_from_reader(self, book_id: str, dest: Destination) -> None:
        position = self._store_position(book_id)
        if position is None or self.library is None:
            return
        book = self.store.get_item(position).book
        paths = [c.path for c in self.library.device_copies(book_id) if c.destination_id == dest.id]
        inside = [p for p in paths if _in_books_folder(p, dest)]
        outside = [p for p in paths if not _in_books_folder(p, dest)]
        body = (
            f"Removes {', '.join(inside)} from {dest.name}. The book stays in your library. "
            "The reader may forget your reading position."
        )
        if outside:
            body += f" The copy in {', '.join(outside)} stays; delete it on the reader."
        dialog = Adw.AlertDialog(
            heading=f"Delete “{book.title}” from {dest.name}?",
            body=body,
            default_response="cancel",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect(
            "response",
            lambda _d, r: self._remove_from_reader(book, dest) if r == "delete" else None,
        )
        dialog.present(self)

    def _remove_from_reader(self, book: Book, dest: Destination) -> None:
        target = self.drive_monitor.find(dest.id)  # now: it may have been unplugged
        if self.library is None or target is None:
            self.toast(f"{dest.name} is not connected any more")
            return
        root = target.root
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.remove_from_device(book.id, dest, root)],
            on_item=lambda result: self._on_removed_from_reader(job, book, dest, result),
            on_done=lambda error: self._on_reader_job_done(job, dest, error),
        )
        self._pending_sends.add(job)

    def _on_removed_from_reader(
        self, job: Job, book: Book, dest: Destination, result: RemoveResult
    ) -> None:
        if not self._is_current(job):
            return
        self._refresh_on_reader()
        text = f"Deleted '{book.title}' from {dest.name}"
        if result.failed:
            text = f"Could not delete {', '.join(result.failed)} from {dest.name}"
        elif result.kept:
            text += f"; the copy in {', '.join(result.kept)} is still there"
        self.toast(text)

    # Files of a book

    def _on_file_action(self, book_id: str, fmt: str, action: str) -> None:
        position = self._store_position(book_id)
        if position is None:
            return
        book = self.store.get_item(position).book
        file = next((f for f in book.files if f.format == fmt), None)
        if file is None:
            return
        if action == "remove":
            self._confirm_remove_format(book, file)
            return
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(file.file_path))
        open_it, finish = (
            (launcher.launch, launcher.launch_finish)
            if action == "open"
            else (launcher.open_containing_folder, launcher.open_containing_folder_finish)
        )

        def done(_launcher: Gtk.FileLauncher, result: Gio.AsyncResult) -> None:
            try:
                finish(result)
            except GLib.Error as e:
                if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.toast(f"Could not open {Path(file.file_path).name}: {e.message}")

        open_it(self, None, done)

    def _confirm_remove_format(self, book: Book, file: BookFile) -> None:
        fmt = file.format.upper()
        to_trash = can_trash(Path(file.file_path))
        others = ", ".join(f.format.upper() for f in book.files if f is not file)
        dialog = Adw.AlertDialog(
            heading=f"Remove the {fmt} of “{book.title}”?",
            body=(
                (
                    "The file goes to the Trash. "
                    if to_trash
                    else "The file is deleted permanently. "
                )
                + f"The book stays, with its {others}."
            ),
            default_response="cancel",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response == "remove":
                self._remove_format(book.id, file.format, to_trash)

        dialog.connect("response", on_response)
        dialog.present(self)

    def _remove_format(self, book_id: str, fmt: str, to_trash: bool) -> None:
        """On the worker, in line with saves, which rewrite and move the same files."""
        if self.library is None:
            return
        remove = move_to_trash if to_trash else Path.unlink

        def removed(book: Book) -> None:
            if self._is_current(job):
                self._refresh_book(book)
                self.toast(f"Removed the {fmt.upper()} of '{book.title}'")

        def done(error: Exception | None) -> None:
            if error is not None and self._is_current(job):
                self.toast(str(error))

        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.remove_format(book_id, fmt, remove)],
            on_item=removed,
            on_done=done,
            must_finish=True,  # confirmed by the user
        )

    def _convert(self, book_id: str, then: Callable[[], None] | None = None) -> None:
        """An EPUB from the book's text file or PDF, on the worker (a long PDF takes a while);
        `then` runs once it worked."""
        if self.library is None:
            return
        if book_id in self._converting:
            if then is not None:
                self._converting[book_id].append(then)
                self.toast("Sending it once the conversion is done")
            return
        book = self.library.get_book_by_id(book_id)
        if then is not None and book is not None and any(f.format == "epub" for f in book.files):
            then()  # converted since this was offered
            return
        self._converting[book_id] = [then] if then is not None else []
        self._details.refresh_files()
        if self._import_job is not None:
            self.toast("Converting once the import is done")

        def converted(result: Converted) -> None:
            waiting = self._converting.pop(book_id, [])
            if not self._is_current(job):
                return
            self._refresh_book(result.book)  # tile and details pane follow "changed"
            text = f"Converted '{result.book.title}' to EPUB"
            if result.missing_images:
                text += f"; {result.missing_images} image(s) could not be included"
            if waiting:
                self.toast(text)
                for action in waiting:
                    action()
            elif result.guessed:
                self._action_toast(
                    f"{text}. A PDF's layout is guessed, so have a look first",
                    "Open",
                    lambda: self._on_file_action(book_id, "epub", "open"),
                    stays=False,
                )
            else:
                self.toast(text)

        def done(error: Exception | None) -> None:
            self._converting.pop(book_id, None)
            self._details.refresh_files()
            if error is not None and self._is_current(job):
                self.toast(f"Could not convert: {error}")

        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.convert_book(book_id)],
            on_item=converted,
            on_done=done,
        )

    def _send(self, book_id: str, destination_id: str) -> None:
        """Send, after offering to optimize a book e-readers would open slowly."""
        if not self._warned_slow(book_id, destination_id):
            self._send_now(book_id, destination_id)

    def _warned_slow(self, book_id: str, destination_id: str) -> bool:
        """True if a slow EPUB is about to go: the dialog then decides what happens."""
        destination = next((d for d in self._destinations if d.id == destination_id), None)
        if self.library is None or destination is None:
            return False
        try:
            book = self.library.get_book_by_id(book_id)
            if book is None or self.library.sends_as_is(book_id):
                return False
            file = choose_format(book, destination)
            size = self._slow_size(file) if file else 0
            if not size:
                return False
            replaced = self.library.would_replace(book_id, destination)
        except RECOVERABLE_ERRORS as e:
            log.warning("Could not check whether '%s' opens slowly: %s", book_id, e)
            return False
        dialog = Adw.AlertDialog(
            heading="Optimize Before Sending?",
            body=(
                f"“{book.title}” opens slowly on e-readers. If you optimize it, the current file "
                "goes to the Trash"
                + (
                    f" and the copy on {destination.name} is replaced, which resets your "
                    "reading position"
                    if replaced
                    else ""
                )
                + "."
            ),
            default_response="optimize",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("as-is", "Send as Is")
        dialog.add_response("optimize", "Optimize and Send")
        dialog.set_response_appearance("optimize", Adw.ResponseAppearance.SUGGESTED)

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if self.library is None or response == "cancel":
                return
            if response == "optimize":
                self._optimize(
                    book_id,  # the dialog said the copy there is replaced: no second prompt
                    then=lambda: self._send_now(book_id, destination_id, replace=replaced),
                )
                return
            try:
                self.library.set_send_as_is(book_id)  # don't ask again for this book
            except RECOVERABLE_ERRORS as e:
                log.warning("Could not remember Send as Is for '%s': %s", book_id, e)
            self._send_now(book_id, destination_id)

        dialog.connect("response", on_response)
        dialog.present(self)
        return True

    def _slow_size(self, file: BookFile) -> int:
        if self.library is None:
            return 0
        key = (file.id, file.sha256)  # a new hash (sync, optimize) asks again
        if key not in self._slow_sizes:
            try:
                self._slow_sizes[key] = self.library.slow_size(file)
            except RECOVERABLE_ERRORS as e:
                log.warning("Could not check %s: %s", file.file_path, e)
                return 0
        return self._slow_sizes[key]

    def _confirm_optimize(self, book_id: str) -> None:
        position = self._store_position(book_id)
        if position is None:
            return
        dialog = Adw.AlertDialog(
            heading=f"Optimize “{self.store.get_item(position).book.title}”?",
            body="It will open faster on e-readers. The current file goes to the Trash.",
            default_response="optimize",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("optimize", "Optimize")
        dialog.set_response_appearance("optimize", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect(
            "response",
            lambda _d, response: self._optimize(book_id) if response == "optimize" else None,
        )
        dialog.present(self)

    def _optimize(self, book_id: str, then: Callable[[], None] | None = None) -> None:
        """On the worker, in line with saves and covers; `then` runs once it worked."""
        if self.library is None:
            return
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.optimize_book(book_id, move_to_trash)],
            on_item=lambda book: self._on_optimized(job, book, then),
            on_done=lambda error: (
                self._on_optimize_failed(job, error, book_id, then) if error else None
            ),
        )

    def _on_optimized(self, job: Job, book: Book, then: Callable[[], None] | None) -> None:
        if not self._is_current(job):
            return
        position = self._store_position(book.id)
        before = self.store.get_item(position).book.files if position is not None else []
        changed = [f.sha256 for f in before] != [f.sha256 for f in book.files]
        self._refresh_book(book)  # tile and details pane follow "changed"
        if then is not None:
            epub = next((f for f in book.files if f.format == "epub"), None)
            # nothing done and still slow: e.g. a click queued behind a failed one
            if not changed and epub is not None and oversized(Path(epub.file_path)):
                self.toast(f"Could not optimize '{book.title}'. Nothing was sent")
            else:
                then()
        elif changed:  # a second click queued behind the first finds nothing to do
            self.toast(f"Optimized '{book.title}' for e-readers; the previous file is in the Trash")

    def _on_optimize_failed(
        self, job: Job, error: Exception, book_id: str, then: Callable[[], None] | None
    ) -> None:
        if not self._is_current(job):
            return
        self._slow_sizes.clear()  # the file may now be known as uncuttable
        reason = str(error).rstrip(".")
        self.toast(f"Could not optimize: {reason}" + (". Nothing was sent" if then else ""))
        try:
            book = self.library.get_book_by_id(book_id)
        except RECOVERABLE_ERRORS:
            book = None
        if book is not None:
            self._refresh_book(book)  # a file found uncuttable drops its Optimize button

    def _send_now(self, book_id: str, destination_id: str, replace: bool = False) -> None:
        """Copy the book to a plugged-in reader, or email it, on the worker."""
        destination = next((r for r in self._destinations if r.id == destination_id), None)
        if destination is not None and destination.kind == "email":
            self._send_email(book_id, destination)
            return
        target = self.drive_monitor.find(destination_id)  # now: it may have been unplugged
        if self.library is None or target is None:
            self.toast("That reader is not connected any more")
            return
        destination, root = target.destination, target.root
        job = self.worker.submit(
            self.library.root_dir,
            lambda library: [library.send_to_usb(book_id, destination, root, replace)],
            on_item=lambda result: self._on_sent(job, destination, result),
            on_done=lambda error: self._on_send_failed(job, destination, error) if error else None,
        )
        self._pending_sends.add(job)

    def _send_email(self, book_id: str, destination: Destination) -> None:
        account = AppConfig.load().email_account
        if account is None:
            self._action_toast(
                "Set up a sending account to email books", "Preferences", self.open_preferences
            )
            return
        key = (book_id, destination.id)
        if key in self._emails_in_flight:
            self.toast(f"Already sending it to {destination.name}")  # each email is another copy
            return
        self._emails_in_flight.add(key)
        self.toast(f"Sending to {destination.name}…")

        def on_password(password: str | None, error: str | None) -> None:
            if self.library is None or self._closing or not password:
                self._emails_in_flight.discard(key)
                if error is not None:
                    self.toast(f"Could not read the keyring: {error}")
                elif not password and self.library is not None:
                    self._action_toast(
                        f"No app password for {account.address} (not saved, or keyring locked)",
                        "Preferences",
                        self.open_preferences,
                    )
                return

            def done(error: Exception | None) -> None:
                self._emails_in_flight.discard(key)
                if error is not None:
                    self._on_send_failed(job, destination, error)

            job = self.worker.submit(
                self.library.root_dir,
                lambda library: [library.send_by_email(book_id, destination, account, password)],
                on_item=lambda result: self._on_sent(job, destination, result),
                on_done=done,
            )

        lookup_password(account, on_password)

    def _on_sent(self, job: Job, destination: Destination, result: SendResult) -> None:
        self._pending_sends.discard(job)
        if not self._is_current(job):
            return
        title = result.book.title
        match result.status:
            case SendStatus.SENT | SendStatus.ALREADY_THERE:
                if destination.kind == "email":
                    self._refresh_on_reader()  # mail badge; also refreshes status and history
                    self.toast(f"Emailed '{title}' to {destination.name}")
                    return
                self._refresh_on_reader()
                text = (
                    f"Copied '{title}' to {destination.name}"
                    if result.status is SendStatus.SENT
                    else f"'{title}' is already on {destination.name}"
                )
                self._action_toast(text, "Eject", lambda: self._eject(destination))
            case SendStatus.DIFFERENT_COPY_THERE:
                self._action_toast(
                    f"{destination.name} already has a different copy of '{title}'",
                    "Replace",
                    lambda: self._send_now(result.book.id, destination.id, replace=True),
                )
            case SendStatus.NO_SUITABLE_FORMAT:
                has = ", ".join(f.format.upper() for f in result.book.files) or "no files"
                takes = ", ".join(f.upper() for f in destination.formats)
                text = f"{destination.name} takes {takes}; '{title}' is only available as {has}"
                if "epub" not in destination.formats or convertible_file(result.book) is None:
                    self.toast(text)
                    return
                book_id = result.book.id
                self._action_toast(
                    text,
                    "Convert and Send",
                    lambda: self._convert(
                        book_id, then=lambda: self._send_now(book_id, destination.id)
                    ),
                )

    def _on_send_failed(self, job: Job, destination: Destination, error: Exception) -> None:
        self._pending_sends.discard(job)
        if self._is_current(job):
            self.toast(f"Could not send to {destination.name}: {error}")

    def _eject(self, destination: Destination) -> None:
        if self._pending_sends:
            self.toast("Wait until Glafka has finished with the reader")
            return
        target = self.drive_monitor.find(destination.id)
        if target is None:
            self.toast(f"{destination.name} can be unplugged")
            return
        mount, operation = target.mount, Gtk.MountOperation(parent=self)

        def done(mount: Gio.Mount, result: Gio.AsyncResult) -> None:
            try:
                if mount.can_eject():
                    mount.eject_with_operation_finish(result)
                else:
                    mount.unmount_with_operation_finish(result)
            except GLib.Error as e:
                self.toast(f"Could not eject {destination.name}: {e.message}")
                return
            self.toast(f"{destination.name} can be unplugged")

        if mount.can_eject():
            mount.eject_with_operation(Gio.MountUnmountFlags.NONE, operation, None, done)
        else:
            mount.unmount_with_operation(Gio.MountUnmountFlags.NONE, operation, None, done)

    def _action_toast(
        self, text: str, label: str, action: Callable[[], object], stays: bool = True
    ) -> Adw.Toast:
        """Stays until dismissed: an offer like Replace must not vanish before it is read."""
        toast = Adw.Toast(
            title=text,
            use_markup=False,
            button_label=label,
            timeout=0 if stays else 8,
            priority=Adw.ToastPriority.HIGH,
        )
        toast.connect("button-clicked", lambda _t: action())
        if stays:
            self._lasting_toasts.add(toast)
            toast.connect("dismissed", self._lasting_toasts.discard)
        self.toast_overlay.add_toast(toast)
        return toast

    def _first_run_prompt(self) -> bool:
        self.open_preferences()
        return GLib.SOURCE_REMOVE

    def _open_library(self, path: Path) -> bool:
        """Make the library at `path` current. On failure the current one, if any, stays."""
        try:
            library = LibraryManager.open(path)
        except RECOVERABLE_ERRORS as e:
            log.error("Failed to open library at %s: %s", path, e)
            if self.library is None:
                self._error = ("Could Not Open Library", f"{path}\n\n{e}")
                self._update_view()
            else:
                self.toast(f"Could not open library at {path}: {e}")
            return False
        self._cancel_import()  # its results belong to the old library
        self._forget_edits()  # and so do edits not saved
        if self.library is not None:
            self.library.close()
        self.library = library
        self._scanned_mounts = set()  # the new library's readers get scanned too
        self.reload_books()
        self._load_destinations()
        self._refresh_history()
        if self._error is None:
            books = (self.store.get_item(i).book for i in range(self.store.get_n_items()))
            thumbnails().prune([Path(b.cover_path) for b in books if b.cover_path])
        return True

    def _switch_library(self, new_path: Path) -> bool:
        if not self._open_library(new_path):
            return False
        # Saved only after a successful open, so a bad choice can't break the next start
        config = AppConfig.load()
        config.library_path = new_path
        try:
            config.save()
        except OSError as e:
            self.toast(f"Library switched, but the setting could not be saved: {e}")
            return True
        self.toast(f"Library switched to {new_path}")
        return True

    def open_about(self) -> None:
        Adw.AboutDialog(
            application_name="Glafka",
            application_icon=APP_ID,
            developer_name="Evripidis Vakalis",
            version=__version__,
            comments="A lightweight, GNOME-native ebook library manager",
            website="https://github.com/evripidisvak/glafka",
            issue_url="https://github.com/evripidisvak/glafka/issues",
            license_type=Gtk.License.GPL_3_0,
        ).present(self)


def _when(moment: datetime) -> str:
    return moment.astimezone().strftime("%-d %b %H:%M")


def _in_books_folder(path: str, dest: Destination) -> bool:
    folder = dest.books_folder.strip("/")
    return bool(folder) and path.startswith(folder + "/")


def _usb_status(dest: Destination, copies: list[DeviceCopy], connected: bool) -> ReaderStatus:
    when = _when(dest.last_checked) if dest.last_checked else None
    mine = [c for c in copies if c.destination_id == dest.id]
    if not mine:
        return ReaderStatus(
            dest.id,
            f"Not on {dest.name}",
            f"Checked {when}" if when else "Not checked yet",
            icon=READER_ICON,
        )
    checked = f"checked {when}" if when else "not checked yet"
    folders = ", ".join(sorted({c.path.split("/")[0] + "/" for c in mine}))
    action = None
    if connected and any(_in_books_folder(c.path, dest) for c in mine):
        action = ("delete", "Delete")
    elif not connected:
        action = ("forget", "Mark as Removed")
    return ReaderStatus(dest.id, f"On {dest.name}", f"In {folders}, {checked}", action, READER_ICON)
