"""Swap your face with the face in a photo (e.g. a younger you).

On each frame: YuNet finds the face and 5 landmarks (eyes, nose, mouth
corners), the face is aligned to 128×128, InsightFace's inswapper redraws it
with the photo's identity (keeping your expression, pose and lighting), and
it's pasted back with soft edges. The photo's identity (ArcFace) is computed
once, when the photo is chosen.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .. import logs
from ..video.frame import Frame
from . import models

log = logs.get(__name__)

# Where ArcFace expects the 5 landmarks, in a 112×112 crop (image left to right:
# eye, eye, nose, mouth corner, mouth corner).
ARCFACE_TEMPLATE = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    np.float32,
)
# FaceFusion's "arcface_128": the same landmarks, the face a bit smaller in
# the crop (more of the head around it). In 112×112 units, like ARCFACE_TEMPLATE.
ARCFACE_128_TEMPLATE = (
    np.array(
        [
            [0.36167656, 0.40387734],
            [0.63696719, 0.40235469],
            [0.50019687, 0.56044219],
            [0.38710391, 0.72160547],
            [0.61507734, 0.72034453],
        ],
        np.float32,
    )
    * 112
)
SWAP_SIZE = 128  # InSwapper's
# Faces are looked for in a frame this wide at most (it's plenty, and fast).
DETECTION_WIDTH = 640
# How much each new frame's landmarks count (less: steadier but laggier).
SMOOTHING = 0.6
# Frames to keep the last face when it's not found (blink, motion blur),
# so that your real face doesn't flash through.
HOLD_FRAMES = 8
# Look for the face every this many frames (it moves little in between).
DETECT_EVERY = 2


class NoFaceError(ValueError):
    def __init__(self, path: str) -> None:
        super().__init__(f"No face in {path}")
        self.path = path


def ordered(landmarks: np.ndarray) -> np.ndarray:
    """The 5 landmarks in the template's order (eyes and mouth corners left to right)."""
    eyes = landmarks[0:2][np.argsort(landmarks[0:2, 0])]
    mouth = landmarks[3:5][np.argsort(landmarks[3:5, 0])]
    return np.vstack([eyes, landmarks[2:3], mouth]).astype(np.float32)


def alignment(
    landmarks: np.ndarray, size: int, template: np.ndarray = ARCFACE_TEMPLATE
) -> np.ndarray:
    """The 2×3 similarity transform from the frame to the aligned size×size crop."""
    template = template * (size / 112)
    matrix, _ = cv2.estimateAffinePartial2D(ordered(landmarks), template, method=cv2.LMEDS)
    if matrix is None:  # Degenerate landmarks.
        matrix, _ = cv2.estimateAffinePartial2D(ordered(landmarks), template)
    return matrix


def mouth_mask(mouth_corners: np.ndarray, size: int) -> np.ndarray:
    """Where the mouth is, in the aligned crop: an ellipse with soft edges.

    `mouth_corners`: the 2 mouth corners, in the crop. The ellipse reaches
    lower than the corners, so that an open mouth stays inside.
    """
    left, right = mouth_corners
    width = float(np.linalg.norm(right - left))
    mask = np.zeros((size, size), np.float32)
    if width < 1:
        return mask
    across = (right - left) / width
    down = np.array([-across[1], across[0]])  # Perpendicular, towards the chin.
    center = (left + right) / 2 + down * 0.25 * width
    angle = float(np.degrees(np.arctan2(across[1], across[0])))
    axes = (round(0.75 * width), round(0.6 * width))
    cv2.ellipse(mask, (round(center[0]), round(center[1])), axes, angle, 0, 360, 1.0, -1)
    kernel = (size // 10) | 1
    return cv2.GaussianBlur(mask, (kernel, kernel), 0)


# The parser's parts (CelebAMask-HQ's): what's the face, and what's the mouth.
# Not hair, ears, glasses, neck, hat: they stay real (and so do hands, over it).
FACE_PARTS = [1, 2, 3, 4, 5, 10, 11, 12, 13]  # Skin, brows, eyes, nose, mouth, lips.
MOUTH_PARTS = [11, 12, 13]  # Inside, upper lip, lower lip.
PARSE_SIZE = 512
# ImageNet's normalization, which the parser was trained with.
PARSE_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
PARSE_STD = np.array([0.229, 0.224, 0.225], np.float32)
# The same, as one multiply-add on 0-255 values.
PARSE_SCALE = (1 / (255 * PARSE_STD)).astype(np.float32)
PARSE_OFFSET = (-PARSE_MEAN / PARSE_STD).astype(np.float32)
# Below this share of the crop, the "face" found is wrong: don't trust it.
MIN_FACE_SHARE = 0.15


def _parser_input(crop: Frame) -> np.ndarray:
    rgb = crop[:, :, ::-1].astype(np.float32)
    return np.ascontiguousarray((rgb * PARSE_SCALE + PARSE_OFFSET).transpose(2, 0, 1)[None])


@dataclass(frozen=True)
class Parts:
    """Masks in the aligned crop, 0 to 1, soft edges."""

    # Your face (None: not found well enough).
    face: np.ndarray | None
    # Your mouth, a bit wider.
    mouth: np.ndarray


class FaceParser:
    """Where exactly your face and mouth are: BiSeNet face parsing.

    On CUDA, its input is prepared on the GPU and its large output (19 parts ×
    512 × 512) stays there, read by CuPy: 8 ms per frame, instead of 22.
    """

    def __init__(self, models_dir: Path, *, gpu: bool) -> None:
        self._session = models.session(models.ensure(models_dir, models.BISENET), gpu=gpu)
        self._cupy: Any = None
        if models.device(self._session) == "cuda":
            try:
                import cupy

                self._cupy = cupy
            except ImportError:
                pass

    @property
    def device(self) -> str:
        return models.device(self._session)

    def labels(
        self, frame: Frame, landmarks: np.ndarray, template: np.ndarray = ARCFACE_TEMPLATE
    ) -> np.ndarray:
        """Each pixel's part, in the 512×512 aligned crop."""
        matrix = alignment(landmarks, PARSE_SIZE, template)
        crop = cv2.warpAffine(frame, matrix, (PARSE_SIZE,) * 2)
        if self._cupy is not None:
            return self._on_gpu(crop)
        return self._on_cpu(_parser_input(crop))

    def parse(
        self,
        frame: Frame,
        landmarks: np.ndarray,
        size: int,
        template: np.ndarray = ARCFACE_TEMPLATE,
    ) -> Parts:
        """The parts, in the size×size crop aligned on `template`."""
        labels = self.labels(frame, landmarks, template)

        def mask(parts: list[int]) -> np.ndarray:
            found = np.isin(labels, parts).astype(np.float32)
            return cv2.resize(found, (size, size), interpolation=cv2.INTER_AREA)

        mouth = mask(MOUTH_PARTS)
        # A bit wider, then soft: no hard edge, and room for fast moves.
        grow = max(1, size // 64)
        disc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * grow + 1,) * 2)
        mouth = cv2.GaussianBlur(cv2.dilate(mouth, disc), ((size // 24) | 1,) * 2, 0)

        face = mask(FACE_PARTS)
        if face.mean() < MIN_FACE_SHARE:
            return Parts(None, mouth)
        # A bit inside, then soft: the seam falls on your skin, not on hair.
        face = cv2.GaussianBlur(cv2.erode(face, disc), ((size // 12) | 1,) * 2, 0)
        return Parts(face, mouth)

    def _on_cpu(self, blob: np.ndarray) -> np.ndarray:
        parts = np.asarray(self._session.run(None, {"input": blob})[0])[0]
        return parts.argmax(0).astype(np.uint8)

    def _on_gpu(self, crop: Frame) -> np.ndarray:
        cp = self._cupy
        rgb = cp.asarray(crop)[:, :, ::-1].astype(cp.float32)
        blob = cp.ascontiguousarray(
            (rgb * cp.asarray(PARSE_SCALE) + cp.asarray(PARSE_OFFSET)).transpose(2, 0, 1)[None]
        )
        device = cp.cuda.Device().id
        binding = self._session.io_binding()
        binding.bind_input("input", "cuda", device, np.float32, list(blob.shape), blob.data.ptr)
        binding.bind_output("output", "cuda", device)
        self._session.run_with_iobinding(binding)
        output = binding.get_outputs()[0]
        shape = output.shape()
        memory = cp.cuda.UnownedMemory(output.data_ptr(), int(np.prod(shape)) * 4, output)
        parts = cp.ndarray(shape, cp.float32, cp.cuda.MemoryPointer(memory, 0))[0]
        return parts.argmax(0).astype(cp.uint8).get()


def match_colors(face: Frame, real: Frame, where: np.ndarray) -> Frame:
    """`face`'s colors, moved to `real`'s (mean and spread, in Lab) where `where` is."""
    weights = where > 0.5
    if weights.sum() < 64:
        return face
    face_lab = cv2.cvtColor(face, cv2.COLOR_BGR2LAB).astype(np.float32)
    real_lab = cv2.cvtColor(real, cv2.COLOR_BGR2LAB).astype(np.float32)
    f, r = face_lab[weights], real_lab[weights]
    scale = (r.std(0) + 1) / (f.std(0) + 1)
    matched = (face_lab - f.mean(0)) * scale + r.mean(0)
    return cv2.cvtColor(np.clip(matched, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)


def feather_mask(size: int) -> np.ndarray:
    """Where the swapped face shows, in the aligned crop: the middle, soft edges."""
    mask = np.zeros((size, size), np.float32)
    inset = size // 10
    mask[inset : size - inset, inset : size - inset] = 1
    kernel = (size // 6) | 1
    return cv2.GaussianBlur(mask, (kernel, kernel), 0)


class FaceDetector:
    def __init__(self, models_dir: Path) -> None:
        path = models.ensure(models_dir, models.YUNET)
        self._detector = cv2.FaceDetectorYN.create(str(path), "", (320, 320), 0.7, 0.3)
        self._size: tuple[int, int] | None = None

    def largest(self, frame: Frame) -> np.ndarray | None:
        """The 5 landmarks (5×2, frame coordinates) of the largest face, if any."""
        h, w = frame.shape[:2]
        scale = min(1.0, DETECTION_WIDTH / w)
        image = frame if scale == 1 else cv2.resize(frame, (round(w * scale), round(h * scale)))
        size = (image.shape[1], image.shape[0])
        if size != self._size:
            self._detector.setInputSize(size)
            self._size = size
        _, faces = self._detector.detect(np.ascontiguousarray(image))
        if faces is None or len(faces) == 0:
            return None
        face = max(faces, key=lambda f: f[2] * f[3])
        return face[4:14].reshape(5, 2) / scale


class InSwapper:
    """InsightFace's inswapper: 128×128, half precision (falls back to the full one)."""

    name = "inswapper"
    size = SWAP_SIZE
    template = ARCFACE_TEMPLATE
    needs = (models.INSWAPPER,)

    def __init__(self, models_dir: Path, *, gpu: bool) -> None:
        self._models_dir, self._gpu = models_dir, gpu
        path = models.ensure(models_dir, models.INSWAPPER)
        self._fast: Any = models.session(path, gpu=gpu)
        self._full: Any = None
        self._session: Any = self._fast
        self._emap = _emap(path)

    @property
    def device(self) -> str:
        return models.device(self._session)

    def latent(self, embedding: np.ndarray) -> np.ndarray:
        latent = (embedding @ self._emap)[np.newaxis].astype(np.float32)
        return latent / np.linalg.norm(latent)

    def prepare(self, crop: Frame, latent: np.ndarray) -> None:
        """The fast swapper, unless it overflows with this identity: the full one."""
        if self._run(self._fast, crop, latent) is not None:
            self._session = self._fast
            return
        log.warning(
            "face_swap.fp16_overflow",
            model=self.name,
            fallback=models.INSWAPPER_FULL.name,
            note="slower, only for this photo",
        )
        # Not through the compositor's progress: rare, and only once.
        if self._full is None:
            path = models.ensure(self._models_dir, models.INSWAPPER_FULL)
            self._full = models.session(path, gpu=self._gpu)
        self._session = self._full

    def run(self, crop: Frame, latent: np.ndarray) -> tuple[Frame | None, np.ndarray | None]:
        return self._run(self._session, crop, latent), None

    @staticmethod
    def _run(session: Any, crop: Frame, latent: np.ndarray) -> Frame | None:
        """The swapped crop (BGR, uint8), or None if the model overflowed (NaN)."""
        blob = cv2.dnn.blobFromImage(crop, 1 / 255, (SWAP_SIZE, SWAP_SIZE), (0, 0, 0), swapRB=True)
        out = np.asarray(session.run(None, {"target": blob, "source": latent})[0])[0]
        if not np.isfinite(out).all():
            return None
        return np.clip(out.transpose(1, 2, 0) * 255, 0, 255)[:, :, ::-1].astype(np.uint8)


class HyperSwap:
    """FaceFusion's HyperSwap: 256×256, as fast as inswapper's 128×128 (25 ms).

    Its input format checked by swapping a face with its own identity: 46 dB
    PSNR with the arcface_128 template and -1..1 values; 30 to 39 otherwise.
    """

    name = "hyperswap"
    size = 256
    template = ARCFACE_128_TEMPLATE
    needs = (models.HYPERSWAP,)

    def __init__(self, models_dir: Path, *, gpu: bool) -> None:
        self._session = models.session(models.ensure(models_dir, models.HYPERSWAP), gpu=gpu)

    @property
    def device(self) -> str:
        return models.device(self._session)

    def latent(self, embedding: np.ndarray) -> np.ndarray:
        return embedding[np.newaxis].astype(np.float32)

    def prepare(self, crop: Frame, latent: np.ndarray) -> None:
        pass

    def run(self, crop: Frame, latent: np.ndarray) -> tuple[Frame | None, np.ndarray | None]:
        """The swapped crop, and the model's own face mask (0 to 1)."""
        blob = cv2.dnn.blobFromImage(
            crop, 1 / 127.5, (self.size, self.size), (127.5,) * 3, swapRB=True
        )
        out, mask = self._session.run(None, {"source": latent, "target": blob})
        face = np.asarray(out)[0]
        if not np.isfinite(face).all():
            return None, None
        face = np.clip((face.transpose(1, 2, 0) * 0.5 + 0.5) * 255, 0, 255)[:, :, ::-1]
        return face.astype(np.uint8), np.asarray(mask)[0, 0].astype(np.float32)


SWAPPERS: dict[str, type[InSwapper] | type[HyperSwap]] = {
    InSwapper.name: InSwapper,
    HyperSwap.name: HyperSwap,
}
Swapper = InSwapper | HyperSwap


class FaceSwap:
    def __init__(self, models_dir: Path, *, gpu: bool, model: str = HyperSwap.name) -> None:
        self._models_dir = models_dir
        self._gpu = gpu
        self._detector = FaceDetector(models_dir)
        self._recognizer = models.session(models.ensure(models_dir, models.ARCFACE), gpu=gpu)
        self._swapper: Swapper = self.load(model)
        self._mask = feather_mask(self._swapper.size)
        self._failures = 0
        # The photo's face: its ArcFace embedding, where it is, and the latent
        # identity the swapper wants.
        self._photo: tuple[Frame, np.ndarray, np.ndarray] | None = None
        self._identity: np.ndarray | None = None
        self.photo: str | None = None
        # How much of your real mouth shows through, 0 to 1: lips that are yours.
        self.mouth = 0.0
        # Where your face and mouth are, exactly; without it, the swapper's mask
        # (or a square) and an ellipse around the mouth.
        self.parser: FaceParser | None = None
        self.reset()

    @property
    def device(self) -> str:
        return self._swapper.device

    @property
    def model(self) -> str:
        return self._swapper.name

    def load(self, model: str) -> Swapper:
        """A swapper (its models must be downloaded); `use` it after."""
        return SWAPPERS[model](self._models_dir, gpu=self._gpu)

    def use(self, swapper: Swapper) -> None:
        log.debug("face_swap.using", model=swapper.name, size=swapper.size, device=swapper.device)
        self._swapper = swapper
        self._mask = feather_mask(swapper.size)
        if self._photo is not None:
            self._identity = self._identity_for(*self._photo)

    def reset(self) -> None:
        """Forget where the face was (after a cut)."""
        self._landmarks: np.ndarray | None = None
        self._missed = 0
        self._frames = 0

    def set_photo(self, path: str) -> None:
        """Raises ValueError (unreadable), NoFaceError."""
        image = cv2.imread(str(Path(path).expanduser()), cv2.IMREAD_COLOR)
        if image is None:
            log.warning("face_swap.photo.unreadable", path=path)
            raise ValueError(f"Can't read image {path}")
        landmarks = self._detector.largest(image)
        if landmarks is None:
            log.warning(
                "face_swap.photo.no_face", path=path, size=f"{image.shape[1]}x{image.shape[0]}"
            )
            raise NoFaceError(path)
        eyes = ordered(landmarks)[:2]
        log.info(
            "face_swap.photo.face",
            path=path,
            size=f"{image.shape[1]}x{image.shape[0]}",
            eye_distance_px=round(float(np.linalg.norm(eyes[1] - eyes[0]))),
            model=self.model,
        )
        self._photo = (image, landmarks, self.embedding(image, landmarks))
        self._identity = self._identity_for(*self._photo)
        self.photo, self._failures = path, 0

    def _identity_for(
        self, image: Frame, landmarks: np.ndarray, embedding: np.ndarray
    ) -> np.ndarray:
        swapper = self._swapper
        latent = swapper.latent(embedding)
        matrix = alignment(landmarks, swapper.size, swapper.template)
        swapper.prepare(cv2.warpAffine(image, matrix, (swapper.size,) * 2), latent)
        return latent

    def embedding(self, image: Frame, landmarks: np.ndarray) -> np.ndarray:
        """The face's ArcFace embedding: (512,), unit length."""
        crop = cv2.warpAffine(image, alignment(landmarks, 112), (112, 112))
        blob = cv2.dnn.blobFromImage(crop, 1 / 127.5, (112, 112), (127.5,) * 3, swapRB=True)
        embedding = np.asarray(self._recognizer.run(None, {"input": blob})[0])[0]
        return embedding / np.linalg.norm(embedding)

    def identity(self, image: Frame, landmarks: np.ndarray) -> np.ndarray:
        """The face's identity, as the swapper wants it."""
        return self._swapper.latent(self.embedding(image, landmarks))

    def apply(self, frame: Frame) -> Frame:
        if self._identity is None:
            return frame
        self._frames += 1
        if self._landmarks is None or self._frames % DETECT_EVERY == 0:
            landmarks = self._track(self._detector.largest(frame))
        else:
            landmarks = self._landmarks
        if landmarks is None:
            return frame
        return self.swap(frame, landmarks, self._identity)

    def _track(self, found: np.ndarray | None) -> np.ndarray | None:
        if found is None:
            self._missed += 1
            if self._missed > HOLD_FRAMES and self._landmarks is not None:
                log.info("face_swap.face.lost", frame=self._frames, missed=self._missed)
                self._landmarks = None
            return self._landmarks
        self._missed = 0
        if self._landmarks is None:
            eyes = ordered(found)[:2]
            log.info(
                "face_swap.face.found",
                frame=self._frames,
                eye_distance_px=round(float(np.linalg.norm(eyes[1] - eyes[0]))),
                parser=self.parser is not None,
                mouth=self.mouth,
            )
            self._landmarks = found
        else:
            self._landmarks = SMOOTHING * found + (1 - SMOOTHING) * self._landmarks
        return self._landmarks

    def swap(self, frame: Frame, landmarks: np.ndarray, identity: np.ndarray) -> Frame:
        swapper = self._swapper
        size, template = swapper.size, swapper.template
        matrix = alignment(landmarks, size, template)
        crop = cv2.warpAffine(frame, matrix, (size, size))
        face, model_mask = swapper.run(crop, identity)
        if face is None:  # Rather the real face than broken pixels.
            self._failures += 1
            # The first, then every 100th: not a line per frame.
            if self._failures == 1 or self._failures % 100 == 0:
                log.warning(
                    "face_swap.frame.failed",
                    reason="NaN",
                    failures=self._failures,
                    model=swapper.name,
                    shown="the real face",
                )
            return frame
        mask = self._mask
        parts = self.parser.parse(frame, landmarks, size, template) if self.parser else None
        if parts is not None and parts.face is not None:
            # Only over your face, in its colors: no square seam, no tone change.
            mask = mask * parts.face
            face = match_colors(face, crop, parts.face)
        elif model_mask is not None:
            mask = mask * model_mask
        if self.mouth > 0:
            if parts is not None:
                mouth = parts.mouth
            else:
                corners = ordered(landmarks)[3:5]
                in_crop = np.hstack([corners, np.ones((2, 1), np.float32)]) @ matrix.T
                mouth = mouth_mask(in_crop, size)
            mask = mask * (1 - self.mouth * mouth)
        return paste(frame, face, mask, matrix)


def paste(frame: Frame, face: Frame, mask: np.ndarray, matrix: np.ndarray) -> Frame:
    """Put the aligned `face` back where it came from, blending with `mask`."""
    h, w = frame.shape[:2]
    size = face.shape[0]
    inverse = cv2.invertAffineTransform(matrix)
    corners = np.array([[0, 0, 1], [size, 0, 1], [0, size, 1], [size, size, 1]], np.float32)
    points = corners @ inverse.T
    x0, y0 = np.floor(points.min(axis=0)).astype(int)
    x1, y1 = np.ceil(points.max(axis=0)).astype(int)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
    if x1 <= x0 or y1 <= y0:  # The face is out of the frame.
        return frame
    # Only around the face: warp into that region.
    inverse = inverse.copy()
    inverse[:, 2] -= (x0, y0)
    region = (x1 - x0, y1 - y0)
    warped = cv2.warpAffine(face, inverse, region).astype(np.float32)
    alpha = cv2.warpAffine(mask, inverse, region)[:, :, np.newaxis]
    out = frame.copy()
    original = out[y0:y1, x0:x1].astype(np.float32)
    out[y0:y1, x0:x1] = (warped * alpha + original * (1 - alpha)).astype(np.uint8)
    return out


def _emap(path: Path) -> np.ndarray:
    """inswapper's mapping from ArcFace identities to its own (its last weights)."""
    cached = path.with_suffix(".emap.npy")
    if cached.exists():
        return np.load(cached)
    try:
        import onnx
        from onnx import numpy_helper
    except ImportError as e:
        raise models.EffectsUnavailable("onnx isn't installed (the gpu extra)") from e
    model: Any = onnx.load(str(path))
    emap = numpy_helper.to_array(model.graph.initializer[-1])
    np.save(cached, emap)
    return emap
