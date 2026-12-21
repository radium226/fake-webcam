"""Effects on the camera's frames: face swap, background (blur, image or video), smiley,
mirror, banner.

The blend of person and background runs on the GPU with CuPy when it can,
else with NumPy: CuPy has NumPy's API, so it's the same code (`xp`).
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .. import logs
from ..model import Background, Effects
from ..video.frame import Frame, Size
from . import models, web_video
from .background import BackgroundVideo
from .face import SWAPPERS, FaceParser, FaceSwap, NoFaceError
from .matting import Matting
from .models import EffectsUnavailable
from .smiley import Smiley, UnknownSmileyError
from .web_video import DownloadError

log = logs.get(__name__)


def _array_module(gpu: bool) -> tuple[Any, str]:
    if gpu:
        try:
            import cupy

            # Fails here if CUDA can't be used, including compiling kernels
            # (which needs NVRTC), as the blend does.
            probe = cupy.zeros((2, 2, 3), cupy.float32) * cupy.ones((2, 2, 1), cupy.float32)
            (probe * 0.5 + 1).astype(cupy.uint8).get()
            log.info("compositing.device", device="cuda", cupy=cupy.__version__)
            return cupy, "cuda"
        except Exception as e:  # ImportError, CUDA errors...
            log.info("compositing.device", device="cpu", reason=repr(e))
    return np, "cpu"


def cover(image: Frame, size: Size) -> Frame:
    """Fill `size` with `image`, keeping its aspect ratio, cropping what's over."""
    w, h = size
    ih, iw = image.shape[:2]
    scale = max(w / iw, h / ih)
    resized = cv2.resize(image, (round(iw * scale), round(ih * scale)))
    y, x = (resized.shape[0] - h) // 2, (resized.shape[1] - w) // 2
    return resized[y : y + h, x : x + w]


def blur(frame: Frame, strength: int) -> Frame:
    """A strong blur, cheaply: on a quarter of the frame, then scaled back."""
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (w // 4, h // 4), interpolation=cv2.INTER_AREA)
    kernel = max(3, (strength // 2) * 2 + 1)
    small = cv2.GaussianBlur(small, (kernel, kernel), 0)
    return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)


def banner(frame: Frame, text: str) -> Frame:
    h, w = frame.shape[:2]
    frame = frame.copy()
    height = max(40, h // 9)
    band = frame[h - height :]
    band[:] = (band * 0.35).astype(np.uint8)
    font, scale, thickness = cv2.FONT_HERSHEY_SIMPLEX, height / 60, max(1, round(height / 30))
    (tw, th), _ = cv2.getTextSize(text, font, scale, thickness)
    origin = ((w - tw) // 2, h - (height - th) // 2)
    cv2.putText(frame, text, origin, font, scale, (255, 255, 255), thickness, cv2.LINE_AA)
    return frame


class Compositor:
    def __init__(
        self,
        size: Size,
        models_dir: Path,
        *,
        gpu: bool,
        fps: int = 30,
        hwaccel: str = "none",
        videos_dir: Path | None = None,
    ) -> None:
        self._size = size
        # Where videos from the web are kept, once downloaded.
        self._videos_dir = videos_dir or models_dir.parent / "videos"
        # For background videos: decoded at this rate, with this hardware.
        self._fps, self._hwaccel = fps, hwaccel
        self._models_dir = models_dir
        self._gpu = gpu
        self._xp, self.compositing_device = _array_module(gpu)
        self._lock = threading.Lock()
        self._effects = Effects()
        self._background_image: Frame | None = None
        self._background_video: BackgroundVideo | None = None
        self._matting: Matting | None = None
        self._face_swap: FaceSwap | None = None
        self._smiley: Smiley | None = None
        # One change of effects at a time: models load once, even if asked twice.
        self._changing = threading.Lock()
        # What's being loaded, for the status ("Downloading ... 34 / 265 MB").
        self.loading: str | None = None
        # Called when `loading` changes (from the thread changing effects).
        self.on_change: Callable[[], None] = lambda: None
        # Milliseconds per frame, smoothed.
        self.frame_time = 0.0

    @property
    def effects(self) -> Effects:
        return self._effects

    @property
    def matting_device(self) -> str | None:
        return self._matting.device if self._matting is not None else None

    @property
    def device(self) -> str:
        """Where the models run (where compositing runs, without models)."""
        for model in (self._face_swap, self._matting):
            if model is not None:
                return model.device
        return self.compositing_device

    def set_effects(self, effects: Effects) -> None:
        """Raises EffectsUnavailable, ValueError (unreadable image), NoFaceError.

        The first time, can download models (the face swap's: 450 MB).
        """
        with self._changing:
            try:
                self._set_effects(effects)
            finally:
                self._loading(None)

    def _loading(self, what: str | None) -> None:
        if what != self.loading:
            self.loading = what
            self.on_change()

    def _step(self, what: str, event: str, **values: Any) -> Any:
        """Show `what` as loading, and log `event` with how long the step took."""
        self._loading(what)
        return logs.timed(log, event, **values)

    def _download(self, *needed: models.Model) -> None:
        for model in needed:
            if (self._models_dir / model.name).exists():
                continue
            label = f"Downloading {model.name}"
            log.info("model.missing", model=model.name, megabytes=model.megabytes)
            self._loading(f"{label}…")
            models.ensure(
                self._models_dir,
                model,
                lambda done, label=label, total=model.megabytes: self._loading(
                    f"{label}: {done >> 20} / {total} MB"
                ),
            )

    def _download_video(self, url: str) -> Path:
        """Raises EffectsUnavailable (no yt-dlp), DownloadError."""
        if (path := web_video.cached(self._videos_dir, url)) is not None:
            return path
        self._loading("Downloading the video…")
        with logs.timed(log, "background.video.downloaded", url=url):
            return web_video.download(
                self._videos_dir,
                url,
                max_height=self._size[1],
                progress=lambda percent: self._loading(f"Downloading the video: {percent:.0f}%"),
            )

    def _load_parser(self, face_swap: FaceSwap) -> None:
        """Your exact face and mouth (on the GPU); else a square and an ellipse."""
        if face_swap.parser is not None:
            return
        try:
            self._download(models.BISENET)
            with self._step("Loading the face finder…", "face_parser.loaded"):
                parser = FaceParser(self._models_dir, gpu=self._gpu)
        except EffectsUnavailable as e:
            log.warning(
                "face_parser.unavailable", reason=str(e), fallback="square face, ellipse mouth"
            )
            return
        if parser.device != "cuda":  # 170 ms per frame: too slow.
            log.warning(
                "face_parser.unused",
                device=parser.device,
                reason="too slow without a GPU",
                fallback="square face, ellipse mouth",
            )
            return
        log.info("face_parser.device", device=parser.device)
        with self._lock:
            face_swap.parser = parser

    def _set_effects(self, effects: Effects) -> None:
        image = None
        video = self._background_video
        if effects.background != Background.VIDEO:
            video = None
        elif (
            video is None
            or video.source != effects.background_video
            or video.loop != effects.background_loop
        ):
            assert effects.background_video is not None
            path = effects.background_video
            if web_video.is_url(path):
                path = str(self._download_video(path))
            # Checked now (a file, with a video in it); played once shown.
            video = BackgroundVideo(
                path,
                loop=effects.background_loop,
                size=self._size,
                fps=self._fps,
                hwaccel=self._hwaccel,
                source=effects.background_video,
            )
        if effects.background == Background.IMAGE:
            assert effects.background_image is not None
            raw = cv2.imread(str(Path(effects.background_image).expanduser()), cv2.IMREAD_COLOR)
            if raw is None:
                log.warning("background.unreadable", path=effects.background_image)
                raise ValueError(f"Can't read image {effects.background_image}")
            image = cover(raw, self._size)
            log.info(
                "background.loaded",
                path=effects.background_image,
                original=f"{raw.shape[1]}x{raw.shape[0]}",
            )
        if effects.background != Background.NONE and self._matting is None:
            self._download(models.RVM)
            with self._step("Loading the segmentation…", "matting.loaded"):
                self._matting = Matting(self._models_dir, gpu=self._gpu)
            log.info(
                "matting.device",
                device=self._matting.device,
                compositing=self.compositing_device,
            )
        if effects.face is not None:
            swapper = SWAPPERS[effects.face_model]
            if self._face_swap is None:
                self._download(models.YUNET, models.ARCFACE, *swapper.needs)
                with self._step(
                    "Loading the face swap…", "face_swap.loaded", model=effects.face_model
                ):
                    self._face_swap = FaceSwap(
                        self._models_dir, gpu=self._gpu, model=effects.face_model
                    )
                log.info(
                    "face_swap.device", model=effects.face_model, device=self._face_swap.device
                )
            elif self._face_swap.model != effects.face_model:
                log.info("face_swap.switching", old=self._face_swap.model, new=effects.face_model)
                self._download(*swapper.needs)
                with self._step(
                    "Loading the face swap…", "face_swap.loaded", model=effects.face_model
                ):
                    loaded = self._face_swap.load(effects.face_model)
                with self._lock:
                    self._face_swap.use(loaded)
                log.info("face_swap.device", model=effects.face_model, device=loaded.device)
            if self._face_swap.photo != effects.face:
                with (
                    self._step(
                        "Reading the face in the photo…", "face_swap.photo.read", path=effects.face
                    ),
                    self._lock,  # Not while a frame is being swapped.
                ):
                    self._face_swap.set_photo(effects.face)
        if effects.face is not None and self._face_swap is not None:
            self._load_parser(self._face_swap)
        if effects.smiley is not None:
            if self._smiley is None:
                self._download(models.YUNET)
                self._smiley = Smiley(self._models_dir)
            if self._smiley.smiley != effects.smiley:
                # Can download the emoji's picture: a few kilobytes.
                with self._step("Getting the smiley…", "smiley.loaded", smiley=effects.smiley):
                    self._smiley.set_smiley(effects.smiley)
        with self._lock:
            self._effects, self._background_image = effects, image
            old_video, self._background_video = self._background_video, video
            if self._face_swap is not None:
                self._face_swap.mouth = effects.mouth / 100
        if old_video is not None and old_video is not video:
            old_video.close()

    def pause(self) -> None:
        """No app watches: stop what runs on its own (a background video)."""
        if (video := self._background_video) is not None:
            video.pause()

    def close(self) -> None:
        with self._lock:
            video, self._background_video = self._background_video, None
        if video is not None:
            video.close()

    def reset(self) -> None:
        """A cut (new source, camera reopened): matting starts afresh."""
        log.debug("effects.reset")
        if self._matting is not None:
            self._matting.reset()
        if self._face_swap is not None:
            self._face_swap.reset()
        if self._smiley is not None:
            self._smiley.reset()

    def apply(self, frame: Frame, *, person: bool) -> Frame:
        """`person`: whether the frame is the camera (else, only text applies)."""
        started = time.perf_counter()
        with self._lock:
            effects, image, video = self._effects, self._background_image, self._background_video
            if person and effects.face is not None and self._face_swap is not None:
                frame = self._face_swap.apply(frame)
            if person and effects.smiley is not None and self._smiley is not None:
                smiley: Smiley | None = self._smiley
            else:
                smiley = None
        if video is not None and not person:  # Not behind a video, an image...
            video.pause()
        if person:
            if effects.background != Background.NONE and self._matting is not None:
                if video is not None:
                    image = video.frame()  # None until its first frame.
                background = image if image is not None else blur(frame, effects.blur)
                frame = self._blend(frame, background, self._matting.alpha(frame))
            # Over the background: all of it shows, even past your hair.
            if smiley is not None:
                frame = smiley.apply(frame)
            if effects.mirror:
                frame = frame[:, ::-1]
        if effects.text:
            frame = banner(frame, effects.text)
        elapsed = (time.perf_counter() - started) * 1000
        self.frame_time = 0.9 * self.frame_time + 0.1 * elapsed
        return frame

    def _blend(self, person: Frame, background: Frame, alpha: np.ndarray) -> Frame:
        xp = self._xp
        a = xp.asarray(alpha)[:, :, None]
        out = xp.asarray(person, dtype=xp.float32) * a + xp.asarray(
            background, dtype=xp.float32
        ) * (1 - a)
        out = out.astype(xp.uint8)
        return out.get() if xp is not np else out


__all__ = [
    "Compositor",
    "EffectsUnavailable",
    "NoFaceError",
    "UnknownSmileyError",
    "DownloadError",
    "blur",
    "banner",
    "cover",
]
