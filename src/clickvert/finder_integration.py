"""The Finder right-click menu on a Mac: "Quick Actions ▸ Clickvert: Convert to GIF".

A Quick Action is a small folder ending in ``.workflow`` inside
``~/Library/Services``. It holds two files: ``Info.plist`` says when Finder
shows it (which file types), and ``document.wflow`` says what it does (here:
one "Run Shell Script" step that starts Clickvert). They are the same files
Apple's Automator app writes, so nothing is installed into Finder itself and
no admin rights are needed.

Each folder carries our own identifier. Uninstalling only deletes folders that
have it, and nothing else.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from .conversions import CONVERSIONS
from .errors import IntegrationError
from .shell_integration import TOOLS

IDENTIFIER = "io.github.salbuildsxyz.clickvert."
FILE_TYPES = {".mp4": "public.mpeg-4", ".gif": "com.compuserve.gif"}  # Apple's names for them


@dataclass(frozen=True)
class QuickAction:
    id: str  # "mp4-gif"
    label: str  # "Clickvert: Convert to GIF"
    file_type: str
    command: str

    @property
    def folder_name(self) -> str:
        return self.label.replace(":", " -") + ".workflow"  # Finder can't show ":" in names


def services_folder() -> Path:
    return Path.home() / "Library" / "Services"


def launcher() -> list[str]:
    """What starts Clickvert: the packaged app, or Python plus the source folder."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve().parent)]


def shell_script(start: list[str], arguments: str) -> str:
    """Open one window per selected file, without making Finder wait for them."""
    program = " ".join(shlex.quote(part) for part in start)
    return f'for file in "$@"; do\n  nohup {program} {arguments} "$file" >/dev/null 2>&1 &\ndone\n'


def plan(start: list[str]) -> list[QuickAction]:
    entries = [(c.source_ext, c.id, c.label, f"convert --to {c.id} --window") for c in CONVERSIONS]
    entries += [(t.source_ext, t.id, t.label.rstrip("."), t.id) for t in TOOLS]
    return [QuickAction(f"{ext[1:]}-{name}", f"Clickvert: {label}", FILE_TYPES[ext], shell_script(start, arguments))
            for ext, name, label, arguments in entries]


def info_plist(action: QuickAction) -> dict:
    return {
        "CFBundleIdentifier": IDENTIFIER + action.id,
        "CFBundleName": action.label,
        "NSServices": [{
            "NSMenuItem": {"default": action.label},
            "NSMessage": "runWorkflowAsService",
            "NSRequiredContext": {"NSApplicationIdentifier": "com.apple.finder"},
            "NSSendFileTypes": [action.file_type],
        }],
    }


def workflow(action: QuickAction) -> dict:
    """The Automator document: a single "Run Shell Script" step that gets the files as arguments."""
    text = {"Container": "List", "Types": ["com.apple.cocoa.string"]}
    step = {
        "AMAccepts": {**text, "Optional": True},
        "AMActionVersion": "2.0.3",
        "AMApplication": ["Automator"],
        "AMParameterProperties": {name: {} for name in (
            "COMMAND_STRING", "CheckedForUserDefaultShell", "inputMethod", "shell", "source")},
        "AMProvides": text,
        "ActionBundlePath": "/System/Library/Automator/Run Shell Script.action",
        "ActionName": "Run Shell Script",
        "ActionParameters": {
            "COMMAND_STRING": action.command,
            "CheckedForUserDefaultShell": True,
            "inputMethod": 1,  # files arrive as "$@", not on standard input
            "shell": "/bin/sh",
            "source": "",
        },
        "BundleIdentifier": "com.apple.RunShellScript",
        "CFBundleVersion": "2.0.3",
        "CanShowSelectedItemsWhenRun": False,
        "CanShowWhenRun": True,
        "Category": ["AMCategoryUtilities"],
        "Class Name": "RunShellScriptAction",
        **{name: str(uuid.uuid5(uuid.NAMESPACE_URL, IDENTIFIER + action.id + name)).upper()
           for name in ("InputUUID", "OutputUUID", "UUID")},
    }
    return {
        "AMApplicationBuild": "523",
        "AMApplicationVersion": "2.10",
        "AMDocumentVersion": "2",
        "actions": [{"action": step, "isViewVisible": 1}],
        "connectors": {},
        "workflowMetaData": {
            "serviceApplicationBundleID": "com.apple.finder",
            "serviceInputTypeIdentifier": "com.apple.Automator.fileSystemObject",
            "serviceOutputTypeIdentifier": "com.apple.Automator.nothing",
            "serviceProcessesInput": 0,
            "workflowTypeIdentifier": "com.apple.Automator.servicesMenu",
        },
    }


def installed(folder: Path) -> list[Path]:
    """The Quick Actions in ``folder`` that Clickvert made."""
    found = []
    for path in sorted(folder.glob("*.workflow")):
        try:
            info = plistlib.loads((path / "Contents" / "Info.plist").read_bytes())
            ours = str(info.get("CFBundleIdentifier", "")).startswith(IDENTIFIER)
        except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
            continue  # not readable: not ours to touch
        if ours and not path.is_symlink():
            found.append(path)
    return found


def install(folder: Path, actions: list[QuickAction]) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        uninstall(folder)  # start clean, so no outdated entries survive
        for action in actions:
            contents = folder / action.folder_name / "Contents"
            contents.mkdir(parents=True)  # fails rather than touch someone else's action of this name
            (contents / "Info.plist").write_bytes(plistlib.dumps(info_plist(action)))
            (contents / "document.wflow").write_bytes(plistlib.dumps(workflow(action)))
    except OSError as exc:
        raise IntegrationError("Your Mac refused to add the right-click menu.", details=repr(exc)) from exc
    refresh_finder()


def uninstall(folder: Path) -> list[Path]:
    """Delete Clickvert's Quick Actions. Returns the ones that existed."""
    removed = installed(folder)
    try:
        for path in removed:
            shutil.rmtree(path)
    except OSError as exc:
        raise IntegrationError("Your Mac refused to remove the right-click menu.", details=repr(exc)) from exc
    if removed:
        refresh_finder()
    return removed


def refresh_finder() -> None:
    """Ask macOS to look for new Quick Actions now rather than at the next login."""
    tool = "/System/Library/CoreServices/pbs"
    if os.path.exists(tool):
        try:
            subprocess.run([tool, "-update"], capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass  # they still appear after logging in again
