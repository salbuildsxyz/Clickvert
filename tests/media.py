"""Helpers that create tiny sample media files with FFmpeg, and inspect results.

Sample files are generated during the tests rather than stored in the repo.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from clickvert.errors import FFmpegNotFoundError
from clickvert.ffmpeg import file_url, find_ffmpeg

try:
    FFMPEG: Path | None = find_ffmpeg()
except FFmpegNotFoundError:
    FFMPEG = None


def _ffmpeg(*args: str) -> subprocess.CompletedProcess:
    assert FFMPEG is not None
    return subprocess.run(
        [str(FFMPEG), "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args],
        capture_output=True,
        check=True,
    )


def make_mp4(
    path: Path, *, seconds: float = 2, size: str = "640x360", audio: bool = True, fps: int = 25,
    noisy: bool = False, bitrate: str | None = None, codec: str = "libx264", audio_codec: str = "aac",
    rotate: int | None = None, silent: bool = False, gop: int | None = None,
    preset: str = "ultrafast",
) -> Path:
    """A test video. ``noisy`` makes it hard to compress (like real camera
    footage); ``bitrate`` forces a size; ``rotate`` stores it sideways with a
    rotation flag, the way phones do. ``silent`` gives it a soundtrack of
    silence, for tests that really play the sound. ``gop`` puts a keyframe
    exactly every ``gop`` frames (and nowhere else). A ``preset`` slower than
    ultrafast adds B-frames, like real camera and phone videos have."""
    source = f"testsrc2=size={size}:rate={fps}:duration={seconds}"
    if noisy:
        source += ",noise=alls=12:allf=t"
    args = ["-f", "lavfi", "-i", source]
    if audio:
        sound = f"anullsrc=r=44100:cl=stereo,atrim=duration={seconds}" if silent \
            else f"sine=frequency=440:duration={seconds}"
        args += ["-f", "lavfi", "-i", sound, "-c:a", audio_codec, "-shortest"]
    args += ["-c:v", codec, "-preset", preset, "-pix_fmt", "yuv420p"]
    if gop:
        args += ["-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0"]
    if bitrate:
        args += ["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bitrate]
    if codec == "libx265":
        args += ["-tag:v", "hvc1", "-x265-params", "log-level=error"]
    if rotate is None:
        _ffmpeg(*args, "-f", "mp4", file_url(path))
    else:
        unrotated = path.with_name(path.stem + "-unrotated.mp4")
        _ffmpeg(*args, "-f", "mp4", file_url(unrotated))
        _ffmpeg("-display_rotation", str(rotate), "-i", file_url(unrotated), "-c", "copy", "-f", "mp4", file_url(path))
        unrotated.unlink()
    return path


def make_gif(path: Path, *, seconds: float = 1, size: str = "121x75", fps: int = 10, noisy: bool = False) -> Path:
    """An odd-sized GIF by default, to check that GIF -> MP4 handles odd dimensions.
    ``noisy`` makes a GIF that compresses badly, so it's big."""
    source = f"testsrc=size={size}:rate={fps}:duration={seconds}"
    if noisy:
        source += ",noise=alls=10:allf=t"
    _ffmpeg("-f", "lavfi", "-i", source, "-f", "gif", file_url(path))
    return path


def has_encoder(name: str) -> bool:
    if FFMPEG is None:
        return False
    result = subprocess.run([str(FFMPEG), "-hide_banner", "-encoders"], capture_output=True)
    return f" {name} " in result.stdout.decode(errors="replace")


_VIDEO_RE = re.compile(r"Stream #\S+: Video: (\w+).*?, (\d+)x(\d+)")
_AUDIO_RE = re.compile(r"Stream #\S+: Audio: (\w+)")


def probe(path: Path) -> dict:
    """Return the codecs and size FFmpeg sees in a file."""
    assert FFMPEG is not None
    result = subprocess.run(
        [str(FFMPEG), "-hide_banner", "-nostdin", "-i", file_url(path)],
        capture_output=True,
    )
    text = result.stderr.decode("utf-8", errors="replace")
    info: dict = {"video": None, "audio": None, "width": None, "height": None}
    if match := _VIDEO_RE.search(text):
        info["video"], info["width"], info["height"] = match.group(1), int(match.group(2)), int(match.group(3))
    if match := _AUDIO_RE.search(text):
        info["audio"] = match.group(1)
    return info
