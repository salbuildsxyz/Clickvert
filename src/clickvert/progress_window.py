"""A small progress window for one conversion, built with tkinter.

How it stays responsive: the conversion (``ConversionJob.run``) runs on a
background thread. That thread never touches the window. It only drops
messages into a queue, and the window checks the queue every 50 ms. tkinter
must only be used from the thread that created the window, and the queue keeps
it that way.

The window goes through these states:

    converting ──► done        (file saved: "Show in folder" / "Close")
        │      ──► error       (plain-language message / "Close")
        ├─ another size ──► starts again with that size (also once done)
        └─ Cancel ──► cancelling ──► window closes, nothing is left behind
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import traceback
from collections.abc import Callable
from pathlib import Path
from tkinter import ttk

from . import drag_out, ui
from .conversions import heading_for
from .converter import ConversionJob
from .discord_optimize import DEFAULT_MB, SIZES_MB
from .drag_out import make_draggable
from .errors import ClickvertError, ConversionCancelledError
from .ffmpeg import find_ffmpeg, probe
from .media_preview import ChildProcesses, read_picture

POLL_MS = 50
WIDTH = 480  # at 100% display scaling

PANEL_HEIGHT = 172  # the part that fills up
BACKGROUND, TEXT, ERROR = ui.BACK, ui.TEXT, ui.RED

JobFactory = Callable[..., ConversionJob]


def shorten_middle(text: str, limit: int = 48) -> str:
    """Shorten long names in the middle so the extension stays visible."""
    if len(text) <= limit:
        return text
    keep = limit - 1
    return text[: keep - keep // 2] + "…" + text[-(keep // 2):]


def format_size(path: Path) -> str:
    """' (18.6 MB)', or '' if the size can't be read."""
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size >= 1_000_000:
        return f" ({size / 1_000_000:.1f} MB)"
    return f" ({max(1, round(size / 1000))} KB)"


class PanelText:
    """Text drawn on the panel, so the colour filling up shows through behind
    it. Used like a label: ``cget("text")`` and ``configure(text=...)``."""

    def __init__(self, canvas: tk.Canvas, x: float, y: float, text: str, colour: str, font: tuple,
                 anchor: str = "nw", width: int = 0) -> None:
        self._canvas = canvas
        self._item = canvas.create_text(x, y, text=text, fill=colour, font=font, anchor=anchor, width=width)

    def cget(self, option: str) -> str:
        return str(self._canvas.itemcget(self._item, option))

    def configure(self, *, text: str | None = None, colour: str | None = None, hidden: bool = False) -> None:
        if text is not None:
            self._canvas.itemconfigure(self._item, text=text)
        if colour is not None:
            self._canvas.itemconfigure(self._item, fill=colour)
        self._canvas.itemconfigure(self._item, state="hidden" if hidden else "normal")

    def move(self, x: float, y: float) -> None:
        self._canvas.coords(self._item, x, y)


class PanelFill:
    """The panel is the progress bar: it fills from the left. Moves smoothly to
    each new value, or slides back and forth while the progress is unknown."""

    def __init__(self, canvas: tk.Canvas, width: int, height: int) -> None:
        self._canvas, self._width, self._height = canvas, width, height
        self._values = {"value": 0.0, "mode": "determinate"}
        self._shown, self._job, self._phase, self._visible = 0.0, None, 0.0, True
        self._item = canvas.create_rectangle(0, 0, 0, height, fill=ui.MINT, outline="")
        self._edge = canvas.create_rectangle(0, 0, 0, height, fill=ui.GREEN, outline="")

    def __getitem__(self, name: str):
        return self._values[name]

    def __setitem__(self, name: str, value) -> None:
        self.configure(**{name: value})

    def configure(self, **values) -> None:
        self._values.update(values)
        if self._job is None:
            self._step()

    def start(self, _interval: int = 0) -> None:
        if self._job is None:
            self._step()

    def stop(self) -> None:
        if self._job is not None:
            self._canvas.after_cancel(self._job)
            self._job = None

    def set_height(self, height: int) -> None:
        self._height = height
        if self._visible:
            self.configure()  # redraw

    def hide(self) -> None:
        self.stop()
        self._visible = False
        for item in (self._item, self._edge):
            self._canvas.itemconfigure(item, state="hidden")

    def reset(self) -> None:
        """Empty again, for a new start."""
        self.stop()
        self._values, self._shown, self._visible = {"value": 0.0, "mode": "determinate"}, 0.0, True
        self._canvas.itemconfigure(self._item, state="normal")
        self._paint(0, 0)

    def winfo_ismapped(self) -> bool:
        return self._visible

    def _paint(self, left: float, right: float) -> None:
        """The pale fill, with a solid green edge while it is still moving along."""
        self._canvas.coords(self._item, left, 0, right, self._height)
        edge = 0 if right <= 0 or right >= self._width and not left else max(2, self._width // 160)
        self._canvas.coords(self._edge, right - edge, 0, right, self._height)
        self._canvas.itemconfigure(self._edge, state="normal" if edge else "hidden")

    def _step(self) -> None:
        self._job = None
        if not self._visible:
            return
        if self._values["mode"] == "indeterminate":
            self._phase = (self._phase + 0.012) % 2
            place = self._phase if self._phase <= 1 else 2 - self._phase
            place = place * place * (3 - 2 * place)
            left = place * 0.65 * self._width
            self._paint(left, left + 0.35 * self._width)
        else:
            goal = float(self._values["value"])
            self._shown += (goal - self._shown) * 0.22
            if abs(goal - self._shown) < 0.15:
                self._shown = goal
            self._paint(0, self._shown / 100 * self._width)
            if self._shown == goal:
                return
        self._job = self._canvas.after(16, self._step)


class ProgressWindow:
    def __init__(
        self,
        root: tk.Tk,
        input_path: str | os.PathLike[str],
        target: str,
        *,
        job_factory: JobFactory = ConversionJob,
        size_mb: int | None = None,
    ) -> None:
        self.root = root
        self.heading_text = heading_for(target)  # "Converting to GIF", "Optimizing for Discord"
        self.exit_code: int | None = None  # set once the conversion has ended
        self.output_path: Path | None = None
        self._messages: queue.Queue = queue.Queue()
        self._close_requested = False
        self._input_path, self._target, self._job_factory = input_path, target, job_factory
        self._input = Path(input_path)
        # Only shrinking for Discord has a size to choose.
        self.size = tk.IntVar(root, size_mb or DEFAULT_MB) if target == "discord" else None
        self._restart = False  # another size was chosen while converting
        self._poll_job: str | None = None
        self._new_job()
        self._children = ChildProcesses()

        scale = root.winfo_fpixels("1i") / 96
        self._px = lambda n: round(n * scale)
        self._build(Path(input_path).name)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda e: self.close())

    # --- layout ---------------------------------------------------------------

    def _build(self, file_name: str) -> None:
        px = self._px
        text, display = ui.family(self.root), ui.family(self.root, "Display")
        self.root.title("Clickvert")
        self.root.configure(background=ui.BACK)
        self.root.resizable(False, False)

        width, height = px(WIDTH), px(PANEL_HEIGHT)
        self.panel = tk.Canvas(self.root, width=width, height=height, background=ui.BACK,
                               highlightthickness=0)
        self.panel.pack(fill="x")
        self.bar = PanelFill(self.panel, width, height)
        self.panel.bind("<Destroy>", self._tidy_up)
        make_draggable(self.panel, lambda: self.output_path)
        side, room = px(24), width - px(24 + 24 + 128 + 20)
        self.heading = PanelText(self.panel, side, px(20), self.heading_text, ui.TEXT, (display, 14, "bold"))
        self.detail = PanelText(self.panel, side, px(50), shorten_middle(file_name, 30), ui.SOFT, (text, 10),
                                width=room)
        self.percent = PanelText(self.panel, side - px(2), height - px(12), "Starting…", ui.GREEN,
                                 (display, 34, "bold"), anchor="sw")
        # The size of the finished file, in place of the percentage.
        self.result = PanelText(self.panel, side - px(2), height - px(12), "", ui.GREEN,
                                (display, 34, "bold"), anchor="sw")
        self.before = PanelText(self.panel, side, height - px(22), "", ui.SOFT, (text, 10), anchor="sw")

        self.buttons = tk.Frame(self.root, background=ui.BACK)
        self.buttons.pack(fill="x", padx=px(20), pady=px(12))
        self.primary = ttk.Button(self.buttons, text="Cancel", command=self.cancel, style="Link.TButton",
                                  cursor="hand2")
        self.primary.pack(side="right")
        self.secondary = ttk.Button(self.buttons, style="Small.TButton", cursor="hand2")  # shown when done

        self.size_buttons: list[ttk.Radiobutton] = []
        if self.size is not None:
            ttk.Label(self.buttons, text="Fit under", style="Muted.TLabel").pack(side="left", padx=(px(4), px(6)))
            for megabytes in SIZES_MB:
                button = ttk.Radiobutton(self.buttons, text=f"{megabytes} MB", variable=self.size, value=megabytes,
                                         command=self._size_chosen, style="Choice.TRadiobutton", cursor="hand2")
                button.pack(side="left")
                self.size_buttons.append(button)
                ui.Tip(button, {10: "For places that allow less", 20: "Discord's free limit",
                                50: "Discord's limit with Nitro Basic"}[megabytes])

        self._fit_height()

    # --- the small picture of the video -----------------------------------------------

    def _fetch_picture(self) -> None:
        """Runs on a background thread. No picture is fine: the space stays empty."""
        try:
            if not self._input.is_file():
                return
            ffmpeg = find_ffmpeg()
            info = probe(ffmpeg, self._input)
            if not info.has_video or not info.width or not info.height:
                return
            fit = min(self._px(128) / info.width, self._px(96) / info.height)
            width, height = max(2, round(info.width * fit)), max(2, round(info.height * fit))
            data = read_picture(self._children, ffmpeg, self._input, (info.duration or 0) * 0.25, width, height)
            if data:
                self._messages.put(("picture", (width, height, data)))
        except (ClickvertError, OSError, ValueError):
            pass

    def _tidy_up(self, _event=None) -> None:
        """The window is going away: stop the animation and the picture's FFmpeg."""
        self.bar.stop()
        if self._poll_job is not None:
            self.root.after_cancel(self._poll_job)
            self._poll_job = None
        self._children.close()

    def _show_picture(self, picture: tuple[int, int, bytes]) -> None:
        width, height, data = picture
        px = self._px
        self._photo = tk.PhotoImage(master=self.root, width=width, height=height)
        self._photo.configure(data=f"P6 {width} {height} 255 ".encode() + data, format="PPM")
        right, top, rim = px(WIDTH - 24), px(24), px(3)
        self.panel.create_rectangle(right - width - rim * 2, top, right, top + height + rim * 2,
                                    fill=ui.WHITE, outline=ui.LINE)
        self.panel.create_image(right - rim, top + rim, image=self._photo, anchor="ne")
        self._picture_middle = (right - width / 2 - rim, top + height + rim * 2 + px(4))
        self._show_drag_hint()

    def _show_drag_hint(self) -> None:
        """Once there is a file to drag, say so under the picture."""
        if not drag_out.AVAILABLE:
            return
        middle = getattr(self, "_picture_middle", None)
        self.panel.configure(cursor="hand2" if self.output_path else "")
        self.panel.delete("drag-hint")
        if self.output_path and middle:
            self.panel.create_text(*middle, text="Drag me out", fill=ui.GREEN_DEEP, anchor="n", tags="drag-hint",
                                   font=(ui.family(self.root), 9, "bold"))

    # --- running ----------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()
        self._picture_thread = threading.Thread(target=self._fetch_picture, name="clickvert-picture", daemon=True)
        self._picture_thread.start()
        self._poll_job = self.root.after(POLL_MS, self._poll)

    def _new_job(self) -> None:
        chosen = {} if self.size is None or self.size.get() == DEFAULT_MB else {"size_mb": self.size.get()}
        self._job = self._job_factory(self._input_path, self._target,
                                      on_progress=lambda f: self._messages.put(("progress", f)), **chosen)
        self._thread = threading.Thread(target=self._work, name="clickvert-conversion")
        self._running_size = self.size.get() if self.size is not None else None

    def _work(self) -> None:
        """Runs on the background thread."""
        try:
            self._messages.put(("done", self._job.run()))
        except ClickvertError as exc:
            self._messages.put(("error", exc))
        except BaseException:
            self._messages.put(("error", ClickvertError(
                "Something unexpected went wrong. Please try again.", details=traceback.format_exc())))

    def _poll(self) -> None:
        self._poll_job = None
        latest_progress, ending = "none", None
        while True:
            try:
                kind, value = self._messages.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                latest_progress = value  # only the newest value matters
            elif kind == "picture":
                self._show_picture(value)
            else:
                ending = (kind, value)

        if ending is None:
            if latest_progress != "none":
                self._show_progress(latest_progress)
            if not self.finished or self._picture_thread.is_alive() or not self._messages.empty():
                self._poll_job = self.root.after(POLL_MS, self._poll)
            return

        self._thread.join()
        kind, value = ending
        if self._restart and not self._close_requested:
            self._start_again()
            return
        if kind == "done":
            self._show_done(value)
        elif isinstance(value, ConversionCancelledError):
            self.exit_code = value.exit_code
            self.root.destroy()
            return
        else:
            self._show_error(value)
        if self._close_requested:
            self.root.destroy()
            return
        self._poll_job = self.root.after(POLL_MS, self._poll)  # the picture may still be on its way

    @property
    def finished(self) -> bool:
        return self.exit_code is not None

    # --- states ------------------------------------------------------------------

    def _show_progress(self, fraction: float | None) -> None:
        if self._job.cancel_requested:
            return
        if fraction is None:
            if str(self.bar["mode"]) != "indeterminate":
                self.bar.configure(mode="indeterminate")
                self.bar.start(15)
            self.percent.configure(text="Working…")
        else:
            if str(self.bar["mode"]) != "determinate":
                self.bar.stop()
                self.bar.configure(mode="determinate")
            self.bar["value"] = fraction * 100
            self.percent.configure(text=f"{fraction:.0%}")

    def _show_done(self, output: Path) -> None:
        self.exit_code = 0
        self.output_path = output
        self._show_drag_hint()
        self.bar.stop()
        self.bar.configure(mode="determinate", value=100)
        self.heading.configure(text="Done")
        lines = [f"Saved as {shorten_middle(output.name, 32)}",
                 f"in {shorten_middle(str(output.parent), 40)}"]
        note = getattr(self._job, "note", "")  # e.g. "Compressed from 48.2 MB (resized to 1280×720)."
        if note:
            lines.append(note)
        self.detail.configure(text="\n".join(lines))
        size, was = format_size(output).strip(" ()"), format_size(self._input).strip(" ()")
        self.percent.configure(text="100%", hidden=bool(size))
        self.result.configure(text=size)
        height = self._fit_panel(below=self._px(68))
        if size and was and not note.startswith("Compressed"):  # that note already says it
            box = self.panel.bbox(self.result._item)
            self.before.configure(text=f"was {was}")
            self.before.move(box[2] + self._px(8), height - self._px(20))
        self.primary.configure(text="Close", command=self.close)
        self.secondary.configure(text="Show in folder", command=self.show_in_folder)
        self.secondary.pack(side="right", padx=(0, self._px(16)))
        self._fit_height()

    def _show_error(self, error: ClickvertError) -> None:
        self.exit_code = error.exit_code
        self.bar.hide()
        self.percent.configure(hidden=True)
        self.heading.configure(text="Couldn't convert", colour=ui.RED)
        self.detail.configure(text=error.user_message, colour=ui.TEXT)
        self._fit_panel(below=self._px(20))
        self.primary.configure(text="Close", command=self.close)
        self.primary.focus_set()
        self._fit_height()

    def _fit_panel(self, below: int) -> int:
        """Make the panel taller if the text needs it, leaving ``below`` under it."""
        height = max(self._px(PANEL_HEIGHT), self.panel.bbox(self.detail._item)[3] + below)
        self.panel.configure(height=height)
        self.bar.set_height(height)
        for text in (self.result, self.percent):
            text.move(self._px(22), height - self._px(12))
        return height

    def _fit_height(self) -> None:
        self.root.update_idletasks()
        self.root.geometry(f"{self._px(WIDTH)}x{self.root.winfo_reqheight()}")

    # --- choosing a size ------------------------------------------------------------

    def _size_chosen(self) -> None:
        """Start again with the chosen size. A file already saved stays."""
        if self._close_requested or self.size.get() == self._running_size:
            return
        if self.finished:
            self._start_again()
        elif not self._restart:  # stop this one first; _poll starts the next
            self._restart = True
            self._job.cancel()
            self.bar.stop()
            self.percent.configure(text="Starting…")

    def _start_again(self) -> None:
        if self._poll_job is not None:
            self.root.after_cancel(self._poll_job)
        self._restart, self.exit_code, self.output_path = False, None, None
        self._new_job()
        self.heading.configure(text=self.heading_text, colour=ui.TEXT)
        self.detail.configure(text=shorten_middle(self._input.name, 30), colour=ui.SOFT)
        self.percent.configure(text="Starting…")
        for text in (self.result, self.before):
            text.configure(text="")
        self._show_drag_hint()
        self.bar.reset()
        self._fit_panel(below=0)
        self.secondary.pack_forget()
        self.primary.configure(text="Cancel", command=self.cancel)
        self._fit_height()
        self._thread.start()
        self._poll_job = self.root.after(POLL_MS, self._poll)

    # --- buttons -----------------------------------------------------------------

    def cancel(self) -> None:
        if self.finished or (self._job.cancel_requested and not self._restart):
            return
        self._job.cancel()
        self.bar.stop()
        self._restart = False
        self.heading.configure(text="Cancelling…")
        self.percent.configure(text="")
        for button in self.size_buttons:
            button.state(["disabled"])
        self.primary.state(["disabled"])

    def close(self) -> None:
        """Window X, Escape, or the Close button."""
        if self.finished:
            self.root.destroy()
        else:
            # Never leave a conversion running behind a closed window:
            # cancel, and close once the partial file has been cleaned up.
            self._close_requested = True
            self.cancel()

    def show_in_folder(self) -> None:
        if self.output_path is not None:
            show_in_folder(self.output_path)


def show_in_folder(path: Path) -> None:
    """Open File Explorer (or Finder) with ``path`` selected."""
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
        return
    # Windows file names can't contain quotes, so this is safe to quote.
    subprocess.Popen(f'explorer /select,"{path}"')


def apply_style(root: tk.Tk) -> None:
    if sys.platform == "darwin":
        # A Mac calls one dot 1/72 inch, Windows 1/96. Use the same measure, so
        # text and spacing come out the same size on both.
        root.tk.call("tk", "scaling", 96 / 72)
    style = ttk.Style(root)
    style.theme_use("clam")  # the most customizable built-in theme
    font = (ui.family(root), 10)
    style.configure(".", background=ui.BACK, foreground=ui.TEXT, font=font, focuscolor=ui.GREEN)
    style.configure("TFrame", background=ui.BACK)
    style.configure("TLabel", background=ui.BACK, foreground=ui.TEXT)
    style.configure("Muted.TLabel", foreground=ui.SOFT)
    scale = root.winfo_fpixels("1i") / 96
    style.configure("Accent.Horizontal.TProgressbar", troughcolor=ui.PANEL, background=ui.GREEN,
                    bordercolor=ui.PANEL, lightcolor=ui.GREEN, darkcolor=ui.GREEN, thickness=round(6 * scale))
    ui.button_style(root, "Accent.TButton", fill=ui.GREEN, hover=ui.GREEN_HOVER, text=ui.WHITE, behind=ui.BACK,
                    off=ui.PANEL, off_text=ui.OFF, padding=(20, 8))
    ui.button_style(root, "Quiet.TButton", fill=ui.PANEL, hover=ui.PANEL_HOVER, text=ui.TEXT, behind=ui.BACK,
                    off=ui.PANEL, off_text=ui.OFF, padding=(12, 5))
    ui.button_style(root, "Small.TButton", fill=ui.GREEN, hover=ui.GREEN_HOVER, text=ui.WHITE, behind=ui.BACK,
                    off=ui.PANEL, off_text=ui.OFF, padding=(16, 6))
    ui.button_style(root, "Choice.TRadiobutton", fill=ui.BACK, hover=ui.PANEL, selected=ui.MINT, text=ui.SOFT,
                    behind=ui.BACK, off=ui.BACK, off_text=ui.OFF, base="TRadiobutton", padding=(10, 5))
    style.map("Choice.TRadiobutton", foreground=[("disabled", ui.OFF), ("selected", ui.GREEN_DEEP)])
    ui.button_style(root, "Drag.TButton", fill=ui.MINT, hover="#BFE6D3", text=ui.GREEN_DEEP, behind=ui.BACK,
                    off=ui.PANEL, off_text=ui.OFF, padding=(14, 5))
    ui.link_style(root, "Link.TButton", text=ui.TEXT, hover=ui.GREEN, behind=ui.BACK, off=ui.OFF)


def _app_icon(root: tk.Tk) -> tk.PhotoImage:
    """A simple accent-colored icon, drawn in code (replaces Tk's feather)."""
    icon = tk.PhotoImage(master=root, width=32, height=32)
    icon.put(ui.GREEN, to=(2, 2, 30, 30))
    for offset in range(6):
        for y in (11 - offset, 11 + offset):
            icon.put("white", to=(23 - offset, y, 26 - offset, y + 1))
            icon.put("white", to=(6 + offset, 31 - y, 9 + offset, 32 - y))
    icon.put("white", to=(8, 10, 24, 13))
    icon.put("white", to=(8, 19, 24, 22))
    return icon


def _enable_sharp_text() -> None:
    """Without this, Windows blurs the window on high-DPI displays."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def run_window(input_path: str | os.PathLike[str], target: str, size_mb: int | None = None) -> int:
    """Show the window, run the conversion, and return an exit code."""
    _enable_sharp_text()
    root = tk.Tk()
    apply_style(root)
    root.iconphoto(True, _app_icon(root))
    window = ProgressWindow(root, input_path, target, size_mb=size_mb)
    ui.colour_title_bar(root, ui.BACK)

    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2
    y = (root.winfo_screenheight() - root.winfo_reqheight()) // 3
    root.geometry(f"+{x}+{y}")
    # Come to the front when launched from Explorer, without staying on top.
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.focus_force()

    window.start()
    try:
        root.mainloop()
    finally:
        # Safety net: if the window died unexpectedly, stop FFmpeg and clean up.
        if window._thread.is_alive():
            window._job.cancel()
            window._thread.join()
    return window.exit_code if window.exit_code is not None else 1
