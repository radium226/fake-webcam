"""The models effects need: downloaded on first use, checked, and run with ONNX Runtime."""

import hashlib
import os
import tempfile
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import logs

log = logs.get(__name__)


class EffectsUnavailable(Exception):
    """An effect can't run: ONNX Runtime missing, model not downloadable..."""


@dataclass(frozen=True)
class Model:
    name: str
    url: str
    sha256: str
    # For the logs: it can take a while.
    megabytes: int


# Robust Video Matting (https://github.com/PeterL1n/RobustVideoMatting, GPL-3.0).
RVM = Model(
    "rvm_mobilenetv3_fp32.onnx",
    "https://github.com/PeterL1n/RobustVideoMatting/releases/download/v1.0.0/"
    "rvm_mobilenetv3_fp32.onnx",
    "88d4531297118f595bf2fd60f6f566aec2e559393802d1f436c380f0cbbd2828",
    15,
)
# YuNet face detector (https://github.com/opencv/opencv_zoo, MIT).
YUNET = Model(
    "face_detection_yunet_2023mar.onnx",
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/"
    "face_detection_yunet_2023mar.onnx",
    "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    1,
)
# InsightFace's face recognition (ArcFace) and face swap models, as FaceFusion
# publishes them. Non-commercial use only (InsightFace's license).
ARCFACE = Model(
    "arcface_w600k_r50.onnx",
    "https://github.com/facefusion/facefusion-assets/releases/download/models-3.0.0/"
    "arcface_w600k_r50.onnx",
    "f1f79dc3b0b79a69f94799af1fffebff09fbd78fd96a275fd8f0cbbea23270d1",
    166,
)
# BiSeNet face parsing (CelebAMask-HQ's 19 parts: skin, lips, mouth...), as
# FaceFusion publishes it (MIT).
BISENET = Model(
    "bisenet_resnet_18.onnx",
    "https://github.com/facefusion/facefusion-assets/releases/download/models-3.1.0/"
    "bisenet_resnet_18.onnx",
    "2218b6183c26ca5c83303232d682a536c670c13ea9695f716c777d1f244eefe9",
    51,
)
# Half precision: 2.4× faster on the GPU (26 ms instead of 64 on an RTX 500).
# But on CUDA, some identities overflow it (all NaN): those need the full one.
INSWAPPER = Model(
    "inswapper_128_fp16.onnx",
    "https://github.com/facefusion/facefusion-assets/releases/download/models-3.0.0/"
    "inswapper_128_fp16.onnx",
    "c4eccca86ad177586c85c28bf1a64a9d9ed237e283a15818d831f7facfd3f420",
    265,
)
# FaceFusion's HyperSwap: 256×256, sharper than inswapper's 128×128, as fast.
# FaceFusion is under OpenRAIL-AS (no deceptive use, among others); the
# model's own license isn't stated in the release.
HYPERSWAP = Model(
    "hyperswap_1a_256.onnx",
    "https://github.com/facefusion/facefusion-assets/releases/download/models-3.3.0/"
    "hyperswap_1a_256.onnx",
    "c0e98a8a03a238f461ed3d2570e426b49f46745ee400854a60dceeb70c246add",
    384,
)
INSWAPPER_FULL = Model(
    "inswapper_128.onnx",
    "https://github.com/facefusion/facefusion-assets/releases/download/models-3.0.0/"
    "inswapper_128.onnx",
    "a290273ed497312095dac48cdef20feec9d5208298223dd01288ab202b54bea7",
    530,
)


def ensure(
    models_dir: Path, model: Model, progress: Callable[[int], None] = lambda _: None
) -> Path:
    """The model's path, downloading (and checking) it if needed.

    `progress` gets the bytes downloaded so far, every megabyte.
    """
    path = models_dir / model.name
    if path.exists():
        log.debug("model.found", model=model.name, path=str(path))
        return path
    models_dir.mkdir(parents=True, exist_ok=True)
    _remove_stale_parts(models_dir)
    log.info("model.downloading", model=model.name, url=model.url, megabytes=model.megabytes)
    fd, temporary = tempfile.mkstemp(dir=models_dir, suffix=".part")
    digest = hashlib.sha256()
    started = time.monotonic()
    try:
        with os.fdopen(fd, "wb") as f, urllib.request.urlopen(model.url, timeout=60) as response:
            done, reported = 0, 0
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                f.write(chunk)
                done += len(chunk)
                progress(done)
                # In the logs: every 10%.
                if model.megabytes and done >> 20 >= reported + model.megabytes / 10:
                    reported = done >> 20
                    seconds = time.monotonic() - started
                    log.info(
                        "model.download.progress",
                        model=model.name,
                        megabytes=reported,
                        of=model.megabytes,
                        mb_per_s=round(reported / seconds, 2) if seconds > 0 else None,
                    )
        if digest.hexdigest() != model.sha256:
            log.error(
                "model.corrupted",
                model=model.name,
                sha256=digest.hexdigest(),
                expected=model.sha256,
            )
            raise EffectsUnavailable(f"The downloaded {model.name} is corrupted")
        os.replace(temporary, path)
        log.info(
            "model.downloaded",
            model=model.name,
            megabytes=round(done / (1 << 20), 1),
            seconds=round(time.monotonic() - started, 1),
        )
    except OSError as e:
        log.warning("model.download.failed", model=model.name, error=str(e))
        raise EffectsUnavailable(f"Can't download {model.name}: {e}") from e
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path


# A download writes every megabyte: a part untouched for this long is left
# from a daemon that stopped mid-download.
STALE_AFTER = 300.0


def _remove_stale_parts(models_dir: Path) -> None:
    now = time.time()
    for part in models_dir.glob("*.part"):
        try:
            if now - part.stat().st_mtime > STALE_AFTER:
                part.unlink()
                log.info("model.stale_part.removed", path=str(part))
        except FileNotFoundError:
            pass


def session(path: Path, *, gpu: bool) -> Any:
    """An ONNX Runtime session, on CUDA if asked and possible."""
    try:
        import onnxruntime as ort
    except ImportError as e:
        raise EffectsUnavailable("onnxruntime isn't installed (the gpu extra)") from e
    providers: list[Any] = ["CPUExecutionProvider"]
    if gpu and "CUDAExecutionProvider" in ort.get_available_providers():
        # CUDA & cuDNN may come as Python wheels (nvidia-*): load them.
        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
        # GPU memory as needed, not in doubling chunks: laptop GPUs are small
        # (4 GB), and several models share it.
        cuda = {"arena_extend_strategy": "kSameAsRequested"}
        providers.insert(0, ("CUDAExecutionProvider", cuda))
    options = ort.SessionOptions()
    options.log_severity_level = 3
    started = time.monotonic()
    loaded = ort.InferenceSession(str(path), options, providers=providers)
    log.info(
        "onnx.session",
        model=path.name,
        device=device(loaded),
        asked_gpu=gpu,
        available=ort.get_available_providers(),
        ms=round((time.monotonic() - started) * 1000),
    )
    return loaded


def device(session: Any) -> str:
    return "cuda" if session.get_providers()[0] == "CUDAExecutionProvider" else "cpu"
