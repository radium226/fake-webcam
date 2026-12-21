"""A smiley over your head: a ball that turns as your head does (yaw, pitch and roll).

On each frame: YuNet finds the face's 5 landmarks, which give the head's pose
in 3D (solvePnP against an average face). The smiley is drawn as a ball over
the head, painted on its front, turned by that pose: it nods, shakes and
tilts with you, and covers your head whichever way you look.

The smiley is an emoji (Noto Emoji's picture of it, downloaded once) or an
image of your own (a PNG with transparency, best round).
"""

import urllib.error
import urllib.request
from pathlib import Path

import cv2
import numpy as np

from .. import logs
from ..video.frame import Frame
from .face import DETECT_EVERY, SMOOTHING, FaceDetector, ordered
from .models import EffectsUnavailable

log = logs.get(__name__)

# An average face, in millimetres: x to the right of the image, y down, z away
# from the camera (when facing it). In `ordered` landmarks' order: eyes, nose
# tip, mouth corners.
FACE_3D = np.array(
    [
        [-32.0, -35.0, 30.0],
        [32.0, -35.0, 30.0],
        [0.0, 0.0, 0.0],
        [-25.0, 32.0, 22.0],
        [25.0, 32.0, 22.0],
    ],
    np.float64,
)
# The ball: around the whole head (it turns around the head's middle, behind the nose).
HEAD_CENTER = np.array([0.0, -20.0, 75.0])
HEAD_RADIUS = 125.0
# How much each new frame's rotation counts, on top of the landmarks' smoothing.
POSE_SMOOTHING = 0.5
# Frames to keep the smiley where it was when the face is lost (~1 s): rather
# than your real face flashing through on a blink or a quick move.
HOLD_FRAMES = 30
# The smiley's picture, square, the drawing filling it.
TEXTURE_SIZE = 512
# How far out in the picture the front of the ball goes; its back has the
# color there (just inside the drawing's edge).
RIM = 0.93
# Light from the camera: the ball's edges are this much darker.
SHADING = 0.3
# The ball's mapping is worked out every this many pixels.
STEP = 2

EMOJI_URL = "https://fonts.gstatic.com/s/e/notoemoji/latest/{code}/512.png"
IMAGE_SUFFIXES = {".png", ".webp", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


class UnknownSmileyError(ValueError):
    def __init__(self, smiley: str) -> None:
        super().__init__(f"No emoji picture for {smiley!r}")
        self.smiley = smiley


def is_image_path(smiley: str) -> bool:
    """Whether `smiley` is an image file's path (else, an emoji)."""
    return "/" in smiley or smiley.startswith("~") or Path(smiley).suffix.lower() in IMAGE_SUFFIXES


def emoji_codes(emoji: str) -> list[str]:
    """Noto Emoji's names for the emoji's picture: "1f600", "2764_fe0f", then without fe0f."""
    code = "_".join(f"{ord(c):x}" for c in emoji)
    plain = "_".join(f"{ord(c):x}" for c in emoji if c != "️")
    return [code] if plain == code else [code, plain]


def emoji_picture(cache: Path, emoji: str) -> Path:
    """The emoji's picture (512×512 PNG), downloaded the first time.

    Raises UnknownSmileyError (no such emoji), EffectsUnavailable (can't download).
    """
    codes = emoji_codes(emoji)
    for code in codes:
        if (path := cache / f"{code}.png").exists():
            return path
    cache.mkdir(parents=True, exist_ok=True)
    for code in codes:
        url = EMOJI_URL.format(code=code)
        log.info("smiley.downloading", emoji=emoji, url=url)
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                data = response.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise EffectsUnavailable(f"Can't download the emoji {emoji}: {e}") from e
        except OSError as e:
            raise EffectsUnavailable(f"Can't download the emoji {emoji}: {e}") from e
        path = cache / f"{code}.png"
        temporary = path.with_suffix(".part")
        temporary.write_bytes(data)
        temporary.replace(path)
        log.info("smiley.downloaded", emoji=emoji, path=str(path), kilobytes=len(data) >> 10)
        return path
    log.warning("smiley.unknown", emoji=emoji, tried=codes)
    raise UnknownSmileyError(emoji)


def texture(image: np.ndarray) -> np.ndarray:
    """The image as BGRA, premultiplied by alpha, square, its drawing filling it.

    Raises ValueError if there's nothing to see in it.
    """
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGRA)
    elif image.shape[2] == 3:
        image = cv2.cvtColor(image, cv2.COLOR_BGR2BGRA)
    visible = np.argwhere(image[:, :, 3] > 16)
    if len(visible) == 0:
        raise ValueError("The smiley's image is all transparent")
    (y0, x0), (y1, x1) = visible.min(0), visible.max(0) + 1
    image = image[y0:y1, x0:x1]
    # Square, centered: transparent around the drawing's shorter side.
    h, w = image.shape[:2]
    side = max(h, w)
    square = np.zeros((side, side, 4), image.dtype)
    square[(side - h) // 2 : (side - h) // 2 + h, (side - w) // 2 : (side - w) // 2 + w] = image
    square = cv2.resize(square, (TEXTURE_SIZE, TEXTURE_SIZE), interpolation=cv2.INTER_AREA)
    # Colors premultiplied by alpha: no dark fringe when sampled between pixels.
    alpha = square[:, :, 3:].astype(np.float32) / 255
    square[:, :, :3] = np.round(square[:, :, :3] * alpha).astype(np.uint8)
    return square


def head_pose(landmarks: np.ndarray, size: tuple[int, int]) -> tuple[np.ndarray, np.ndarray] | None:
    """The head's rotation (3×3) and position (mm), in the camera's frame; or None."""
    camera = camera_matrix(size)
    ok, rvec, tvec = cv2.solvePnP(
        FACE_3D, ordered(landmarks).astype(np.float64), camera, None, flags=cv2.SOLVEPNP_SQPNP
    )
    if not ok or tvec[2, 0] <= 0:
        return None
    rotation, _ = cv2.Rodrigues(rvec)
    return rotation, tvec[:, 0]


def camera_matrix(size: tuple[int, int]) -> np.ndarray:
    """A typical webcam's: about 55° wide."""
    w, h = size
    return np.array([[w, 0, w / 2], [0, w, h / 2], [0, 0, 1]], np.float64)


def orthonormal(matrix: np.ndarray) -> np.ndarray:
    """The rotation closest to `matrix` (e.g. an average of rotations)."""
    u, _, vt = np.linalg.svd(matrix)
    rotation = u @ vt
    if np.linalg.det(rotation) < 0:
        u[:, -1] *= -1
        rotation = u @ vt
    return rotation


def draw_ball(
    frame: Frame, picture: np.ndarray, rotation: np.ndarray, center: np.ndarray, radius: float
) -> Frame:
    """`picture` painted on the front of a ball at `center` (pixels), turned by `rotation`.

    Each pixel of the ball's disc is a point on the ball, facing the camera;
    turned back into the head's frame, its x and y are where it is in the
    picture (the front half), or past the picture's edge (the back: its rim's
    color).
    """
    h, w = frame.shape[:2]
    cx, cy = center
    x0, y0 = max(0, int(cx - radius) - 1), max(0, int(cy - radius) - 1)
    x1, y1 = min(w, int(cx + radius) + 2), min(h, int(cy + radius) + 2)
    if x1 <= x0 or y1 <= y0 or radius < 2:  # Out of the frame, or tiny.
        return frame
    # Where each pixel's point is in the picture, and how lit it is: smooth,
    # so worked out on a coarser grid (STEP pixels), then scaled up (4× faster).
    # (Each coarse value is the middle of its STEP×STEP block, as cv2.resize has it.)
    gx = np.arange(x0, x1 + STEP, STEP, dtype=np.float32) + (STEP - 1) / 2
    gy = np.arange(y0, y1 + STEP, STEP, dtype=np.float32) + (STEP - 1) / 2
    dx = ((gx + 0.5 - cx) / radius)[None, :]
    dy = ((gy + 0.5 - cy) / radius)[:, None]
    d2 = dx * dx + dy * dy
    dz = -np.sqrt(np.clip(1 - d2, 0, 1))  # Towards the camera.
    # In the head's frame: Rᵀ·p.
    m = rotation.astype(np.float32)
    u = (dx * m[0, 0] + dy * m[1, 0] + dz * m[2, 0]) * RIM
    v = (dx * m[0, 1] + dy * m[1, 1] + dz * m[2, 1]) * RIM
    back = dx * m[0, 2] + dy * m[1, 2] + dz * m[2, 2] > 0
    # The front half shows the picture up to RIM, the back has the color
    # there: no seam between them (the drawing's own edge is soft).
    scale = np.where(back, RIM / (np.sqrt(u * u + v * v) + 1e-6), 1)
    half = (TEXTURE_SIZE - 1) / 2

    def full(coarse: np.ndarray) -> np.ndarray:
        size = (coarse.shape[1] * STEP, coarse.shape[0] * STEP)
        coarse = coarse.astype(np.float32, copy=False)
        return cv2.resize(coarse, size, interpolation=cv2.INTER_LINEAR)[: y1 - y0, : x1 - x0]

    sampled = cv2.remap(
        picture,
        full(u * scale * half + half),
        full(v * scale * half + half),
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    # On the disc (soft edge), lit from the camera.
    edge = np.clip((1 - np.sqrt(d2)) * radius, 0, 1)
    light = edge * ((1 - SHADING) + SHADING * -dz)
    # (With OpenCV from here: a few big arrays, 4× faster than with NumPy.)
    alpha = cv2.multiply(cv2.extractChannel(sampled, 3), full(edge), dtype=cv2.CV_32F) / 255
    color = cv2.multiply(  # Premultiplied.
        cv2.cvtColor(sampled, cv2.COLOR_BGRA2BGR), cv2.merge([full(light)] * 3), dtype=cv2.CV_32F
    )
    out = frame.copy()
    region = out[y0:y1, x0:x1]
    behind = cv2.multiply(region, cv2.merge([1 - alpha] * 3), dtype=cv2.CV_32F)
    region[:] = cv2.convertScaleAbs(cv2.add(behind, color))
    return out


class Smiley:
    def __init__(self, models_dir: Path) -> None:
        self._detector = FaceDetector(models_dir)
        self._cache = models_dir / "emoji"
        self._picture: np.ndarray | None = None
        self.smiley: str | None = None
        self.reset()

    def reset(self) -> None:
        """Forget where the head was (after a cut)."""
        self._landmarks: np.ndarray | None = None
        self._rotation: np.ndarray | None = None
        self._missed = 0
        self._frames = 0

    def set_smiley(self, smiley: str) -> None:
        """An emoji, or an image's path.

        Raises UnknownSmileyError, ValueError (unreadable image), EffectsUnavailable.
        """
        if is_image_path(smiley):
            path = Path(smiley).expanduser()
        else:
            path = emoji_picture(self._cache, smiley)
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None:
            log.warning("smiley.unreadable", path=str(path))
            raise ValueError(f"Can't read image {smiley}")
        self._picture = texture(image)
        self.smiley = smiley
        log.info("smiley.set", smiley=smiley, path=str(path))

    def apply(self, frame: Frame) -> Frame:
        if self._picture is None:
            return frame
        self._frames += 1
        if self._landmarks is None or self._frames % DETECT_EVERY == 0:
            self._track(self._detector.largest(frame))
        if self._landmarks is None:
            return frame
        size = (frame.shape[1], frame.shape[0])
        pose = head_pose(self._landmarks, size)
        if pose is None:
            return frame
        rotation, translation = pose
        if self._rotation is not None:
            rotation = orthonormal(
                POSE_SMOOTHING * rotation + (1 - POSE_SMOOTHING) * self._rotation
            )
        self._rotation = rotation
        center = rotation @ HEAD_CENTER + translation
        if center[2] <= HEAD_RADIUS:  # The camera would be in the ball.
            return frame
        projected = camera_matrix(size) @ center
        radius = size[0] * HEAD_RADIUS / center[2]
        return draw_ball(frame, self._picture, rotation, projected[:2] / projected[2], radius)

    def _track(self, found: np.ndarray | None) -> None:
        if found is None:
            self._missed += 1
            if self._missed > HOLD_FRAMES and self._landmarks is not None:
                log.info("smiley.face.lost", frame=self._frames, missed=self._missed)
                self._landmarks, self._rotation = None, None
            return
        self._missed = 0
        if self._landmarks is None:
            log.info("smiley.face.found", frame=self._frames, smiley=self.smiley)
            self._landmarks = found
        else:
            self._landmarks = SMOOTHING * found + (1 - SMOOTHING) * self._landmarks
