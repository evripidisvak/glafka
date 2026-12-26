from pathlib import Path

from gi.repository import Gio, GLib


def move_to_trash(path: Path) -> None:
    """Move a file to the Trash (restorable from Files). Raises GLib.Error, e.g. no trash there."""
    Gio.File.new_for_path(str(path)).trash(None)


def can_trash(path: Path) -> bool:
    """False on drives without a Trash, e.g. some network folders."""
    try:
        info = Gio.File.new_for_path(str(path)).query_info(
            Gio.FILE_ATTRIBUTE_ACCESS_CAN_TRASH, Gio.FileQueryInfoFlags.NONE, None
        )
    except GLib.Error:
        return False
    return info.get_attribute_boolean(Gio.FILE_ATTRIBUTE_ACCESS_CAN_TRASH)
