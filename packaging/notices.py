"""Collect runtime notices from the Python installation used for the build."""
from importlib.metadata import distribution
from pathlib import Path
import sys

runtime = Path(sys.base_prefix)
installer = distribution("pyinstaller")
copying = next(f for f in installer.files if f.name == "COPYING.txt")
notices = {
    "Clickvert": Path("LICENSE"),
    "Python": runtime / "LICENSE.txt",
    "Tk": runtime / "tcl/tk8.6/license.terms",
    "PyInstaller bootloader": Path(installer.locate_file(copying)),
}
with Path("dist/NOTICES.txt").open("w", encoding="utf-8") as output:
    for name, file in notices.items():
        output.write(f"{name}\n{'=' * len(name)}\n\n{file.read_text(encoding='utf-8')}\n\n")
