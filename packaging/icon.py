"""Generate the Windows icon from the same artwork used in the app."""
import tkinter as tk
from PIL import Image
from clickvert.progress_window import _app_icon

root = tk.Tk()
root.withdraw()
_app_icon(root).write("build/icon.png", format="png")
root.destroy()
Image.open("build/icon.png").save("build/clickvert.ico", sizes=[(16, 16), (24, 24), (32, 32)])
