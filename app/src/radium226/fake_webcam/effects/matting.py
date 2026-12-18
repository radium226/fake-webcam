"""Who's the person in the frame: Robust Video Matting (RVM), with ONNX Runtime.

RVM (https://github.com/PeterL1n/RobustVideoMatting, GPL-3.0) is made for
video: it carries a memory from frame to frame, which keeps the matte stable.
The model is downloaded on first use.
"""

import hashlib
import logging
import os
import tempfile
import urllib.request
from pathlib import Path

import numpy as np

from ..video.frame import Frame

log = logging.getLogger(__name__)

MODEL_URL = (
    "https://github.com/PeterL1n/RobustVideoMatting/releases/download/v1.0.0/"
    "rvm_mobilenetv3_fp32.onnx"
)
MODEL_SHA256 = "88d4531297118f595bf2fd60f6f566aec2e559393802d1f436c380f0cbbd2828"
MODEL_NAME = "rvm_mobilenetv3_fp32.onnx"


class MattingUnavailable(Exception):
    pass


def ensure_model(models_dir: Path) -> Path:
    """The model's path, downloading (and checking) it if needed."""
    path = models_dir / MODEL_NAME
    if path.exists():
        return path
    models_dir.mkdir(parents=True, exist_ok=True)
    log.info("Downloading %s", MODEL_URL)
    try:
        with urllib.request.urlopen(MODEL_URL, timeout=60) as response:
            data = response.read()
    except OSError as e:
        raise MattingUnavailable(f"Can't download the segmentation model: {e}") from e
    if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise MattingUnavailable("The downloaded segmentation model is corrupted")
    fd, temporary = tempfile.mkstemp(dir=models_dir, suffix=".part")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(temporary, path)
    return path


def _providers(gpu: bool) -> list[str]:
    import onnxruntime as ort

    available = ort.get_available_providers()
    if gpu and "CUDAExecutionProvider" in available:
        # CUDA & cuDNN may come as Python wheels (nvidia-*): load them.
        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


class Matting:
    def __init__(self, model: Path, *, gpu: bool, downsample_ratio: float = 0.25) -> None:
        try:
            import onnxruntime as ort
        except ImportError as e:
            raise MattingUnavailable("onnxruntime isn't installed") from e
        options = ort.SessionOptions()
        options.log_severity_level = 3
        self._session = ort.InferenceSession(str(model), options, providers=_providers(gpu))
        self._ratio = np.array([downsample_ratio], np.float32)
        self.reset()

    @property
    def device(self) -> str:
        provider = self._session.get_providers()[0]
        return "cuda" if provider == "CUDAExecutionProvider" else "cpu"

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
