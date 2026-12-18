"""What the pipeline can show. Each tick, it asks the current source for a frame."""

import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from .. import logs
from .ffmpeg import FrameReader, has_audio, hwaccel_args, pulse_output
from .frame import Frame, Size, decode_jpeg, encode_jpeg

log = logs.get(__name__)


class Source:
    # Whether the real camera must be running for this source.
    needs_camera = False
    # Set once a source has nothing more to show (a video played once).
    finished = False
    # Set if the source failed.
    error: str | None = None

    def frame(self, camera: Frame | None) -> Frame | None:
        """The frame to show now, or None to keep showing the previous one."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class CameraSource(Source):
    needs_camera = True

    def frame(self, camera: Frame | None) -> Frame | None:
        return camera


class StillSource(Source):
    """Always the same frame: a frozen camera frame or an image."""

    def __init__(self, frame: Frame) -> None:
        self._frame = frame

    def frame(self, camera: Frame | None) -> Frame | None:
        return self._frame


class LoopSource(Source):
    """Recorded camera frames, played forward then backward, forever."""

    def __init__(self, recording: list[bytes]) -> None:
        if not recording:
            raise ValueError("Nothing to loop")
        # Ping-pong so the loop has no visible jump.
        self._frames = recording + recording[-2:0:-1] if len(recording) > 2 else recording
        self._index = 0

    def frame(self, camera: Frame | None) -> Frame | None:
        frame = decode_jpeg(self._frames[self._index])
        self._index = (self._index + 1) % len(self._frames)
        return frame


class VideoSource(Source):
    def __init__(
        self,
        path: Path,
        *,
        once: bool,
        size: Size,
        fps: int,
        hwaccel: str,
        audio_sink: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._latest: Frame | None = None
        input_args = [
            "-re",
            *([] if once else ["-stream_loop", "-1"]),
            *hwaccel_args(hwaccel),
            "-i", str(path),
        ]  # fmt: skip
        # The video's sound goes into the fake microphone, from the same ffmpeg
        # (and so, the same clock) as the frames.
        audio = []
        if audio_sink and has_audio(str(path)):
            audio = pulse_output(audio_sink, f"video {path.name}")
        log.info(
            "video.starting",
            path=str(path),
            once=once,
            sound_to=audio_sink if audio else None,
            hwaccel=hwaccel,
        )
        self._reader = FrameReader(
            input_args, size, fps, self._on_frame, self._on_end, extra_outputs=audio
        )

    def _on_frame(self, frame: Frame) -> None:
        with self._lock:
            self._latest = frame

    def _on_end(self, error: str | None) -> None:
        log.info("video.ended", frames=self._reader.frames, error=error)
        self.error = error
        self.finished = True

    def frame(self, camera: Frame | None) -> Frame | None:
        with self._lock:
            return self._latest

    def close(self) -> None:
        self._reader.stop()


class CameraFeed:
    """The real camera, decoded by ffmpeg, with the last seconds kept for loops."""

    def __init__(
        self,
        device: str,
        *,
        size: Size,
        fps: int,
        hwaccel: str,
        recorder: Recorder,
        on_error: Callable[[CameraFeed, str], None],
    ) -> None:
        self.device = device
        self._size = size
        self._fps = fps
        self._recorder = recorder
        self._on_error = on_error
        self._lock = threading.Lock()
        self._latest: Frame | None = None
        w, h = size
        # Ask for MJPEG at our size first (what UVC cameras do best), then
        # let ffmpeg pick if the camera doesn't like it.
        self._attempts = [
            ["-input_format", "mjpeg", "-video_size", f"{w}x{h}", "-framerate", str(fps)],
            [],
        ]
        self._hwaccel = hwaccel
        self._reader = self._start()

    def _start(self) -> FrameReader:
        input_args = [*hwaccel_args(self._hwaccel), "-f", "v4l2", *self._attempts[0]]
        log.debug("camera.starting", path=self.device, asked=" ".join(self._attempts[0]) or "any")
        return FrameReader(
            [*input_args, "-i", self.device], self._size, self._fps, self._on_frame, self._on_end
        )

    @property
    def pid(self) -> int:
        return self._reader.pid

    def _on_frame(self, frame: Frame) -> None:
        with self._lock:
            first, self._latest = self._latest is None, frame
        if first:
            log.info("camera.first_frame", path=self.device, shape=list(frame.shape))
        self._recorder.add(frame)

    def _on_end(self, error: str | None) -> None:
        if self._reader.frames == 0 and len(self._attempts) > 1:
            log.info(
                "camera.retrying",
                path=self.device,
                failed_with=" ".join(self._attempts[0]),
                error=error,
                next=" ".join(self._attempts[1]) or "ffmpeg's choice",
            )
            self._attempts.pop(0)
            self._reader = self._start()
            return
        log.debug("camera.ended", path=self.device, frames=self._reader.frames, error=error)
        self._on_error(self, f"Camera {self.device} stopped: {error or 'end of stream'}")

    def latest(self) -> Frame | None:
        with self._lock:
            return self._latest

    def close(self) -> None:
        self._reader.stop()


class Recorder:
    """The last `max_seconds` of camera, as JPEG (a raw 720p second is ~80 MB)."""

    def __init__(self, max_seconds: float) -> None:
        self._max_seconds = max_seconds
        self._lock = threading.Lock()
        self._frames: deque[tuple[float, bytes]] = deque()

    def add(self, frame: Frame) -> None:
        now = time.monotonic()
        data = encode_jpeg(frame)
        with self._lock:
            self._frames.append((now, data))
            while self._frames and now - self._frames[0][0] > self._max_seconds:
                self._frames.popleft()

    def last(self, seconds: float) -> list[bytes]:
        with self._lock:
            if not self._frames:
                return []
            end = self._frames[-1][0]
            return [data for t, data in self._frames if end - t <= seconds]

    def clear(self) -> None:
        with self._lock:
            dropped = len(self._frames)
            self._frames.clear()
        log.debug("recorder.cleared", frames=dropped)
