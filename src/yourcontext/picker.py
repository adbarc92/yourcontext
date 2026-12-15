"""Native OS folder/file picker dialogs with a clean headless fallback.

tkinter is imported lazily inside the dialog helpers so that importing this module never
fails on headless servers or Python builds without Tk.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _tk_ask_directory(title: str, initial_dir: str | None = None) -> str:
    """Show a native "choose folder" dialog; return the chosen path or "" if cancelled."""
    import tkinter
    from tkinter import filedialog

    root = tkinter.Tk()
    try:
        root.withdraw()
        with contextlib.suppress(tkinter.TclError):
            root.attributes("-topmost", True)
        result = filedialog.askdirectory(
            parent=root,
            title=title,
            initialdir=initial_dir,
            mustexist=True,
        )
        return str(result) if result else ""
    finally:
        root.destroy()


def _tk_ask_open_files(title: str, initial_dir: str | None = None) -> tuple[str, ...]:
    """Show a native multi-file "open" dialog; return chosen paths or () if cancelled."""
    import tkinter
    from tkinter import filedialog

    root = tkinter.Tk()
    try:
        root.withdraw()
        with contextlib.suppress(tkinter.TclError):
            root.attributes("-topmost", True)
        result = filedialog.askopenfilenames(
            parent=root,
            title=title,
            initialdir=initial_dir,
        )
        if not result:
            return ()
        return tuple(str(item) for item in result)
    finally:
        root.destroy()


def pick_folder(
    *,
    title: str = "Select a folder",
    initial_dir: Path | None = None,
) -> Path | None:
    """Ask the user to choose a folder; return None if cancelled or no GUI is available."""
    try:
        chosen = _tk_ask_directory(title, str(initial_dir) if initial_dir else None)
    except Exception:  # ImportError, RuntimeError, OSError, tkinter.TclError, ...
        return None
    if not chosen:
        return None
    return Path(chosen)


def pick_files(
    *,
    title: str = "Select export files",
    initial_dir: Path | None = None,
) -> list[Path]:
    """Ask the user to choose files; return [] if cancelled or no GUI is available."""
    try:
        chosen = _tk_ask_open_files(title, str(initial_dir) if initial_dir else None)
    except Exception:  # ImportError, RuntimeError, OSError, tkinter.TclError, ...
        return []
    return [Path(item) for item in chosen if item]


def open_in_file_manager(path: Path) -> bool:
    """Open *path* in Explorer / Finder / the desktop file manager; True if launched."""
    target = path if path.is_dir() else path.parent
    if not target.exists():
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(target))
        elif sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            opener = shutil.which("xdg-open")
            if opener is None:
                return False
            subprocess.Popen(
                [opener, str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception:
        return False
    return True
