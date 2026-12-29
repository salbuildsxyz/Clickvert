"""Tests for dragging a finished file out of the window.

They run Windows' real drag loop, but with a stand-in for the mouse button
that always ends in "cancel", so nothing is ever dropped anywhere.
"""

import ctypes
import gc
import os
import tempfile
import threading
import time
import tkinter as tk
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest import mock

from clickvert import drag_out

from .test_progress_window import tk_available


class CancelAfter:
    """A Windows IDropSource that lets the drag run for a moment, then cancels it."""

    def __init__(self, seconds):
        self.asked = 0
        end = time.monotonic() + seconds
        kind = ctypes.WINFUNCTYPE

        def query(_this, _guid, out):
            out[0] = self.pointer.value
            return 0

        def go_on(_this, _escape, _keys):
            self.asked += 1
            return 0 if time.monotonic() < end else 0x00040101  # DRAGDROP_S_CANCEL

        self._functions = [
            kind(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(query),
            kind(ctypes.c_ulong, ctypes.c_void_p)(lambda _this: 2),
            kind(ctypes.c_ulong, ctypes.c_void_p)(lambda _this: 1),
            kind(ctypes.c_long, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD)(go_on),
            kind(ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)(lambda _this, _effect: 0x00040102),
        ]
        self._table = (ctypes.c_void_p * 5)(*(ctypes.cast(f, ctypes.c_void_p).value for f in self._functions))
        self._object = ctypes.c_void_p(ctypes.addressof(self._table))
        self.pointer = ctypes.c_void_p(ctypes.addressof(self._object))


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD), ("active", wintypes.HWND),
                ("focus", wintypes.HWND), ("capture", wintypes.HWND), ("menu", wintypes.HWND),
                ("moving", wintypes.HWND), ("caret", wintypes.HWND), ("caret_at", wintypes.RECT)]


def nudge(thread, stop):
    """Windows' drag loop only looks up when the mouse does something. Send its
    hidden window "mouse moved" messages; the real pointer is never touched."""
    user32 = ctypes.windll.user32
    info = GUITHREADINFO(ctypes.sizeof(GUITHREADINFO))
    while not stop.wait(0.02):
        if user32.GetGUIThreadInfo(thread, ctypes.byref(info)) and info.capture:
            user32.PostMessageW(wintypes.HWND(info.capture), 0x0200, 0, 0)


class FORMATETC(ctypes.Structure):
    _fields_ = [("format", wintypes.WORD), ("device", ctypes.c_void_p), ("aspect", wintypes.DWORD),
                ("index", wintypes.LONG), ("medium", wintypes.DWORD)]


class STGMEDIUM(ctypes.Structure):
    _fields_ = [("medium", wintypes.DWORD), ("handle", ctypes.c_void_p), ("owner", ctypes.c_void_p)]


@unittest.skipUnless(os.name == "nt" and tk_available(), "needs Windows and a display")
class DragOutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "Ferien für 2 🎬 & more.mp4"
        self.file.write_bytes(b"video")
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()
        self.root = None
        gc.collect()

    def test_windows_gets_exactly_this_file(self):
        ctypes.windll.ole32.OleInitialize(None)
        self.addCleanup(ctypes.windll.ole32.OleUninitialize)
        with drag_out.file_object(self.file) as data:
            wanted, got = FORMATETC(15, None, 1, -1, 1), STGMEDIUM()  # CF_HDROP: a list of files
            get_data = drag_out._method(data, 3, ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p)
            get_data(ctypes.byref(wanted), ctypes.byref(got))
            name = ctypes.create_unicode_buffer(1024)
            query = ctypes.windll.shell32.DragQueryFileW
            query.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
            self.assertEqual(query(got.handle, 0xFFFFFFFF, None, 0), 1)
            query(got.handle, 0, name, 1024)
            ctypes.windll.ole32.ReleaseStgMedium(ctypes.byref(got))
        self.assertEqual(Path(name.value).resolve(), self.file.resolve())

    def test_a_drag_does_not_upset_tk(self):
        """Timers keep falling due while Windows runs the drag. They must wait."""
        ticks = []

        def tick():
            ticks.append(time.monotonic())
            self.root.after(1, tick)

        results = []
        source = CancelAfter(0.4)

        def drag():
            started = time.monotonic()
            results.append(drag_out.drag_file(self.root.winfo_id(), self.file, source.pointer))
            results.append((started, time.monotonic()))

        stop = threading.Event()
        self.addCleanup(stop.set)
        threading.Thread(target=nudge, args=(ctypes.windll.kernel32.GetCurrentThreadId(), stop), daemon=True).start()
        tick()
        self.root.after(20, drag)
        end = time.monotonic() + 1
        while time.monotonic() < end:
            self.root.update()
        self.assertGreater(source.asked, 0, "Windows' drag loop never ran")
        self.assertIs(results[0], False, "nothing took the file")
        started, stopped = results[1]
        self.assertFalse([t for t in ticks if started < t < stopped])
        self.assertGreater(len([t for t in ticks if t > stopped]), 5, "Tk didn't wake up again")
        self.assertTrue(self.file.is_file())

    def test_a_missing_file_is_ignored(self):
        self.assertFalse(drag_out.drag_file(self.root.winfo_id(), self.file.with_name("gone.mp4")))

    def test_only_a_real_movement_starts_a_drag(self):
        class Event:
            def __init__(self, x, y):
                self.x, self.y = x, y

        handlers = {}
        widget = mock.Mock()
        widget.bind = lambda name, handler, add: handlers.__setitem__(name, handler)
        ready = [None]
        drag_out.make_draggable(widget, lambda: ready[0])
        with mock.patch.object(drag_out, "drag_file") as drag:
            handlers["<ButtonPress-1>"](Event(10, 10))
            handlers["<B1-Motion>"](Event(60, 10))
            drag.assert_not_called()  # nothing finished yet
            ready[0] = self.file
            handlers["<B1-Motion>"](Event(12, 12))
            drag.assert_not_called()  # a click with a shaky hand
            handlers["<B1-Motion>"](Event(20, 10))
            handlers["<B1-Motion>"](Event(30, 10))
            drag.assert_called_once()
            self.assertEqual(drag.call_args.args[1], self.file)


if __name__ == "__main__":
    unittest.main()
