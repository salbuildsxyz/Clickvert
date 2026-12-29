"""Video preview playback for the trim window.

There are no extra libraries: FFmpeg decodes the video into raw RGB frames,
which tkinter can show directly, and decodes the sound into raw samples, which
Clickvert plays through Windows' built-in audio output (winmm).

    FramePlayer     runs ``ffmpeg -ss <time> ... -f rawvideo pipe:`` and reads
                    frames on a background thread into a small queue.
    FrameGrabber    fetches single frames for seeking while paused. Only the
                    newest request matters; older ones are skipped.
    AudioPlayer     runs ``ffmpeg -ss <time> ... -f s16le pipe:`` and plays the
                    samples. It is also THE playback clock (see below).
    ChildProcesses  makes sure none of these programs outlive Clickvert, even
                    if Clickvert crashes or is ended from Task Manager.

Keeping picture and sound together
----------------------------------
Both decoders start at exactly the same time T (FFmpeg's ``-ss`` is exact when
decoding). Windows reports how many samples the speakers have played, so

    clock = T + samples played / 48000

is where the *sound* really is. The window shows each video frame when this
clock reaches the frame's time, so the picture follows the sound and the two
can't drift apart. (An earlier version used ffplay for sound. ffplay quietly
starts from the keyframe *before* T, which made the sound lag by up to
several seconds after seeking.)

The window decides *when* to show each frame (see ``trim_window.py``); this
module only produces them.
"""

from __future__ import annotations

import ctypes
import math
import os
import queue
import subprocess
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .ffmpeg import file_url

MAX_PREVIEW_WIDTH = 854
MAX_PREVIEW_HEIGHT = 480
MAX_PREVIEW_FPS = 30
_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


MIN_PREVIEW_SIDE = 120  # on tiny screens, never shrink the preview below this


def preview_size(width: int, height: int, max_width: int = MAX_PREVIEW_WIDTH,
                 max_height: int = MAX_PREVIEW_HEIGHT) -> tuple[int, int]:
    """Fit the video inside the preview area, keeping its shape. Never enlarges."""
    max_width = max(MIN_PREVIEW_SIDE, min(max_width, MAX_PREVIEW_WIDTH))
    max_height = max(MIN_PREVIEW_SIDE, min(max_height, MAX_PREVIEW_HEIGHT))
    if width <= 0 or height <= 0:
        return max_width // 2 * 2, max_height // 2 * 2
    scale = min(max_width / width, max_height / height, 1.0)
    return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def preview_fps(fps: float | None) -> float:
    return min(fps or MAX_PREVIEW_FPS, MAX_PREVIEW_FPS)


# --- making sure child programs never outlive us ---------------------------------


class ChildProcesses:
    """Starts programs inside a Windows "job object" set to kill everything in
    it when the job closes. Windows closes it automatically when Clickvert
    exits for any reason, so FFmpeg can never be left running."""

    def __init__(self) -> None:
        self.pids: list[int] = []  # every process ever started (lets tests check they all ended)
        self._running: list[subprocess.Popen] = []
        self._job = _create_kill_on_close_job()

    def popen(self, command: list[str], **kwargs) -> subprocess.Popen:
        proc = subprocess.Popen(command, creationflags=_CREATION_FLAGS, **kwargs)
        if self._job:
            _assign_to_job(self._job, proc.pid)
        self.pids.append(proc.pid)
        self._running = [p for p in self._running if p.poll() is None] + [proc]
        return proc

    def close(self) -> None:
        for proc in self._running:
            stop_process(proc)
        self._running = []
        if self._job:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(self._job)
            self._job = None


def stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.kill()
    proc.wait()
    for pipe in (proc.stdout, proc.stderr, proc.stdin):
        if pipe is not None:
            pipe.close()


def _create_kill_on_close_job():
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BASIC_LIMITS(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED_LIMITS(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC_LIMITS), ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = EXTENDED_LIMITS()
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    if not kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                            ctypes.byref(limits), ctypes.sizeof(limits)):
        kernel32.CloseHandle(job)
        return None
    return job


def _assign_to_job(job, pid: int) -> None:
    import ctypes
    from ctypes import wintypes

    PROCESS_SET_QUOTA, PROCESS_TERMINATE = 0x0100, 0x0001
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    if handle:
        kernel32.AssignProcessToJobObject(job, handle)
        kernel32.CloseHandle(handle)


# --- video frames ---------------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    time: float  # seconds into the video
    rgb: bytes  # width × height × 3 bytes


def frame_start(position: float, fps: float) -> float:
    """The time of the frame showing at ``position`` (frames sit at 0, 1/fps, 2/fps ...)."""
    return math.floor(max(0.0, position) * fps + 1e-6) / fps


def _frame_command(ffmpeg: Path, source: Path, start: float, width: int, height: int,
                   fps: float | None, frames: int | None = None) -> list[str]:
    filters = f"scale={width}:{height}:flags=bilinear"
    if fps:
        # Even spacing starting exactly at the seek point, so frame N is at
        # start + N / fps (start_time=0 fills any gap before the first frame).
        filters = f"fps={fps:g}:start_time=0," + filters
    command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
               "-ss", f"{max(0.0, start):.3f}", "-i", file_url(source), "-an", "-sn", "-vf", filters]
    if frames:
        command += ["-frames:v", str(frames)]
    return command + ["-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]


def read_picture(children: ChildProcesses, ffmpeg: Path, source: Path, position: float,
                 width: int, height: int) -> bytes | None:
    """One small picture from the video, as raw RGB. Waits for it, so only call
    this from a background thread."""
    proc = children.popen(_frame_command(ffmpeg, source, position, width, height, None, 1),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        data = proc.stdout.read(width * height * 3)
    except (OSError, ValueError):  # the window closed meanwhile
        return None
    finally:
        stop_process(proc)
    return data if len(data) == width * height * 3 else None


class FramePlayer:
    """Decodes frames from ``start`` onwards. Read them with ``frames.get()``."""

    QUEUE_SIZE = 8  # about a quarter second; the decoder waits when it's full

    def __init__(self, children: ChildProcesses, ffmpeg: Path, source: Path,
                 width: int, height: int, fps: float) -> None:
        self._children = children
        self._ffmpeg, self._source = ffmpeg, source
        self.width, self.height, self.fps = width, height, fps
        self.frames: queue.Queue[Frame] = queue.Queue(self.QUEUE_SIZE)
        self.finished = threading.Event()  # set when the video has no more frames
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None

    def start(self, position: float) -> None:
        self.stop()
        self.frames = queue.Queue(self.QUEUE_SIZE)
        self.finished.clear()
        self._stop.clear()
        # Frames only exist every 1/fps seconds. Start on the frame that is
        # showing at ``position`` (not at ``position`` itself), so every
        # frame's time below is its real time in the video. Otherwise, after
        # seeking to e.g. 2.37 s in a 25 fps video, all frames would be
        # labelled 10 ms off.
        start = frame_start(position, self.fps)
        command = _frame_command(self._ffmpeg, self._source, start, self.width, self.height, self.fps)
        self._proc = self._children.popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL)
        self._thread = threading.Thread(target=self._read, args=(self._proc, start, self.frames),
                                        name="clickvert-frames", daemon=True)
        self._thread.start()

    def _read(self, proc: subprocess.Popen, start: float, frames: queue.Queue) -> None:
        frame_bytes = self.width * self.height * 3
        index = 0
        while not self._stop.is_set():
            data = proc.stdout.read(frame_bytes)
            if len(data) < frame_bytes:
                break  # end of video, or we were stopped
            frame = Frame(start + index / self.fps, data)
            index += 1
            while not self._stop.is_set():  # wait for room, checking often so stop() is quick
                try:
                    frames.put(frame, timeout=0.01)
                    break
                except queue.Full:
                    pass
        self.finished.set()

    def stop(self) -> None:
        self._stop.set()
        stop_process(self._proc)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._proc = self._thread = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None


class FrameGrabber:
    """Fetches one frame at a time for seeking. If requests pile up while
    dragging, only the newest is fetched. ``on_frame`` runs on a background
    thread, so the window must hand the result to its own thread."""

    def __init__(self, children: ChildProcesses, ffmpeg: Path, source: Path,
                 width: int, height: int, on_frame) -> None:
        self._children = children
        self._ffmpeg, self._source = ffmpeg, source
        self._width, self._height = width, height
        self._on_frame = on_frame
        self._wanted: float | None = None
        self._wake = threading.Condition()
        self._closed = False
        self._proc: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._work, name="clickvert-seek", daemon=True)
        self._thread.start()

    def request(self, position: float) -> None:
        with self._wake:
            self._wanted = position
            self._wake.notify()

    def _work(self) -> None:
        while True:
            with self._wake:
                while self._wanted is None and not self._closed:
                    self._wake.wait()
                if self._closed:
                    return
                position, self._wanted = self._wanted, None
            frame = self._grab(position)
            if frame is not None and not self._closed:
                self._on_frame(frame)

    def _grab(self, position: float) -> Frame | None:
        command = _frame_command(self._ffmpeg, self._source, position, self._width, self._height,
                                 fps=None, frames=1)
        proc = self._children.popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        self._proc = proc
        try:
            data = proc.stdout.read(self._width * self._height * 3)
        finally:
            stop_process(proc)
            self._proc = None
        return Frame(position, data) if len(data) == self._width * self._height * 3 else None

    def close(self) -> None:
        with self._wake:
            self._closed = True
            self._wake.notify()
        stop_process(self._proc)
        self._thread.join(timeout=5)


# --- sound ---------------------------------------------------------------------

SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_SAMPLE = 2 * CHANNELS  # 16-bit stereo
CHUNK_SAMPLES = 960  # 20 ms per buffer handed to Windows
BUFFER_COUNT = 10  # up to 200 ms queued ahead
PREROLL_CHUNKS = 4  # 80 ms ready before the sound starts, so it starts cleanly


class AudioPlayer:
    """Decodes the sound with FFmpeg and plays it through Windows.

    ``clock()`` says how far playback has really got, based on how many
    samples Windows has played. Use it to time the video.

    Typical use:  start(t) -> wait for ``ready`` -> resume() -> clock() ... -> stop()
    """

    def __init__(self, children: ChildProcesses, ffmpeg: Path, source: Path, has_audio: bool) -> None:
        self._children = children
        self._ffmpeg, self._source = ffmpeg, source
        self._out = _WaveOut.open() if has_audio else None
        self.available = self._out is not None
        self.volume = 100  # 0-100; 0 still plays (silently), so the clock keeps running
        self.ready = threading.Event()  # enough sound decoded to start
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._start_position = 0.0
        self._written = 0  # samples handed to Windows since start()
        self._decoder_done = False
        self._drained_at: float | None = None  # when the sound ran out, if it has
        self._drained_clock = 0.0

    def start(self, position: float) -> None:
        """Start decoding from ``position``. The sound stays paused until ``resume()``."""
        self.stop()
        self._start_position = position
        self._written, self._decoder_done, self._drained_at = 0, False, None
        self.ready.clear()
        self._stop.clear()
        if not self.available:
            return
        self._out.pause()
        command = [str(self._ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-ss", f"{max(0.0, position):.3f}", "-i", file_url(self._source),
                   "-map", "0:a:0", "-vn", "-sn",
                   # Pad with silence if the sound starts a little after T, so
                   # sample 0 is exactly at T, like video frame 0.
                   "-af", "aresample=async=1:first_pts=0",
                   "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1"]
        self._proc = self._children.popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL)
        self._thread = threading.Thread(target=self._feed, args=(self._proc,), name="clickvert-audio", daemon=True)
        self._thread.start()

    def _feed(self, proc: subprocess.Popen) -> None:
        """Background thread: decoded sound -> Windows, keeping ~200 ms queued."""
        chunk_bytes = CHUNK_SAMPLES * BYTES_PER_SAMPLE
        chunks = 0
        while not self._stop.is_set():
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            data = data[: len(data) - len(data) % BYTES_PER_SAMPLE]
            if not self._queue_chunk(data):
                break  # stopped while waiting for room
            chunks += 1
            if chunks >= PREROLL_CHUNKS:
                self.ready.set()
        self._decoder_done = True
        self.ready.set()  # very short clips: start with whatever there is
        # The sound can be shorter than the video. Note the moment Windows
        # finishes the last buffer, so clock() can carry on from there.
        while not self._stop.is_set() and not self._out.idle():
            self._stop.wait(0.005)
        if not self._stop.is_set():
            self._drained_clock = self._start_position + self._out.played() / SAMPLE_RATE
            self._drained_at = time.perf_counter()

    def _queue_chunk(self, data: bytes) -> bool:
        if not self._out.write(data, self._stop):
            return False
        self._written += len(data) // BYTES_PER_SAMPLE
        return True

    def resume(self) -> None:
        if self.available:
            self._out.resume()

    def clock(self) -> float:
        """Seconds into the video that the speakers have reached."""
        if self._drained_at is not None:
            # The sound has ended: carry on with the computer's clock from
            # the moment it stopped.
            return self._drained_clock + time.perf_counter() - self._drained_at
        played = self._out.played() if self.available else 0
        return self._start_position + played / SAMPLE_RATE

    def set_volume(self, volume: int) -> None:
        """Takes effect immediately; nothing is restarted."""
        self.volume = max(0, min(100, int(volume)))
        if self.available:
            self._out.set_volume(self.volume)

    def stop(self) -> None:
        self._stop.set()
        stop_process(self._proc)
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self.available:
            self._out.reset()  # silence now, and give back all queued buffers
        self._proc = self._thread = None

    def close(self) -> None:
        self.stop()
        if self.available:
            self._out.close()
            self.available = False

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None


class _WaveOut:
    """The smallest useful wrapper around Windows' waveOut audio API (winmm.dll).

    Sound is handed over in a ring of small buffers. Windows plays them in
    order and counts the samples it has played, which ``played()`` reports.
    """

    WHDR_INQUEUE = 0x10
    WAVE_MAPPER = 0xFFFFFFFF
    TIME_SAMPLES = 2

    def __init__(self, handle, winmm) -> None:
        self._winmm = winmm
        self._handle = handle
        self._lock = threading.Lock()
        size = CHUNK_SAMPLES * BYTES_PER_SAMPLE
        self._buffers = [ctypes.create_string_buffer(size) for _ in range(BUFFER_COUNT)]
        self._headers = []
        for buffer in self._buffers:
            header = _WAVEHDR(ctypes.cast(buffer, ctypes.c_void_p), size)
            winmm.waveOutPrepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
            self._headers.append(header)
        self._next = 0

    @classmethod
    def open(cls) -> _WaveOut | None:
        """Open the default sound device, or return None if there isn't one."""
        if os.name != "nt":
            return None
        winmm = ctypes.windll.winmm
        fmt = _WAVEFORMATEX(1, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * BYTES_PER_SAMPLE, BYTES_PER_SAMPLE, 16, 0)
        handle = wintypes.HANDLE()
        if winmm.waveOutOpen(ctypes.byref(handle), cls.WAVE_MAPPER, ctypes.byref(fmt), 0, 0, 0) != 0:
            return None
        return cls(handle, winmm)

    def write(self, data: bytes, stop: threading.Event) -> bool:
        """Queue ``data`` (at most one chunk), waiting for a free buffer. False if stopped."""
        header = self._headers[self._next]
        while header.dwFlags & self.WHDR_INQUEUE:
            if stop.wait(0.005):
                return False
        with self._lock:
            if stop.is_set():
                return False
            ctypes.memmove(self._buffers[self._next], data, len(data))
            header.dwBufferLength = len(data)
            self._winmm.waveOutWrite(self._handle, ctypes.byref(header), ctypes.sizeof(header))
        self._next = (self._next + 1) % BUFFER_COUNT
        return True

    def idle(self) -> bool:
        """True when Windows has finished every buffer we gave it."""
        return not any(header.dwFlags & self.WHDR_INQUEUE for header in self._headers)

    def played(self) -> int:
        """Samples played since the last reset."""
        position = _MMTIME(self.TIME_SAMPLES)
        self._winmm.waveOutGetPosition(self._handle, ctypes.byref(position), ctypes.sizeof(position))
        return position.sample

    def pause(self) -> None:
        self._winmm.waveOutPause(self._handle)

    def resume(self) -> None:
        self._winmm.waveOutRestart(self._handle)

    def reset(self) -> None:
        """Stop at once, return every buffer, and set the sample count back to 0."""
        with self._lock:
            self._winmm.waveOutReset(self._handle)
        self._next = 0

    def set_volume(self, volume: int) -> None:
        level = round(0xFFFF * volume / 100)
        self._winmm.waveOutSetVolume(self._handle, level | (level << 16))  # left | right

    def close(self) -> None:
        self.reset()
        for header in self._headers:
            self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(header), ctypes.sizeof(header))
        self._winmm.waveOutClose(self._handle)


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD), ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD), ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


class _MMTIME(ctypes.Structure):
    _fields_ = [("wType", wintypes.UINT), ("sample", wintypes.DWORD), ("padding", wintypes.DWORD)]
