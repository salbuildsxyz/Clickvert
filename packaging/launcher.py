"""Windowed entry point used by Explorer and setup."""
import sys
from tkinter import messagebox

from clickvert.cli import main

if len(sys.argv) == 1:
    messagebox.showinfo(
        "Clickvert",
        "Right-click an MP4 or GIF in File Explorer and choose Clickvert.\n\n"
        "On Windows 11, choose Show more options first.",
    )
    sys.exit(0)

sys.exit(main())
