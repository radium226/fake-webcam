"""Frames are numpy arrays of shape (height, width, 3), BGR, uint8."""

from pathlib import Path

import cv2
import numpy as np

type Frame = np.ndarray
type Size = tuple[int, int]  # (width, height)


def letterbox(image: Frame, size: Size) -> Frame:
    """Fit `image` into `size`, keeping its aspect ratio, padding with black."""
    w, h = size
    ih, iw = image.shape[:2]
    scale = min(w / iw, h / ih)
    nw, nh = max(1, round(iw * scale)), max(1, round(ih * scale))
    resized = cv2.resize(image, (nw, nh), interpolation=cv2.INTER_AREA)
    frame = np.zeros((h, w, 3), np.uint8)
    x, y = (w - nw) // 2, (h - nh) // 2
    frame[y : y + nh, x : x + nw] = resized
    return frame


def read_image(path: Path, size: Size) -> Frame:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Can't read image {path}")
    return letterbox(image, size)


def placeholder(size: Size, text: str) -> Frame:
    """A dark frame with `text` in the middle."""
    w, h = size
    frame = np.full((h, w, 3), 32, np.uint8)
    font, scale, thickness = cv2.FONT_HERSHEY_SIMPLEX, h / 720, max(1, round(2 * h / 720))
    (tw, th), _ = cv2.getTextSize(text, font, scale, thickness)
    origin = ((w - tw) // 2, (h + th) // 2)
    cv2.putText(frame, text, origin, font, scale, (200, 200, 200), thickness, cv2.LINE_AA)
    return frame


def encode_jpeg(frame: Frame, quality: int = 85) -> bytes:
    ok, data = cv2.imencode(".jpg", frame, (cv2.IMWRITE_JPEG_QUALITY, quality))
    if not ok:
        raise ValueError("Can't encode frame")
    return data.tobytes()


def decode_jpeg(data: bytes) -> Frame:
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
