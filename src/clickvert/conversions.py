"""The table of supported conversions and the FFmpeg settings for each.

To add a conversion later, write a ``_build_*`` function and add one
``Conversion(...)`` entry to ``CONVERSIONS``. Nothing else needs to change.

A conversion is made of one or more *passes* (FFmpeg runs). Each pass has a
``weight``: its share of the progress bar.

Most conversions are a fixed recipe (``build``). Some, like the Discord
optimizers, are *adaptive* (``optimize``): they inspect the file, encode, check
the result, and try again with different settings if needed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .errors import InvalidInputError
from .ffmpeg import file_url

GIF_FPS = 12
GIF_MAX_WIDTH = 480


@dataclass(frozen=True)
class Pass:
    args: tuple[str, ...]
    weight: float


# build(input_path, temp_output_path, scratch_folder) -> passes
PassBuilder = Callable[[Path, Path, Path], list[Pass]]
# optimize(context) -> a short note for the user (see converter.JobContext)
Optimizer = Callable[..., str]


@dataclass(frozen=True)
class Conversion:
    source: str  # "mp4"
    target: str  # "gif"
    label: str  # shown in menus: "Convert to GIF"
    build: PassBuilder | None = None  # a fixed recipe...
    optimize: Optimizer | None = None  # ...or an adaptive one
    name: str = ""  # used by --to and the menu; defaults to the target ("gif")
    suffix: str = ""  # added to the output name: "clip_discord.mp4"
    title: str = ""  # progress window heading; defaults to "Converting to GIF"

    @property
    def id(self) -> str:
        return self.name or self.target

    @property
    def heading(self) -> str:
        return self.title or f"Converting to {self.target.upper()}"

    @property
    def source_ext(self) -> str:
        return f".{self.source}"

    @property
    def target_ext(self) -> str:
        return f".{self.target}"


def _gif_filters() -> str:
    # Lower the frame rate, then shrink to at most 480 px wide (never enlarge).
    # Height -1 keeps the aspect ratio. Lanczos gives sharp downscaling.
    return f"fps={GIF_FPS},scale='min({GIF_MAX_WIDTH},iw)':-1:flags=lanczos"


def gif_passes(src: Path, out: Path, scratch: Path, *, filters: str, palettegen: str, paletteuse: str) -> list[Pass]:
    """Make a GIF in two passes.

    GIFs can only use 256 colors. Pass 1 studies the video and picks the best
    colors (a "palette"); pass 2 draws the GIF using that palette. This looks
    far better than FFmpeg's generic palette.
    """
    palette = scratch / "palette.png"
    find_palette = Pass(
        args=(
            "-i", file_url(src),
            "-vf", f"{filters},{palettegen}",
            "-update", "1", "-frames:v", "1",
            "-f", "image2", file_url(palette),
        ),
        weight=0.4,
    )
    draw_gif = Pass(
        args=(
            "-i", file_url(src),
            "-i", file_url(palette),
            "-lavfi", f"{filters}[v];[v][1:v]{paletteuse}",
            "-loop", "0",  # loop forever, like most GIFs
            "-f", "gif", file_url(out),
        ),
        weight=0.6,
    )
    return [find_palette, draw_gif]


def _build_mp4_to_gif(src: Path, out: Path, scratch: Path) -> list[Pass]:
    return gif_passes(
        src, out, scratch,
        filters=_gif_filters(),
        palettegen="palettegen=stats_mode=diff",
        paletteuse="paletteuse=dither=sierra2_4a",
    )


def _build_mp4_to_mp3(src: Path, out: Path, scratch: Path) -> list[Pass]:
    return [
        Pass(
            args=(
                "-i", file_url(src),
                "-map", "0:a:0",  # first audio track; fails clearly if there is none
                "-vn",
                "-c:a", "libmp3lame", "-q:a", "2",  # high-quality variable bitrate (~190 kbps)
                "-id3v2_version", "3",  # tag version Windows Explorer reads best
                "-f", "mp3", file_url(out),
            ),
            weight=1.0,
        )
    ]


def _build_gif_to_mp4(src: Path, out: Path, scratch: Path) -> list[Pass]:
    return [
        Pass(
            args=(
                "-i", file_url(src),
                # H.264 needs even width and height: add a 1 px border if needed.
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                "-pix_fmt", "yuv420p",  # the color format every player supports
                "-movflags", "+faststart",  # can start playing before fully downloaded
                "-an",
                "-f", "mp4", file_url(out),
            ),
            weight=1.0,
        )
    ]


# The Discord optimizers live in their own module, which builds on this one;
# importing it only when used avoids a circular import.
def _optimize_mp4_for_discord(ctx) -> str:
    from .discord_optimize import optimize_mp4

    return optimize_mp4(ctx)


def _optimize_gif_for_discord(ctx) -> str:
    from .discord_optimize import optimize_gif

    return optimize_gif(ctx)


_DISCORD = dict(name="discord", suffix="_discord", title="Optimizing for Discord")

CONVERSIONS: tuple[Conversion, ...] = (
    Conversion("mp4", "gif", "Convert to GIF", _build_mp4_to_gif),
    Conversion("mp4", "mp3", "Convert to MP3", _build_mp4_to_mp3),
    Conversion("mp4", "mp4", "Optimize MP4 for Discord", optimize=_optimize_mp4_for_discord, **_DISCORD),
    Conversion("gif", "mp4", "Convert to MP4", _build_gif_to_mp4),
    Conversion("gif", "gif", "Optimize GIF for Discord", optimize=_optimize_gif_for_discord, **_DISCORD),
)


def conversions_for(path: Path) -> list[Conversion]:
    """All conversions available for a file, based on its extension."""
    ext = path.suffix.lower()
    return [c for c in CONVERSIONS if c.source_ext == ext]


def heading_for(target: str) -> str:
    """The progress window heading for ``--to <target>``."""
    target = target.lower().lstrip(".")
    for conversion in CONVERSIONS:
        if conversion.id == target:
            return conversion.heading
    return f"Converting to {target.upper()}"


def get_conversion(path: Path, target: str) -> Conversion:
    target = target.lower().lstrip(".")
    options = conversions_for(path)
    for conversion in options:
        if conversion.id == target:
            return conversion
    if not options:
        supported = ", ".join(sorted({c.source.upper() for c in CONVERSIONS}))
        raise InvalidInputError(
            f"Clickvert can't convert “{path.name}”. Supported file types: {supported}."
        )
    choices = ", ".join(c.id.upper() for c in options)
    raise InvalidInputError(
        f"“{path.name}” can't be converted to {target.upper()}. Available: {choices}."
    )
