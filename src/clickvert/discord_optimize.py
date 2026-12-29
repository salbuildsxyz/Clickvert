"""Shrink MP4s and GIFs to fit an upload limit (Discord's free one, unless
another size is chosen), keeping as much
quality as possible.

The two halves:

* **Deciding** (``plan_mp4``, ``next_gif_settings``, ...): plain functions with
  no FFmpeg involved, so they're easy to test.
* **Doing** (``optimize_mp4``, ``optimize_gif``): run FFmpeg through the
  conversion job's context, check the real file size, and try again with
  smaller settings if needed.

MP4 approach: size = bitrate × length. We divide the size budget by the
video's length to get a bitrate, then pick the largest resolution that bitrate
can keep sharp. Two-pass encoding lets x264 spend that budget where it matters
and land close to the target size.

GIF approach: GIFs can't be given a "bitrate", so we estimate, encode, measure,
and adjust. Size grows roughly with (width × height) × frame rate, so to shrink
by some factor we lower the frame rate a little (never below 15 fps unless
there's no other way) and the resolution a little, instead of ruining just one.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from .conversions import Pass, gif_passes
from .errors import ConversionFailedError, TooBigToFitError
from .ffmpeg import MediaInfo, file_url

# Discord's free upload limit is 20 MB (since August 2026). We never exceed
# LIMIT_BYTES, and aim a bit lower so estimation errors don't push us over.
# Both are in decimal megabytes, the stricter reading of "20 MB".
LIMIT_BYTES = 20_000_000
TARGET_BYTES = 19_000_000
LIMIT_TEXT = "20 MB"
# The sizes offered in the window. 20 is Discord's free limit, 50 is Nitro
# Basic's, and 10 is for places that allow less.
SIZES_MB = (10, 20, 50)
DEFAULT_MB = 20

# --- MP4 settings ---
COMPATIBLE_VIDEO = {"h264"}
COMPATIBLE_PIXEL_FORMATS = {"yuv420p", "yuvj420p"}
COMPATIBLE_AUDIO = {"aac"}
CONTAINER_OVERHEAD = 0.97  # share of the budget left for audio+video after MP4 bookkeeping
AUDIO_KBPS_STEPS = ((1000, 128), (500, 96), (0, 64))  # (total kbps at least, audio kbps)
MIN_VIDEO_KBPS = 150  # below this, video turns to mush: give a clear error instead
MIN_BITS_PER_PIXEL = 0.04  # rough H.264 "still looks good" threshold
SHORT_SIDES = (1080, 720, 540, 480, 360, 240)  # resolutions tried, by the shorter side
MAX_FPS_WHEN_TIGHT = 30
MAX_MP4_TRIES = 3

# --- GIF settings ---
GIF_SAFETY = 0.9  # aim 10% under the target when estimating
GIF_MIN_FPS = 15  # lower frame rates look choppy; only used as a last resort...
GIF_LAST_RESORT_FPS = 10  # ...down to this (both snap to the nearest real GIF rate)
GIF_MIN_WIDTH = 160
GIF_TRY_ORIGINAL_UP_TO = 1.5  # if within 1.5× the limit, first try re-encoding as-is
MAX_GIF_TRIES = 6


class Context(Protocol):
    """What the conversion job gives us (see ``converter.JobContext``)."""

    source: Path
    output: Path
    scratch: Path

    def probe(self) -> MediaInfo: ...
    def run(self, passes: list[Pass], share: float = 1.0) -> None: ...
    def copy_source(self) -> None: ...
    def output_size(self) -> int: ...


def budget(ctx: Context) -> tuple[int, int, str]:
    """(never exceed, aim for, how to say it) for the size chosen for this job."""
    size_mb = getattr(ctx, "size_mb", None)
    if size_mb in (None, DEFAULT_MB):
        return LIMIT_BYTES, TARGET_BYTES, LIMIT_TEXT
    return size_mb * 1_000_000, size_mb * 950_000, f"{size_mb} MB"


def megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


# ============================== MP4 ==============================================


@dataclass(frozen=True)
class Mp4Plan:
    width: int
    height: int
    video_kbps: int
    audio_kbps: int | None  # None: the video has no audio
    fps: float | None = None  # None: keep the original frame rate


def is_discord_ready(info: MediaInfo) -> bool:
    """H.264 video and AAC (or no) audio play everywhere in Discord."""
    return (
        info.video_codec in COMPATIBLE_VIDEO
        and info.pix_fmt in COMPATIBLE_PIXEL_FORMATS
        and (not info.has_audio or info.audio_codec in COMPATIBLE_AUDIO)
    )


def even_size(width: int, height: int, short_side: int) -> tuple[int, int]:
    """Scale so the shorter side is ``short_side``. H.264 needs even numbers."""
    factor = short_side / min(width, height)
    return max(2, round(width * factor / 2) * 2), max(2, round(height * factor / 2) * 2)


def max_minutes(target_bytes: int) -> float:
    """The longest video (with audio) that still fits at the minimum quality."""
    return target_bytes * 8 * CONTAINER_OVERHEAD / ((MIN_VIDEO_KBPS + 64) * 1000) / 60


def plan_mp4(info: MediaInfo, name: str, target_bytes: int, limit_text: str = LIMIT_TEXT) -> Mp4Plan:
    if not info.duration or info.duration <= 0:
        raise ConversionFailedError(f"Clickvert couldn't tell how long “{name}” is, so it can't size it.")

    total_kbps = target_bytes * 8 / info.duration / 1000 * CONTAINER_OVERHEAD
    audio_kbps = None
    if info.has_audio:
        audio_kbps = next(audio for minimum, audio in AUDIO_KBPS_STEPS if total_kbps >= minimum)
    video_kbps = int(total_kbps - (audio_kbps or 0))
    if video_kbps < MIN_VIDEO_KBPS:
        minutes, seconds = divmod(round(info.duration), 60)
        raise TooBigToFitError(
            f"“{name}” is too long ({minutes}:{seconds:02d}) to fit under {limit_text} "
            f"without looking terrible. Videos up to about {max_minutes(target_bytes):.0f} "
            "minutes fit. Try trimming it into shorter clips."
        )

    fps = None
    if info.fps and info.fps > MAX_FPS_WHEN_TIGHT + 0.5 and video_kbps < 4000:
        fps = float(MAX_FPS_WHEN_TIGHT)  # 60 fps doubles the cost of every second
    frames_per_second = fps or info.fps or 30

    # Keep the original resolution if the bitrate can carry it; otherwise step
    # down until each pixel gets enough bits. Never enlarge.
    original_short = min(info.width, info.height)
    candidates = [original_short] + [s for s in SHORT_SIDES if s < original_short]
    for short_side in candidates:
        width, height = even_size(info.width, info.height, short_side)
        if video_kbps * 1000 / (width * height * frames_per_second) >= MIN_BITS_PER_PIXEL:
            break
    return Mp4Plan(width, height, video_kbps, audio_kbps, fps)


def _video_filters(plan: Mp4Plan) -> str:
    filters = [f"scale={plan.width}:{plan.height}:flags=lanczos", "setsar=1"]
    if plan.fps:
        filters.append(f"fps={plan.fps:g}")
    return ",".join(filters)


def _audio_args(info: MediaInfo, audio_kbps: int | None) -> list[str]:
    if audio_kbps is None:
        return ["-an"]
    args = ["-map", "0:a:0", "-c:a", "aac", "-b:a", f"{audio_kbps}k"]
    if info.audio_channels > 2:
        args += ["-ac", "2"]  # surround sound wastes budget; Discord plays stereo
    return args


def two_pass_passes(ctx: Context, info: MediaInfo, plan: Mp4Plan) -> list[Pass]:
    # Pass 1 only analyses the video (output thrown away); pass 2 uses that
    # analysis, stored in the scratch folder, to hit the bitrate accurately.
    video = ["-map", "0:v:0", "-vf", _video_filters(plan), "-c:v", "libx264", "-preset", "medium",
             "-b:v", f"{plan.video_kbps}k", "-pix_fmt", "yuv420p", "-passlogfile", str(ctx.scratch / "x264")]
    analyse = Pass(("-i", file_url(ctx.source), *video, "-pass", "1", "-an", "-f", "null", os.devnull), 0.4)
    encode = Pass(
        ("-i", file_url(ctx.source), *video, "-pass", "2", "-profile:v", "high",
         *_audio_args(info, plan.audio_kbps), "-movflags", "+faststart", "-f", "mp4", file_url(ctx.output)),
        0.6,
    )
    return [analyse, encode]


def quality_passes(ctx: Context, info: MediaInfo) -> list[Pass]:
    """Re-encode at high quality and the original resolution (for small files in the wrong format)."""
    args = ("-i", file_url(ctx.source), "-map", "0:v:0", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-pix_fmt", "yuv420p", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            *_audio_args(info, 160 if info.has_audio else None), "-movflags", "+faststart",
            "-f", "mp4", file_url(ctx.output))
    return [Pass(args, 1.0)]


def remux_passes(ctx: Context) -> list[Pass]:
    """Copy the streams without re-encoding. Moves playback info to the start
    of the file so Discord can show a preview sooner."""
    args = ("-i", file_url(ctx.source), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-movflags", "+faststart", "-f", "mp4", file_url(ctx.output))
    return [Pass(args, 1.0)]


def optimize_mp4(ctx: Context) -> str:
    """Make a Discord-ready copy. Returns a short note for the user."""
    limit, target, limit_text = budget(ctx)
    info = ctx.probe()
    name = ctx.source.name
    if not info.has_video:
        raise ConversionFailedError(f"“{name}” has no video track to optimize.")

    if info.size <= limit:
        if is_discord_ready(info):
            ctx.run(remux_passes(ctx), share=0.9)
            if ctx.output_size() <= limit:
                return "Already small enough, so it was copied as it is. No quality lost."
        else:
            ctx.run(quality_passes(ctx, info), share=0.6)
            if ctx.output_size() <= limit:
                return "Already small enough. Converted so it plays everywhere."

    plan = plan_mp4(info, name, target, limit_text)
    for attempt in range(MAX_MP4_TRIES):
        ctx.run(two_pass_passes(ctx, info, plan), share=0.85)
        size = ctx.output_size()
        if size <= limit:
            return _describe_mp4(info, plan, size)
        # Rare: the encoder overshot. Lower the bitrate by how much we missed.
        plan = replace(plan, video_kbps=int(plan.video_kbps * target / size * 0.95))
        if plan.video_kbps < MIN_VIDEO_KBPS:
            break
    raise TooBigToFitError(f"Clickvert couldn't get “{name}” under {limit_text} with acceptable quality.")


def _describe_mp4(info: MediaInfo, plan: Mp4Plan, size: int) -> str:
    changes = []
    if (plan.width, plan.height) != (info.width, info.height):
        changes.append(f"resized to {plan.width}×{plan.height}")
    if plan.fps:
        changes.append(f"{plan.fps:g} fps")
    summary = ", ".join(changes) if changes else "kept the original resolution"
    return f"Compressed from {megabytes(info.size)} ({summary})."


# ============================== GIF ==============================================


@dataclass(frozen=True)
class GifSettings:
    scale: float = 1.0  # 1.0 = original size
    fps: float | None = None  # None = original frame rate
    colors: int = 256


def gif_frame_rate(fps: float) -> float:
    """The nearest frame rate a GIF can actually store. GIFs time frames in
    hundredths of a second, so only 100/2, 100/3, 100/4, ... fps exist
    (50, 33.3, 25, 20, 16.7, 14.3, 12.5, ...)."""
    return 100 / max(2, round(100 / fps))


def next_gif_settings(info: MediaInfo, current: GifSettings, size: int, target: int) -> GifSettings | None:
    """Smaller settings expected to bring ``size`` under ``target``, or None if
    there's nothing reasonable left to try."""
    need = min(target / size * GIF_SAFETY, 0.95)  # always shrink at least 5%
    source_fps = info.fps or 10.0
    fps_now = current.fps or source_fps
    min_scale = min(1.0, GIF_MIN_WIDTH / info.width) if info.width else 1.0

    # 1. The frame rate takes about half the reduction (the square root),
    #    but doesn't go below about 15 fps.
    fps = fps_now
    if fps_now > GIF_MIN_FPS:
        fps = min(fps_now, gif_frame_rate(max(fps_now * math.sqrt(need), GIF_MIN_FPS)))
    # 2. The resolution takes the rest. Area shrinks with scale², hence the root.
    scale = min(current.scale, current.scale * math.sqrt(need / (fps / fps_now)))
    colors = current.colors

    # 3. Last resorts, once the GIF is as small as it sensibly gets.
    if scale < min_scale:
        leftover = need / (fps / fps_now) / (min_scale / current.scale) ** 2
        scale = min_scale
        fps = gif_frame_rate(max(min(fps, fps * leftover), GIF_LAST_RESORT_FPS))
        colors = 128

    new = GifSettings(scale=scale, fps=None if fps >= source_fps - 0.01 else fps, colors=colors)
    shrank = (
        new.scale < current.scale - 1e-3
        or (new.fps or source_fps) < fps_now - 0.01
        or new.colors < current.colors
    )
    return new if shrank else None


def gif_size(info: MediaInfo, settings: GifSettings) -> tuple[int, int]:
    return max(1, round(info.width * settings.scale)), max(1, round(info.height * settings.scale))


def gif_settings_passes(ctx: Context, info: MediaInfo, settings: GifSettings) -> list[Pass]:
    filters = []
    if settings.fps:
        filters.append(f"fps={settings.fps:g}")
    if settings.scale < 1.0:
        width, height = gif_size(info, settings)
        filters.append(f"scale={width}:{height}:flags=lanczos")
    # Bayer dithering and "rectangle" mode only redraw what changed between
    # frames in a regular pattern, which compresses far better in GIFs than the
    # noisier default dithering.
    return gif_passes(
        ctx.source, ctx.output, ctx.scratch,
        filters=",".join(filters) or "null",
        palettegen=f"palettegen=max_colors={settings.colors}:stats_mode=diff",
        paletteuse="paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle",
    )


def optimize_gif(ctx: Context) -> str:
    limit, target, limit_text = budget(ctx)
    info = ctx.probe()
    name = ctx.source.name
    if info.size <= limit:
        ctx.copy_source()
        return "Already small enough. Copied unchanged."
    if not info.width or not info.height:
        raise ConversionFailedError(f"Clickvert couldn't read the size of “{name}”.")

    settings = GifSettings()
    if info.size > limit * GIF_TRY_ORIGINAL_UP_TO:
        # Far too big: skip straight to an estimate, using the original as the measurement.
        settings = next_gif_settings(info, settings, info.size, target)
    for _ in range(MAX_GIF_TRIES):
        if settings is None:
            break
        ctx.run(gif_settings_passes(ctx, info, settings), share=0.6)
        size = ctx.output_size()
        if size <= limit:
            return _describe_gif(info, settings)
        settings = next_gif_settings(info, settings, size, target)

    raise TooBigToFitError(
        f"“{name}” can't fit under {limit_text} without becoming too small or choppy. "
        "Try trimming it, or convert it to MP4 instead: MP4s are usually 5-10× smaller."
    )


def _describe_gif(info: MediaInfo, settings: GifSettings) -> str:
    if settings == GifSettings():
        return f"Compressed from {megabytes(info.size)}, keeping the original size and frame rate."
    changes = []
    if settings.scale < 1.0:
        width, height = gif_size(info, settings)
        changes.append(f"resized to {width}×{height}")
    if settings.fps:
        changes.append(f"{settings.fps:.0f} fps")
    if settings.colors < 256:
        changes.append(f"{settings.colors} colors")
    return f"Compressed from {megabytes(info.size)} ({', '.join(changes)})."
