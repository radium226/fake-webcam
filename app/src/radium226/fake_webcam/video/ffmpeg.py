"""ffmpeg processes that decode into, or encode from, raw BGR frames."""

import shlex
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable

import numpy as np

from .. import logs
from .frame import Frame, Size

log = logs.get(__name__)


def scale_filter(size: Size) -> str:
    """Fit into `size`, keeping the aspect ratio, padding with black."""
    w, h = size
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )


def cover_filter(size: Size) -> str:
    """Fill `size`, keeping the aspect ratio, cropping what's over."""
    w, h = size
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"


def _has_stream(path: str, kind: str) -> bool:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "stream=index",
         "-of", "csv=p=0", path],
        capture_output=True, text=True,
    )  # fmt: skip
    return bool(result.stdout.strip())


def has_audio(path: str) -> bool:
    return _has_stream(path, "a")


def has_video(path: str) -> bool:
    return _has_stream(path, "v")


def pulse_output(sink: str, stream_name: str) -> list[str]:
    """An extra ffmpeg output sending the input's audio to a PipeWire/Pulse sink."""
    return ["-map", "0:a:0", "-f", "pulse", "-device", sink, stream_name]


def hwaccel_args(hwaccel: str) -> list[str]:
    return [] if hwaccel in ("", "none") else ["-hwaccel", hwaccel]


class FrameReader:
    """Run ffmpeg with `input_args` and hand every decoded frame to `on_frame`.

    `on_end(error)` is called once ffmpeg is done: error is None if it ended
    normally (end of file), or the last line ffmpeg printed otherwise.
    """

    def __init__(
        self,
        input_args: list[str],
        size: Size,
        fps: int,
        on_frame: Callable[[Frame], None],
        on_end: Callable[[str | None], None] = lambda _: None,
        extra_outputs: list[str] | None = None,
        video_filter: str | None = None,
    ) -> None:
        """`video_filter`: how frames are fitted to `size` (default: letterboxed)."""
        self._size = size
        self._on_frame = on_frame
        self._on_end = on_end
        self._stopping = False
        self._stderr: deque[str] = deque(maxlen=5)
        self.frames = 0
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            *input_args,
            "-map", "0:v:0", "-vf", video_filter or scale_filter(size), "-r", str(fps),
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
            *(extra_outputs or []),
        ]  # fmt: skip
        self._started = time.monotonic()
        self._process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._log = log.bind(ffmpeg=self._process.pid)
        self._log.debug("ffmpeg.reader.started", command=shlex.join(command))
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self._thread = threading.Thread(target=self._read_frames, daemon=True)
        self._thread.start()

    @property
    def pid(self) -> int:
        return self._process.pid

    def _read_stderr(self) -> None:
        assert self._process.stderr is not None
        for line in self._process.stderr:
            text = line.decode(errors="replace").rstrip()
            self._log.info("ffmpeg.said", line=text)
            self._stderr.append(text)

    def _read_frames(self) -> None:
        assert self._process.stdout is not None
        w, h = self._size
        frame_size = w * h * 3
        stdout = self._process.stdout
        while True:
            data = stdout.read(frame_size)
            if len(data) < frame_size:
                break
            if self.frames == 0:
                self._log.debug(
                    "ffmpeg.first_frame", ms=round((time.monotonic() - self._started) * 1000)
                )
            self.frames += 1
            self._on_frame(np.frombuffer(data, np.uint8).reshape(h, w, 3))
        code = self._process.wait()
        seconds = time.monotonic() - self._started
        self._log.debug(
            "ffmpeg.reader.exited",
            exit_code=code,
            frames=self.frames,
            seconds=round(seconds, 1),
            fps=round(self.frames / seconds, 1) if seconds > 0 else None,
            stopped=self._stopping,
        )
        if self._stopping:
            return
        error = None if code == 0 else (self._stderr[-1] if self._stderr else f"exit code {code}")
        self._on_end(error)

    def stop(self) -> None:
        self._stopping = True
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._log.warning("ffmpeg.reader.killed", reason="didn't exit in 2 s")
                self._process.kill()
        self._thread.join(timeout=2)


class FrameWriter:
    """A process taking raw BGR frames on stdin: ffmpeg to a v4l2 device, or ffplay."""

    def __init__(self, command: list[str]) -> None:
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE)
        log.debug("ffmpeg.writer.started", pid=self._process.pid, command=shlex.join(command))

    @staticmethod
    def _raw_input(size: Size, fps: int) -> list[str]:
        w, h = size
        return [
            "-f", "rawvideo", "-pixel_format", "bgr24", "-video_size", f"{w}x{h}",
            "-framerate", str(fps), "-i", "-",
        ]  # fmt: skip

    @classmethod
    def v4l2(cls, device: str, size: Size, fps: int) -> FrameWriter:
        return cls([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            *cls._raw_input(size, fps),
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "v4l2", device,
        ])  # fmt: skip

    @classmethod
    def preview(cls, size: Size, fps: int) -> FrameWriter:
        return cls([
            "ffplay", "-hide_banner", "-loglevel", "error",
            "-window_title", "Fake Webcam (preview)", "-fflags", "nobuffer",
            *cls._raw_input(size, fps),
        ])  # fmt: skip

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def alive(self) -> bool:
        return self._process.poll() is None

    def write(self, frame: Frame) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(np.ascontiguousarray(frame).data)

    def close(self) -> None:
        if self._process.stdin:
            try:
                self._process.stdin.close()
            except BrokenPipeError:
                pass
        try:
            code = self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log.warning("ffmpeg.writer.killed", pid=self._process.pid, reason="didn't exit in 2 s")
            self._process.kill()
            return
        log.debug("ffmpeg.writer.exited", pid=self._process.pid, exit_code=code)


class NullWriter:
    """Throws frames away, counting them."""

    pid = -1
    alive = True

    def __init__(self) -> None:
        self.frames = 0

    def write(self, frame: Frame) -> None:
        self.frames += 1

    def close(self) -> None:
        pass
