"""Keyboard shortcuts: the keys themselves, and the dialog that lists them."""

from gi.repository import Adw, Gtk

# Action -> keys, as GNOME apps usually have them; Ctrl+W goes through GTK's built-in action
ACCELS = {
    "win.add-books": ["<Control>o"],
    "win.add-folder": ["<Control><Shift>o"],
    "win.search": ["<Control>f"],
    "win.save-details": ["<Control>s"],
    "win.preferences": ["<Control>comma"],
    "win.shortcuts": ["<Control>question"],
    "window.close": ["<Control>w"],
    "app.quit": ["<Control>q"],
}
_SECTIONS = (
    (
        "Library",
        (
            ("Add Books", "<Control>o"),
            ("Add Folder or Calibre Library", "<Control><Shift>o"),
            ("Search (or just start typing)", "<Control>f"),
        ),
    ),
    ("Book Details", (("Save Changes", "<Control>s"), ("Close", "Escape"))),
    (
        "General",
        (
            ("Preferences", "<Control>comma"),
            ("Keyboard Shortcuts", "<Control>question"),
            ("Close Window", "<Control>w"),
            ("Quit", "<Control>q"),
        ),
    ),
)


def available() -> bool:
    return hasattr(Adw, "ShortcutsDialog")  # libadwaita 1.8, GNOME 49


def show_shortcuts(parent: Gtk.Widget) -> None:
    dialog = Adw.ShortcutsDialog()
    for title, items in _SECTIONS:
        section = Adw.ShortcutsSection.new(title)
        for name, keys in items:
            section.add(Adw.ShortcutsItem.new(name, keys))
        dialog.add(section)
    dialog.present(parent)
