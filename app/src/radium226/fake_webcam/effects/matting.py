"""Who's the person in the frame: Robust Video Matting (RVM), with ONNX Runtime.

RVM is made for video: it carries a memory from frame to frame, which keeps
the matte stable.
"""

from pathlib import Path

import numpy as np

from ..video.frame import Frame
from . import models


class Matting:
    def __init__(self, models_dir: Path, *, gpu: bool, downsample_ratio: float = 0.25) -> None:
        self._session = models.session(models.ensure(models_dir, models.RVM), gpu=gpu)
        self._ratio = np.array([downsample_ratio], np.float32)
        self.reset()

    @property
    def device(self) -> str:
        return models.device(self._session)

    def reset(self) -> None:
        """Forget the previous frames (after a cut)."""
        self._memory = [np.zeros((1, 1, 1, 1), np.float32)] * 4

    def alpha(self, frame: Frame) -> np.ndarray:
        """How much each pixel is the person: (height, width) float32, 0 to 1."""
        rgb = frame[:, :, ::-1].transpose(2, 0, 1)[np.newaxis].astype(np.float32) / 255
        _, pha, *self._memory = self._session.run(
            None,
            {
                "src": rgb,
                "r1i": self._memory[0],
                "r2i": self._memory[1],
                "r3i": self._memory[2],
                "r4i": self._memory[3],
                "downsample_ratio": self._ratio,
            },
        )
        return np.asarray(pha)[0, 0]
