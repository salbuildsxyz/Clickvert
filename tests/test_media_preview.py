"""Tests for the preview engine: frame decoding, seeking, sound, and cleanup.

Sync between sound and picture is measured separately, in test_av_sync.py.
"""

import ctypes
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from ctypes import wintypes
from pathlib import Path

from clickvert import media_preview as mp

from clickvert.ffmpeg import file_url

from .media import FFMPEG, _ffmpeg, make_mp4

SRC = Path(__file__).resolve().parent.parent / "src"


def is_running(pid: int) -> bool:
    """True if the process exists and hasn't exited (Windows)."""
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel32.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


class SizingTests(unittest.TestCase):
    def test_fits_inside_preview_area(self):
        self.assertEqual(mp.preview_size(1920, 1080), (854, 480))
        self.assertEqual(mp.preview_size(3840, 2160), (854, 480))

    def test_portrait(self):
        width, height = mp.preview_size(1080, 1920)
        self.assertEqual(height, 480)
        self.assertLess(width, height)

    def test_never_enlarges_and_stays_even(self):
        self.assertEqual(mp.preview_size(320, 240), (320, 240))
        width, height = mp.preview_size(1001, 563)
        self.assertEqual((width % 2, height % 2), (0, 0))

    def test_frame_start_snaps_to_the_frame_showing_at_that_time(self):
        self.assertAlmostEqual(mp.frame_start(2.37, 25), 2.36)
        self.assertAlmostEqual(mp.frame_start(2.40, 25), 2.40)  # exactly on a frame
        self.assertAlmostEqual(mp.frame_start(1.0, 24000 / 1001), 23 * 1001 / 24000)
        self.assertEqual(mp.frame_start(-1, 30), 0)

    def test_frame_rate_is_capped(self):
        self.assertEqual(mp.preview_fps(60), 30)
        self.assertEqual(mp.preview_fps(24), 24)
        self.assertEqual(mp.preview_fps(None), 30)


@unittest.skipIf(FFMPEG is None or os.name != "nt", "needs FFmpeg on Windows")
class PlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.video = make_mp4(Path(cls._tmp.name) / "clip.mp4", seconds=4, size="640x360", fps=25, silent=True)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.children = mp.ChildProcesses()
        self.addCleanup(self.children.close)

    def player(self):
        return mp.FramePlayer(self.children, FFMPEG, self.video, 320, 180, 25)

    def drain(self, player):
        frames = []
        while not (player.finished.is_set() and player.frames.empty()):
            try:
                frames.append(player.frames.get(timeout=5))
            except Exception:
                break
        return frames

    def test_frames_start_at_the_requested_time(self):
        player = self.player()
        player.start(1.0)
        frames = self.drain(player)
        self.assertAlmostEqual(frames[0].time, 1.0, places=2)
        self.assertEqual(len(frames), 75)  # 3 seconds at 25 fps
        self.assertTrue(all(len(f.rgb) == 320 * 180 * 3 for f in frames))
        self.assertEqual([f.time for f in frames], sorted(f.time for f in frames))

    def test_stop_ends_ffmpeg_and_the_reader_thread(self):
        player = self.player()
        player.start(0.0)
        player.frames.get(timeout=5)
        player.stop()
        self.assertFalse(player.running)
        self.assertFalse(any(is_running(pid) for pid in self.children.pids))
        self.assertFalse(any(t.name == "clickvert-frames" for t in threading.enumerate()))

    def test_restarting_replaces_the_old_decoder(self):
        player = self.player()
        player.start(0.0)
        first_pid = self.children.pids[-1]
        player.start(2.0)
        self.assertFalse(is_running(first_pid))
        self.assertAlmostEqual(player.frames.get(timeout=5).time, 2.0, places=2)
        player.stop()

    def test_grabber_skips_outdated_requests(self):
        got, done = [], threading.Event()

        def on_frame(frame):
            got.append(frame.time)
            if frame.time == 3.5:
                done.set()

        grabber = mp.FrameGrabber(self.children, FFMPEG, self.video, 320, 180, on_frame)
        for position in (0.5, 1.0, 1.5, 2.0, 3.5):  # like dragging quickly
            grabber.request(position)
        self.assertTrue(done.wait(10))
        grabber.close()
        self.assertEqual(got[-1], 3.5)
        self.assertLess(len(got), 5, "every outdated request was fetched")

    def sound(self, video=None):
        audio = mp.AudioPlayer(self.children, FFMPEG, video or self.video, has_audio=True)
        if not audio.available:
            self.skipTest("no sound device")
        self.addCleanup(audio.close)
        audio.set_volume(0)  # silent tests; the clock still runs
        return audio

    def test_sound_waits_for_resume_then_its_clock_runs(self):
        audio = self.sound()
        audio.start(1.0)
        self.assertTrue(audio.ready.wait(5))
        time.sleep(0.2)
        self.assertAlmostEqual(audio.clock(), 1.0, delta=0.001)  # paused: nothing played yet
        audio.resume()
        started = time.perf_counter()
        time.sleep(0.5)
        self.assertAlmostEqual(audio.clock(), 1.0 + time.perf_counter() - started, delta=0.03)
        audio.stop()
        self.assertFalse(audio.running)
        self.assertFalse(any(is_running(pid) for pid in self.children.pids))

    def test_volume_changes_are_instant_and_restart_nothing(self):
        audio = self.sound()
        audio.start(0.0)
        audio.ready.wait(5)
        audio.resume()
        pids = list(self.children.pids)
        for volume in (40, 0, 100, 0):
            audio.set_volume(volume)
        self.assertEqual(audio.volume, 0)
        self.assertEqual(self.children.pids, pids)
        self.assertTrue(audio.running)

    def test_clock_keeps_going_after_a_short_soundtrack_ends(self):
        video = Path(self._tmp.name) / "short-sound.mp4"
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=3",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo,atrim=duration=0.5",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", file_url(video))
        audio = self.sound(video)
        audio.start(0.0)
        audio.ready.wait(5)
        audio.resume()
        time.sleep(1.2)  # well past the end of the sound
        first = audio.clock()
        time.sleep(0.3)
        self.assertGreater(first, 1.0)
        self.assertAlmostEqual(audio.clock() - first, 0.3, delta=0.03)

    def test_no_sound_track(self):
        audio = mp.AudioPlayer(self.children, FFMPEG, self.video, has_audio=False)
        self.assertFalse(audio.available)
        audio.start(0.0)
        self.assertFalse(audio.running)
        self.assertEqual(self.children.pids, [])

    def test_close_stops_everything(self):
        player = self.player()
        player.start(0.0)
        audio = self.sound()
        audio.start(0.0)
        self.children.close()
        audio.close()
        self.assertFalse(audio.available)
        self.assertTrue(wait_until(lambda: not any(is_running(pid) for pid in self.children.pids)))

    def test_children_die_even_if_clickvert_crashes(self):
        """Start FFmpeg from another Python process, then kill that process
        without any cleanup. Windows must end FFmpeg too."""
        script = textwrap.dedent(f"""
            import os, sys, time
            sys.path.insert(0, {str(SRC)!r})
            from clickvert.media_preview import ChildProcesses
            import subprocess
            children = ChildProcesses()
            proc = children.popen([{str(FFMPEG)!r}, "-hide_banner", "-loglevel", "error", "-re",
                                   "-f", "lavfi", "-i", "anullsrc", "-f", "null", "-"],
                                  stdin=subprocess.DEVNULL)
            print(proc.pid, flush=True)
            time.sleep(0.5)
            os._exit(1)  # crash: no cleanup code runs
        """)
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
        pid = int(result.stdout.split()[0])
        self.assertTrue(wait_until(lambda: not is_running(pid)), "FFmpeg outlived the crashed process")


if __name__ == "__main__":
    unittest.main()
