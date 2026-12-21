"""The heart of the fake webcam: a thread writing a frame to the sink at a steady rate.

Each tick takes a frame from the current source and writes it out. The real
camera only runs while the current source needs it *and* some app is reading
the fake webcam: when nobody watches, we tick slowly and keep the camera off.
"""

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import cv2

from .. import logs
from ..config import Config
from ..effects.compositor import Compositor, EffectsUnavailable
from ..model import Camera, Effects, Source, SourceKind, Status
from . import devices
from .ffmpeg import FrameWriter, NullWriter
from .frame import Frame, Size, placeholder, read_image
from .sources import CameraFeed, CameraSource, LoopSource, Recorder, StillSource, VideoSource
from .sources import Source as RunningSource

log = logs.get(__name__)

PREVIEW = "preview"
# The sources showing the person in front of the camera (where effects apply).
PERSON_SOURCES = (SourceKind.CAMERA, SourceKind.FREEZE, SourceKind.LOOP)
# Frames go nowhere (tests, benchmarks).
NULL = "null"
VIRTUAL_DEVICES = (PREVIEW, NULL)
# Ticks per second when nobody reads the fake webcam: enough to keep it alive.
IDLE_FPS = 2
# How often we look for apps reading the fake webcam (it scans /proc).
READERS_EVERY = 1.0
# How often the pipeline reports its frame rate, while someone watches.
STATS_EVERY = 60.0


def process_name(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return "?"


def _describe(spec: Source) -> dict[str, object]:
    return {k: v for k, v in spec.to_json().items() if v not in (None, False)}


class NothingToLoopError(Exception):
    pass


class Pipeline:
    def __init__(self, config: Config, on_change: Callable[[], None] = lambda: None) -> None:
        self._config = config
        self._size: Size = (config.width, config.height)
        self._on_change = on_change
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="pipeline", daemon=True)

        self._spec = Source(SourceKind.CAMERA)
        self._source: RunningSource = CameraSource()
        self._camera: Camera | None = self._pick_camera(config.camera)
        self._feed: CameraFeed | None = None
        self._recorder = Recorder(config.loop_max_seconds)
        self._writer: FrameWriter | NullWriter | None = None
        self._readers: set[int] = set()
        self._last_read = 0.0
        self._last_read_seen = float("-inf")
        self._last_frame: Frame | None = None
        self._error: str | None = None
        # Where video files play their sound: the fake microphone's mix, if any.
        self.audio_sink: str | None = None
        # Set once a frame has been written to the device (or the preview).
        self.first_frame = threading.Event()
        self._warning: str | None = None
        # Effects on the frames (set by the daemon); None: frames as they are.
        self.compositor: Compositor | None = None
        # The last frame written, and the cross-fade from it to a new source.
        self._last_output: Frame | None = None
        self._fade_from: Frame | None = None
        self._fade_start = 0.0
        # Frame rate and timing, reported every STATS_EVERY.
        self._was_active: bool | None = None
        self._stats_since = time.monotonic()
        self._stats_ticks = 0
        self._stats_late = 0
        self._stats_busy = 0.0
        self._stats_worst = 0.0

    # --- Control (any thread) ------------------------------------------------

    def start(self) -> None:
        log.info(
            "pipeline.starting",
            device=self._config.device,
            size=f"{self._size[0]}x{self._size[1]}",
            fps=self._config.fps,
            camera=self._camera.path if self._camera else None,
            camera_name=self._camera.name if self._camera else None,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            log.warning("pipeline.stop.timeout", waited_s=5)

    def status(self) -> Status:
        with self._lock:
            return Status(
                source=self._spec,
                device=self._config.device,
                width=self._config.width,
                height=self._config.height,
                fps=self._config.fps,
                camera=self._camera,
                camera_open=self._feed is not None,
                consumers=len(self._readers),
                error=self._error,
                warning=self._warning,
                effects=self.compositor.effects if self.compositor else Effects(),
                effects_device=self._effects_device(),
                frame_time=round(self.compositor.frame_time, 1) if self.compositor else 0.0,
                effects_loading=self.compositor.loading if self.compositor else None,
            )

    def _effects_device(self) -> str:
        if self.compositor is None:
            return "none"
        return self.compositor.device

    def set_effects(self, effects: Effects) -> None:
        """Raises EffectsUnavailable, ValueError."""
        if self.compositor is None:
            raise EffectsUnavailable("No effects in this daemon")
        log.info("effects.setting", **effects.to_json())
        with logs.timed(log, "effects.set"):
            self.compositor.set_effects(effects)
        self._on_change()

    def set_warning(self, warning: str | None) -> None:
        with self._lock:
            changed, self._warning = warning != self._warning, warning
        if changed:
            if warning:
                log.warning("pipeline.warning", warning=warning)
            else:
                log.info("pipeline.warning.cleared")
            self._on_change()

    def cameras(self) -> list[Camera]:
        cameras = [Camera(d.path, d.name) for d in devices.list_cameras()]
        log.debug("cameras.listed", cameras={c.path: c.name for c in cameras})
        return cameras

    def set_camera(self, path: str) -> None:
        camera = next((c for c in self.cameras() if c.path == path), None)
        if camera is None:
            log.warning("camera.not_found", path=path)
            raise LookupError(path)
        log.info("camera.selected", path=camera.path, name=camera.name)
        with self._lock:
            self._camera = camera
            self._error = None
            self._close_feed()
            self._recorder.clear()
        self._on_change()

    def show(self, spec: Source) -> None:
        with logs.timed(log, "source.prepared", **_describe(spec)):
            source = self._make_source(spec)
        with self._lock:
            old, self._source, self._spec = self._source, source, spec
            log.info(
                "source.shown",
                previous=self._kind_of(old),
                fade_s=self._config.transition if self._last_output is not None else 0,
                **_describe(spec),
            )
            self._error = None
            self._start_fade()
        old.close()
        self._on_change()

    def _start_fade(self) -> None:
        """Under the lock: cross-fade from what's shown now to the next source."""
        if self._config.transition > 0 and self._last_output is not None:
            self._fade_from, self._fade_start = self._last_output, time.monotonic()
        if self.compositor is not None:
            self.compositor.reset()

    @staticmethod
    def _kind_of(source: RunningSource) -> str:
        return type(source).__name__.removesuffix("Source").lower()

    def _make_source(self, spec: Source) -> RunningSource:
        match spec.kind:
            case SourceKind.CAMERA:
                return CameraSource()
            case SourceKind.FREEZE:
                with self._lock:
                    frame = self._last_frame
                return StillSource(frame if frame is not None else self._placeholder())
            case SourceKind.LOOP:
                seconds = spec.seconds or 5.0
                recording = self._recorder.last(seconds)
                if not recording:
                    raise NothingToLoopError("No camera recorded yet")
                log.debug("loop.recorded", asked_s=seconds, frames=len(recording))
                return LoopSource(recording)
            case SourceKind.IMAGE:
                assert spec.path is not None
                return StillSource(read_image(_existing(spec.path), self._size))
            case SourceKind.VIDEO:
                assert spec.path is not None
                return VideoSource(
                    _existing(spec.path),
                    once=spec.once,
                    size=self._size,
                    fps=self._config.fps,
                    hwaccel=self._config.hwaccel,
                    audio_sink=self.audio_sink if spec.audio else None,
                )

    # --- The loop (pipeline thread) -----------------------------------------

    def _run(self) -> None:
        log.debug("pipeline.thread.started")
        try:
            next_tick = time.monotonic()
            while not self._stopping.is_set():
                started = time.monotonic()
                active = self._tick()
                self._count(active, started, time.monotonic() - started)
                next_tick += 1 / (self._config.fps if active else IDLE_FPS)
                delay = next_tick - time.monotonic()
                if delay < 0:
                    self._stats_late += 1
                if delay < -1:  # Way behind (suspend, debugger): don't catch up.
                    log.warning("pipeline.behind", behind_s=round(-delay, 2))
                    next_tick = time.monotonic()
                self._stopping.wait(max(0.0, delay))
        except Exception:
            log.exception("pipeline.crashed")
            raise
        finally:
            log.debug("pipeline.thread.stopping")
            with self._lock:
                self._source.close()
                self._close_feed()
                if self._writer is not None:
                    self._writer.close()
            if self.compositor is not None:
                self.compositor.close()

    def _tick(self) -> bool:
        now = time.monotonic()
        changed = False
        with self._lock:
            if now - self._last_read >= READERS_EVERY:
                changed |= self._update_readers(now)
            active = self._active(now)
            source = self._source

            if source.finished:
                if source.error:
                    self._error = source.error
                    log.warning("source.failed", source=self._kind_of(source), error=source.error)
                else:
                    log.info("source.finished", source=self._kind_of(source), back_to="camera")
                source.close()
                self._source, self._spec = CameraSource(), Source(SourceKind.CAMERA)
                source = self._source
                changed = True

            wants_camera = active and source.needs_camera and self._camera is not None
            if wants_camera and self._feed is None:
                changed |= self._open_feed()
            elif not wants_camera and self._feed is not None:
                self._close_feed()
                changed = True

            camera_frame = self._feed.latest() if self._feed is not None else None
            frame = source.frame(camera_frame)
            if frame is None:
                frame = self._last_frame if self._last_frame is not None else self._placeholder()
            self._last_frame = frame
            person = self._spec.kind in PERSON_SOURCES
            fade_from, fade_start = self._fade_from, self._fade_start

        if active and self.compositor is not None:
            frame = self.compositor.apply(frame, person=person)
        elif self.compositor is not None:
            self.compositor.pause()
        if fade_from is not None:
            progress = (now - fade_start) / self._config.transition
            if progress >= 1:
                with self._lock:
                    self._fade_from = None
            else:
                frame = cv2.addWeighted(fade_from, 1 - progress, frame, progress, 0)
        with self._lock:
            self._last_output = frame
        self._write(frame)
        if changed:
            self._on_change()
        return active

    def _count(self, active: bool, now: float, busy: float) -> None:
        """Frame rate and timing: logged when watching starts or stops, and every minute."""
        if active != self._was_active:
            if self._was_active is not None:
                self._report(now)
            log.info(
                "pipeline.active" if active else "pipeline.idle",
                fps=self._config.fps if active else IDLE_FPS,
                readers=len(self._readers),
            )
            self._was_active = active
            self._reset_stats(now)
        self._stats_ticks += 1
        self._stats_busy += busy
        self._stats_worst = max(self._stats_worst, busy)
        if active and now - self._stats_since >= STATS_EVERY:
            self._report(now)
            self._reset_stats(now)

    def _report(self, now: float) -> None:
        seconds = now - self._stats_since
        if not self._stats_ticks or seconds <= 0:
            return
        compositor = self.compositor
        log.info(
            "pipeline.stats",
            seconds=round(seconds),
            fps=round(self._stats_ticks / seconds, 1),
            target_fps=self._config.fps if self._was_active else IDLE_FPS,
            frame_ms=round(self._stats_busy / self._stats_ticks * 1000, 1),
            worst_ms=round(self._stats_worst * 1000, 1),
            late=self._stats_late,
            effects_ms=round(compositor.frame_time, 1) if compositor else None,
            source=self._spec.kind.value,
            camera_open=self._feed is not None,
        )

    def _reset_stats(self, now: float) -> None:
        self._stats_since, self._stats_ticks, self._stats_late = now, 0, 0
        self._stats_busy = self._stats_worst = 0.0

    def _active(self, now: float) -> bool:
        if self._config.device in VIRTUAL_DEVICES:
            return True
        return bool(self._readers) or now - self._last_read_seen < self._config.release_after

    def _update_readers(self, now: float) -> bool:
        self._last_read = now
        if self._config.device in VIRTUAL_DEVICES:
            return False
        ours = {os.getpid()}
        if self._writer is not None:
            ours.add(self._writer.pid)
        readers = devices.readers(self._config.device, ours)
        if readers:
            self._last_read_seen = now
        changed = readers != self._readers
        if changed:
            for pid in sorted(readers - self._readers):
                log.info(
                    "reader.opened", device=self._config.device, pid=pid, process=process_name(pid)
                )
            for pid in sorted(self._readers - readers):
                log.info("reader.closed", device=self._config.device, pid=pid)
            log.debug("readers", count=len(readers), pids=sorted(readers))
        self._readers = readers
        return changed

    def _open_feed(self) -> bool:
        assert self._camera is not None
        log.info(
            "camera.opening",
            path=self._camera.path,
            name=self._camera.name,
            size=f"{self._size[0]}x{self._size[1]}",
            fps=self._config.fps,
            hwaccel=self._config.hwaccel,
            source=self._spec.kind.value,
        )
        if self.compositor is not None:
            self.compositor.reset()
        self._feed = CameraFeed(
            self._camera.path,
            size=self._size,
            fps=self._config.fps,
            hwaccel=self._config.hwaccel,
            recorder=self._recorder,
            on_error=self._on_feed_error,
        )
        return True

    def _close_feed(self) -> None:
        if self._feed is not None:
            log.info("camera.closing", path=self._feed.device)
            self._feed.close()
            self._feed = None

    def _on_feed_error(self, feed: CameraFeed, error: str) -> None:
        log.warning("camera.failed", path=feed.device, error=error)
        with self._lock:
            if feed is not self._feed:
                return  # A feed we already closed.
            self._error = error
            self._feed = None
            if self._source.needs_camera:
                # Don't retry in a loop: show the error until asked for something else.
                self._source = StillSource(self._placeholder(error))
        self._on_change()

    def _write(self, frame: Frame) -> None:
        if self._writer is not None and not self._writer.alive:
            log.warning("writer.exited", device=self._config.device, fix="restarting it")
            self._writer = None
        if self._writer is None:
            self._writer = self._make_writer()
            log.info("writer.started", device=self._config.device, kind=type(self._writer).__name__)
        writer = self._writer
        try:
            writer.write(frame)
            if not self.first_frame.is_set():
                log.info("writer.first_frame", device=self._config.device)
            self.first_frame.set()
        except BrokenPipeError:
            log.warning("writer.broken_pipe", device=self._config.device)
            self._writer = None

    def _make_writer(self) -> FrameWriter | NullWriter:
        if self._config.device == NULL:
            return NullWriter()
        if self._config.device == PREVIEW:
            return FrameWriter.preview(self._size, self._config.fps)
        return FrameWriter.v4l2(self._config.device, self._size, self._config.fps)

    def _placeholder(self, text: str | None = None) -> Frame:
        if text is None:
            text = "No camera" if self._camera is None else "Starting camera..."
        return placeholder(self._size, text)

    def _pick_camera(self, path: str) -> Camera | None:
        cameras = self.cameras()
        if path:
            camera = next((c for c in cameras if c.path == path), None)
            if camera is None:
                log.warning("camera.configured.missing", path=path, found=[c.path for c in cameras])
                camera = Camera(path, path)
        else:
            camera = cameras[0] if cameras else None
            if camera is None:
                log.warning("camera.none")
        if camera is not None:
            log.info("camera.picked", path=camera.path, name=camera.name, configured=bool(path))
        return camera


def _existing(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(path)
    return p
