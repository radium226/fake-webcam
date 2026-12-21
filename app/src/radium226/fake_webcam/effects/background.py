"""A video behind you: decoded by ffmpeg as it plays, looped (or played once)."""

import threading
from pathlib import Path

from .. import logs
from ..video.ffmpeg import FrameReader, cover_filter, has_video, hwaccel_args
from ..video.frame import Frame, Size

log = logs.get(__name__)


class BackgroundVideo:
    """Plays only while frames are asked for: `pause` stops ffmpeg (no app
    watches), the next `frame` starts it again, from the beginning.
    """

    def __init__(
        self,
        path: str,
        *,
        loop: bool,
        size: Size,
        fps: int,
        hwaccel: str,
        source: str | None = None,
    ) -> None:
        """Raises ValueError: no such file, or no video in it.

        `source`: where the file comes from (a web address), else the file.
        """
        self.path = path
        self.source = source or path
        self.loop = loop
        self._file = Path(path).expanduser()
        if not self._file.is_file():
            raise ValueError(f"No such file: {path}")
        if not has_video(str(self._file)):
            log.warning("background.video.no_video", path=path)
            raise ValueError(f"No video in {path}")
        self._size, self._fps, self._hwaccel = size, fps, hwaccel
        self._lock = threading.Lock()
        self._reader: FrameReader | None = None
        self._latest: Frame | None = None
        # Played once to its end (not looping), or failed: not started again.
        self._done = False

    def frame(self) -> Frame | None:
        """The video's current frame (None until the first one is decoded)."""
        with self._lock:
            if self._reader is None and not self._done:
                self._start()
            return self._latest

    def _start(self) -> None:
        input_args = [
            "-re",
            *(["-stream_loop", "-1"] if self.loop else []),
            *hwaccel_args(self._hwaccel),
            "-i", str(self._file),
        ]  # fmt: skip
        log.info("background.video.starting", path=self.path, loop=self.loop)
        self._reader = FrameReader(
            input_args,
            self._size,
            self._fps,
            self._on_frame,
            self._on_end,
            video_filter=cover_filter(self._size),
        )

    def _on_frame(self, frame: Frame) -> None:
        with self._lock:
            self._latest = frame

    def _on_end(self, error: str | None) -> None:
        with self._lock:
            frames = self._reader.frames if self._reader is not None else 0
            # Its last frame stays, behind you.
            self._done = True
        if error:
            log.warning("background.video.failed", path=self.path, error=error, frames=frames)
        else:
            log.info("background.video.ended", path=self.path, frames=frames, kept="last frame")

    def pause(self) -> None:
        with self._lock:
            reader, self._reader = self._reader, None
        # (Its frame stays until the next start's first one: no flash.)
        if reader is not None:
            log.info("background.video.paused", path=self.path, frames=reader.frames)
            reader.stop()

    def close(self) -> None:
        with self._lock:
            reader, self._reader, self._done = self._reader, None, True
        if reader is not None:
            reader.stop()
