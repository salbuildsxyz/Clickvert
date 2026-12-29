"""Mac support: Finder's Quick Actions, finding FFmpeg, and both windows.

Most of it runs on any system, with the Mac parts switched on by hand. The last
class opens the real windows on whatever system runs the tests.
"""

import gc
import io
import os
import plistlib
import subprocess
import tempfile
import time
import tkinter as tk
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from clickvert import cli, ffmpeg, finder_integration as finder, paths, progress_window as pw, trim_window as tw
from clickvert.errors import IntegrationError

from .media import FFMPEG, make_mp4
from .test_progress_window import tk_available

START = ["/usr/local/bin/python3", "/Users/sam/My Apps/it's here/clickvert"]


class QuickActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "Library" / "Services"
        patcher = mock.patch.object(finder, "refresh_finder")
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self, action, name):
        return plistlib.loads((self.folder / action.folder_name / "Contents" / name).read_bytes())

    def test_every_menu_entry_becomes_a_quick_action(self):
        labels = [(a.label, a.file_type) for a in finder.plan(START)]
        self.assertEqual(labels, [
            ("Clickvert: Convert to GIF", "public.mpeg-4"),
            ("Clickvert: Convert to MP3", "public.mpeg-4"),
            ("Clickvert: Optimize MP4 for Discord", "public.mpeg-4"),
            ("Clickvert: Convert to MP4", "com.compuserve.gif"),
            ("Clickvert: Optimize GIF for Discord", "com.compuserve.gif"),
            ("Clickvert: Trim Video", "public.mpeg-4"),
        ])

    def test_files_say_when_to_show_and_what_to_run(self):
        actions = finder.plan(START)
        finder.install(self.folder, actions)
        for action in actions:
            service = self.read(action, "Info.plist")["NSServices"][0]
            self.assertEqual(service["NSMenuItem"]["default"], action.label)
            self.assertEqual(service["NSSendFileTypes"], [action.file_type])
            step = self.read(action, "document.wflow")["actions"][0]["action"]
            self.assertEqual(step["ActionParameters"]["COMMAND_STRING"], action.command)
            self.assertEqual(step["ActionParameters"]["inputMethod"], 1)

    def test_awkward_paths_are_quoted(self):
        command = finder.plan(START)[0].command
        self.assertIn("""'/Users/sam/My Apps/it'"'"'s here/clickvert' convert --to gif --window "$file\"""", command)

    @unittest.skipIf(os.name == "nt", "needs a Unix shell")
    def test_the_script_really_passes_every_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log"
            program = Path(tmp) / "it's a program"
            program.write_text(f'#!/bin/sh\necho "$1|$2" >> "{log}"\n')
            program.chmod(0o755)
            script = finder.shell_script([str(program)], "trim")
            subprocess.run(["/bin/sh", "-c", script, "sh", "/a b.mp4", "/ü$x.mp4"], check=True)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not (log.exists() and log.read_text().count("\n") == 2):
                time.sleep(0.05)
            self.assertEqual(sorted(log.read_text().splitlines()), ["trim|/a b.mp4", "trim|/ü$x.mp4"])

    def test_installing_twice_changes_nothing_and_uninstall_only_removes_ours(self):
        other = self.folder / "Resize Image.workflow" / "Contents"
        other.mkdir(parents=True)
        (other / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.someone.else"}))
        broken = self.folder / "Broken.workflow"
        broken.mkdir()
        actions = finder.plan(START)
        finder.install(self.folder, actions)
        finder.install(self.folder, actions)
        self.assertEqual(len(finder.installed(self.folder)), len(actions))
        self.assertEqual(len(finder.uninstall(self.folder)), len(actions))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["Broken.workflow", "Resize Image.workflow"])

    def test_never_overwrites_someone_elses_action(self):
        action = finder.plan(START)[0]
        theirs = self.folder / action.folder_name / "Contents"
        theirs.mkdir(parents=True)
        (theirs / "keep.txt").write_text("mine")
        with self.assertRaises(IntegrationError):
            finder.install(self.folder, [action])
        self.assertEqual((theirs / "keep.txt").read_text(), "mine")

    def test_install_command_on_a_mac(self):
        with mock.patch.object(cli.sys, "platform", "darwin"), \
                mock.patch.object(finder, "services_folder", return_value=self.folder), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["install", "--dry-run"]), 0)
            self.assertFalse(self.folder.exists())
            self.assertEqual(cli.main(["install"]), 0)
            self.assertEqual(len(finder.installed(self.folder)), 6)
            self.assertEqual(cli.main(["uninstall"]), 0)
        self.assertEqual(finder.installed(self.folder), [])
        self.assertIn("Quick Actions", out.getvalue())


class MacDetailsTests(unittest.TestCase):
    def test_ffmpeg_is_found_although_finder_has_a_short_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp) / ffmpeg.EXE_NAME
            program.write_bytes(b"")
            with mock.patch.object(ffmpeg.sys, "platform", "darwin"), \
                    mock.patch.object(ffmpeg, "MAC_FOLDERS", ("/nowhere", tmp)), \
                    mock.patch.dict(os.environ, {"PATH": "", "CLICKVERT_FFMPEG": ""}):
                self.assertEqual(ffmpeg.find_ffmpeg(), program)

    def test_show_in_folder_uses_finder(self):
        with mock.patch.object(pw.sys, "platform", "darwin"), mock.patch.object(pw.subprocess, "Popen") as popen:
            pw.show_in_folder(Path("/tmp/a b.mp4"))
        popen.assert_called_once_with(["open", "-R", str(Path("/tmp/a b.mp4"))])

    def test_disks_without_hard_links(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(paths.os, "name", "posix"), \
                mock.patch.object(paths.os, "link", side_effect=PermissionError):
            new, wanted = os.path.join(tmp, "new"), os.path.join(tmp, "wanted")
            for text in ("one", "two"):
                with open(new, "w") as file:
                    file.write(text)
                if text == "one":
                    paths._move_without_overwrite(new, wanted)
                else:
                    with self.assertRaises(FileExistsError):
                        paths._move_without_overwrite(new, wanted)
            with open(wanted) as file:
                self.assertEqual(file.read(), "one")


@unittest.skipUnless(tk_available() and FFMPEG is not None, "needs a display and FFmpeg")
class RealWindowTests(unittest.TestCase):
    """Opens both windows with a real video, on Windows or a Mac."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.video = make_mp4(Path(tmp.name) / "clip.mp4", seconds=2, silent=True)
        self.root = tk.Tk()
        self.root.withdraw()
        pw.apply_style(self.root)

    def tearDown(self):
        self.root = self.window = None
        gc.collect()

    def pump_until(self, condition, timeout=60):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            self.root.update()
            time.sleep(0.005)

    def test_convert(self):
        self.window = window = pw.ProgressWindow(self.root, self.video, "discord")
        window.start()
        self.pump_until(lambda: window.finished)
        self.assertEqual(window.exit_code, 0)
        self.assertTrue(window.output_path.is_file())
        window.close()

    def test_play_and_trim(self):
        self.window = window = tw.TrimWindow(self.root, FFMPEG, self.video, ffmpeg.probe(FFMPEG, self.video))
        window.play()
        self.pump_until(lambda: window.frames_shown >= 5)
        window.pause()
        window.set_selection(0.5, 1.5)
        window.export()
        self.pump_until(lambda: not window.exporting)
        self.assertAlmostEqual(ffmpeg.probe(FFMPEG, window.output_path).duration, 1.0, delta=0.1)
        window.close()

    def test_same_size_on_a_mac(self):
        """Tk measures a Mac's screen differently; the windows must not shrink."""
        with mock.patch.object(pw.sys, "platform", "darwin"):
            pw.apply_style(self.root)
        self.assertAlmostEqual(self.root.winfo_fpixels("1i"), 96, delta=1)
        self.root.destroy()


if __name__ == "__main__":
    unittest.main()
