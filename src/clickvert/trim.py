"""Saving a section of a video (the "Trim Video" export).

Two ways to cut, because there's a real trade-off:

* **Exact** (``precise``, the default): the new file starts and ends on exactly the
  frames you chose. The picture is re-encoded (H.264, CRF 18: visually
  lossless) and the sound becomes AAC. Takes about as long as converting.
* **Quick** (``--fast``): the video is copied as-is, so it's nearly instant and loses no
  quality. But a copied video can only start on a *keyframe* (a complete
  picture that the following frames are built from; often one every 2-10 s).
  So the start moves back to the last keyframe at or before your start, and
  Clickvert tells you where it actually starts.

Why Quick finds the keyframe itself: FFmpeg would do the same thing silently
(keeping everything from the keyframe before your start), so asking for it
explicitly makes the result predictable and lets us report it. Measured with
FFmpeg 8.1: ``-avoid_negative_ts make_zero`` shifted the picture ~0.1 s
against the sound in copied files, so it is deliberately not used.

The original is only read. The result goes next to it as ``clip_trimmed.mp4``
(or ``clip_trimmed (1).mp4`` ...), using the same temp-file-then-rename steps
as every conversion (see ``paths.py``), so a partial file never appears and
nothing is overwritten.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from .errors import ConversionCancelledError, ConversionFailedError, InvalidInputError
from .ffmpeg import FFmpegOutcome, file_url, find_ffmpeg, find_ffprobe, probe, run_ffmpeg
from .paths import create_temp_output, finalize_output, remove_quietly, validate_input

SUFFIX = "_trimmed"
EXTENSIONS = (".mp4",)
MIN_LENGTH = 0.1  # seconds; anything shorter is almost certainly a mistake
END_TOLERANCE = 0.01  # times are shown to 1/100 s, so "0:03.00" may mean 2.996
KEYFRAME_SEARCH_WINDOW = 60.0  # seconds before the start to look for a keyframe
SNAP_NOTE_THRESHOLD = 0.05  # mention the moved start if it moved more than this

ProgressCallback = Callable[[float | None], None]

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InvalidTrimError(InvalidInputError):
    """The start or end time can't be used."""


# --- times ---------------------------------------------------------------------


def format_time(seconds: float) -> str:
    """65.4 -> '1:05.40', 3723.5 -> '1:02:03.50'."""
    centiseconds = max(0, round(seconds * 100))
    minutes, centis = divmod(centiseconds, 6000)
    hours, minutes = divmod(minutes, 60)
    secs = f"{centis // 100:02d}.{centis % 100:02d}"
    return f"{hours}:{minutes:02d}:{secs}" if hours else f"{minutes}:{secs}"


_NUMBER = r"\d+(?:\.\d*)?|\.\d+"
_TIME_RE = re.compile(rf"^(?:(\d+):)?(?:(\d+):)?({_NUMBER})$")


def parse_time(text: str) -> float:
    """Read a time a person typed: '12', '12.5', '1:05', '1:05.25', '1:02:03.5'.

    A comma works as the decimal point too ('12,5'), as many keyboards type it.
    """
    cleaned = text.strip().replace(",", ".")
    cleaned = re.sub(r"\s*s(ec(ond)?s?)?$", "", cleaned)  # '12s', '12 sec'
    match = _TIME_RE.match(cleaned)
    if not match:
        raise InvalidTrimError(
            f"“{text.strip()}” isn't a time Clickvert understands. "
            "Type it like 1:05 or 1:05.50 (minutes:seconds), or just seconds like 65.5."
        )
    first, second, seconds_text = match.groups()
    hours, minutes = (int(first), int(second)) if second is not None else (0, int(first or 0))
    seconds = float(seconds_text)
    if (first is not None and seconds >= 60) or (second is not None and minutes >= 60):
        raise InvalidTrimError(
            f"“{text.strip()}” isn't a valid time: minutes and seconds go up to 59."
        )
    return hours * 3600 + minutes * 60 + seconds


def validate_range(start: float, end: float, duration: float) -> tuple[float, float]:
    """Check a selection and return it, with the end clamped to the video's length."""
    if start < 0 or end < 0:
        raise InvalidTrimError("Times can't be negative.")
    if end > duration + END_TOLERANCE:
        raise InvalidTrimError(
            f"The end ({format_time(end)}) is after the end of the video ({format_time(duration)})."
        )
    end = min(end, duration)
    if start >= duration:
        raise InvalidTrimError(
            f"The start ({format_time(start)}) is at or after the end of the video ({format_time(duration)})."
        )
    if end <= start:
        raise InvalidTrimError("The end must be after the start.")
    if end - start < MIN_LENGTH - 1e-9:
        raise InvalidTrimError(f"The selection is too short. Make it at least {MIN_LENGTH:g} seconds long.")
    return start, end


def output_name_for(source: Path) -> str:
    """'clip.mp4' -> 'clip_trimmed.mp4' (the first choice; taken names get ' (1)' and so on)."""
    return f"{source.stem}{SUFFIX}{source.suffix.lower()}"


# --- keyframes -----------------------------------------------------------------


def keyframe_at_or_before(ffmpeg: Path, source: Path, position: float) -> float:
    """The time of the last video keyframe at or before ``position`` (seconds
    from the start of the file, as FFmpeg's ``-ss`` counts them)."""
    ffprobe = find_ffprobe(ffmpeg)
    windows = [max(0.0, position - KEYFRAME_SEARCH_WINDOW)]
    if windows[0] > 0:
        windows.append(0.0)  # very long gap between keyframes: search from the start
    for window_start in windows:
        times = _keyframe_times(ffprobe, source, window_start, position)
        earlier = [t for t in times if t <= position + 1e-3]
        if earlier:
            return max(earlier)
    return 0.0


def _keyframe_times(ffprobe: Path, source: Path, window_start: float, position: float) -> list[float]:
    """Keyframe times between about ``window_start`` and ``position``, relative to the file's start."""
    base = _start_time(ffprobe, source)
    # ffprobe's -read_intervals uses the file's own timestamps, which don't
    # always begin at 0; -ss counts from the file's start. Convert both ways.
    interval = f"{base + window_start:.6f}%{base + position + 0.5:.6f}"
    command = [str(ffprobe), "-v", "error", "-select_streams", "v:0", "-read_intervals", interval,
               "-show_entries", "packet=pts_time,flags", "-of", "json", file_url(source)]
    data = _run_json(command, source)
    times = []
    for packet in data.get("packets", []):
        if "K" in packet.get("flags", ""):
            try:
                times.append(max(0.0, float(packet["pts_time"]) - base))
            except (KeyError, ValueError):
                continue
    return times


def _start_time(ffprobe: Path, source: Path) -> float:
    data = _run_json([str(ffprobe), "-v", "error", "-show_entries", "format=start_time", "-of", "json",
                      file_url(source)], source)
    try:
        return float(data.get("format", {}).get("start_time", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _run_json(command: list[str], source: Path) -> dict:
    try:
        result = subprocess.run(command, capture_output=True, timeout=120, creationflags=_CREATION_FLAGS)
        return json.loads(result.stdout.decode("utf-8", errors="replace") or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise ConversionFailedError(f"Clickvert couldn't read “{source.name}”.", details=repr(exc)) from exc


# --- FFmpeg settings -------------------------------------------------------------


def fast_args(source: Path, output: Path, start: float, length: float) -> list[str]:
    """Copy the streams from ``start`` (a keyframe) for ``length`` seconds."""
    return [
        "-ss", f"{start:.6f}", "-i", file_url(source),
        "-t", f"{length:.6f}",
        "-map", "0:v:0", "-map", "0:a?",  # the picture and every sound track
        "-c", "copy",
        "-map_metadata", "0",
        "-movflags", "+faststart",
        "-f", "mp4", file_url(output),
    ]


def precise_args(source: Path, output: Path, start: float, length: float) -> list[str]:
    """Re-encode from exactly ``start`` (``-ss`` before ``-i`` is frame-exact when encoding)."""
    return [
        "-ss", f"{start:.6f}", "-i", file_url(source),
        "-t", f"{length:.6f}",
        "-map", "0:v:0", "-map", "0:a?",
        # H.264 needs even width and height (FFmpeg has already turned sideways phone videos upright).
        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-map_metadata", "0",
        "-movflags", "+faststart",
        "-f", "mp4", file_url(output),
    ]


# --- the job -------------------------------------------------------------------


class TrimJob:
    """Saves ``start``..``end`` of a video as a new file next to it.

    Like ``ConversionJob``: ``run()`` blocks and returns the new file's path;
    ``cancel()`` may be called from any thread; ``on_progress`` gets 0.0-1.0
    (or None while unknown) on a background thread; ``note`` holds an extra
    sentence for the user once finished.
    """

    def __init__(
        self,
        input_path: str | os.PathLike[str],
        start: float,
        end: float | None,
        *,
        precise: bool = True,
        ffmpeg_path: Path | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.input_path = input_path
        self.start = start
        self.end = end  # None means "to the end of the video"
        self.precise = precise
        self.ffmpeg_path = ffmpeg_path
        self.on_progress = on_progress
        self.note = ""
        self.actual_start: float | None = None  # where the saved file really starts
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> Path:
        source = validate_input(self.input_path)
        if source.suffix.lower() not in EXTENSIONS:
            raise InvalidInputError(f"Trim Video works with MP4 files. “{source.name}” isn't one.")
        ffmpeg = self.ffmpeg_path or find_ffmpeg()
        info = probe(ffmpeg, source)
        if not info.has_video or not info.duration:
            raise InvalidInputError(f"“{source.name}” doesn't contain a video Clickvert can trim.")
        end = info.duration if self.end is None else self.end
        start, end = validate_range(self.start, end, info.duration)
        self._raise_if_cancelled()

        if self.precise:
            cut_start = start
        else:
            self._report(None)
            cut_start = keyframe_at_or_before(ffmpeg, source, start)
            self._raise_if_cancelled()
        self.actual_start = cut_start
        length = end - cut_start

        temp_output = create_temp_output(source, ".mp4")
        try:
            build = precise_args if self.precise else fast_args
            self._run(ffmpeg, build(source, temp_output, cut_start, length), source, length)
            self._raise_if_cancelled()
            if temp_output.stat().st_size == 0:
                raise ConversionFailedError(f"FFmpeg finished but produced an empty file from “{source.name}”.")
            final = finalize_output(temp_output, source, ".mp4", SUFFIX)
        except BaseException:
            remove_quietly(temp_output)  # failure, cancel or Ctrl+C: leave nothing behind
            raise

        self.note = self._describe(start, end, cut_start)
        self._report(1.0)
        return final

    def _run(self, ffmpeg: Path, args: list[str], source: Path, length: float) -> None:
        def on_time(seconds: float | None, _total: float | None) -> None:
            # FFmpeg's own "total" is the whole video; our output is ``length`` long.
            self._report(None if seconds is None else min(seconds / length, 1.0))

        outcome = run_ffmpeg(ffmpeg, args, cancel_event=self._cancel_event, on_time=on_time)
        if outcome.cancelled:
            raise ConversionCancelledError("Trimming cancelled.")
        if outcome.returncode != 0:
            raise self._explain_failure(outcome, source)

    def _explain_failure(self, outcome: FFmpegOutcome, source: Path) -> ConversionFailedError:
        reason = outcome.last_error_line
        if len(reason) > 200:
            reason = reason[:197] + "..."
        message = f"FFmpeg couldn't trim “{source.name}”. The file may be damaged."
        if not self.precise:
            message += " Choosing Exact instead of Quick may help."
        if reason:
            message += f"\n\nFFmpeg said: {reason}"
        return ConversionFailedError(message, details=outcome.describe())

    def _describe(self, start: float, end: float, cut_start: float) -> str:
        note = f"Kept {format_time(cut_start)} to {format_time(end)} ({format_time(end - cut_start)} long)."
        if start - cut_start > SNAP_NOTE_THRESHOLD:
            note += (f"\nQuick had to start {format_time(start - cut_start)} before your start. "
                     "Choose Exact to start right on it.")
        return note

    def _raise_if_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise ConversionCancelledError("Trimming cancelled.")

    def _report(self, fraction: float | None) -> None:
        if self.on_progress is not None:
            self.on_progress(fraction)
