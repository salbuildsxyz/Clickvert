"""Measures audio/video synchronization in the trim window's preview.

Method ("flash and beep"):

* Each test video has a white flash and a 1 kHz beep at exactly the same
  moments, twice per second, so the right answer is known.
* Sound side: we record every chunk of decoded sound the player hands to
  Windows, find the exact sample where each beep starts, and turn that into
  a time on the playback clock (start time + sample number / 48000). That's
  when the speakers play it.
* Picture side: we record every frame the window actually displays, with the
  playback clock at that moment, and spot the flashes by brightness.
* Sync error = clock when the flash appeared - clock when its beep plays.
  Positive means the picture is late; negative means the sound is late.

Because it compares the *content* (flash vs beep), this catches problems that
timestamps alone hide, like the old ffplay bug (sound starting from the
keyframe before the seek point). Tests play at volume 0, so they're silent.

What this does not include: the few milliseconds the sound hardware itself
adds after Windows counts a sample as played (same for every frame, so it
can't cause drift), and the extra delay Bluetooth headphones add.

Set CLICKVERT_SYNC_REPORT=1 to print a table of the measurements.
"""

import array
import gc
import os
import queue
import statistics
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from clickvert import trim_window as tw
from clickvert.ffmpeg import file_url, probe
from clickvert import media_preview as mp
from clickvert.media_preview import SAMPLE_RATE, _WaveOut
from clickvert.progress_window import apply_style

from .media import FFMPEG, _ffmpeg
from .test_media_preview import is_running
from .test_progress_window import tk_available

FLASH_EVERY = 0.5  # seconds
FLASH_LENGTH = 0.1
BEEP_LENGTH = 0.04
MAX_ERROR = 0.035  # about one frame at 30 fps
MAX_MEDIAN_ERROR = 0.020
REPORT = []


def make_sync_video(path: Path, *, seconds: float, fps: str, audio: str | None = "aac", rate: int = 48000,
                    channels: int = 2, keyframe_every: float = 2.0, variable_frame_rate: bool = False) -> Path:
    """A black video with a white flash + a beep at the same moments.

    The flash starts on the first frame of each half-second, and the beep is
    computed to start at exactly that frame's time, even at 23.976 fps."""
    fps_value = eval(fps.replace("/", "/1.0/") if "/" in fps else fps)  # e.g. "24000/1001"
    frame_at = f"ceil(floor(t/{FLASH_EVERY})*{FLASH_EVERY}*{fps_value!r})/{fps_value!r}"
    flash = f"drawbox=t=fill:c=white:enable='lt(mod(t,{FLASH_EVERY}),{FLASH_LENGTH})'"
    video = f"color=c=black:s=320x180:r={fps}:d={seconds},{flash}"
    args = ["-f", "lavfi", "-i", video]
    if audio:
        layout = {1: "mono", 2: "stereo", 6: "5.1"}[channels]  # the beep goes to every channel
        beep = (f"aevalsrc='0.5*sin(2*PI*1000*t)*gte(t,{frame_at})*lt(t,{frame_at}+{BEEP_LENGTH})'"
                f":s={rate}:c={layout}:d={seconds}")
        codec = {"aac": "aac", "mp3": "libmp3lame", "opus": "libopus", "ac3": "ac3"}[audio]
        args += ["-f", "lavfi", "-i", beep, "-c:a", codec, "-ac", str(channels)]
    vf = ["-vf", "select='not(eq(mod(n\\,5)\\,3))'", "-fps_mode", "vfr"] if variable_frame_rate else []
    gop = str(max(1, round(keyframe_every * fps_value)))
    _ffmpeg(*args, *vf, "-c:v", "libx264", "-preset", "ultrafast", "-g", gop, "-keyint_min", gop,
            "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-shortest", "-f", "mp4", file_url(path))
    return path


def beep_onsets(start: float, pcm: bytes) -> list[float]:
    """Clock times at which beeps start in one playback run of 16-bit stereo sound.

    A beep only counts if this run heard silence before it, so a run that
    begins in the middle of a beep (after pausing there) isn't mistaken for
    a beep starting at that moment."""
    samples = array.array("h", pcm)[::2]  # left channel
    onsets, quiet_for, threshold = [], 0, 3000
    for index, value in enumerate(samples):
        if abs(value) > threshold:
            if quiet_for > SAMPLE_RATE * 0.1:  # a new beep after silence
                onsets.append(start + index / SAMPLE_RATE)
            quiet_for = 0
        else:
            quiet_for += 1
    return onsets


@unittest.skipUnless(tk_available() and FFMPEG is not None and os.name == "nt" and _WaveOut.open() is not None,
                     "needs a display, FFmpeg, and a sound device")
class AudioVideoSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        if os.environ.get("CLICKVERT_SYNC_REPORT") and REPORT:
            print("\n\n  case                          flashes  median    worst   (sync error, ms)", file=sys.stderr)
            for name, errors in REPORT:
                ms = [e * 1000 for e in errors]
                print(f"  {name:<30}{len(ms):>5}  {statistics.median(ms):>+7.1f}  {max(ms, key=abs):>+7.1f}",
                      file=sys.stderr)

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        apply_style(self.root)
        self.window = None

    def tearDown(self):
        if self.window is not None and not self.window.closed:
            self.window.close()
        self.root = self.window = None
        gc.collect()

    # --- measuring --------------------------------------------------------------

    def open(self, video: Path):
        window = tw.TrimWindow(self.root, FFMPEG, video, probe(FFMPEG, video))
        self.window = window
        window.volume.set(0)  # silent tests; the clock still runs
        window._volume_changed()
        self.sound = []  # (clock time of the run's first sample, pcm bytes)
        self.shown = []  # (clock when displayed, frame time, is_bright)
        audio = window.audio
        real_start, real_queue = audio.start, audio._queue_chunk

        def start(position):
            self.sound.append((position, bytearray()))
            real_start(position)

        def queue_chunk(data):
            accepted = real_queue(data)
            if accepted:
                self.sound[-1][1].extend(data)
            return accepted

        real_show = window._show_frame

        def show(frame):
            real_show(frame)
            if window.playing:
                bright = sum(frame.rgb[::997]) / len(frame.rgb[::997]) > 128
                run = len(self.sound) if audio.available else window._start_position
                self.shown.append((window.current_time(), frame.time, bright, run))

        mock.patch.object(audio, "start", start).start()
        mock.patch.object(audio, "_queue_chunk", queue_chunk).start()
        mock.patch.object(window, "_show_frame", show).start()
        self.addCleanup(mock.patch.stopall)
        return window

    def pump_for(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(0.002)

    def play_for(self, seconds):
        self.window.play()
        self.pump_for(seconds)
        self.window.pause()

    def flash_onsets(self) -> list[tuple[float, float]]:
        """(clock when shown, frame time) for each flash's first bright frame.
        Like beeps, a flash only counts if a dark frame came before it in the
        same playback run."""
        onsets, previous, previous_run = [], None, None
        for clock, frame_time, bright, run in self.shown:
            if run != previous_run:
                previous, previous_run = None, run
            if bright and previous is False:
                onsets.append((clock, frame_time))
            previous = bright
        return onsets

    def sync_errors(self) -> list[float]:
        beeps = [t for start, pcm in self.sound for t in beep_onsets(start, bytes(pcm))]
        errors = []
        for shown_at, frame_time in self.flash_onsets():
            nearest = min(beeps, key=lambda b: abs(b - frame_time), default=None)
            if nearest is not None and abs(nearest - frame_time) < FLASH_EVERY / 2:
                errors.append(shown_at - nearest)
        return errors

    def check(self, name: str, errors: list[float], minimum_flashes: int):
        REPORT.append((name, errors))
        self.assertGreaterEqual(len(errors), minimum_flashes, f"{name}: too few flashes measured")
        worst = max(errors, key=abs)
        self.assertLessEqual(abs(worst), MAX_ERROR, f"{name}: worst sync error {worst * 1000:+.1f} ms")
        self.assertLessEqual(abs(statistics.median(errors)), MAX_MEDIAN_ERROR,
                             f"{name}: median sync error {statistics.median(errors) * 1000:+.1f} ms")

    def exercise(self, video: Path, seek_to: tuple[float, ...] = (2.37,)):
        """Play from the start, seek, pause and resume, then measure."""
        self.open(video)
        self.play_for(1.3)
        for position in seek_to:
            self.window.seek(position)
            self.play_for(1.3)
        self.pump_for(0.2)  # paused for a moment
        self.play_for(1.0)  # resume

    # --- frame rates and sound formats --------------------------------------------

    def run_case(self, name, **video_options):
        video = make_sync_video(self.folder / f"{name}.mp4", seconds=6, **video_options)
        self.exercise(video)
        self.check(name, self.sync_errors(), minimum_flashes=6)

    def test_23_976_fps_aac_48k_stereo(self):
        self.run_case("23.976 fps, AAC 48k stereo", fps="24000/1001")

    def test_25_fps_aac_44k_mono(self):
        self.run_case("25 fps, AAC 44.1k mono", fps="25", rate=44100, channels=1)

    def test_29_97_fps_aac_5_1(self):
        self.run_case("29.97 fps, AAC 5.1", fps="30000/1001", channels=6)

    def test_variable_frame_rate(self):
        self.run_case("VFR (~24-30 fps), AAC", fps="30", variable_frame_rate=True)

    def test_50_fps_mp3(self):
        self.run_case("50 fps, MP3 44.1k", fps="50", audio="mp3", rate=44100)

    def test_59_94_fps_opus(self):
        self.run_case("59.94 fps, Opus 48k", fps="60000/1001", audio="opus")

    def test_60_fps_ac3(self):
        self.run_case("60 fps, AC-3 48k", fps="60", audio="ac3")

    # --- seeking far from keyframes (phone and screen recordings) -----------------

    def test_seeking_between_distant_keyframes(self):
        """Keyframes 10 s apart: the case that broke the ffplay version."""
        video = make_sync_video(self.folder / "gop.mp4", seconds=12, fps="30", keyframe_every=10)
        self.exercise(video, seek_to=(3.37, 7.62, 1.11))
        self.check("30 fps, keyframes 10 s apart", self.sync_errors(), minimum_flashes=10)
        # Content check: every beep found in the decoded sound must sit on a flash
        # time (a multiple of 0.5 s); a keyframe bug would shift them all.
        beeps = [t for start, pcm in self.sound for t in beep_onsets(start, bytes(pcm))]
        for beep in beeps:
            self.assertLess(abs(beep - round(beep / FLASH_EVERY) * FLASH_EVERY), 0.002)

    def test_frame_times_are_exact_after_seeking_off_the_frame_grid(self):
        """Regression test: after seeking to a time between two frames (2.37 s
        at 25 fps), frames were once labelled 10 ms off. Compare each flash
        frame's time with its beep in the decoded sound, without a window."""
        for fps, preview in (("25", 25.0), ("24000/1001", 24000 / 1001), ("60", 30.0)):
            video = make_sync_video(self.folder / f"grid-{fps.replace('/', '_')}.mp4", seconds=5, fps=fps)
            children = mp.ChildProcesses()
            player = mp.FramePlayer(children, FFMPEG, video, 64, 36, preview)
            audio = mp.AudioPlayer(children, FFMPEG, video, has_audio=True)
            captured = bytearray()
            real_queue = audio._queue_chunk
            audio._queue_chunk = lambda data: real_queue(data) and (captured.extend(data) or True)
            audio.set_volume(0)
            for seek in (2.37, 1.111):
                captured.clear()
                audio.start(seek)
                audio.ready.wait(5)
                audio.resume()
                player.start(seek)
                flash_frames, previous = [], None
                while True:
                    try:
                        frame = player.frames.get(timeout=1)
                    except queue.Empty:
                        break  # the decoder has finished
                    bright = sum(frame.rgb[::7]) / len(frame.rgb[::7]) > 128
                    if bright and previous is False:
                        flash_frames.append(frame.time)
                    previous = bright
                time.sleep(1.4)  # sound decodes in real time: collect ~1.5 s of it
                beeps = beep_onsets(seek, bytes(captured))
                heard_until = seek + len(captured) / 4 / SAMPLE_RATE - 0.1
                audio.stop()
                with self.subTest(fps=fps, seek=seek):
                    checked = [t for t in flash_frames if t < heard_until]
                    offsets = [t - min(beeps, key=lambda b: abs(b - t)) for t in checked]
                    self.assertGreaterEqual(len(offsets), 2)
                    self.assertLess(max(abs(o) for o in offsets), 0.002)
            player.stop()
            audio.close()
            children.close()

    # --- interactions ---------------------------------------------------------------

    def test_volume_changes_do_not_restart_or_shift_the_sound(self):
        video = make_sync_video(self.folder / "volume.mp4", seconds=6, fps="30")
        window = self.open(video)
        window.play()
        self.pump_for(0.6)
        processes_before = len(window.children.pids)
        with mock.patch.object(window.audio._out, "set_volume") as set_volume:
            for value in (0, 50, 0, 100, 0):  # dragging the slider, then mute/unmute
                window.volume.set(value)
                window._volume_changed()
                self.pump_for(0.15)
            window.toggle_mute()
            window.toggle_mute()
        self.pump_for(1.0)
        window.pause()
        self.assertEqual(len(window.children.pids), processes_before, "volume change restarted FFmpeg")
        self.assertGreaterEqual(set_volume.call_count, 7)
        self.check("30 fps, volume changes while playing", self.sync_errors(), minimum_flashes=4)

    def test_no_drift_over_a_longer_play(self):
        video = make_sync_video(self.folder / "long.mp4", seconds=14, fps="30000/1001")
        self.open(video)
        self.play_for(13.0)
        errors = self.sync_errors()
        self.check("29.97 fps, 13 s continuous", errors, minimum_flashes=24)
        first, last = statistics.mean(errors[:6]), statistics.mean(errors[-6:])
        self.assertLess(abs(last - first), 0.010, f"drifted {(last - first) * 1000:+.1f} ms over 13 s")

    def test_clock_follows_the_sound_not_the_computer(self):
        """While playing, current_time() must equal the audio clock."""
        video = make_sync_video(self.folder / "clock.mp4", seconds=4, fps="30")
        window = self.open(video)
        window.play()
        self.pump_for(0.8)
        self.assertTrue(window._started)
        self.assertAlmostEqual(window.current_time(), window.audio.clock(), delta=0.005)
        window.pause()

    # --- no sound -------------------------------------------------------------------

    def test_video_without_sound_follows_real_time(self):
        video = make_sync_video(self.folder / "silent.mp4", seconds=6, fps="25", audio=None)
        window = self.open(video)
        self.assertFalse(window.audio.available)
        window.play()
        while not window._started:
            self.pump_for(0.01)
        readings = []  # (real time, playback time) pairs
        end = time.perf_counter() + 2.0
        while time.perf_counter() < end:
            self.root.update()
            readings.append((time.perf_counter(), window.current_time()))
            time.sleep(0.002)
        window.pause()
        (real_start, play_start), (real_end, play_end) = readings[0], readings[-1]
        self.assertAlmostEqual(play_end - play_start, real_end - real_start, delta=0.005)
        lags = [clock - frame_time for clock, frame_time, _, _ in self.shown]
        self.assertGreater(len(lags), 40)
        self.assertLess(max(lags), MAX_ERROR)
        REPORT.append(("25 fps, no sound (display lag)", lags))

    # --- cleanup --------------------------------------------------------------------

    def test_close_while_playing_stops_ffmpeg_and_the_sound_device(self):
        video = make_sync_video(self.folder / "close.mp4", seconds=4, fps="30")
        window = self.open(video)
        window.play()
        self.pump_for(0.5)
        pids = list(window.children.pids)
        window.close()
        self.assertFalse(window.audio.available, "sound device left open")
        deadline = time.monotonic() + 5
        while any(is_running(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if is_running(pid)], [])


if __name__ == "__main__":
    unittest.main()
