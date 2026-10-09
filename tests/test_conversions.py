import os
import unittest
from pathlib import Path

from clickvert.conversions import (
    CONVERSIONS,
    GIF_FPS,
    GIF_MAX_WIDTH,
    conversions_for,
    get_conversion,
    heading_for,
)
from clickvert.errors import InvalidInputError

ROOT = Path(os.path.abspath("videos"))  # only used to build names; never touched


class ConversionTableTests(unittest.TestCase):
    def test_exactly_the_supported_conversions(self):
        pairs = {(c.source, c.id) for c in CONVERSIONS}
        self.assertEqual(pairs, {("mp4", "gif"), ("mp4", "mp3"), ("mp4", "discord"),
                                 ("gif", "mp4"), ("gif", "discord")})

    def test_each_conversion_has_exactly_one_recipe(self):
        for c in CONVERSIONS:
            with self.subTest(conversion=c.label):
                self.assertNotEqual(c.build is None, c.optimize is None)

    def test_discord_options(self):
        mp4 = get_conversion(ROOT / "clip.mp4", "discord")
        gif = get_conversion(ROOT / "anim.GIF", "Discord")
        self.assertEqual((mp4.label, mp4.target_ext, mp4.suffix), ("Optimize MP4 for Discord", ".mp4", "_discord"))
        self.assertEqual((gif.label, gif.target_ext, gif.suffix), ("Optimize GIF for Discord", ".gif", "_discord"))
        self.assertEqual(heading_for("discord"), "Optimizing for Discord")
        self.assertEqual(heading_for("gif"), "Converting to GIF")

    def test_gif_defaults(self):
        self.assertEqual((GIF_FPS, GIF_MAX_WIDTH), (12, 480))

    def test_lookup_is_case_insensitive(self):
        self.assertEqual(get_conversion(ROOT / "CLIP.MP4", "GIF").target, "gif")
        self.assertEqual(get_conversion(ROOT / "clip.gif", ".mp4").target, "mp4")

    def test_options_by_extension(self):
        self.assertEqual([c.id for c in conversions_for(ROOT / "a.mp4")], ["gif", "mp3", "discord"])
        self.assertEqual([c.id for c in conversions_for(ROOT / "a.gif")], ["mp4", "discord"])
        self.assertEqual(conversions_for(ROOT / "a.mp3"), [])

    def test_unsupported_type(self):
        with self.assertRaises(InvalidInputError) as ctx:
            get_conversion(ROOT / "notes.txt", "gif")
        self.assertIn("notes.txt", ctx.exception.user_message)

    def test_unsupported_target(self):
        with self.assertRaises(InvalidInputError) as ctx:
            get_conversion(ROOT / "anim.gif", "mp3")
        self.assertIn("Available: MP4, DISCORD", ctx.exception.user_message)


class PassArgumentTests(unittest.TestCase):
    """Every pass must name its output format explicitly and use file: URLs."""

    def test_every_pass_is_safe(self):
        for conversion in [c for c in CONVERSIONS if c.build]:  # adaptive ones: see test_discord
            src = ROOT / f"-tricky name.{conversion.source}"
            out = ROOT / f"x.clickvert-tmp-0{conversion.target_ext}"
            passes = conversion.build(src, out, ROOT / "scratch")
            with self.subTest(conversion=conversion.label):
                self.assertAlmostEqual(sum(p.weight for p in passes), 1.0)
                for p in passes:
                    args = list(p.args)
                    self.assertIn("-f", args, "output format must be explicit")
                    inputs = [args[i + 1] for i, a in enumerate(args) if a == "-i"]
                    self.assertTrue(inputs)
                    for value in inputs:
                        self.assertTrue(value.startswith("file:"), "inputs must be file: URLs")
                    self.assertTrue(args[-1].startswith("file:"), "output must be a file: URL")
                self.assertEqual(passes[-1].args[-1], f"file:{out}")
                self.assertEqual(passes[-1].args[-2], conversion.target)


if __name__ == "__main__":
    unittest.main()
