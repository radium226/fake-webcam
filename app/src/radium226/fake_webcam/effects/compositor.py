"""Effects on the camera's frames: face swap, background (blur or image), mirror, banner.

The blend of person and background runs on the GPU with CuPy when it can,
else with NumPy: CuPy has NumPy's API, so it's the same code (`xp`).
"""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from ..model import Background, Effects
from ..video.frame import Frame, Size
from . import models
from .face import SWAPPERS, FaceParser, FaceSwap, NoFaceError
from .matting import Matting
from .models import EffectsUnavailable

log = logging.getLogger(__name__)


def _array_module(gpu: bool) -> tuple[Any, str]:
    if gpu:
        try:
            import cupy

            # Fails here if CUDA can't be used, including compiling kernels
            # (which needs NVRTC), as the blend does.
            probe = cupy.zeros((2, 2, 3), cupy.float32) * cupy.ones((2, 2, 1), cupy.float32)
            (probe * 0.5 + 1).astype(cupy.uint8).get()
            return cupy, "cuda"
        except Exception as e:  # ImportError, CUDA errors...
            log.info("No GPU compositing (%s): using the CPU", e)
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
    def __init__(self, size: Size, models_dir: Path, *, gpu: bool) -> None:
        self._size = size
        self._models_dir = models_dir
        self._gpu = gpu
        self._xp, self.compositing_device = _array_module(gpu)
        self._lock = threading.Lock()
        self._effects = Effects()
        self._background_image: Frame | None = None
        self._matting: Matting | None = None
        self._face_swap: FaceSwap | None = None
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

    def _download(self, *needed: models.Model) -> None:
        for model in needed:
            if (self._models_dir / model.name).exists():
                continue
            label = f"Downloading {model.name}"
            self._loading(f"{label}…")
            models.ensure(
                self._models_dir,
                model,
                lambda done, label=label, total=model.megabytes: self._loading(
                    f"{label}: {done >> 20} / {total} MB"
                ),
            )

    def _load_parser(self, face_swap: FaceSwap) -> None:
        """Your exact face and mouth (on the GPU); else a square and an ellipse."""
        if face_swap.parser is not None:
            return
        try:
            self._download(models.BISENET)
            self._loading("Loading the face finder…")
            parser = FaceParser(self._models_dir, gpu=self._gpu)
        except EffectsUnavailable as e:
            log.warning("No face finder (%s): a square face, an ellipse mouth", e)
            return
        if parser.device != "cuda":  # 170 ms per frame: too slow.
            log.warning("No GPU for the face finder: a square face, an ellipse mouth")
            return
        log.info("Face finder on %s", parser.device)
        with self._lock:
            face_swap.parser = parser

    def _set_effects(self, effects: Effects) -> None:
        image = None
        if effects.background == Background.IMAGE:
            assert effects.background_image is not None
            raw = cv2.imread(str(Path(effects.background_image).expanduser()), cv2.IMREAD_COLOR)
            if raw is None:
                raise ValueError(f"Can't read image {effects.background_image}")
            image = cover(raw, self._size)
        if effects.background != Background.NONE and self._matting is None:
            self._download(models.RVM)
            self._loading("Loading the segmentation…")
            self._matting = Matting(self._models_dir, gpu=self._gpu)
            log.info("Segmentation on %s, compositing on %s", self._matting.device,
                     self.compositing_device)  # fmt: skip
        if effects.face is not None:
            swapper = SWAPPERS[effects.face_model]
            if self._face_swap is None:
                self._download(models.YUNET, models.ARCFACE, *swapper.needs)
                self._loading("Loading the face swap…")
                self._face_swap = FaceSwap(
                    self._models_dir, gpu=self._gpu, model=effects.face_model
                )
                log.info("Face swap (%s) on %s", effects.face_model, self._face_swap.device)
            elif self._face_swap.model != effects.face_model:
                self._download(*swapper.needs)
                self._loading("Loading the face swap…")
                loaded = self._face_swap.load(effects.face_model)
                with self._lock:
                    self._face_swap.use(loaded)
                log.info("Face swap now %s, on %s", effects.face_model, loaded.device)
            if self._face_swap.photo != effects.face:
                self._loading("Reading the face in the photo…")
                with self._lock:  # Not while a frame is being swapped.
                    self._face_swap.set_photo(effects.face)
        if effects.face is not None and self._face_swap is not None:
            self._load_parser(self._face_swap)
        with self._lock:
            self._effects, self._background_image = effects, image
            if self._face_swap is not None:
                self._face_swap.mouth = effects.mouth / 100

    def reset(self) -> None:
        """A cut (new source, camera reopened): matting starts afresh."""
        if self._matting is not None:
            self._matting.reset()
        if self._face_swap is not None:
            self._face_swap.reset()

    def apply(self, frame: Frame, *, person: bool) -> Frame:
        """`person`: whether the frame is the camera (else, only text applies)."""
        started = time.perf_counter()
        with self._lock:
            effects, image = self._effects, self._background_image
            if person and effects.face is not None and self._face_swap is not None:
                frame = self._face_swap.apply(frame)
        if person:
            if effects.background != Background.NONE and self._matting is not None:
                background = image if image is not None else blur(frame, effects.blur)
                frame = self._blend(frame, background, self._matting.alpha(frame))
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


__all__ = ["Compositor", "EffectsUnavailable", "NoFaceError", "blur", "banner", "cover"]
