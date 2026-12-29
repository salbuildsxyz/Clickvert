"""The look shared by both Clickvert windows: colours, type, and rounded controls.

Tk draws hard-edged grey boxes. Here every button, field and handle is a small
smooth-edged picture made in code, so nothing extra has to be installed. The
widgets are still ordinary ttk widgets: keyboard, focus and disabled states
work as before.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

BACK = "#FFFFFF"  # the window
PANEL = "#F0F5F2"  # quiet buttons and boxes
PANEL_HOVER = "#DFEAE4"
LINE = "#C6D3CC"
TEXT = "#12201A"
SOFT = "#56665E"  # secondary text
OFF = "#94A39B"  # disabled text
GREEN = "#0B7A55"  # the Clickvert colour
GREEN_HOVER = "#0A6B4B"
GREEN_DEEP = "#06553B"
MINT = "#D3F0E2"  # the progress filling up
WHITE = "#FFFFFF"
RED = "#B3261E"


def rgb(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def family(root: tk.Misc, size: str = "Text") -> str:
    """The system's own typeface: Segoe UI on Windows, San Francisco on a Mac."""
    if sys.platform == "darwin":
        wanted = f"SF Pro {size}"  # only listed if installed separately
        return wanted if wanted in tkfont.families(root) else "Helvetica Neue"
    wanted = f"Segoe UI Variable {size}"
    return wanted if wanted in tkfont.families(root) else "Segoe UI"


def rounded(root: tk.Misc, width: int, height: int, radius: float, fill: str, behind: str,
            border: str | None = None, line: float = 1.0) -> tk.PhotoImage:
    """A smooth-edged rounded rectangle on the colour ``behind``."""
    inner, outer, edge = rgb(fill), rgb(behind), rgb(border or fill)
    radius = min(radius, width / 2, height / 2)
    data = bytearray()
    for y in range(height):
        for x in range(width):
            dx = max(abs(x + 0.5 - width / 2) - (width / 2 - radius), 0.0)
            dy = max(abs(y + 0.5 - height / 2) - (height / 2 - radius), 0.0)
            distance = (dx * dx + dy * dy) ** 0.5 - radius
            if not dx and not dy:
                distance = max(abs(x + 0.5 - width / 2) - width / 2, abs(y + 0.5 - height / 2) - height / 2)
            shape = min(max(0.5 - distance, 0.0), 1.0)
            core = min(max(0.5 - distance - line, 0.0), 1.0)
            for i in range(3):
                painted = edge[i] + (inner[i] - edge[i]) * core
                data.append(round(outer[i] + (painted - outer[i]) * shape))
    image = tk.PhotoImage(master=root, width=width, height=height)
    image.configure(data=f"P6 {width} {height} 255 ".encode() + bytes(data), format="PPM")
    return image


def _keep(root: tk.Misc, image: tk.PhotoImage) -> tk.PhotoImage:
    """Tk forgets pictures nobody holds on to."""
    top = root.winfo_toplevel()
    if not hasattr(top, "_clickvert_images"):
        top._clickvert_images = []
    top._clickvert_images.append(image)
    return image


def button_style(root: tk.Misc, name: str, *, fill: str, hover: str, text: str, behind: str, off: str,
                 off_text: str, border: str | None = None, ring: str = GREEN_DEEP, base: str = "TButton",
                 padding: tuple[int, int] = (16, 6), radius: int = 9, selected: str | None = None) -> None:
    """Define a rounded ttk style called ``name``."""
    style = ttk.Style(root)
    scale = root.winfo_fpixels("1i") / 96
    px = lambda n: max(1, round(n * scale))  # noqa: E731
    size, r = px(radius * 2 + 6), radius * scale

    def picture(colour: str, edge: str | None = None, width: float = 1.0) -> tk.PhotoImage:
        return _keep(root, rounded(root, size, size, r, colour, behind, edge or border, width * scale))

    element = name.replace(".", "") + ".shape"
    states = [("disabled", picture(off, off)), ("focus", picture(fill, ring, 2)),
              ("pressed", picture(hover)), ("active", picture(hover))]
    if selected:
        states[1:2] = [("selected", "focus", picture(selected, ring, 2)), ("selected", picture(selected)),
                       ("focus", picture(fill, ring, 2))]
    if element not in style.element_names():
        style.element_create(element, "image", picture(fill), *states, border=px(radius) + 1, padding=0,
                             sticky="nsew")
    label = "Radiobutton.label" if base == "TRadiobutton" else "Button.label"
    style.layout(name, [(element, {"sticky": "nsew", "children": [
        ("Button.padding", {"sticky": "nsew", "children": [(label, {"sticky": ""})]})]})])
    style.configure(name, foreground=text, background=behind, padding=(px(padding[0]), px(padding[1])),
                    anchor="center", width="", font=(family(root), 10, "bold"))
    style.map(name, foreground=[("disabled", off_text)], background=[])


def field_style(root: tk.Misc, name: str) -> None:
    """A rounded text box."""
    style = ttk.Style(root)
    scale = root.winfo_fpixels("1i") / 96
    size = round(22 * scale)

    def picture(edge: str, width: float) -> tk.PhotoImage:
        return _keep(root, rounded(root, size, size, 8 * scale, PANEL, BACK, edge, width * scale))

    element = name.replace(".", "") + ".shape"
    if element not in style.element_names():
        style.element_create(element, "image", picture(LINE, 1), ("focus", picture(GREEN, 2)),
                             border=round(8 * scale) + 1, padding=0, sticky="nsew")
    style.layout(name, [(element, {"sticky": "nsew", "children": [
        ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
    style.configure(name, foreground=TEXT, insertcolor=TEXT, selectbackground=GREEN, selectforeground=WHITE,
                    background=BACK, fieldbackground=PANEL, padding=(round(6 * scale), round(5 * scale)))
    style.map(name, foreground=[("disabled", SOFT)])


def slider_style(root: tk.Misc, name: str) -> None:
    """A thin line with a round knob. ``name`` ends in ``.Horizontal.TScale``."""
    style = ttk.Style(root)
    scale = root.winfo_fpixels("1i") / 96
    line, knob = max(3, round(4 * scale)), round(14 * scale)
    element = name.replace(".", "")
    if element + ".trough" not in style.element_names():
        style.element_create(element + ".trough", "image", _keep(root, rounded(root, 12, line, line / 2, LINE, BACK)),
                             border=(4, 0), sticky="ew")
        style.element_create(element + ".slider", "image",
                             _keep(root, rounded(root, knob, knob, knob / 2, GREEN, BACK)),
                             ("disabled", _keep(root, rounded(root, knob, knob, knob / 2, LINE, BACK))),
                             ("focus", _keep(root, rounded(root, knob, knob, knob / 2, GREEN, BACK,
                                                           GREEN_DEEP, 3 * scale))),
                             sticky="")
    style.layout(name, [(element + ".trough", {"sticky": "ew"}),
                        (element + ".slider", {"side": "left", "sticky": ""})])
    style.configure(name, background=BACK)


def link_style(root: tk.Misc, name: str, *, text: str, hover: str, behind: str, off: str) -> None:
    """A plain underlined text button."""
    style = ttk.Style(root)
    style.layout(name, [("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": ""})]})])
    style.configure(name, foreground=text, background=behind, padding=(4, 6), anchor="center", width="",
                    font=(family(root), 10, "bold underline"))
    style.map(name, foreground=[("disabled", off), ("focus", hover), ("active", hover)], background=[])


def colour_title_bar(root: tk.Tk, colour: str) -> None:
    """Make the title bar the same colour as the window (Windows 11; ignored on 10)."""
    try:
        root.update_idletasks()
        handle = ctypes.windll.user32.GetParent(root.winfo_id())
        (r, g, b), (tr, tg, tb) = rgb(colour), rgb(TEXT)
        for attribute, value in ((20, 0), (35, r | g << 8 | b << 16), (36, tr | tg << 8 | tb << 16)):
            setting = ctypes.c_int(value)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, attribute, ctypes.byref(setting), 4)
    except (AttributeError, OSError, tk.TclError):
        pass


class Tip:
    """A small label under a control while the pointer rests on it."""

    def __init__(self, widget: tk.Widget, text: str) -> None:
        self.widget, self.text = widget, text
        self._window: tk.Toplevel | None = None
        self._job = None
        widget.bind("<Enter>", self._wait, add="+")
        for event in ("<Leave>", "<ButtonPress>", "<Destroy>"):
            widget.bind(event, self._hide, add="+")

    def _wait(self, _event) -> None:
        self._job = self.widget.after(450, self._show)

    def _show(self) -> None:
        self._job = None
        self._window = window = tk.Toplevel(self.widget, background=TEXT)
        window.overrideredirect(True)
        tk.Label(window, text=self.text, background=TEXT, foreground=WHITE, padx=8, pady=4,
                 font=(family(self.widget), 9)).pack(padx=1, pady=1)
        window.geometry(f"+{self.widget.winfo_rootx()}+{self.widget.winfo_rooty() + self.widget.winfo_height() + 6}")

    def _hide(self, _event=None) -> None:
        if self._job is not None:
            self.widget.after_cancel(self._job)
            self._job = None
        if self._window is not None:
            self._window.destroy()
            self._window = None


# --- icons -----------------------------------------------------------------------

def _inside(points: list[tuple[float, float]], x: float, y: float) -> bool:
    hit = False
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def _glyph(name: str, x: float, y: float) -> bool:
    """Is the point (0 to 24, 0 to 24) inside this icon?"""
    if name == "play":
        return _inside([(8.5, 6.2), (18.2, 12), (8.5, 17.8)], x, y)
    if name == "pause":
        return 6.5 <= y <= 17.5 and (7.5 <= x <= 10.7 or 13.3 <= x <= 16.5)
    speaker = _inside([(4, 9.5), (7.2, 9.5), (11.5, 5.8), (11.5, 18.2), (7.2, 14.5), (4, 14.5)], x, y)
    if name == "muted":
        cross = min(abs((x - 17) - (y - 12)), abs((x - 17) + (y - 12))) < 1.2
        return speaker or (cross and abs(x - 17) < 3 and abs(y - 12) < 3)
    reach = ((x - 11.5) ** 2 + (y - 12) ** 2) ** 0.5
    ahead = x - 11.5 > abs(y - 12) * 0.95
    return speaker or (ahead and (3.2 < reach < 4.9 or 6.6 < reach < 8.3))


def icon(root: tk.Misc, name: str, size: int, colour: str, behind: str, disc: str | None = None,
         ring: str | None = None) -> tk.PhotoImage:
    """An icon, optionally on a filled circle."""
    glyph, back, plate, outline = rgb(colour), rgb(behind), rgb(disc or behind), rgb(ring or disc or behind)
    data, steps = bytearray(), (0.125, 0.375, 0.625, 0.875)
    for row in range(size):
        for column in range(size):
            total = [0, 0, 0]
            for sy in steps:
                for sx in steps:
                    x, y = (column + sx) / size, (row + sy) / size
                    away = ((x - 0.5) ** 2 + (y - 0.5) ** 2) ** 0.5
                    if disc:  # leave room around the icon
                        x, y = (x - 0.5) * 1.35 + 0.5, (y - 0.5) * 1.35 + 0.5
                    if _glyph(name, x * 24, y * 24):
                        colour_here = glyph
                    elif not disc or away > 0.5:
                        colour_here = back
                    else:
                        colour_here = outline if away > 0.5 - 2.5 / size else plate
                    for i in range(3):
                        total[i] += colour_here[i]
            data.extend(round(value / 16) for value in total)
    image = tk.PhotoImage(master=root, width=size, height=size)
    image.configure(data=f"P6 {size} {size} 255 ".encode() + bytes(data), format="PPM")
    return _keep(root, image)


def icon_button(parent: tk.Misc, text: str, command, picture: tuple) -> ttk.Button:
    """A picture-only button. ``text`` stays as its name."""
    style = ttk.Style(parent)
    style.layout("Icon.TButton", [("Button.label", {"sticky": ""})])
    style.configure("Icon.TButton", background=BACK, padding=0)
    style.map("Icon.TButton", background=[])
    return ttk.Button(parent, text=text, command=command, style="Icon.TButton", image=picture, compound="image",
                      cursor="hand2")
