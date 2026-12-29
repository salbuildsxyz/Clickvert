"""Tests for Discord optimization.

Three layers:

1. The sizing decisions (pure functions, no FFmpeg).
2. The optimize loops with a FakeContext that pretends to encode, so retries
   and size checks can be tested exactly.
3. Real FFmpeg runs. These shrink the size limit (to a few hundred KB) so they
   finish in seconds; the logic is the same at 20 MB.
"""

import hashlib
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from clickvert import discord_optimize as discord
from clickvert.converter import ConversionJob
from clickvert.discord_optimize import GifSettings, Mp4Plan
from clickvert.errors import ConversionCancelledError, ConversionFailedError, TooBigToFitError
from clickvert.ffmpeg import MediaInfo, parse_probe, probe
from clickvert.paths import TEMP_MARKER

from .media import FFMPEG, has_encoder, make_gif, make_mp4

MB = 1_000_000


def video(**overrides) -> MediaInfo:
    """A typical 1080p30 phone-style clip; override what a test cares about."""
    values = dict(size=50 * MB, duration=60.0, video_codec="h264", width=1920, height=1080, fps=30.0,
                  pix_fmt="yuv420p", audio_codec="aac", audio_channels=2)
    values.update(overrides)
    return MediaInfo(**values)


def gif(**overrides) -> MediaInfo:
    values = dict(size=40 * MB, duration=10.0, video_codec="gif", width=640, height=360, fps=25.0, pix_fmt="bgra")
    values.update(overrides)
    return MediaInfo(**values)


# ---------------------------------------------------------------- 1. decisions


class ProbeParsingTests(unittest.TestCase):
    def test_reads_video_and_audio(self):
        info = parse_probe({
            "format": {"duration": "12.5"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                 "avg_frame_rate": "30000/1001", "pix_fmt": "yuv420p"},
                {"codec_type": "audio", "codec_name": "aac", "channels": 6},
            ],
        }, size=1234)
        self.assertEqual((info.size, info.duration, info.width, info.height), (1234, 12.5, 1920, 1080))
        self.assertAlmostEqual(info.fps, 29.97, places=2)
        self.assertEqual((info.audio_codec, info.audio_channels), ("aac", 6))

    def test_phone_rotation_swaps_width_and_height(self):
        for rotation in (90, -90, 270):
            with self.subTest(rotation=rotation):
                info = parse_probe({"format": {}, "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                     "side_data_list": [{"rotation": rotation}]}]}, size=1)
                self.assertEqual((info.width, info.height), (1080, 1920))

    def test_cover_art_is_not_the_video(self):
        info = parse_probe({"format": {}, "streams": [
            {"codec_type": "audio", "codec_name": "aac"},
            {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}]}, size=1)
        self.assertFalse(info.has_video)

    def test_missing_values(self):
        info = parse_probe({"format": {"duration": "N/A"}, "streams": [
            {"codec_type": "video", "codec_name": "h264", "avg_frame_rate": "0/0"}]}, size=1)
        self.assertIsNone(info.duration)
        self.assertIsNone(info.fps)
        self.assertFalse(info.has_audio)


class Mp4DecisionTests(unittest.TestCase):
    def test_compatibility(self):
        self.assertTrue(discord.is_discord_ready(video()))
        self.assertTrue(discord.is_discord_ready(video(audio_codec=None)))
        self.assertFalse(discord.is_discord_ready(video(video_codec="hevc")))
        self.assertFalse(discord.is_discord_ready(video(pix_fmt="yuv420p10le")))
        self.assertFalse(discord.is_discord_ready(video(audio_codec="opus")))

    def test_even_size_keeps_aspect_and_orientation(self):
        self.assertEqual(discord.even_size(1920, 1080, 720), (1280, 720))
        self.assertEqual(discord.even_size(1080, 1920, 720), (720, 1280))
        width, height = discord.even_size(1001, 563, 360)
        self.assertEqual((width % 2, height % 2), (0, 0))

    def test_plan_fits_the_target(self):
        for seconds in (5, 30, 60, 180, 400):
            with self.subTest(seconds=seconds):
                plan = discord.plan_mp4(video(duration=seconds), "x.mp4", discord.TARGET_BYTES)
                estimated = (plan.video_kbps + plan.audio_kbps) * 1000 / 8 * seconds
                self.assertLessEqual(estimated, discord.TARGET_BYTES)

    def test_short_video_keeps_full_resolution(self):
        plan = discord.plan_mp4(video(duration=20), "x.mp4", discord.TARGET_BYTES)
        self.assertEqual((plan.width, plan.height), (1920, 1080))
        self.assertEqual(plan.audio_kbps, 128)

    def test_longer_video_steps_resolution_down(self):
        sizes = [discord.plan_mp4(video(duration=s), "x.mp4", discord.TARGET_BYTES).height for s in (20, 120, 400)]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertLess(sizes[-1], 1080)

    def test_never_enlarges(self):
        plan = discord.plan_mp4(video(width=640, height=360, duration=10), "x.mp4", discord.TARGET_BYTES)
        self.assertEqual((plan.width, plan.height), (640, 360))

    def test_portrait_stays_portrait(self):
        plan = discord.plan_mp4(video(width=1080, height=1920, duration=120), "x.mp4", discord.TARGET_BYTES)
        self.assertLess(plan.width, plan.height)

    def test_no_audio_gives_all_bits_to_video(self):
        with_audio = discord.plan_mp4(video(), "x.mp4", discord.TARGET_BYTES)
        silent = discord.plan_mp4(video(audio_codec=None), "x.mp4", discord.TARGET_BYTES)
        self.assertIsNone(silent.audio_kbps)
        self.assertGreater(silent.video_kbps, with_audio.video_kbps)

    def test_audio_bitrate_drops_for_long_videos(self):
        self.assertEqual(discord.plan_mp4(video(duration=400), "x.mp4", discord.TARGET_BYTES).audio_kbps, 64)

    def test_60fps_is_capped_only_when_tight(self):
        roomy = discord.plan_mp4(video(fps=60, duration=10), "x.mp4", discord.TARGET_BYTES)
        tight = discord.plan_mp4(video(fps=60, duration=120), "x.mp4", discord.TARGET_BYTES)
        self.assertIsNone(roomy.fps)
        self.assertEqual(tight.fps, 30)

    def test_too_long_gives_a_helpful_error(self):
        with self.assertRaises(TooBigToFitError) as ctx:
            discord.plan_mp4(video(duration=45 * 60), "lecture.mp4", discord.TARGET_BYTES)
        message = ctx.exception.user_message
        self.assertIn("lecture.mp4", message)
        self.assertIn("45:00", message)
        self.assertIn("trimming", message)

    def test_unknown_length(self):
        with self.assertRaises(ConversionFailedError):
            discord.plan_mp4(video(duration=None), "x.mp4", discord.TARGET_BYTES)


class GifDecisionTests(unittest.TestCase):
    def test_frame_rates_are_ones_gifs_can_store(self):
        self.assertEqual(discord.gif_frame_rate(25), 25)
        self.assertEqual(discord.gif_frame_rate(21), 20)
        self.assertAlmostEqual(discord.gif_frame_rate(15), 100 / 7)

    def test_small_overshoot_means_small_change(self):
        new = discord.next_gif_settings(gif(), GifSettings(), size=20_500_000, target=19 * MB)
        self.assertGreater(new.scale, 0.85)

    def test_shrinks_both_fps_and_size_without_getting_choppy(self):
        new = discord.next_gif_settings(gif(), GifSettings(), size=80 * MB, target=19 * MB)
        self.assertLess(new.scale, 1.0)
        self.assertLess(new.fps, 25)
        self.assertGreaterEqual(new.fps, 14)  # not choppy
        self.assertEqual(new.colors, 256)

    def test_never_grows(self):
        current = GifSettings(scale=0.5, fps=20)
        new = discord.next_gif_settings(gif(), current, size=25 * MB, target=19 * MB)
        self.assertLessEqual(new.scale, current.scale)
        self.assertLessEqual(new.fps, current.fps)

    def test_last_resorts_then_gives_up(self):
        """Keep asking for less until nothing's left: it must stop, within limits."""
        info, settings, steps = gif(), GifSettings(), 0
        while settings is not None:
            last = settings
            settings = discord.next_gif_settings(info, settings, size=100 * MB, target=19 * MB)
            steps += 1
            self.assertLess(steps, 30, "never gave up")
        self.assertAlmostEqual(last.scale * info.width, discord.GIF_MIN_WIDTH, delta=1)
        self.assertGreaterEqual(last.fps, discord.GIF_LAST_RESORT_FPS - 0.01)


# --------------------------------------------------- 2. loops with a fake encoder


class FakeContext:
    """Pretends to encode: each run() 'produces' the next size in ``sizes``."""

    def __init__(self, info, sizes):
        self.info, self.sizes, self.runs, self.copied = info, list(sizes), [], False
        root = Path("C:/" if os.name == "nt" else "/")
        self.source, self.output, self.scratch = root / "v/clip.mp4", root / "v/tmp.mp4", root / "tmp"
        self._size = None

    def probe(self):
        return self.info

    def run(self, passes, share=1.0):
        self.runs.append(passes)
        self._size = self.sizes.pop(0)

    def copy_source(self):
        self.copied = True
        self._size = self.info.size

    def output_size(self):
        return self._size


class Mp4LoopTests(unittest.TestCase):
    def test_already_fine_is_copied_not_recompressed(self):
        ctx = FakeContext(video(size=12 * MB), sizes=[12 * MB])
        note = discord.optimize_mp4(ctx)
        self.assertEqual(len(ctx.runs), 1)
        self.assertIn("-c", ctx.runs[0][0].args)  # stream copy
        self.assertIn("copied as it is", note)

    def test_small_but_incompatible_is_reencoded(self):
        ctx = FakeContext(video(size=12 * MB, video_codec="hevc"), sizes=[14 * MB])
        self.assertIn("Converted so it plays everywhere", discord.optimize_mp4(ctx))

    def test_another_size_can_be_chosen(self):
        bitrates = []
        for size_mb in (10, 20, 50):
            ctx = FakeContext(video(size=90 * MB), sizes=[size_mb * MB - 1])
            ctx.size_mb = size_mb
            discord.optimize_mp4(ctx)
            args = ctx.runs[0][1].args
            bitrates.append(int(args[args.index("-b:v") + 1].rstrip("k")))
        self.assertLess(bitrates[0], bitrates[1])
        self.assertLess(bitrates[1], bitrates[2])

    def test_a_smaller_size_is_never_exceeded(self):
        ctx = FakeContext(video(size=12 * MB), sizes=[11 * MB, 9 * MB])
        ctx.size_mb = 10
        discord.optimize_mp4(ctx)
        self.assertEqual(len(ctx.runs), 2)  # 12 MB isn't "already small enough", and 11 MB is tried again

    def test_too_long_names_the_chosen_size(self):
        ctx = FakeContext(video(duration=30 * 60), sizes=[])
        ctx.size_mb = 10
        with self.assertRaises(TooBigToFitError) as caught:
            discord.optimize_mp4(ctx)
        self.assertIn("under 10 MB", caught.exception.user_message)

    def test_uses_two_passes(self):
        ctx = FakeContext(video(), sizes=[18 * MB])
        discord.optimize_mp4(ctx)
        args = [list(p.args) for p in ctx.runs[0]]
        self.assertEqual([a[a.index("-pass") + 1] for a in args], ["1", "2"])

    def test_overshoot_is_retried_with_lower_bitrate(self):
        ctx = FakeContext(video(), sizes=[21 * MB, 18 * MB])
        discord.optimize_mp4(ctx)
        first, second = (int(p[1].args[p[1].args.index("-b:v") + 1].rstrip("k")) for p in ctx.runs)
        self.assertLess(second, first)

    def test_never_returns_a_file_over_the_limit(self):
        ctx = FakeContext(video(), sizes=[21 * MB] * 10)
        with self.assertRaises(TooBigToFitError):
            discord.optimize_mp4(ctx)
        self.assertLessEqual(len(ctx.runs), discord.MAX_MP4_TRIES)

    def test_audio_only_file(self):
        with self.assertRaises(ConversionFailedError):
            discord.optimize_mp4(FakeContext(video(video_codec=None), sizes=[]))


class GifLoopTests(unittest.TestCase):
    def test_already_fits_is_copied(self):
        ctx = FakeContext(gif(size=8 * MB), sizes=[])
        self.assertIn("unchanged", discord.optimize_gif(ctx))
        self.assertTrue(ctx.copied)
        self.assertEqual(ctx.runs, [])

    def test_slightly_too_big_tries_original_settings_first(self):
        ctx = FakeContext(gif(size=24 * MB), sizes=[18 * MB])
        note = discord.optimize_gif(ctx)
        self.assertIn("keeping the original size and frame rate", note)
        self.assertNotIn("scale=", " ".join(ctx.runs[0][0].args))

    def test_retries_until_it_fits(self):
        ctx = FakeContext(gif(size=24 * MB), sizes=[23 * MB, 21 * MB, 18 * MB])
        discord.optimize_gif(ctx)
        self.assertEqual(len(ctx.runs), 3)

    def test_gives_up_with_a_helpful_error(self):
        ctx = FakeContext(gif(size=500 * MB), sizes=[400 * MB] * 20)
        with self.assertRaises(TooBigToFitError) as caught:
            discord.optimize_gif(ctx)
        self.assertIn("MP4", caught.exception.user_message)
        self.assertLessEqual(len(ctx.runs), discord.MAX_GIF_TRIES)


# ------------------------------------------------------------ 3. real FFmpeg


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipIf(FFMPEG is None, "FFmpeg is not installed")
class RealOptimizationTests(unittest.TestCase):
    LIMIT, TARGET = 600_000, 570_000  # stand-ins for 20 MB / 19 MB

    @classmethod
    def setUpClass(cls):
        cls._samples = tempfile.TemporaryDirectory()
        d = Path(cls._samples.name)
        cls.big_mp4 = make_mp4(d / "big.mp4", seconds=6, noisy=True, bitrate="2M")
        cls.big_silent_mp4 = make_mp4(d / "silent.mp4", seconds=6, noisy=True, bitrate="2M", audio=False)
        cls.small_mp4 = make_mp4(d / "small.mp4", seconds=2)
        cls.big_portrait = make_mp4(d / "portrait.mp4", seconds=6, noisy=True, bitrate="2M", rotate=90)
        cls.big_gif = make_gif(d / "big.gif", seconds=3, size="320x240", fps=20, noisy=True)
        cls.small_gif = make_gif(d / "small.gif")

    @classmethod
    def tearDownClass(cls):
        cls._samples.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        patcher = mock.patch.multiple(discord, LIMIT_BYTES=self.LIMIT, TARGET_BYTES=self.TARGET)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def copy_in(self, sample, name):
        shutil.copyfile(sample, self.dir / name)
        return self.dir / name

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def optimize(self, path, **kwargs):
        job = ConversionJob(path, "discord", **kwargs)
        return job.run(), job.note

    # --- MP4 ---

    def test_big_mp4_shrinks_under_the_limit(self):
        source = self.copy_in(self.big_mp4, "clip.mp4")
        before = sha256(source)
        self.assertGreater(source.stat().st_size, self.LIMIT)

        output, note = self.optimize(source)

        self.assertEqual(output.name, "clip_discord.mp4")
        self.assertLessEqual(output.stat().st_size, self.LIMIT)
        info = probe(FFMPEG, output)
        self.assertEqual((info.video_codec, info.audio_codec, info.pix_fmt), ("h264", "aac", "yuv420p"))
        self.assertAlmostEqual(info.duration, 6, delta=0.3)
        self.assertEqual(sha256(source), before, "original was modified")
        self.assertIn("Compressed", note)
        self.assertEqual(self.names(), ["clip.mp4", "clip_discord.mp4"])

    def test_video_without_audio(self):
        source = self.copy_in(self.big_silent_mp4, "silent.mp4")
        output, _ = self.optimize(source)
        info = probe(FFMPEG, output)
        self.assertTrue(info.has_video)
        self.assertFalse(info.has_audio)
        self.assertLessEqual(output.stat().st_size, self.LIMIT)

    def test_small_compatible_mp4_is_not_recompressed(self):
        source = self.copy_in(self.small_mp4, "small.mp4")
        output, note = self.optimize(source)
        self.assertIn("copied as it is", note)
        self.assertAlmostEqual(output.stat().st_size, source.stat().st_size, delta=2000)

    @unittest.skipUnless(has_encoder("libx265"), "no HEVC encoder to make a test file")
    def test_small_hevc_is_made_compatible(self):
        source = make_mp4(self.dir / "hevc.mp4", seconds=2, codec="libx265")
        output, note = self.optimize(source)
        self.assertEqual(probe(FFMPEG, output).video_codec, "h264")
        self.assertIn("Converted so it plays everywhere", note)

    def test_portrait_phone_video_stays_portrait(self):
        source = self.copy_in(self.big_portrait, "phone.mp4")
        self.assertLess(probe(FFMPEG, source).width, probe(FFMPEG, source).height)  # sanity
        output, _ = self.optimize(source)
        info = probe(FFMPEG, output)
        self.assertLess(info.width, info.height)

    def test_too_long_to_fit(self):
        source = self.copy_in(self.big_mp4, "long.mp4")
        with mock.patch.multiple(discord, LIMIT_BYTES=60_000, TARGET_BYTES=57_000):
            with self.assertRaises(TooBigToFitError):
                self.optimize(source)
        self.assertEqual(self.names(), ["long.mp4"])

    def test_existing_discord_file_is_kept(self):
        source = self.copy_in(self.small_mp4, "clip.mp4")
        (self.dir / "clip_discord.mp4").write_bytes(b"keep me")
        output, _ = self.optimize(source)
        self.assertEqual(output.name, "clip_discord (1).mp4")
        self.assertEqual((self.dir / "clip_discord.mp4").read_bytes(), b"keep me")

    def test_damaged_file(self):
        source = self.dir / "broken.mp4"
        source.write_bytes(b"not a video at all")
        with self.assertRaises(ConversionFailedError):
            self.optimize(source)
        self.assertEqual(self.names(), ["broken.mp4"])

    def test_cancel_cleans_up_output_and_two_pass_logs(self):
        source = self.copy_in(self.big_mp4, "clip.mp4")
        scratch_folders = []
        real_passes = discord.two_pass_passes

        def spy(ctx, info, plan):
            scratch_folders.append(ctx.scratch)
            return real_passes(ctx, info, plan)

        job = None

        def on_progress(fraction):
            if fraction is not None and fraction > 0.05:
                job.cancel()

        job = ConversionJob(source, "discord", on_progress=on_progress)
        with mock.patch.object(discord, "two_pass_passes", spy):
            with self.assertRaises(ConversionCancelledError):
                job.run()

        self.assertEqual(self.names(), ["clip.mp4"])
        self.assertTrue(scratch_folders)
        self.assertFalse(scratch_folders[0].exists(), "two-pass log folder was left behind")

    # --- GIF ---

    def test_big_gif_shrinks_under_the_limit(self):
        source = self.copy_in(self.big_gif, "anim.gif")
        before = sha256(source)
        self.assertGreater(source.stat().st_size, self.LIMIT)

        output, note = self.optimize(source)

        self.assertEqual(output.name, "anim_discord.gif")
        self.assertLessEqual(output.stat().st_size, self.LIMIT)
        self.assertEqual(output.read_bytes()[:6], b"GIF89a")
        info = probe(FFMPEG, output)
        self.assertLessEqual(info.width, 320)
        self.assertGreaterEqual(info.fps, 14)  # not choppy
        self.assertEqual(sha256(source), before)
        self.assertIn("Compressed", note)

    def test_small_gif_is_copied_unchanged(self):
        source = self.copy_in(self.small_gif, "tiny.gif")
        output, note = self.optimize(source)
        self.assertEqual(sha256(output), sha256(source))
        self.assertIn("unchanged", note)

    def test_gif_that_cannot_fit(self):
        source = self.copy_in(self.big_gif, "huge.gif")
        with mock.patch.multiple(discord, LIMIT_BYTES=3_000, TARGET_BYTES=2_800):
            with self.assertRaises(TooBigToFitError):
                self.optimize(source)
        self.assertEqual(self.names(), ["huge.gif"])

    def test_gif_cancel_cleans_up(self):
        source = self.copy_in(self.big_gif, "anim.gif")
        started = threading.Event()
        job = ConversionJob(source, "discord", on_progress=lambda f: started.set())
        result = []
        thread = threading.Thread(target=lambda: result.append(self._capture(job)))
        thread.start()
        self.assertTrue(started.wait(30))
        job.cancel()
        thread.join(30)
        self.assertIsInstance(result[0], ConversionCancelledError)
        self.assertEqual(self.names(), ["anim.gif"])
        self.assertFalse(any(TEMP_MARKER in n for n in self.names()))

    @staticmethod
    def _capture(job):
        try:
            return job.run()
        except Exception as exc:
            return exc


if __name__ == "__main__":
    unittest.main()
