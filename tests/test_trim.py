"""Tests for saving a trimmed section (``clickvert.trim``) and the ``trim`` command.

Videos are generated in temporary folders. Every test that writes a file
also checks that the original is byte-for-byte unchanged and that no
temporary file is left behind.
"""

import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from clickvert import cli
from clickvert import trim as tr
from clickvert.errors import (
    ConversionCancelledError,
    ConversionFailedError,
    FFmpegNotFoundError,
    InvalidInputError,
)
from clickvert.ffmpeg import file_url, find_ffprobe
from clickvert.paths import TEMP_MARKER

from .media import FFMPEG, make_mp4

SIZE = (160, 90)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def gray_frame(path: Path, at: float | None = None) -> bytes:
    """One decoded frame (exact seek), as gray pixels."""
    seek = ["-ss", f"{at:.3f}"] if at is not None else []
    result = subprocess.run(
        [str(FFMPEG), "-v", "error", *seek, "-i", file_url(path), "-frames:v", "1",
         "-vf", f"scale={SIZE[0]}:{SIZE[1]}", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
        capture_output=True, check=True)
    return result.stdout


def difference(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / max(len(a), 1)


def streams(path: Path) -> dict:
    """{'video': {...}, 'audio': {...}} from ffprobe, plus the format duration."""
    result = subprocess.run(
        [str(find_ffprobe(FFMPEG)), "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,start_time,duration,width,height:stream_side_data=rotation"
         ":format=duration", "-of", "json", file_url(path)],
        capture_output=True, check=True)
    data = json.loads(result.stdout)
    info = {s["codec_type"]: s for s in data.get("streams", [])}
    info["duration"] = float(data["format"]["duration"])
    return info


class ParseTimeTests(unittest.TestCase):
    def test_accepted_forms(self):
        cases = {
            "12": 12, "12.5": 12.5, "12,5": 12.5, ".5": 0.5, "1:05": 65, "1:05.25": 65.25,
            "01:02:03.5": 3723.5, "0:00": 0, "90:00": 5400, " 7 ": 7, "12s": 12, "3 sec": 3,
            "2 seconds": 2,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertAlmostEqual(tr.parse_time(text), expected)

    def test_round_trips_with_format_time(self):
        for seconds in (0, 0.04, 9.99, 65.4, 3723.5):
            self.assertAlmostEqual(tr.parse_time(tr.format_time(seconds)), seconds, places=2)

    def test_rejected_forms(self):
        for text in ("", "abc", "-5", "1:75", "1:60:00", "1::5", "1:2:3:4", "5m", "1.2.3"):
            with self.subTest(text=text), self.assertRaises(tr.InvalidTrimError) as ctx:
                tr.parse_time(text)
            self.assertTrue(ctx.exception.user_message)

    def test_error_is_an_input_error(self):
        """So the CLI and windows report it like any other bad input (exit code 3)."""
        self.assertTrue(issubclass(tr.InvalidTrimError, InvalidInputError))


class ValidateRangeTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(tr.validate_range(1, 2, 10), (1, 2))
        self.assertEqual(tr.validate_range(0, 10, 10), (0, 10))

    def test_end_slightly_past_the_end_is_clamped(self):
        """'0:03.00' typed for a 2.996 s video means 'the end'."""
        self.assertEqual(tr.validate_range(0, 3.0, 2.996), (0, 2.996))

    def test_invalid(self):
        cases = {
            (5, 4): "after the start",
            (5, 5): "after the start",
            (5, 5.05): "too short",
            (-1, 4): "negative",
            (0, 11): "after the end of the video",
            (10, 10): "at or after the end",
        }
        for (start, end), message in cases.items():
            with self.subTest(start=start, end=end), self.assertRaises(tr.InvalidTrimError) as ctx:
                tr.validate_range(start, end, 10)
            self.assertIn(message, ctx.exception.user_message)


class FfmpegArgumentTests(unittest.TestCase):
    def setUp(self):
        self.src, self.out = Path(r"C:\v\-y clip.mp4").resolve(), Path(r"C:\v\out.mp4").resolve()

    def test_paths_are_file_urls(self):
        for args in (tr.fast_args(self.src, self.out, 1, 2), tr.precise_args(self.src, self.out, 1, 2)):
            self.assertIn(file_url(self.src), args)
            self.assertEqual(args[-1], file_url(self.out))

    def test_fast_copies_and_never_shifts_timestamps(self):
        args = tr.fast_args(self.src, self.out, 2, 3)
        self.assertIn("copy", args)
        self.assertNotIn("-avoid_negative_ts", args)  # measured to desync sound (see trim.py)
        self.assertEqual(args[args.index("-ss") + 1], "2.000000")
        self.assertEqual(args[args.index("-t") + 1], "3.000000")

    def test_precise_reencodes_from_the_exact_start(self):
        args = tr.precise_args(self.src, self.out, 2.37, 1)
        self.assertLess(args.index("-ss"), args.index("-i"))  # input seek: exact when encoding
        self.assertIn("libx264", args)
        self.assertIn("aac", args)

    def test_output_name(self):
        self.assertEqual(tr.output_name_for(Path("Holiday.MP4")), "Holiday_trimmed.mp4")


@unittest.skipIf(FFMPEG is None, "FFmpeg is not installed")
class TrimJobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._samples = tempfile.TemporaryDirectory()
        samples = Path(cls._samples.name)
        # 10 s, 25 fps, keyframes exactly every 2 s (0, 2, 4, 6, 8), with
        # B-frames like real videos (they make sound/picture offsets show up).
        cls.sample = make_mp4(samples / "sample.mp4", seconds=10, size="320x180", gop=50, preset="fast")
        cls.no_sound = make_mp4(samples / "no-sound.mp4", seconds=3, size="320x180", audio=False)
        cls.sideways = make_mp4(samples / "phone.mp4", seconds=3, size="320x180", rotate=90, gop=25)
        cls.long = make_mp4(samples / "long.mp4", seconds=60, size="1280x720", noisy=True)

    @classmethod
    def tearDownClass(cls):
        cls._samples.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def copy_in(self, sample: Path, name: str = "clip.mp4") -> Path:
        dest = self.dir / name
        shutil.copyfile(sample, dest)
        return dest

    def trim(self, source: Path, start, end, **kwargs) -> tuple[Path, tr.TrimJob]:
        before = sha256(source)
        job = tr.TrimJob(source, start, end, **kwargs)
        output = job.run()
        self.assertEqual(sha256(source), before, "the original was modified")
        self.assert_no_temp_files()
        return output, job

    def assert_no_temp_files(self):
        self.assertEqual([p.name for p in self.dir.iterdir() if TEMP_MARKER in p.name], [])

    def assert_best_match(self, output: Path, source: Path, expected: float):
        """The output's first frame is the source frame at ``expected``, not a neighbor."""
        first = gray_frame(output)
        scores = {t: difference(first, gray_frame(source, t)) for t in (expected - 0.04, expected, expected + 0.04)
                  if t >= 0}
        self.assertEqual(min(scores, key=scores.get), expected, scores)

    # --- precise --------------------------------------------------------------------

    def test_precise_cuts_exactly(self):
        source = self.copy_in(self.sample)
        output, job = self.trim(source, 3.0, 5.5)
        self.assertEqual(output.name, "clip_trimmed.mp4")
        info = streams(output)
        self.assertAlmostEqual(float(info["video"]["duration"]), 2.5, delta=0.05)
        self.assertEqual(info["audio"]["codec_name"], "aac")
        self.assert_best_match(output, source, 3.0)
        self.assertEqual(job.actual_start, 3.0)
        self.assertIn("0:03.00 to 0:05.50", job.note)
        self.assertNotIn("Quick", job.note)

    def test_precise_start_between_keyframes(self):
        source = self.copy_in(self.sample)
        output, _ = self.trim(source, 2.96, 4.0)
        self.assert_best_match(output, source, 2.96)

    def test_sound_and_picture_start_together(self):
        for precise in (True, False):
            with self.subTest(precise=precise):
                source = self.copy_in(self.sample, f"sync-{precise}.mp4")
                output, _ = self.trim(source, 3.0, 6.0, precise=precise)
                info = streams(output)
                self.assertAlmostEqual(float(info["video"]["start_time"]), float(info["audio"]["start_time"]),
                                       delta=0.03)

    # --- fast -----------------------------------------------------------------------

    def test_fast_starts_at_the_keyframe_before_the_start(self):
        source = self.copy_in(self.sample)
        output, job = self.trim(source, 3.0, 6.0, precise=False)
        self.assertEqual(job.actual_start, 2.0)
        self.assertEqual(gray_frame(output), gray_frame(source, 2.0))  # copied, so identical
        info = streams(output)
        self.assertEqual(info["video"]["codec_name"], "h264")
        self.assertAlmostEqual(float(info["video"]["duration"]), 4.0, delta=0.1)
        self.assertIn("before your start", job.note)
        self.assertIn("0:01.00 before your start", job.note)

    def test_fast_start_on_a_keyframe_is_exact_and_needs_no_note(self):
        source = self.copy_in(self.sample)
        output, job = self.trim(source, 4.0, 5.0, precise=False)
        self.assertEqual(job.actual_start, 4.0)
        self.assertEqual(gray_frame(output), gray_frame(source, 4.0))
        self.assertNotIn("Quick", job.note)

    def test_fast_falls_back_to_searching_from_the_start(self):
        """If there's no keyframe in the search window, look further back."""
        source = self.copy_in(self.sample)
        with mock.patch.object(tr, "KEYFRAME_SEARCH_WINDOW", 0.5):
            self.assertEqual(tr.keyframe_at_or_before(FFMPEG, source, 7.9), 6.0)
            self.assertEqual(tr.keyframe_at_or_before(FFMPEG, source, 1.0), 0.0)

    # --- different videos -----------------------------------------------------------

    def test_to_the_end(self):
        source = self.copy_in(self.sample)
        output, job = self.trim(source, 8.0, None)
        self.assertAlmostEqual(streams(output)["duration"], 2.0, delta=0.1)

    def test_video_without_sound(self):
        for precise in (True, False):
            with self.subTest(precise=precise):
                source = self.copy_in(self.no_sound, f"quiet-{precise}.mp4")
                output, _ = self.trim(source, 0.5, 2.0, precise=precise)
                info = streams(output)
                self.assertIn("video", info)
                self.assertNotIn("audio", info)

    def test_sideways_phone_video_stays_upright(self):
        source = self.copy_in(self.sideways)
        precise, _ = self.trim(source, 1.0, 2.0)
        info = streams(precise)["video"]
        self.assertEqual((info["width"], info["height"]), (180, 320))  # turned upright
        fast, _ = self.trim(source, 1.0, 2.0, precise=False)
        info = streams(fast)["video"]
        rotation = abs(int(info.get("side_data_list", [{}])[0].get("rotation", 0)))
        self.assertEqual(((info["width"], info["height"]), rotation), ((320, 180), 90))  # flag kept

    def test_unusual_file_name(self):
        source = self.copy_in(self.sample, "-y café 🎬 & 'q' 50%.mp4")
        output, _ = self.trim(source, 1, 2, precise=False)
        self.assertEqual(output.name, "-y café 🎬 & 'q' 50%_trimmed.mp4")

    def test_uppercase_extension(self):
        source = self.copy_in(self.sample, "CLIP.MP4")
        output, _ = self.trim(source, 1, 2, precise=False)
        self.assertEqual(output.name, "CLIP_trimmed.mp4")

    # --- never overwrite ------------------------------------------------------------

    def test_existing_output_is_kept(self):
        source = self.copy_in(self.sample)
        existing = self.dir / "clip_trimmed.mp4"
        existing.write_bytes(b"keep me")
        output, _ = self.trim(source, 1, 2, precise=False)
        self.assertEqual(output.name, "clip_trimmed (1).mp4")
        self.assertEqual(existing.read_bytes(), b"keep me")
        output2, _ = self.trim(source, 1, 2, precise=False)
        self.assertEqual(output2.name, "clip_trimmed (2).mp4")

    # --- errors ---------------------------------------------------------------------

    def assert_nothing_created(self, *expected_names):
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), sorted(expected_names))

    def test_invalid_range_creates_nothing(self):
        source = self.copy_in(self.sample)
        for start, end in ((5, 4), (0, 99), (20, 30)):
            with self.subTest(start=start, end=end), self.assertRaises(tr.InvalidTrimError):
                tr.TrimJob(source, start, end).run()
        self.assert_nothing_created("clip.mp4")

    def test_damaged_file(self):
        source = self.dir / "broken.mp4"
        source.write_bytes(b"this is not a video" * 100)
        with self.assertRaises(ConversionFailedError) as ctx:
            tr.TrimJob(source, 0, 1).run()
        self.assertIn("broken.mp4", ctx.exception.user_message)
        self.assert_nothing_created("broken.mp4")

    def test_truncated_file(self):
        """Half a download: the end of the file is missing."""
        source = self.dir / "half.mp4"
        data = self.sample.read_bytes()
        source.write_bytes(data[: len(data) // 2])
        with self.assertRaises((ConversionFailedError, InvalidInputError)):
            tr.TrimJob(source, 0, 1).run()
        self.assert_nothing_created("half.mp4")

    def test_missing_file(self):
        with self.assertRaises(InvalidInputError) as ctx:
            tr.TrimJob(self.dir / "gone.mp4", 0, 1).run()
        self.assertIn("could not be found", ctx.exception.user_message)

    def test_not_an_mp4(self):
        source = self.dir / "anim.gif"
        source.write_bytes(b"GIF89a")
        with self.assertRaises(InvalidInputError) as ctx:
            tr.TrimJob(source, 0, 1).run()
        self.assertIn("MP4", ctx.exception.user_message)

    def test_ffmpeg_missing(self):
        source = self.copy_in(self.sample)
        error = FFmpegNotFoundError("Clickvert needs FFmpeg, but couldn't find it.")
        with mock.patch.object(tr, "find_ffmpeg", side_effect=error):
            with self.assertRaises(FFmpegNotFoundError):
                tr.TrimJob(source, 0, 1).run()
        self.assert_nothing_created("clip.mp4")

    def test_ffmpeg_failure_is_explained(self):
        source = self.copy_in(self.sample)
        with mock.patch.object(tr, "fast_args", return_value=["-i", "file:Z:\\nope\\missing.mp4", "-f", "null", "-"]):
            with self.assertRaises(ConversionFailedError) as ctx:
                tr.TrimJob(source, 1, 2, precise=False).run()
        self.assertIn("Exact", ctx.exception.user_message)
        self.assertIn("Command:", ctx.exception.details)
        self.assert_nothing_created("clip.mp4")

    # --- progress and cancel --------------------------------------------------------

    def test_progress_runs_from_0_to_1(self):
        source = self.copy_in(self.long, "long.mp4")
        seen = []
        self.trim(source, 10, 20, on_progress=seen.append)
        numbers = [f for f in seen if f is not None]
        self.assertEqual(numbers[-1], 1.0)
        self.assertEqual(numbers, sorted(numbers))
        self.assertTrue(all(0 <= f <= 1 for f in numbers))
        self.assertGreater(len(numbers), 2, "progress should move in steps, relative to the section")

    def test_cancel_stops_ffmpeg_and_cleans_up(self):
        source = self.copy_in(self.long, "long.mp4")
        before = sha256(source)
        job = None

        def on_progress(fraction):
            if fraction is not None and fraction > 0:
                job.cancel()

        job = tr.TrimJob(source, 0, 60, on_progress=on_progress)
        started = time.monotonic()
        with self.assertRaises(ConversionCancelledError):
            job.run()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(sha256(source), before)
        self.assert_nothing_created("long.mp4")

    def test_cancel_before_start(self):
        source = self.copy_in(self.sample)
        job = tr.TrimJob(source, 0, 1)
        job.cancel()
        with self.assertRaises(ConversionCancelledError):
            job.run()
        self.assert_nothing_created("clip.mp4")


@unittest.skipIf(FFMPEG is None, "FFmpeg is not installed")
class TrimCommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.video = make_mp4(self.dir / "clip.mp4", seconds=3, size="160x90")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_saves_a_section(self):
        code, out, err = self.run_cli("trim", str(self.video), "--start", "0:00.5", "--end", "2", "-q")
        self.assertEqual(code, 0, err)
        self.assertEqual(Path(out.strip()), self.dir / "clip_trimmed.mp4")
        self.assertAlmostEqual(streams(self.dir / "clip_trimmed.mp4")["duration"], 1.5, delta=0.1)

    def test_only_start_means_to_the_end(self):
        code, out, err = self.run_cli("trim", str(self.video), "--start", "2", "--fast")
        self.assertEqual(code, 0, err)
        self.assertIn("Kept", err)  # the note

    def test_bad_time(self):
        code, _, err = self.run_cli("trim", str(self.video), "--start", "1:75")
        self.assertEqual(code, 3)
        self.assertIn("59", err)
        self.assertFalse((self.dir / "clip_trimmed.mp4").exists())

    def test_end_before_start(self):
        code, _, err = self.run_cli("trim", str(self.video), "--start", "2", "--end", "1")
        self.assertEqual(code, 3)
        self.assertIn("after the start", err)

    def test_without_times_opens_the_window(self):
        with mock.patch("clickvert.trim_window.run_trim_window", return_value=0) as run:
            self.assertEqual(cli.main(["trim", str(self.video)]), 0)
            self.assertEqual(cli.main(["trim", str(self.video), "--fast"]), 0)  # no times: still the window
        self.assertEqual(run.call_count, 2)
        self.assertFalse((self.dir / "clip_trimmed.mp4").exists())


if __name__ == "__main__":
    unittest.main()
