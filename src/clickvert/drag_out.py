"""Drag a finished file out of a Clickvert window, straight into Discord, an
email or a folder.

Windows does the dragging: we hand its shell the file and it runs the drag,
picture under the pointer included, exactly as if the file came from File
Explorer. It is offered as a copy, so the saved file always stays where it is.

One catch: while something is being dragged, Windows runs its own event loop
inside our call. Tk must not run Python code from that loop (Python is still
busy in the call, and would crash), so Tk's events are paused until the drop.
"""

from __future__ import annotations

import ctypes
import os
import tkinter as tk
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

AVAILABLE = os.name == "nt"  # Mac: not yet, "Show in folder" does the job
THRESHOLD = 6  # px the pointer must move before a press becomes a drag
DROP_COPY = 1


class _GUID(ctypes.Structure):
    _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    value = _GUID()
    ctypes.oledll.ole32.CLSIDFromString(text, ctypes.byref(value))
    return value


def _method(pointer: ctypes.c_void_p, index: int, result, *arguments):
    """Method number ``index`` of a Windows (COM) object."""
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    function = ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *arguments)(table[index])
    return lambda *values: function(pointer, *values)


def _release(pointer: ctypes.c_void_p) -> None:
    if pointer:
        _method(pointer, 2, ctypes.c_ulong)()


@contextmanager
def file_object(path: Path):
    """The shell's own description of a file, as File Explorer would drag it."""
    shell = ctypes.oledll.shell32
    item, folder, child, data = (ctypes.c_void_p() for _ in range(4))
    try:
        shell.SHParseDisplayName(ctypes.c_wchar_p(str(path)), None, ctypes.byref(item), 0, None)
        shell.SHBindToParent(item, ctypes.byref(_guid("{000214E6-0000-0000-C000-000000000046}")),
                             ctypes.byref(folder), ctypes.byref(child))
        get_object = _method(folder, 10, ctypes.HRESULT, wintypes.HWND, wintypes.UINT, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        get_object(None, 1, ctypes.byref(child), ctypes.byref(_guid("{0000010E-0000-0000-C000-000000000046}")),
                   None, ctypes.byref(data))
        yield data
    finally:
        _release(data)
        _release(folder)
        if item:
            ctypes.windll.ole32.CoTaskMemFree(item)


@contextmanager
def tk_paused():
    """Keep Tk from running anything until this ends. Raises OSError if Tk's
    library can't be found, so nothing risky is tried."""
    version = str(tk.TclVersion).replace(".", "")
    for name in (f"tcl{version}t.dll", f"tcl{version}.dll"):
        ctypes.windll.kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        handle = ctypes.windll.kernel32.GetModuleHandleW(name)
        if handle:
            break
    else:
        raise OSError("Tcl library not found")
    tcl = ctypes.CDLL(name, handle=handle)
    before = tcl.Tcl_SetServiceMode(0)
    try:
        yield
    finally:
        tcl.Tcl_SetServiceMode(before)


def drag_file(window: int, path: Path, source: ctypes.c_void_p | None = None) -> bool:
    """Drag ``path`` until the button is let go. True if something took it.
    ``source`` decides when to stop; None means Windows' normal rules."""
    if not AVAILABLE or not path.is_file():
        return False
    effect = wintypes.DWORD()
    started = False
    try:
        with tk_paused():
            started = ctypes.windll.ole32.OleInitialize(None) in (0, 1)
            if not started:
                return False
            with file_object(path) as data:
                ctypes.windll.user32.ReleaseCapture()  # Tk took the mouse when it was pressed
                shell = ctypes.windll.shell32
                shell.SHDoDragDrop.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.POINTER(wintypes.DWORD)]
                shell.SHDoDragDrop.restype = ctypes.c_long
                shell.SHDoDragDrop(window, data, source, DROP_COPY, ctypes.byref(effect))
    except OSError:  # couldn't start: "Show in folder" still works
        return False
    finally:
        if started:
            ctypes.windll.ole32.OleUninitialize()
    return bool(effect.value)


def make_draggable(widget: tk.Widget, path) -> None:
    """Let the file returned by ``path()`` be dragged out of ``widget``.
    ``path()`` may return None when there is nothing to drag."""
    if not AVAILABLE:
        return
    pressed: dict = {}

    def press(event) -> None:
        pressed["at"] = (event.x, event.y)

    def motion(event) -> None:
        if "at" not in pressed or path() is None:
            return
        x, y = pressed["at"]
        if max(abs(event.x - x), abs(event.y - y)) >= THRESHOLD:
            pressed.clear()
            drag_file(widget.winfo_toplevel().winfo_id(), path())

    widget.bind("<ButtonPress-1>", press, add="+")
    widget.bind("<B1-Motion>", motion, add="+")
    widget.bind("<ButtonRelease-1>", lambda _event: pressed.clear(), add="+")
