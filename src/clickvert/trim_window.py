"""The Trim Video window: watch the video, choose a section, save it.

Choosing the section
--------------------
The timeline shows pictures from the video, with two green handles: drag them
to set the start and the end.
The preview shows the frame under the handle while you drag (for the end
handle, the *last frame kept*). You can also type times, use the "Set start" /
"Set end" buttons (or the I and O keys) at the current position, and press
"Play selection" to check the result before saving.

Saving runs a ``TrimJob`` (see ``trim.py``) on a background thread, with a
progress bar and Cancel inside this window. The original is never changed.

How playback stays smooth, in sync, and responsive:

* FFmpeg decodes frames and sound on background threads (``media_preview``).
* Playback starts only when the first frame *and* some sound are ready, so
  both begin together.
* The clock is the sound itself: how many samples Windows has played
  (``AudioPlayer.clock()``). Every 10 ms the window shows the newest frame
  that clock has reached, skipping late ones. So the picture always follows
  the sound and can't drift. Videos without sound use the computer's clock.
* Nothing slow ever runs on the window's own thread.

Seeking while paused asks ``FrameGrabber`` for one frame; while you drag, only
the latest position is fetched.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import messagebox, ttk

from . import drag_out, ui
from .drag_out import make_draggable
from .errors import ClickvertError, ConversionCancelledError, InvalidInputError
from .ffmpeg import MediaInfo, find_ffmpeg, probe
from .media_preview import (
    AudioPlayer,
    ChildProcesses,
    FrameGrabber,
    FramePlayer,
    preview_fps,
    preview_size,
    read_picture,
)
from .paths import validate_input
from .progress_window import (
    BACKGROUND,
    ERROR,
    TEXT,
    _app_icon,
    _enable_sharp_text,
    apply_style,
    format_size,
    shorten_middle,
    show_in_folder,
)
from .trim import EXTENSIONS, MIN_LENGTH, InvalidTrimError, TrimJob, format_time, parse_time, validate_range

__all__ = ["format_time", "Timeline", "TrimWindow", "run_trim_window"]

TICK_MS = 10
DEFAULT_VOLUME = 80
SEEK_STEP = 1.0  # seconds, for the arrow keys
PREVIEW_BACKGROUND = ui.PANEL
# Room the controls under the preview need (at 100% scaling), so the whole
# window fits on screen; the preview shrinks on small screens. Checked by a test.
CONTROLS_HEIGHT = 350
SCREEN_MARGIN = 80  # taskbar and title bar

PRECISE_HELP = "Cuts exactly where you set it."
FAST_HELP = "Saves almost instantly, but may start a few seconds early."


class Timeline(tk.Canvas):
    """A bar you can click or drag to seek, with two handles marking the section to keep.

    Seeking calls ``on_scrub_start()``, ``on_scrub(seconds)`` while dragging,
    and ``on_scrub_end(seconds)``. Dragging a handle calls
    ``on_trim(which, seconds)`` ("start" or "end") and ``on_trim_end(which)``.
    """

    HEIGHT = 60
    STRIP = 48  # height of the row of pictures
    MARGIN = 10  # room for the handles at either end
    GRAB = 9  # how close (px) to a handle a click must be to grab it

    def __init__(self, master, duration: float, *, on_scrub_start, on_scrub, on_scrub_end, scale: float,
                 on_trim=None, on_trim_end=None) -> None:
        super().__init__(master, height=round(self.HEIGHT * scale), background=BACKGROUND,
                         highlightthickness=0, cursor="hand2")
        self._bright = self._dim = self._kept = None  # the row of pictures
        self.duration = max(duration, 0.001)
        self.position = 0.0
        self.selection = (0.0, self.duration)
        self.enabled = True
        self._scale = scale
        self._on_scrub_start, self._on_scrub, self._on_scrub_end = on_scrub_start, on_scrub, on_scrub_end
        self._on_trim, self._on_trim_end = on_trim, on_trim_end
        self._dragging: str | None = None  # "start", "end" or "playhead"
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._hover)

    def _track(self) -> tuple[float, float]:
        margin = self.MARGIN * self._scale
        width = self.winfo_width()
        if width <= 1:  # not drawn on screen yet: use the requested width
            width = int(self["width"])
        return margin, max(margin + 1, width - margin)

    def x_to_time(self, x: float) -> float:
        left, right = self._track()
        return min(max((x - left) / (right - left), 0.0), 1.0) * self.duration

    def time_to_x(self, seconds: float) -> float:
        left, right = self._track()
        return left + (right - left) * min(max(seconds / self.duration, 0.0), 1.0)

    def set_position(self, seconds: float) -> None:
        self.position = seconds
        self._move_playhead()  # runs 100 times a second while playing: move one thing only

    def set_selection(self, start: float, end: float) -> None:
        self.selection = (start, end)
        self._draw()

    def handle_at(self, x: float) -> str | None:
        """Which handle (if any) a click at ``x`` grabs."""
        if self._on_trim is None:
            return None
        start_x, end_x = (self.time_to_x(t) for t in self.selection)
        grab = self.GRAB * self._scale
        near_start, near_end = abs(x - start_x) <= grab, abs(x - end_x) <= grab
        if near_start and near_end:  # handles overlap: pick by side
            return "start" if x <= (start_x + end_x) / 2 else "end"
        return "start" if near_start else "end" if near_end else None

    # --- mouse ---------------------------------------------------------------------

    def _press(self, event) -> None:
        if not self.enabled:
            return
        self.focus_set()  # leave any time box, so keyboard shortcuts work again
        handle = self.handle_at(event.x)
        if handle is not None:
            self._dragging = handle
            self._on_trim(handle, self.x_to_time(event.x))
            return
        self._dragging = "playhead"
        self._on_scrub_start()
        self._on_scrub(self.x_to_time(event.x))

    def _motion(self, event) -> None:
        if self._dragging in ("start", "end"):
            self._on_trim(self._dragging, self.x_to_time(event.x))
        elif self._dragging == "playhead":
            self._on_scrub(self.x_to_time(event.x))

    def _release(self, event) -> None:
        dragging, self._dragging = self._dragging, None
        if dragging in ("start", "end"):
            if self._on_trim_end is not None:
                self._on_trim_end(dragging)
        elif dragging == "playhead":
            self._on_scrub_end(self.x_to_time(event.x))

    def _hover(self, event) -> None:
        wanted = "sb_h_double_arrow" if self.enabled and self.handle_at(event.x) else "hand2"
        if str(self["cursor"]) != wanted:
            self.configure(cursor=wanted)

    # --- drawing -------------------------------------------------------------------

    def set_pictures(self, width: int, height: int, rgb: bytes) -> None:
        """The row of pictures, as one image as wide as the track."""
        header = f"P6 {width} {height} 255 ".encode()
        shade = bytes(round(value * 0.3 + 172) for value in range(256))
        self._bright = tk.PhotoImage(master=self, width=width, height=height)
        self._bright.configure(data=header + rgb, format="PPM")
        self._dim = tk.PhotoImage(master=self, width=width, height=height)
        self._dim.configure(data=header + rgb.translate(shade), format="PPM")
        self._kept = tk.PhotoImage(master=self)
        self._draw()

    def _rows(self) -> tuple[float, float]:
        """Top and bottom of the row of pictures."""
        height = self.winfo_height() if self.winfo_height() > 1 else self.HEIGHT * self._scale
        half = self.STRIP * self._scale / 2
        return round(height / 2 - half), round(height / 2 + half)

    def _draw(self) -> None:
        self.delete("all")
        s = self._scale
        left, right = (round(x) for x in self._track())
        top, bottom = self._rows()
        start_x, end_x = (round(self.time_to_x(t)) for t in self.selection)
        self.create_rectangle(left, top, right, bottom, fill=ui.PANEL, outline="")
        if self._dim is not None:
            self.create_image(left, top, image=self._dim, anchor="nw")
        if self._on_trim is not None:
            if self._bright is not None:
                x1, x2 = start_x - left, min(end_x - left, self._bright.width())
                if x2 > x1:
                    self.tk.call(self._kept, "copy", self._bright, "-from", x1, 0, x2, self._bright.height(),
                                 "-to", 0, 0, "-shrink", "-compositingrule", "set")
                    self.create_image(start_x, top, image=self._kept, anchor="nw")
            line, wide = round(3 * s), round(self.MARGIN * s)
            for y in (top, bottom - line):
                self.create_rectangle(start_x, y, end_x, y + line, fill=ui.GREEN, outline="")
            for x in (start_x - wide, end_x):
                self.create_rectangle(x, top, x + wide, bottom, fill=ui.GREEN, outline="")
                middle, grip = x + wide / 2, round(8 * s)
                self.create_rectangle(round(middle - s), (top + bottom) / 2 - grip, round(middle + s),
                                      (top + bottom) / 2 + grip, fill=ui.WHITE, outline="")
        self.create_rectangle(0, 0, 0, 0, fill=ui.TEXT, outline=ui.WHITE, tags="playhead")
        self._move_playhead()

    def _move_playhead(self) -> None:
        x, half = round(self.time_to_x(self.position)), round(2 * self._scale)
        top, bottom = self._rows()
        over = round(5 * self._scale)
        self.coords("playhead", x - half, top - over, x + half, bottom + over)


class FilmStrip:
    """Fetches the pictures for the timeline, one after another in the
    background. ``on_ready(width, height, rgb)`` runs on that thread.

    It has its own ``ChildProcesses``, so it can be stopped without touching
    playback."""

    def __init__(self, ffmpeg: Path, source: Path, duration: float, shape: float, on_ready) -> None:
        self._ffmpeg, self._source, self._duration = ffmpeg, source, duration
        self._shape = shape  # width / height of the video
        self._on_ready = on_ready
        self._children = ChildProcesses()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def fetch(self, width: int, height: int) -> None:
        self.close()
        self._children = ChildProcesses()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, args=(self._children, self._stop, width, height),
                                        name="clickvert-strip", daemon=True)
        self._thread.start()

    def _work(self, children: ChildProcesses, stop: threading.Event, width: int, height: int) -> None:
        count = max(1, min(24, round(width / max(24.0, height * self._shape))))
        edges = [round(i * width / count) for i in range(count + 1)]
        strip = bytearray(bytes(ui.rgb(ui.PANEL)) * (width * height))
        for left, right in zip(edges, edges[1:], strict=False):
            middle = (left + right) / 2 / width * self._duration
            slot = right - left
            # Fill the slot (never squash the picture), then keep its middle.
            tall = max(height, round(slot / self._shape))
            wide = max(slot, round(tall * self._shape))
            try:
                data = read_picture(children, self._ffmpeg, self._source, middle, wide, tall)
            except OSError:
                data = None
            if stop.is_set():
                return
            if data is None:
                continue
            skip_x, skip_y = (wide - slot) // 2, (tall - height) // 2
            for row in range(height):
                begin = ((row + skip_y) * wide + skip_x) * 3
                strip[(row * width + left) * 3:(row * width + right) * 3] = data[begin:begin + slot * 3]
            self._on_ready(width, height, bytes(strip))

    def close(self) -> None:
        self._stop.set()
        self._children.close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


class TrimWindow:
    def __init__(self, root: tk.Tk, ffmpeg: Path, source: Path, info: MediaInfo, *,
                 job_factory=TrimJob) -> None:
        self.root = root
        self.ffmpeg = ffmpeg
        self.source = source
        self.duration = info.duration or 0.0
        self._px = lambda n: round(n * root.winfo_fpixels("1i") / 96)
        max_width = root.winfo_screenwidth() - self._px(64)
        max_height = root.winfo_screenheight() - self._px(CONTROLS_HEIGHT + SCREEN_MARGIN)
        self.width, self.height = preview_size(info.width, info.height, max_width, max_height)
        self.fps = preview_fps(info.fps)
        self.position = 0.0
        self.playing = False
        self.closed = False
        self.frames_shown = 0

        # The section to keep.
        self.sel_start, self.sel_end = 0.0, self.duration

        self.children = ChildProcesses()
        self.player = FramePlayer(self.children, ffmpeg, source, self.width, self.height, self.fps)
        self.seek_frames: queue.Queue = queue.Queue()
        self.grabber = FrameGrabber(self.children, ffmpeg, source, self.width, self.height,
                                    on_frame=self.seek_frames.put)
        self.audio = AudioPlayer(self.children, ffmpeg, source, has_audio=info.has_audio)
        self.audio.set_volume(DEFAULT_VOLUME)

        self._started = False  # playing, and the clock is running
        self._start_position = 0.0
        self._wall_start = 0.0  # perf_counter() at start, for videos without sound
        self._next_frame = None  # decoded but not yet due
        self._resume_after_scrub = False
        self._stop_at: float | None = None  # "Play selection" pauses here
        self._tick_job = None
        self._ppm_header = f"P6 {self.width} {self.height} 255 ".encode()

        # Saving.
        self._job_factory = job_factory
        self.job = None
        self.export_thread: threading.Thread | None = None
        self.output_path: Path | None = None
        self._export_messages: queue.Queue = queue.Queue()
        self._close_requested = False

        self._strips: queue.Queue = queue.Queue()
        self.strip = FilmStrip(ffmpeg, source, self.duration, self.width / self.height,
                               on_ready=lambda *strip: self._strips.put(strip))
        self._strip_width = 0
        self._strip_job = None

        self._build(info)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<space>", self._shortcut(self.toggle_play, skip=("TButton", "TRadiobutton")))
        root.bind("<Left>", self._shortcut(lambda: self.seek(self.current_time() - SEEK_STEP), skip=("TScale",)))
        root.bind("<Right>", self._shortcut(lambda: self.seek(self.current_time() + SEEK_STEP), skip=("TScale",)))
        root.bind("<Home>", self._shortcut(lambda: self.seek(0)))
        root.bind("<End>", self._shortcut(lambda: self.seek(self.duration)))
        for key in ("i", "I"):
            root.bind(f"<KeyPress-{key}>", self._shortcut(self.set_start_here))
        for key in ("o", "O"):
            root.bind(f"<KeyPress-{key}>", self._shortcut(self.set_end_here))

        self.grabber.request(0.0)  # show the first frame
        self._tick_job = root.after(TICK_MS, self._tick)

    # --- layout ------------------------------------------------------------------

    def _build(self, info: MediaInfo) -> None:
        px = self._px
        text = ui.family(self.root)
        self.root.title(f"{self.source.name} – Clickvert")
        self.root.configure(background=BACKGROUND)
        style = ttk.Style(self.root)
        style.configure("Status.TLabel", foreground=TEXT)
        style.configure("StatusError.TLabel", foreground=ERROR)
        ui.slider_style(self.root, "Volume.Horizontal.TScale")
        ui.field_style(self.root, "Time.TEntry")
        ui.link_style(self.root, "Plain.TButton", text=ui.TEXT, hover=ui.GREEN, behind=ui.BACK, off=ui.OFF)

        # The video, from edge to edge.
        screen = tk.Frame(self.root, background=PREVIEW_BACKGROUND, width=self.width, height=self.height)
        screen.pack(fill="both", expand=True)
        screen.pack_propagate(False)
        self.photo = tk.PhotoImage(master=self.root, width=self.width, height=self.height)
        self.screen = tk.Label(screen, image=self.photo, background=PREVIEW_BACKGROUND, borderwidth=0,
                               cursor="hand2")
        self.screen.place(relx=0.5, rely=0.5, anchor="center")
        self.screen.bind("<Button-1>", lambda e: (self.screen.focus_set(), self.toggle_play()))

        # The handles stick out by MARGIN, so the pictures line up with the rest.
        self.timeline = Timeline(self.root, self.duration, on_scrub_start=self._scrub_start, on_scrub=self._scrub,
                                 on_scrub_end=self._scrub_end, on_trim=self._drag_handle,
                                 on_trim_end=self._drag_handle_end, scale=self.root.winfo_fpixels("1i") / 96)
        self.timeline.pack(fill="x", padx=px(24 - Timeline.MARGIN), pady=(px(10), 0))
        self.timeline.bind("<Configure>", self._strip_resized, add="+")

        body = ttk.Frame(self.root, padding=(px(24), px(6), px(24), px(16)))
        body.pack(fill="x")

        # Play, time, sound.
        self._icons = self._make_icons()
        controls = ttk.Frame(body)
        controls.pack(fill="x")
        self.play_button = ui.icon_button(controls, "▶  Play", self.toggle_play, self._icons["play"])
        self.play_button.pack(side="left")
        ui.Tip(self.play_button, "Play or pause (Space)")
        self.time_label = ttk.Label(controls, text=self._time_text(), font=(text, 12, "bold"))
        self.time_label.pack(side="left", padx=(px(12), px(20)))
        self.preview_button = ttk.Button(controls, text="Play selection", command=self.play_selection,
                                         style="Plain.TButton", cursor="hand2")
        self.preview_button.pack(side="left")

        self.volume = tk.IntVar(value=DEFAULT_VOLUME)
        self.muted = tk.BooleanVar(value=False)
        self.volume_slider = ttk.Scale(controls, from_=0, to=100, variable=self.volume, length=px(96),
                                       style="Volume.Horizontal.TScale", command=lambda _: self._volume_changed())
        self.volume_slider.pack(side="right")
        self.mute_button = ui.icon_button(controls, "Mute", self.toggle_mute, self._icons["sound"])
        self.mute_button.pack(side="right", padx=(0, px(6)))
        if not self.audio.available:
            self.mute_button.configure(image=self._icons["muted"])
            self.mute_button.state(["disabled"])
            self.volume_slider.state(["disabled"])
            if not info.has_audio:
                reason = "No sound track"
            elif sys.platform == "darwin":
                reason = "The preview is silent on Mac"  # the saved video keeps its sound
            else:
                reason = "No sound (no audio device found)"
            self.sound_note = ttk.Label(controls, text=reason, style="Muted.TLabel")
            self.sound_note.pack(side="right", padx=(0, px(8)))

        # The section to keep.
        section = ttk.Frame(body)
        section.pack(fill="x", pady=(px(14), 0))
        self.start_text = tk.StringVar(value=format_time(self.sel_start))
        self.end_text = tk.StringVar(value=format_time(self.sel_end))

        def time_box(name: str, value: tk.StringVar, action, tip: str) -> tuple[ttk.Entry, ttk.Button]:
            ttk.Label(section, text=name).pack(side="left")
            entry = ttk.Entry(section, textvariable=value, width=9, justify="center", style="Time.TEntry",
                              font=(text, 10))
            entry.pack(side="left", padx=(px(8), px(6)))
            button = ttk.Button(section, text="Set", command=action, style="Quiet.TButton", cursor="hand2")
            button.pack(side="left", padx=(0, px(20)))
            ui.Tip(button, tip)
            return entry, button

        self.start_entry, self.set_start_button = time_box("Start", self.start_text, self.set_start_here,
                                                           "Start at this spot (I)")
        self.end_entry, self.set_end_button = time_box("End", self.end_text, self.set_end_here,
                                                       "End at this spot (O)")
        self.length_label = ttk.Label(section, text="", style="Muted.TLabel")
        self.length_label.pack(side="left")
        self.save_button = ttk.Button(section, text="Save trimmed video", style="Accent.TButton",
                                      command=self.export, cursor="hand2")
        self.save_button.pack(side="right", padx=(px(20), 0))
        for entry, which in ((self.start_entry, "start"), (self.end_entry, "end")):
            entry.bind("<Return>", lambda e, w=which: self._entry_done(w, move_focus=True))
            entry.bind("<KP_Enter>", lambda e, w=which: self._entry_done(w, move_focus=True))
            entry.bind("<FocusOut>", lambda e, w=which: self._entry_done(w))
            entry.bind("<Escape>", lambda e: (self._refresh_selection(), self.root.focus_set()))

        # How to cut.
        self.precise = tk.BooleanVar(value=True)
        modes = ttk.Frame(body)
        modes.pack(fill="x", pady=(px(12), 0))
        self.precise_radio = ttk.Radiobutton(modes, text="Exact", variable=self.precise, value=True,
                                             command=self._mode_changed, style="Choice.TRadiobutton", cursor="hand2")
        self.precise_radio.pack(side="left", anchor="n")
        self.fast_radio = ttk.Radiobutton(modes, text="Quick", variable=self.precise, value=False,
                                          command=self._mode_changed, style="Choice.TRadiobutton", cursor="hand2")
        self.fast_radio.pack(side="left", anchor="n", padx=(px(4), px(14)))
        self.mode_help = ttk.Label(modes, text=PRECISE_HELP, style="Muted.TLabel", wraplength=px(500),
                                   justify="left")
        self.mode_help.pack(side="left", fill="x", pady=(px(5), 0))

        # Status: an error, progress while saving, or the saved file. The key
        # hints sit here when there is nothing else to say.
        self.status = ttk.Frame(body)
        self.status.pack(fill="x", pady=(px(14), 0))
        self.status.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(self.status, text="", style="Status.TLabel", wraplength=px(560),
                                      justify="left")
        self.export_bar = ttk.Progressbar(self.status, style="Accent.Horizontal.TProgressbar", maximum=100)
        self.export_percent = ttk.Label(self.status, text="", style="Muted.TLabel", width=9, anchor="e")
        self.cancel_button = ttk.Button(self.status, text="Cancel", command=self.cancel_export,
                                        style="Plain.TButton", cursor="hand2")
        self.show_button = ttk.Button(self.status, text="Show in folder", command=self.show_in_folder,
                                      style="Plain.TButton", cursor="hand2")
        self.drag_handle = ttk.Button(self.status, text="Drag the file out", style="Drag.TButton", cursor="hand2",
                                      takefocus=False)
        make_draggable(self.drag_handle, lambda: self.output_path)
        hint = "Space plays and pauses.  ← → jump one second.  I and O set the start and end."
        self.hint = ttk.Label(self.status, text=hint, style="Muted.TLabel", font=(text, 9), wraplength=px(560),
                              justify="left")
        self.hint.grid(row=0, column=0, sticky="w")

        self._refresh_selection()
        self.root.update_idletasks()
        self.root.minsize(body.winfo_reqwidth(), px(CONTROLS_HEIGHT + 60))
        self.root.bind("<Configure>", self._rewrap, add="+")

    def _make_icons(self) -> dict[str, tuple]:
        big, small, r = self._px(40), self._px(30), self.root
        icons = {}
        for name in ("play", "pause"):
            icons[name] = (ui.icon(r, name, big, ui.WHITE, ui.BACK, ui.GREEN),
                           "disabled", ui.icon(r, name, big, ui.WHITE, ui.BACK, ui.LINE),
                           "focus", ui.icon(r, name, big, ui.WHITE, ui.BACK, ui.GREEN, ui.TEXT),
                           "active", ui.icon(r, name, big, ui.WHITE, ui.BACK, ui.GREEN_HOVER))
        for name in ("sound", "muted"):
            icons[name] = (ui.icon(r, name, small, ui.TEXT, ui.BACK),
                           "disabled", ui.icon(r, name, small, ui.OFF, ui.BACK),
                           "focus", ui.icon(r, name, small, ui.GREEN, ui.BACK),
                           "active", ui.icon(r, name, small, ui.GREEN, ui.BACK))
        return icons

    # --- the row of pictures ---------------------------------------------------------

    def _strip_resized(self, _event=None) -> None:
        """Fetch pictures that fit, once the window has stopped changing size."""
        if self._strip_job is not None:
            self.root.after_cancel(self._strip_job)
        self._strip_job = self.root.after(250 if self._strip_width else 1, self._fetch_strip)

    def _fetch_strip(self) -> None:
        self._strip_job = None
        left, right = self.timeline._track()
        width = round(right) - round(left)
        if not self.closed and width != self._strip_width and width > 40:
            self._strip_width = width
            self.strip.fetch(width, self._px(Timeline.STRIP))

    def _rewrap(self, event) -> None:
        if event.widget is self.root:
            width = max(self._px(300), event.width - self._px(48))
            self.mode_help.configure(wraplength=width - self._px(170))
            self.status_label.configure(wraplength=width - self._px(260))
            self.hint.configure(wraplength=width)

    def _time_text(self) -> str:
        return f"{format_time(self.position)} / {format_time(self.duration)}"

    # --- keyboard ------------------------------------------------------------------

    def _shortcut(self, action, skip: tuple[str, ...] = ()):
        """Run ``action`` for a window-wide key, unless the key belongs to the
        focused control (typing in a time box, Space on a button, arrows on
        the volume slider) or a save is running."""
        def handler(event):
            try:
                widget_class = event.widget.winfo_class()
            except (AttributeError, tk.TclError):
                widget_class = ""
            if widget_class in ("TEntry", "Entry", *skip) or self.exporting:
                return None
            action()
            return "break"
        return handler

    # --- playback ----------------------------------------------------------------

    def current_time(self) -> float:
        """Where playback is now. While playing, this comes from the sound."""
        if not (self.playing and self._started):
            return self.position
        if self.audio.available:
            now = self.audio.clock()
        else:
            now = self._start_position + time.perf_counter() - self._wall_start
        return min(now, self.duration)

    def toggle_play(self) -> None:
        self.pause() if self.playing else self.play()

    def play(self) -> None:
        if self.playing or self.closed or self.exporting:
            return
        if self.position >= self.duration - 1 / self.fps:
            self.position = 0.0  # at the end: start over
        self.playing = True
        self._started = False  # _tick starts the clock once frames and sound are ready
        self._start_position = self.position
        self._next_frame = None
        self.audio.start(self.position)
        self.player.start(self.position)
        self.play_button.configure(text="❚❚  Pause", image=self._icons["pause"])

    def pause(self) -> None:
        self._stop_at = None
        if not self.playing:
            return
        self.position = self.current_time()
        self.playing = False
        self.player.stop()
        self.audio.stop()
        while not self.seek_frames.empty():
            self.seek_frames.get_nowait()  # a still from before playing would jump the picture back
        self.play_button.configure(text="▶  Play", image=self._icons["play"])
        self._update_time()

    def seek(self, seconds: float) -> None:
        was_playing = self.playing
        self.pause()
        self._show_position(seconds)
        if was_playing:
            self.play()

    def play_selection(self) -> None:
        """Play just the chosen section, then stop at its end."""
        if self.exporting:
            return
        self.pause()
        self._show_position(self.sel_start)
        self.play()
        self._stop_at = self.sel_end

    def _show_position(self, seconds: float) -> None:
        """Move to ``seconds`` while paused and fetch that frame."""
        self.position = min(max(seconds, 0.0), self.duration)
        self.grabber.request(self.position)
        self._update_time()

    def _update_time(self) -> None:
        self.time_label.configure(text=self._time_text())
        self.timeline.set_position(self.position)

    def _tick(self) -> None:
        """Runs every 10 ms on the window's thread. Never waits for anything."""
        if self.closed:
            return
        if self.playing:
            self._advance_playback()
        else:
            frame = None
            while not self.seek_frames.empty():
                frame = self.seek_frames.get_nowait()  # only the newest matters
            if frame is not None:
                self._show_frame(frame)
        strip = None
        while not self._strips.empty():
            strip = self._strips.get_nowait()
        if strip is not None and strip[0] == self._strip_width:
            self.timeline.set_pictures(*strip)
        self._poll_export()
        if self.closed:  # the export finished after the window was asked to close
            return
        self._tick_job = self.root.after(TICK_MS, self._tick)

    def _advance_playback(self) -> None:
        if not self._started and not self._ready_to_start():
            return
        due = None
        while True:
            if self._next_frame is None:
                try:
                    self._next_frame = self.player.frames.get_nowait()
                except queue.Empty:
                    break
            if self._next_frame.time > self.current_time():
                break
            due, self._next_frame = self._next_frame, None  # skip to the newest due frame
        if due is not None:
            self._show_frame(due)

        self.position = self.current_time()
        self._update_time()
        if self._stop_at is not None and self.position >= self._stop_at:
            stop_at = self._stop_at
            self.pause()
            self.position = stop_at
            self._update_time()
            return
        out_of_frames = self.player.finished.is_set() and self.player.frames.empty() and self._next_frame is None
        if self.position >= self.duration or out_of_frames:
            self.pause()
            self.position = self.duration if out_of_frames else self.position
            self._update_time()

    def _ready_to_start(self) -> bool:
        """Start sound and clock together, once the first frame and ~80 ms of
        sound are decoded. Until then, nothing moves."""
        if self._next_frame is None:
            try:
                self._next_frame = self.player.frames.get_nowait()
            except queue.Empty:
                pass
        video_ready = self._next_frame is not None or self.player.finished.is_set()
        sound_ready = not self.audio.available or self.audio.ready.is_set()
        if not (video_ready and sound_ready):
            return False
        self.audio.resume()
        self._wall_start = time.perf_counter()
        self._started = True
        return True

    def _show_frame(self, frame) -> None:
        self.photo.configure(data=self._ppm_header + frame.rgb, format="PPM")
        self.frames_shown += 1

    # --- timeline dragging ---------------------------------------------------------

    def _scrub_start(self) -> None:
        self._resume_after_scrub = self.playing
        self.pause()

    def _scrub(self, seconds: float) -> None:
        self._show_position(seconds)

    def _scrub_end(self, seconds: float) -> None:
        self._show_position(seconds)
        if self._resume_after_scrub:
            self._resume_after_scrub = False
            self.play()

    # --- choosing the section ------------------------------------------------------

    def _last_frame_before(self, seconds: float) -> float:
        """The section ends *before* the frame at ``seconds``; this is the last one kept."""
        return max(self.sel_start, seconds - 1 / self.fps)

    def set_selection(self, start: float | None = None, end: float | None = None) -> None:
        """Move one or both ends, keeping start before end with at least
        ``MIN_LENGTH`` between them. Values outside the video are clamped."""
        start = self.sel_start if start is None else start
        end = self.sel_end if end is None else end
        min_length = min(MIN_LENGTH, self.duration)
        self.sel_start = min(max(start, 0.0), max(self.duration - min_length, 0.0))
        self.sel_end = min(max(end, self.sel_start + min_length), self.duration)
        self._refresh_selection()

    def _refresh_selection(self) -> None:
        self.start_text.set(format_time(self.sel_start))
        self.end_text.set(format_time(self.sel_end))
        self.length_label.configure(text=f"Length {format_time(self.sel_end - self.sel_start)}")
        self.timeline.set_selection(self.sel_start, self.sel_end)

    def _drag_handle(self, which: str, seconds: float) -> None:
        if self.exporting:
            return
        self.pause()
        self._clear_status()
        if which == "start":
            self.set_selection(start=min(seconds, self.sel_end - MIN_LENGTH))
            self._show_position(self.sel_start)
        else:
            self.set_selection(end=max(seconds, self.sel_start + MIN_LENGTH))
            self._show_position(self._last_frame_before(self.sel_end))

    def _drag_handle_end(self, which: str) -> None:
        pass  # the frame under the handle is already showing

    def set_start_here(self) -> None:
        if self.exporting:
            return
        self._clear_status()
        here = self.current_time()
        if here > self.duration - MIN_LENGTH:
            self._show_message("The start must be at least a moment before the end of the video.", error=True)
            return
        if here > self.sel_end - MIN_LENGTH:  # past the end: the end moves to the end of the video
            self.set_selection(start=here, end=self.duration)
        else:
            self.set_selection(start=here)

    def set_end_here(self) -> None:
        if self.exporting:
            return
        self._clear_status()
        here = self.current_time()
        if here < MIN_LENGTH:
            self._show_message("The end must be a moment after the start of the video.", error=True)
            return
        if here < self.sel_start + MIN_LENGTH:  # before the start: the start moves to the beginning
            self.set_selection(start=0.0, end=here)
        else:
            self.set_selection(end=here)

    def _entry_done(self, which: str, move_focus: bool = False) -> bool:
        """Apply a typed time. Returns False (and explains) if it can't be used."""
        if self.closed:
            return False
        ok = self._apply_typed_times(which)
        if ok and move_focus:
            self.root.focus_set()
        return ok

    def _apply_typed_times(self, which: str | None = None) -> bool:
        def typed(text: tk.StringVar, current: float) -> float:
            # Untouched boxes keep the exact time (the box only shows 1/100 s,
            # and rounding could move the cut to a neighboring frame).
            return current if text.get().strip() == format_time(current) else parse_time(text.get())

        try:
            start = typed(self.start_text, self.sel_start)
            end = typed(self.end_text, self.sel_end)
            start, end = validate_range(start, end, self.duration)
        except InvalidTrimError as exc:
            self._show_message(exc.user_message, error=True)
            return False
        changed = (abs(start - self.sel_start) > 0.005, abs(end - self.sel_end) > 0.005)
        self.sel_start, self.sel_end = start, end
        self._refresh_selection()
        if str(self.status_label.cget("style")) == "StatusError.TLabel":
            self._clear_status()
        if which == "start" and changed[0]:
            self.seek(start)
        elif which == "end" and changed[1]:
            self.seek(self._last_frame_before(end))
        return True

    def _mode_changed(self) -> None:
        self.mode_help.configure(text=PRECISE_HELP if self.precise.get() else FAST_HELP)

    # --- saving --------------------------------------------------------------------

    @property
    def exporting(self) -> bool:
        return self.export_thread is not None

    def export(self) -> None:
        """Save the selection as a new file next to the original."""
        if self.exporting or self.closed:
            return
        if not self._apply_typed_times():
            return
        self.pause()
        self.output_path = None
        self._export_messages = queue.Queue()
        messages = self._export_messages
        self.job = self._job_factory(self.source, self.sel_start, self.sel_end, precise=self.precise.get(),
                                     ffmpeg_path=self.ffmpeg, on_progress=lambda f: messages.put(("progress", f)))
        self.export_thread = threading.Thread(target=self._export_work, args=(self.job, messages),
                                              name="clickvert-trim")
        self._set_controls_enabled(False)
        self._show_progress(None)
        self.export_thread.start()

    def _export_work(self, job, messages: queue.Queue) -> None:
        """Runs on the background thread."""
        try:
            messages.put(("done", job.run()))
        except ClickvertError as exc:
            messages.put(("error", exc))
        except BaseException:
            messages.put(("error", ClickvertError(
                "Something unexpected went wrong. Please try again.", details=traceback.format_exc())))

    def _poll_export(self) -> None:
        if not self.exporting:
            return
        latest, ending = "none", None
        while True:
            try:
                kind, value = self._export_messages.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                latest = value
            else:
                ending = (kind, value)
        if ending is None:
            if latest != "none" and not self.job.cancel_requested:
                self._show_progress(latest)
            return

        self.export_thread.join()
        self.export_thread = None
        self._set_controls_enabled(True)
        kind, value = ending
        if kind == "done":
            self.output_path = value
            lines = [f"Saved as {shorten_middle(value.name)}{format_size(value)}",
                     f"in {shorten_middle(str(value.parent), 60)}"]
            if getattr(self.job, "note", ""):
                lines.append(self.job.note)
            self._show_message("\n".join(lines), saved=True)
        elif isinstance(value, ConversionCancelledError):
            self._show_message("Cancelled. Nothing was saved.")
        else:
            self._show_message(value.user_message, error=True)
        if self._close_requested:
            self.close()

    def cancel_export(self) -> None:
        if not self.exporting or self.job.cancel_requested:
            return
        self.job.cancel()
        self.export_bar.stop()
        self.export_percent.configure(text="")
        self.status_label.configure(text="Cancelling…", style="Status.TLabel")
        self.cancel_button.state(["disabled"])

    def show_in_folder(self) -> None:
        if self.output_path is not None:
            show_in_folder(self.output_path)

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = ["!disabled"] if enabled else ["disabled"]
        for widget in (self.play_button, self.preview_button, self.save_button, self.set_start_button,
                       self.set_end_button, self.start_entry, self.end_entry, self.precise_radio,
                       self.fast_radio):
            widget.state(state)
        self.timeline.enabled = enabled

    # --- the status area -------------------------------------------------------------

    def _clear_status(self) -> None:
        self.export_bar.stop()  # an animated bar keeps a timer running, even when hidden
        for widget in (self.export_bar, self.export_percent, self.cancel_button, self.show_button,
                       self.drag_handle):
            widget.grid_remove()
        self.status_label.configure(text="", style="Status.TLabel")
        self.status_label.grid_remove()
        self.hint.grid()

    def _say(self) -> None:
        """Make room for a message where the key hints are."""
        self.hint.grid_remove()
        self.status_label.grid(row=0, column=0, sticky="w")

    def _show_message(self, text: str, *, error: bool = False, saved: bool = False) -> None:
        self._clear_status()
        self._say()
        self.status_label.configure(text=text, style="StatusError.TLabel" if error else "Status.TLabel")
        if saved:
            self.show_button.grid(row=0, column=2, sticky="ne", padx=(self._px(12), 0))
            if drag_out.AVAILABLE:
                self.drag_handle.grid(row=0, column=1, sticky="ne")
            self.show_button.focus_set()

    def _show_progress(self, fraction: float | None) -> None:
        if not self.export_bar.grid_info():  # first update: show the progress row
            self._clear_status()
            self._say()
            self.status_label.configure(text="Saving the trimmed video…")
            self.export_bar.grid(row=1, column=0, sticky="ew", pady=(self._px(6), 0))
            self.export_percent.grid(row=1, column=1, sticky="e", padx=(self._px(8), 0), pady=(self._px(6), 0))
            self.cancel_button.grid(row=1, column=2, sticky="e", padx=(self._px(12), 0), pady=(self._px(6), 0))
            self.cancel_button.state(["!disabled"])
        if fraction is None:
            if str(self.export_bar["mode"]) != "indeterminate":
                self.export_bar.configure(mode="indeterminate")
                self.export_bar.start(15)
            self.export_percent.configure(text="Working…")
        else:
            if str(self.export_bar["mode"]) != "determinate":
                self.export_bar.stop()
                self.export_bar.configure(mode="determinate")
            self.export_bar["value"] = fraction * 100
            self.export_percent.configure(text=f"{fraction:.0%}")

    # --- sound ---------------------------------------------------------------------

    def _effective_volume(self) -> int:
        return 0 if self.muted.get() else int(self.volume.get())

    def toggle_mute(self) -> None:
        self.muted.set(not self.muted.get())
        muted = self.muted.get()
        self.mute_button.configure(text="Unmute" if muted else "Mute", image=self._icons["muted" if muted else "sound"])
        self._volume_changed()

    def _volume_changed(self) -> None:
        # Instant, and nothing restarts. Muted sound keeps playing silently so
        # the clock carries on.
        self.audio.set_volume(self._effective_volume())

    # --- closing -------------------------------------------------------------------

    def close(self) -> None:
        """Stop every FFmpeg process and the sound device, then close the window.

        While saving, this cancels the save first (so no partial file is left)
        and closes once it has stopped."""
        if self.closed:
            return
        if self.exporting:
            self._close_requested = True
            self.cancel_export()
            return
        self.closed = True
        if self._tick_job is not None:
            self.root.after_cancel(self._tick_job)
        if self._strip_job is not None:
            self.root.after_cancel(self._strip_job)
        self.export_bar.stop()
        self.player.stop()
        self.audio.close()
        self.grabber.close()
        self.strip.close()
        self.children.close()
        self.root.destroy()


def run_trim_window(path: str | os.PathLike[str]) -> int:
    """Open the trim window for a video file. Returns an exit code."""
    _enable_sharp_text()
    try:
        source = validate_input(path)
        if source.suffix.lower() not in EXTENSIONS:
            raise InvalidInputError(f"Trim Video works with MP4 files. “{source.name}” isn't one.")
        ffmpeg = find_ffmpeg()
        info = probe(ffmpeg, source)
        if not info.has_video or not info.duration:
            raise InvalidInputError(f"“{source.name}” doesn't contain a video Clickvert can play.")
    except ClickvertError as exc:
        _show_error(exc.user_message)
        return exc.exit_code

    root = tk.Tk()
    apply_style(root)
    root.iconphoto(True, _app_icon(root))
    window = TrimWindow(root, ffmpeg, source, info)
    ui.colour_title_bar(root, ui.BACK)
    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2
    y = (root.winfo_screenheight() - root.winfo_reqheight()) // 3
    root.geometry(f"+{max(0, x)}+{max(0, y)}")
    # Come to the front when launched from Explorer, without staying on top.
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.focus_force()
    try:
        root.mainloop()
    finally:
        # Safety net if the window died unexpectedly: stop the save (which
        # deletes its partial file) and every preview process.
        if window.export_thread is not None and window.export_thread.is_alive():
            window.job.cancel()
            window.export_thread.join()
        if not window.closed:
            window.children.close()
            window.strip.close()
    return 0


def _show_error(message: str) -> None:
    root = tk.Tk()
    root.withdraw()
    messagebox.showerror("Clickvert", message, parent=root)
    root.destroy()
