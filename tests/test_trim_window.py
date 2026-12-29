"""Tests for the Trim Video window: preview, playback, seeking, sound,
choosing the section (handles, buttons, typed times) and saving it.

The window is kept hidden. Videos have silent soundtracks, so the sound
really plays without making noise. Sync between sound and picture is measured
in test_av_sync.py.
"""

import gc
import hashlib
import os
import shutil
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from clickvert import cli, trim_window as tw
from clickvert.errors import ConversionCancelledError, ConversionFailedError
from clickvert.ffmpeg import probe
from clickvert.paths import TEMP_MARKER
from clickvert.progress_window import apply_style
from clickvert.trim import MIN_LENGTH

from .media import FFMPEG, make_mp4
from .test_media_preview import is_running
from .test_progress_window import tk_available


class FormatTimeTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(tw.format_time(0), "0:00.00")
        self.assertEqual(tw.format_time(65.4), "1:05.40")
        self.assertEqual(tw.format_time(3723.5), "1:02:03.50")
        self.assertEqual(tw.format_time(59.999), "1:00.00")
        self.assertEqual(tw.format_time(-1), "0:00.00")


@unittest.skipUnless(tk_available(), "no display available for tkinter")
class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.events = []
        self.timeline = tw.Timeline(
            self.root, 100.0, scale=1.0,
            on_scrub_start=lambda: self.events.append("start"),
            on_scrub=lambda t: self.events.append(round(t, 1)),
            on_scrub_end=lambda t: self.events.append(("end", round(t, 1))),
        )
        self.timeline.configure(width=220)  # track runs from x=10 to x=210

    def tearDown(self):
        self.root.destroy()
        self.root = self.timeline = None
        gc.collect()

    def test_position_mapping(self):
        self.assertEqual(self.timeline.x_to_time(10), 0)
        self.assertEqual(self.timeline.x_to_time(110), 50)
        self.assertEqual(self.timeline.x_to_time(210), 100)
        self.assertEqual(self.timeline.time_to_x(25), 60)

    def test_clicks_outside_the_track_are_clamped(self):
        self.assertEqual(self.timeline.x_to_time(-50), 0)
        self.assertEqual(self.timeline.x_to_time(500), 100)

    def test_click_and_drag(self):
        class Event:
            def __init__(self, x):
                self.x = x

        # Real mouse events need a visible window, so call the handlers the
        # bindings use: press at x=60, drag through x=110, release at x=160.
        self.timeline._press(Event(60))
        self.timeline._on_scrub(self.timeline.x_to_time(110))
        self.timeline._on_scrub_end(self.timeline.x_to_time(160))
        self.assertEqual(self.events, ["start", 25.0, 50.0, ("end", 75.0)])

    def test_no_handles_without_trim_callbacks(self):
        self.assertIsNone(self.timeline.handle_at(10))


class Event:
    def __init__(self, x=0, widget=None):
        self.x, self.widget = x, widget


@unittest.skipUnless(tk_available(), "no display available for tkinter")
class TimelineHandleTests(unittest.TestCase):
    """The start/end handles. Track runs from x=10 to x=210 over 100 s."""

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.events = []
        self.timeline = tw.Timeline(
            self.root, 100.0, scale=1.0,
            on_scrub_start=lambda: self.events.append("scrub-start"),
            on_scrub=lambda t: self.events.append(("scrub", round(t))),
            on_scrub_end=lambda t: self.events.append(("scrub-end", round(t))),
            on_trim=lambda which, t: self.events.append((which, round(t))),
            on_trim_end=lambda which: self.events.append((which, "done")),
        )
        self.timeline.configure(width=220)
        self.timeline.set_selection(20, 80)  # handles at x=50 and x=170

    def tearDown(self):
        self.root.destroy()
        self.root = self.timeline = None
        gc.collect()

    def test_grabbing_handles(self):
        self.assertEqual(self.timeline.handle_at(52), "start")
        self.assertEqual(self.timeline.handle_at(166), "end")
        self.assertIsNone(self.timeline.handle_at(110))

    def test_overlapping_handles_are_picked_by_side(self):
        self.timeline.set_selection(50, 50.5)
        self.assertEqual(self.timeline.handle_at(108), "start")
        self.assertEqual(self.timeline.handle_at(112), "end")

    def test_dragging_a_handle(self):
        self.timeline._press(Event(50))
        self.timeline._motion(Event(70))
        self.timeline._release(Event(70))
        self.assertEqual(self.events, [("start", 20), ("start", 30), ("start", "done")])

    def test_clicking_elsewhere_seeks(self):
        self.timeline._press(Event(110))
        self.timeline._motion(Event(130))
        self.timeline._release(Event(130))
        self.assertEqual(self.events, ["scrub-start", ("scrub", 50), ("scrub", 60), ("scrub-end", 60)])

    def test_disabled_timeline_ignores_clicks(self):
        self.timeline.enabled = False
        self.timeline._press(Event(50))
        self.timeline._motion(Event(70))
        self.timeline._release(Event(70))
        self.assertEqual(self.events, [])


@unittest.skipUnless(tk_available() and FFMPEG is not None and os.name == "nt", "needs a display and FFmpeg")
class TrimWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        folder = Path(cls._tmp.name)
        cls.video = make_mp4(folder / "clip.mp4", seconds=3, size="640x360", fps=25, silent=True)
        cls.silent_video = make_mp4(folder / "no-sound.mp4", seconds=2, audio=False)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        apply_style(self.root)
        self.window = None

    def tearDown(self):
        if self.window is not None and not self.window.closed:
            self.window.close()
        self.root = self.window = None
        gc.collect()  # free Tk objects on this thread (see test_progress_window)

    def open(self, video=None):
        video = video or self.video
        self.window = tw.TrimWindow(self.root, FFMPEG, video, probe(FFMPEG, video))
        return self.window

    def pump_until(self, condition, timeout=15):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("timed out")
            self.root.update()
            time.sleep(0.005)

    def pump_for(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(0.005)

    def label(self, widget):
        return str(widget.cget("text"))

    # --- opening ------------------------------------------------------------------

    def test_opens_on_the_first_frame_with_duration(self):
        window = self.open()
        self.pump_until(lambda: window.frames_shown >= 1)
        self.assertEqual(self.label(window.time_label), "0:00.00 / 0:03.00")
        self.assertIn("clip.mp4", self.root.title())
        self.assertFalse(window.playing)

    def test_preview_is_scaled_to_fit(self):
        with mock.patch.object(self.root, "winfo_screenheight", return_value=1080), \
                mock.patch.object(self.root, "winfo_screenwidth", return_value=1920):
            window = self.open()
        self.assertEqual((window.photo.width(), window.photo.height()), (640, 360))

    # --- playback -----------------------------------------------------------------

    def test_play_follows_real_time(self):
        window = self.open()
        window.play()
        self.assertEqual(self.label(window.play_button), "❚❚  Pause")
        self.pump_until(lambda: window.frames_shown >= 3)
        start_position, start_clock = window.position, time.monotonic()
        self.pump_for(1.0)
        elapsed = window.position - start_position
        self.assertAlmostEqual(elapsed, time.monotonic() - start_clock, delta=0.15)
        self.assertGreater(window.frames_shown, 20)

    def test_pause_stops_video_and_sound(self):
        window = self.open()
        window.play()
        self.pump_until(lambda: window.frames_shown >= 3)
        self.assertTrue(window.player.running)
        window.pause()
        paused_at = window.position
        self.pump_for(0.3)
        self.assertEqual(window.position, paused_at)
        self.assertFalse(window.player.running)
        self.assertFalse(window.audio.running)
        self.assertEqual(self.label(window.play_button), "▶  Play")

    def test_plays_to_the_end_and_stops(self):
        window = self.open()
        window.seek(2.5)
        window.play()
        self.pump_until(lambda: not window.playing, timeout=10)
        self.assertAlmostEqual(window.position, 3.0, delta=0.05)
        self.assertFalse(window.player.running)

    def test_play_at_the_end_starts_over(self):
        window = self.open()
        window.seek(3.0)
        window.play()
        self.pump_until(lambda: window.frames_shown >= 2)
        self.assertLess(window.position, 1.0)

    # --- seeking ------------------------------------------------------------------

    def test_seek_while_paused_shows_that_frame(self):
        window = self.open()
        self.pump_until(lambda: window.frames_shown >= 1)
        shown = window.frames_shown
        window.seek(1.5)
        self.pump_until(lambda: window.frames_shown > shown)
        self.assertEqual(self.label(window.time_label), "0:01.50 / 0:03.00")
        self.assertEqual(window.timeline.position, 1.5)

    def test_seek_is_clamped(self):
        window = self.open()
        window.seek(-5)
        self.assertEqual(window.position, 0)
        window.seek(99)
        self.assertEqual(window.position, 3.0)

    def test_seek_while_playing_keeps_playing(self):
        window = self.open()
        window.play()
        self.pump_until(lambda: window.frames_shown >= 2)
        window.seek(2.0)
        self.assertTrue(window.playing)
        self.pump_for(0.3)
        self.assertGreaterEqual(window.position, 2.0)

    def test_dragging_the_timeline_pauses_then_resumes(self):
        window = self.open()
        window.play()
        self.pump_until(lambda: window.frames_shown >= 2)
        window._scrub_start()
        self.assertFalse(window.playing)
        window._scrub(1.0)
        window._scrub(2.2)
        window._scrub_end(2.2)
        self.assertTrue(window.playing)
        self.assertGreaterEqual(window.current_time(), 2.2)

    def test_keyboard_shortcuts_are_bound(self):
        self.open()
        for key in ("<space>", "<Left>", "<Right>", "<Home>", "<End>"):
            self.assertTrue(self.root.bind(key), key)

    # --- sound --------------------------------------------------------------------

    def test_sound_plays_with_the_video(self):
        window = self.open()
        if not window.audio.available:
            self.skipTest("no sound device")
        window.play()
        self.pump_until(lambda: window._started)
        self.assertTrue(window.audio.running)

    def test_mute_and_unmute_are_instant_and_keep_the_clock(self):
        window = self.open()
        if not window.audio.available:
            self.skipTest("no sound device")
        window.play()
        self.pump_until(lambda: window._started)
        pids = list(window.children.pids)
        window.toggle_mute()
        self.assertEqual(window.audio.volume, 0)
        self.assertEqual(self.label(window.mute_button), "Unmute")
        self.assertTrue(window.audio.running, "muting must not stop the sound clock")
        window.toggle_mute()
        self.assertEqual(window.audio.volume, tw.DEFAULT_VOLUME)
        self.assertEqual(window.children.pids, pids, "mute/unmute restarted FFmpeg")

    def test_volume_slider_applies_immediately(self):
        window = self.open()
        if not window.audio.available:
            self.skipTest("no sound device")
        window.play()
        pids = list(window.children.pids)
        for value in (70, 60, 50, 40):  # dragging the slider
            window.volume.set(value)
            window._volume_changed()
            self.assertEqual(window.audio.volume, value)
        self.assertEqual(window.children.pids, pids)

    def test_video_without_sound(self):
        window = self.open(self.silent_video)
        self.assertIn("disabled", window.mute_button.state())
        self.assertEqual(self.label(window.sound_note), "No sound track")
        window.play()
        self.pump_until(lambda: window.frames_shown >= 2)
        self.assertFalse(window.audio.running)

    def test_without_a_sound_device(self):
        with mock.patch("clickvert.media_preview._WaveOut.open", return_value=None):
            window = self.open()
        self.assertEqual(self.label(window.sound_note), "No sound (no audio device found)")
        window.play()
        self.pump_until(lambda: window.frames_shown >= 2)  # video still plays

    # --- closing ------------------------------------------------------------------

    def test_closing_leaves_nothing_running(self):
        window = self.open()
        window.play()
        self.pump_until(lambda: window.frames_shown >= 2)
        window.seek(1.0)
        pids = list(window.children.pids)
        window.close()
        self.assertTrue(window.closed)
        self.assertGreaterEqual(len(pids), 2)
        deadline = time.monotonic() + 5
        while any(is_running(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if is_running(pid)], [])

    def test_close_twice_is_harmless(self):
        window = self.open()
        window.close()
        window.close()


class FakeTrimJob:
    """Behaves like TrimJob, but the test decides when it finishes."""

    instances = []

    def __init__(self, input_path, start, end, *, precise, ffmpeg_path=None, on_progress=None):
        self.input_path, self.start, self.end, self.precise = Path(input_path), start, end, precise
        self.on_progress = on_progress
        self.finish = threading.Event()
        self.error = None
        self.note = "Kept 0:01.00 to 0:02.00 (0:01.00 long)."
        self._cancel = threading.Event()
        FakeTrimJob.instances.append(self)

    def cancel(self):
        self._cancel.set()

    @property
    def cancel_requested(self):
        return self._cancel.is_set()

    def run(self):
        self.on_progress(0.25)
        while not self.finish.wait(0.01):
            if self._cancel.is_set():
                time.sleep(0.05)  # like FFmpeg taking a moment to stop
                raise ConversionCancelledError("Trimming cancelled.")
        if self.error:
            raise self.error
        output = self.input_path.with_name(self.input_path.stem + "_trimmed.mp4")
        output.write_bytes(b"trimmed")
        return output


@unittest.skipUnless(tk_available() and FFMPEG is not None and os.name == "nt", "needs a display and FFmpeg")
class TrimSectionTests(unittest.TestCase):
    """Choosing the section and saving it."""

    @classmethod
    def setUpClass(cls):
        cls._samples = tempfile.TemporaryDirectory()
        samples = Path(cls._samples.name)
        cls.sample = make_mp4(samples / "clip.mp4", seconds=3, size="320x180", fps=25, silent=True)
        cls.long_sample = make_mp4(samples / "long.mp4", seconds=40, size="1280x720", noisy=True)

    @classmethod
    def tearDownClass(cls):
        cls._samples.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.video = self.dir / "clip.mp4"
        shutil.copyfile(self.sample, self.video)
        self.root = tk.Tk()
        self.root.withdraw()
        apply_style(self.root)
        self.window = None
        FakeTrimJob.instances = []

    def tearDown(self):
        window = self.window
        if window is not None and not window.closed:
            if window.exporting:
                window.job.cancel()
                window.export_thread.join()
                window._poll_export()
            if not window.closed:
                window.close()
        self.root = self.window = None
        gc.collect()

    def open(self, video=None, job_factory=FakeTrimJob):
        video = video or self.video
        self.window = tw.TrimWindow(self.root, FFMPEG, video, probe(FFMPEG, video), job_factory=job_factory)
        return self.window

    def pump_until(self, condition, timeout=15):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("timed out")
            self.root.update()
            time.sleep(0.005)

    def status(self):
        return str(self.window.status_label.cget("text"))

    def files(self):
        return sorted(p.name for p in self.dir.iterdir())

    # --- the starting state ---------------------------------------------------------

    def test_starts_with_the_whole_video_selected(self):
        window = self.open()
        self.assertEqual((window.sel_start, window.sel_end), (0.0, 3.0))
        self.assertEqual(window.start_text.get(), "0:00.00")
        self.assertEqual(window.end_text.get(), "0:03.00")
        self.assertEqual(str(window.length_label.cget("text")), "Length 0:03.00")
        self.assertTrue(window.precise.get(), "Exact is the default")

    def test_window_fits_on_a_small_screen(self):
        """The controls never need more room than the preview leaves for them."""
        window = self.open()
        window.export()  # the tallest state: progress bar and Cancel showing
        self.root.update_idletasks()
        controls = self.root.winfo_reqheight() - window.height
        self.assertLessEqual(controls, window._px(tw.CONTROLS_HEIGHT))
        FakeTrimJob.instances[-1].finish.set()

    def test_preview_shrinks_on_small_screens(self):
        with mock.patch.object(self.root, "winfo_screenheight", return_value=768), \
                mock.patch.object(self.root, "winfo_screenwidth", return_value=1366):
            big = make_mp4(self.dir / "big.mp4", seconds=1, size="1280x720", audio=False)
            window = self.open(big)
        self.assertLessEqual(window.height, 768 - window._px(tw.CONTROLS_HEIGHT + tw.SCREEN_MARGIN))
        self.assertAlmostEqual(window.width / window.height, 16 / 9, delta=0.02)

    # --- handles --------------------------------------------------------------------

    def test_dragging_the_start_handle_shows_that_frame(self):
        window = self.open()
        self.pump_until(lambda: window.frames_shown >= 1)
        shown = window.frames_shown
        window._drag_handle("start", 1.2)
        self.assertEqual(window.sel_start, 1.2)
        self.assertEqual(window.position, 1.2)
        self.assertEqual(window.start_text.get(), "0:01.20")
        self.assertEqual(window.timeline.selection, (1.2, 3.0))
        self.pump_until(lambda: window.frames_shown > shown)

    def test_dragging_the_end_handle_shows_the_last_frame_kept(self):
        window = self.open()
        window._drag_handle("end", 2.0)
        self.assertEqual(window.sel_end, 2.0)
        self.assertAlmostEqual(window.position, 2.0 - 1 / 25)
        self.assertEqual(str(window.length_label.cget("text")), "Length 0:02.00")

    def test_handles_cannot_cross(self):
        window = self.open()
        window._drag_handle("end", 1.0)
        window._drag_handle("start", 2.5)
        self.assertAlmostEqual(window.sel_start, 1.0 - MIN_LENGTH)
        self.assertEqual(window.sel_end, 1.0)
        window._drag_handle("end", 0.0)
        self.assertAlmostEqual(window.sel_end, window.sel_start + MIN_LENGTH)

    def test_dragging_a_handle_pauses_playback(self):
        window = self.open()
        window.play()
        window._drag_handle("start", 0.5)
        self.assertFalse(window.playing)

    # --- buttons and keys -----------------------------------------------------------

    def test_set_start_and_end_here(self):
        window = self.open()
        window.seek(0.8)
        window.set_start_here()
        window.seek(2.1)
        window.set_end_here()
        self.assertEqual((window.sel_start, window.sel_end), (0.8, 2.1))

    def test_setting_start_after_the_end_moves_the_end(self):
        window = self.open()
        window.seek(1.0)
        window.set_end_here()
        window.seek(2.0)
        window.set_start_here()
        self.assertEqual((window.sel_start, window.sel_end), (2.0, 3.0))

    def test_setting_end_before_the_start_moves_the_start(self):
        window = self.open()
        window.seek(2.0)
        window.set_start_here()
        window.seek(1.0)
        window.set_end_here()
        self.assertEqual((window.sel_start, window.sel_end), (0.0, 1.0))

    def test_start_at_the_very_end_is_explained(self):
        window = self.open()
        window.seek(3.0)
        window.set_start_here()
        self.assertEqual(window.sel_start, 0.0)
        self.assertIn("before the end", self.status())

    def test_i_and_o_keys_are_bound(self):
        self.open()
        for key in ("<KeyPress-i>", "<KeyPress-o>", "<KeyPress-I>", "<KeyPress-O>"):
            self.assertTrue(self.root.bind(key), key)

    def test_shortcuts_leave_typing_alone(self):
        window = self.open()
        calls = []
        handler = window._shortcut(lambda: calls.append(1), skip=("TButton",))
        self.assertIsNone(handler(Event(widget=window.start_entry)))  # typing "i" or space in a time box
        self.assertIsNone(handler(Event(widget=window.save_button)))  # Space presses the focused button
        self.assertEqual(handler(Event(widget=self.root)), "break")
        self.assertEqual(calls, [1])

    def test_play_selection_stops_at_the_end(self):
        window = self.open()
        window.set_selection(1.0, 1.6)
        window.play_selection()
        self.assertTrue(window.playing)
        self.pump_until(lambda: not window.playing, timeout=10)
        self.assertAlmostEqual(window.position, 1.6, delta=0.001)

    def test_pausing_keeps_the_picture_where_it_stopped(self):
        """The still fetched when "Play selection" was pressed must not appear after pausing."""
        window = self.open()
        window.set_selection(1.0, 1.8)
        window.play_selection()
        self.pump_until(lambda: window.position > 1.5, timeout=10)
        window.pause()
        shown = window.frames_shown
        until = time.monotonic() + 0.3
        self.pump_until(lambda: time.monotonic() > until)
        self.assertEqual(window.frames_shown, shown)

    # --- typed times ----------------------------------------------------------------

    def test_typed_times_are_applied(self):
        window = self.open()
        window.start_text.set("0:00.5")
        self.assertTrue(window._entry_done("start"))
        window.end_text.set("2,25")
        self.assertTrue(window._entry_done("end"))
        self.assertEqual((window.sel_start, window.sel_end), (0.5, 2.25))
        self.assertEqual(window.start_text.get(), "0:00.50")  # tidied up
        self.assertAlmostEqual(window.position, 2.25 - 1 / 25)  # shows the last frame kept

    def test_bad_typed_time_is_explained_and_changes_nothing(self):
        window = self.open()
        for start, end, message in (("abc", "0:03.00", "isn't a time"), ("2", "1", "after the start"),
                                    ("0", "9", "after the end of the video")):
            with self.subTest(start=start, end=end):
                window.start_text.set(start)
                window.end_text.set(end)
                self.assertFalse(window._entry_done("start"))
                self.assertIn(message, self.status())
                self.assertEqual(str(window.status_label.cget("style")), "StatusError.TLabel")
                self.assertEqual((window.sel_start, window.sel_end), (0.0, 3.0))

    def test_fixing_a_bad_time_clears_the_error(self):
        window = self.open()
        window.start_text.set("abc")
        window._entry_done("start")
        window.start_text.set("1")
        window._entry_done("start")
        self.assertEqual(self.status(), "")

    def test_untouched_boxes_keep_exact_times(self):
        """The boxes show 1/100 s; that rounding must not move a dragged handle."""
        window = self.open()
        window._drag_handle("start", 1.2345)
        self.assertTrue(window._apply_typed_times())
        self.assertEqual(window.sel_start, 1.2345)

    def test_mode_help_changes(self):
        window = self.open()
        window.precise.set(False)
        window._mode_changed()
        self.assertIn("start a few seconds early", str(window.mode_help.cget("text")))

    # --- saving (with a stand-in job) ---------------------------------------------------

    def test_save_runs_in_the_background_and_reports_the_file(self):
        window = self.open()
        window.set_selection(1.0, 2.0)
        window.precise.set(False)
        window.export()
        job = FakeTrimJob.instances[-1]
        self.assertEqual((job.start, job.end, job.precise), (1.0, 2.0, False))
        self.assertTrue(window.exporting)
        self.assertIn("disabled", window.save_button.state())
        self.assertFalse(window.timeline.enabled)
        self.pump_until(lambda: str(window.export_percent.cget("text")) == "25%")

        window.play()  # ignored while saving
        self.assertFalse(window.playing)
        window.export()  # a second save can't start
        self.assertEqual(len(FakeTrimJob.instances), 1)

        job.finish.set()
        self.pump_until(lambda: not window.exporting)
        self.assertIn("Saved as clip_trimmed.mp4", self.status())
        self.assertIn("Kept 0:01.00", self.status())
        self.assertTrue(window.show_button.grid_info())
        self.assertNotIn("disabled", window.save_button.state())
        self.assertTrue(window.timeline.enabled)
        self.assertEqual(window.output_path, self.dir / "clip_trimmed.mp4")
        with mock.patch("clickvert.progress_window.subprocess.Popen") as popen:
            window.show_in_folder()
        popen.assert_called_once_with(f'explorer /select,"{self.dir / "clip_trimmed.mp4"}"')

    def test_save_error_is_shown_and_controls_come_back(self):
        window = self.open()
        window.export()
        job = FakeTrimJob.instances[-1]
        job.error = ConversionFailedError("FFmpeg couldn't trim “clip.mp4”. The file may be damaged.")
        job.finish.set()
        self.pump_until(lambda: not window.exporting)
        self.assertIn("couldn't trim", self.status())
        self.assertEqual(str(window.status_label.cget("style")), "StatusError.TLabel")
        self.assertFalse(window.show_button.grid_info())
        self.assertNotIn("disabled", window.save_button.state())

    def test_unexpected_crash_in_save_is_reported(self):
        window = self.open()
        window.export()
        FakeTrimJob.instances[-1].error = RuntimeError("boom")
        FakeTrimJob.instances[-1].finish.set()
        self.pump_until(lambda: not window.exporting)
        self.assertIn("unexpected", self.status())

    def test_cancel_save(self):
        window = self.open()
        window.export()
        window.cancel_export()
        self.assertEqual(self.status(), "Cancelling…")
        self.assertIn("disabled", window.cancel_button.state())
        self.pump_until(lambda: not window.exporting)
        self.assertEqual(self.status(), "Cancelled. Nothing was saved.")
        self.assertEqual(self.files(), ["clip.mp4"])

    def test_closing_while_saving_cancels_first(self):
        window = self.open()
        window.export()
        window.close()
        self.assertFalse(window.closed, "must wait for the save to stop")
        self.assertTrue(FakeTrimJob.instances[-1].cancel_requested)
        deadline = time.monotonic() + 10
        while not window.closed and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.005)
        self.assertTrue(window.closed)
        self.assertEqual(self.files(), ["clip.mp4"])

    def test_invalid_times_block_saving(self):
        window = self.open()
        window.end_text.set("nope")
        window.export()
        self.assertFalse(window.exporting)
        self.assertEqual(FakeTrimJob.instances, [])
        self.assertIn("isn't a time", self.status())

    # --- saving for real ------------------------------------------------------------

    def test_real_save_fast_and_precise(self):
        before = hashlib.sha256(self.video.read_bytes()).hexdigest()
        window = self.open(job_factory=tw.TrimJob)
        window.set_selection(0.5, 1.5)
        # The sample's only keyframe is at 0 s, so Fast starts there: 0-1.5 s.
        for precise, name, length in ((True, "clip_trimmed.mp4", 1.0), (False, "clip_trimmed (1).mp4", 1.5)):
            window.precise.set(precise)
            window.export()
            self.pump_until(lambda: not window.exporting, timeout=60)
            self.assertIn(f"Saved as {name}", self.status())
            info = probe(FFMPEG, self.dir / name)
            self.assertAlmostEqual(info.duration, length, delta=0.1)
        self.assertIn("Quick had to start 0:00.50 before your start", self.status())
        self.assertEqual(hashlib.sha256(self.video.read_bytes()).hexdigest(), before)
        self.assertFalse([n for n in self.files() if TEMP_MARKER in n])

    def test_real_save_closed_midway_leaves_nothing(self):
        long_video = self.dir / "long.mp4"
        shutil.copyfile(self.long_sample, long_video)
        window = self.open(long_video, job_factory=tw.TrimJob)
        window.export()  # precise, the whole 40 s: takes a while
        self.pump_until(lambda: str(window.export_percent.cget("text")).endswith("%")
                        and str(window.export_percent.cget("text")) != "0%", timeout=30)
        window.close()
        self.pump_until(lambda: window.closed, timeout=30)
        self.assertEqual(self.files(), ["clip.mp4", "long.mp4"])


class OpeningErrorsTests(unittest.TestCase):
    def setUp(self):
        self.errors = []
        patcher = mock.patch.object(tw, "_show_error", self.errors.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_missing_file(self):
        self.assertEqual(tw.run_trim_window(self.dir / "gone.mp4"), 3)
        self.assertIn("could not be found", self.errors[0])

    def test_not_an_mp4(self):
        path = self.dir / "anim.gif"
        path.write_bytes(b"GIF89a")
        self.assertEqual(tw.run_trim_window(path), 3)
        self.assertIn("MP4", self.errors[0])

    def test_ffmpeg_missing(self):
        path = self.dir / "clip.mp4"
        path.write_bytes(b"\0" * 100)
        with mock.patch.dict(os.environ, {"CLICKVERT_FFMPEG": "", "PATH": str(self.dir)}):
            self.assertEqual(tw.run_trim_window(path), 4)
        self.assertIn("winget install Gyan.FFmpeg", self.errors[0])

    @unittest.skipIf(FFMPEG is None, "FFmpeg is not installed")
    def test_damaged_video(self):
        path = self.dir / "broken.mp4"
        path.write_bytes(b"not a video")
        self.assertNotEqual(tw.run_trim_window(path), 0)
        self.assertIn("broken.mp4", self.errors[0])


class CliTrimCommandTests(unittest.TestCase):
    def test_trim_command_opens_the_window(self):
        with mock.patch("clickvert.trim_window.run_trim_window", return_value=0) as run:
            self.assertEqual(cli.main(["trim", "clip.mp4"]), 0)
        run.assert_called_once_with("clip.mp4")


if __name__ == "__main__":
    unittest.main()
