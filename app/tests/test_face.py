"""The face swap. Without a photo of a real face here, detection is only checked
not to find faces where there are none; the swap itself is fed landmarks."""

import inspect
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import cv2
import numpy as np
import pytest

from radium226.fake_webcam.effects import compositor as compositor_module
from radium226.fake_webcam.effects import models as effect_models
from radium226.fake_webcam.effects.compositor import Compositor
from radium226.fake_webcam.effects.face import (
    ARCFACE_TEMPLATE,
    SWAP_SIZE,
    FaceParser,
    FaceSwap,
    HyperSwap,
    InSwapper,
    NoFaceError,
    Parts,
    _parser_input,
    alignment,
    feather_mask,
    match_colors,
    mouth_mask,
    ordered,
    paste,
)
from radium226.fake_webcam.model import Effects

SIZE = (640, 360)


@pytest.fixture(scope="session")
def models() -> Path:
    """The models, downloaded once for all test runs (the swap's: 450 MB)."""
    cache = Path.home() / ".cache" / "fake-webcam-tests"
    for model in (
        effect_models.YUNET,
        effect_models.ARCFACE,
        effect_models.INSWAPPER,
        effect_models.HYPERSWAP,
    ):
        effect_models.ensure(cache, model)
    return cache


@pytest.fixture(scope="session")
def swap(models: Path) -> FaceSwap:
    """With inswapper: the geometry below is its crop's (128×128, ARCFACE_TEMPLATE)."""
    return FaceSwap(models, gpu=True, model="inswapper")


def noise(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 255, (SIZE[1] // 8, SIZE[0] // 8, 3), dtype=np.uint8)
    return cv2.resize(small, SIZE, interpolation=cv2.INTER_CUBIC)


# A face in the middle of the frame: the template, scaled up 2.5× and moved.
LANDMARKS = ARCFACE_TEMPLATE * 2.5 + (180, 40)


def test_ordered() -> None:
    swapped = LANDMARKS[[1, 0, 2, 4, 3]]  # Eyes and mouth corners the other way.
    assert np.allclose(ordered(swapped), LANDMARKS)


def test_alignment_maps_landmarks_to_the_template() -> None:
    matrix = alignment(LANDMARKS, SWAP_SIZE)
    mapped = np.hstack([LANDMARKS, np.ones((5, 1))]) @ matrix.T
    assert np.allclose(mapped, ARCFACE_TEMPLATE * SWAP_SIZE / 112, atol=0.5)


def test_paste_only_touches_the_face() -> None:
    frame = np.zeros((SIZE[1], SIZE[0], 3), np.uint8)
    face = np.full((SWAP_SIZE, SWAP_SIZE, 3), 255, np.uint8)
    matrix = alignment(LANDMARKS, SWAP_SIZE)
    out = paste(frame, face, feather_mask(SWAP_SIZE), matrix)
    nose = LANDMARKS[2].astype(int)
    assert out[nose[1], nose[0]].min() > 200  # The face is there...
    assert out[5, 5].max() == 0 and out[-5, -5].max() == 0  # ...and only there.


def test_paste_out_of_the_frame() -> None:
    frame = noise()
    matrix = alignment(LANDMARKS + (5000, 5000), SWAP_SIZE)
    face = np.zeros((SWAP_SIZE, SWAP_SIZE, 3), np.uint8)
    assert np.array_equal(paste(frame, face, feather_mask(SWAP_SIZE), matrix), frame)


def test_no_face_in_photo(swap: FaceSwap, tmp_path: Path) -> None:
    photo = tmp_path / "landscape.png"
    cv2.imwrite(str(photo), noise())
    with pytest.raises(NoFaceError):
        swap.set_photo(str(photo))


def test_unreadable_photo(swap: FaceSwap, tmp_path: Path) -> None:
    photo = tmp_path / "broken.jpg"
    photo.write_text("not an image")
    with pytest.raises(ValueError):
        swap.set_photo(str(photo))


def test_swap(swap: FaceSwap) -> None:
    frame = noise(1)
    identity = swap.identity(noise(2), LANDMARKS)
    assert identity.shape == (1, 512) and identity.dtype == np.float32
    assert np.isclose(np.linalg.norm(identity), 1, atol=1e-4)
    # An identity from noise can overflow the fast swapper on CUDA (see
    # test_photo_that_overflows_the_fast_swapper_uses_the_full_one): a random
    # one doesn't.
    rng = np.random.default_rng(0)
    identity = rng.standard_normal((1, 512)).astype(np.float32)
    identity /= np.linalg.norm(identity)
    out = swap.swap(frame, LANDMARKS, identity)
    assert out.shape == frame.shape and out.dtype == np.uint8
    nose = LANDMARKS[2].astype(int)
    around = (slice(nose[1] - 20, nose[1] + 20), slice(nose[0] - 20, nose[0] + 20))
    assert not np.array_equal(out[around], frame[around])  # Redrawn...
    assert np.array_equal(out[:20, -20:], frame[:20, -20:])  # ...only the face.


def test_no_face_in_frame_leaves_it_alone(swap: FaceSwap) -> None:
    swap._identity = swap.identity(noise(2), LANDMARKS)
    swap.reset()
    frame = noise(3)
    assert np.array_equal(swap.apply(frame), frame)


def test_holds_the_last_face_briefly(swap: FaceSwap) -> None:
    swap.reset()
    assert swap._track(LANDMARKS) is not None
    assert np.allclose(swap._track(None), LANDMARKS)  # A missed frame: still there.
    for _ in range(20):
        held = swap._track(None)
    assert held is None  # Gone for long: your face again.


def test_compositor_without_a_face_in_the_photo(models: Path, tmp_path: Path) -> None:
    photo = tmp_path / "landscape.png"
    cv2.imwrite(str(photo), noise())
    compositor = Compositor(SIZE, models, gpu=False)
    with pytest.raises(NoFaceError):
        compositor.set_effects(Effects(face=str(photo)))
    assert compositor.effects == Effects()  # Unchanged.


class Overflowing:
    """A swapper that overflows (all NaN), like the half precision one can."""

    def run(self, _outputs: object, _inputs: object) -> list[np.ndarray]:
        return [np.full((1, 3, SWAP_SIZE, SWAP_SIZE), np.nan, np.float32)]


def test_overflowing_swap_shows_the_frame_as_it_is(swap: FaceSwap) -> None:
    frame = noise(4)
    identity = swap.identity(noise(2), LANDMARKS)
    swapper = swap._swapper
    assert isinstance(swapper, InSwapper)
    session = swapper._session
    swapper._session = Overflowing()
    try:
        assert np.array_equal(swap.swap(frame, LANDMARKS, identity), frame)
    finally:
        swapper._session = session


def test_photo_that_overflows_the_fast_swapper_uses_the_full_one(swap: FaceSwap) -> None:
    swapper = swap._swapper
    assert isinstance(swapper, InSwapper)
    fast, full = swapper._fast, object()
    swapper._fast, swapper._full = Overflowing(), full  # The full one "already loaded".
    try:
        crop = cv2.warpAffine(noise(2), alignment(LANDMARKS, SWAP_SIZE), (SWAP_SIZE,) * 2)
        swapper.prepare(crop, swap.identity(noise(2), LANDMARKS))
        assert swapper._session is full
    finally:
        swapper._fast, swapper._full, swapper._session = fast, None, fast


def test_models_load_once_with_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking for the face swap twice at once (two clicks) downloads once."""
    downloads: list[str] = []
    swaps: list[object] = []

    def ensure(models_dir: Path, model: effect_models.Model, progress) -> Path:  # type: ignore[no-untyped-def]
        downloads.append(model.name)
        time.sleep(0.05)  # The other request comes in meanwhile.
        progress(3 << 20)
        (models_dir / model.name).write_bytes(b"")
        return models_dir / model.name

    class FakeFaceSwap:
        def __init__(self, *_: object, **__: object) -> None:
            swaps.append(self)
            self.photo: str | None = None
            self.device = "cpu"
            self.parser: object = None
            self.mouth = 0.0
            self.model = "hyperswap"

        def set_photo(self, path: str) -> None:
            self.photo = path

        def reset(self) -> None:
            pass

    class FakeFaceParser:
        device = "cuda"

        def __init__(self, *_: object, **__: object) -> None:
            pass

    monkeypatch.setattr(effect_models, "ensure", ensure)
    monkeypatch.setattr(compositor_module, "FaceSwap", FakeFaceSwap)
    monkeypatch.setattr(compositor_module, "FaceParser", FakeFaceParser)
    compositor = Compositor(SIZE, tmp_path, gpu=False)
    seen: list[str | None] = []
    compositor.on_change = lambda: seen.append(compositor.loading)

    effects = Effects(face="young.jpg")
    threads = [threading.Thread(target=compositor.set_effects, args=(effects,)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(downloads) == sorted(
        m.name
        for m in (
            effect_models.YUNET,
            effect_models.ARCFACE,
            effect_models.HYPERSWAP,
            effect_models.BISENET,
        )
    )
    assert len(swaps) == 1
    assert compositor.effects == effects
    assert f"Downloading {effect_models.HYPERSWAP.name}: 3 / 384 MB" in seen
    assert compositor.loading is None and seen[-1] is None  # Done.


def test_mouth_mask_follows_the_mouth() -> None:
    corners = np.array([[50.0, 100.0], [80.0, 100.0]], np.float32)
    mask = mouth_mask(corners, SWAP_SIZE)
    assert mask[103, 65] > 0.9  # Between the lips, a bit below the corners.
    assert mask[115, 65] > 0.5  # Where the lower lip goes, mouth open.
    assert mask[50, 65] == 0 and mask[100, 10] == 0  # Not the eyes, not the cheek.
    tilted = mouth_mask(np.array([[50.0, 95.0], [80.0, 105.0]], np.float32), SWAP_SIZE)
    assert not np.array_equal(tilted, mask)  # It turns with the head.


def test_real_mouth_shows_through(swap: FaceSwap) -> None:
    frame = noise(5)
    rng = np.random.default_rng(0)
    identity = rng.standard_normal((1, 512)).astype(np.float32)
    identity /= np.linalg.norm(identity)
    mouth = ((LANDMARKS[3] + LANDMARKS[4]) / 2 + (0, 6)).astype(int)
    cheek = (LANDMARKS[0] + (0, 40)).astype(int)
    try:
        swap.mouth = 0.0
        swapped = swap.swap(frame, LANDMARKS, identity).astype(int)
        swap.mouth = 1.0
        with_mouth = swap.swap(frame, LANDMARKS, identity).astype(int)
    finally:
        swap.mouth = 0.0
    real = frame.astype(int)
    at = (mouth[1], mouth[0])
    assert np.abs(with_mouth[at] - real[at]).max() <= 2  # Your mouth...
    assert np.abs(swapped[at] - real[at]).max() > 2  # ...where it was swapped.
    cheek_at = (cheek[1], cheek[0])
    assert np.array_equal(with_mouth[cheek_at], swapped[cheek_at])  # The rest: swapped.


def test_mouth_setting() -> None:
    assert Effects.from_json(Effects(face="a.jpg", mouth=70).to_json()).mouth == 70
    assert Effects.from_json({"background": "none"}).mouth == 0
    with pytest.raises(ValueError):
        Effects(mouth=101)


@pytest.fixture(scope="session")
def parser(models: Path) -> FaceParser:
    effect_models.ensure(models, effect_models.BISENET)
    return FaceParser(models, gpu=True)


def test_parser_gives_a_soft_mask(parser: FaceParser) -> None:
    parts = parser.parse(noise(6), LANDMARKS, SWAP_SIZE)
    assert parts.mouth.shape == (SWAP_SIZE, SWAP_SIZE) and parts.mouth.dtype == np.float32
    assert 0 <= parts.mouth.min() and parts.mouth.max() <= 1
    assert parts.face is None  # No face in noise: not trusted.


def test_parser_on_gpu_matches_cpu(parser: FaceParser) -> None:
    if parser._cupy is None:
        pytest.skip("No CUDA")
    crop = cv2.warpAffine(noise(7), alignment(LANDMARKS, 512), (512, 512))
    on_cpu = parser._on_cpu(_parser_input(crop))
    # Float rounding differs on the GPU: a few pixels on the edge may flip.
    assert (parser._on_gpu(crop) != on_cpu).mean() < 0.001


def test_parser_input_is_imagenet_normalized() -> None:
    crop = np.random.default_rng(0).integers(0, 256, (8, 8, 3), dtype=np.uint8)
    expected = (crop[:, :, ::-1] / 255 - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    assert np.allclose(_parser_input(crop)[0].transpose(1, 2, 0), expected, atol=1e-5)


def test_real_mouth_uses_the_parser(swap: FaceSwap) -> None:
    """With the parser, where your mouth shows is where it says your mouth is."""

    class Parser:
        def parse(
            self, frame: np.ndarray, landmarks: np.ndarray, size: int, template: object
        ) -> Parts:
            mask = np.zeros((size, size), np.float32)
            mask[90:110, 40:90] = 1  # "Your mouth".
            return Parts(face=None, mouth=mask)

    frame = noise(8)
    rng = np.random.default_rng(0)
    identity = rng.standard_normal((1, 512)).astype(np.float32)
    identity /= np.linalg.norm(identity)
    matrix = alignment(LANDMARKS, SWAP_SIZE)
    inverse = cv2.invertAffineTransform(matrix)
    x, y = (np.array([65, 100, 1.0]) @ inverse.T).astype(int)  # Middle of "your mouth".
    try:
        swap.mouth, swap.parser = 1.0, Parser()  # type: ignore[assignment]
        out = swap.swap(frame, LANDMARKS, identity)
    finally:
        swap.mouth, swap.parser = 0.0, None
    assert np.abs(out[y, x].astype(int) - frame[y, x]).max() <= 2


def test_match_colors() -> None:
    rng = np.random.default_rng(0)
    real = np.clip(rng.normal((60, 110, 170), 12, (64, 64, 3)), 0, 255).astype(np.uint8)
    face = np.clip(rng.normal((120, 140, 140), 30, (64, 64, 3)), 0, 255).astype(np.uint8)
    everywhere = np.ones((64, 64), np.float32)
    matched = match_colors(face, real, everywhere)
    assert np.abs(matched.mean((0, 1)) - real.mean((0, 1))).max() < 6
    assert np.abs(matched.std((0, 1)) - real.std((0, 1))).max() < 6
    nowhere = np.zeros((64, 64), np.float32)
    assert np.array_equal(match_colors(face, real, nowhere), face)


def test_swap_only_over_the_face(swap: FaceSwap) -> None:
    """With the face found, what's not the face (hair, ears) stays real."""

    class Parser:
        def parse(
            self, frame: np.ndarray, landmarks: np.ndarray, size: int, template: object
        ) -> Parts:
            face = np.zeros((size, size), np.float32)
            face[40:120, 30:100] = 1  # "Your face": the middle; the forehead is "hair".
            return Parts(face=face, mouth=np.zeros((size, size), np.float32))

    frame = noise(9)
    rng = np.random.default_rng(0)
    identity = rng.standard_normal((1, 512)).astype(np.float32)
    identity /= np.linalg.norm(identity)
    inverse = cv2.invertAffineTransform(alignment(LANDMARKS, SWAP_SIZE))

    def at(x: float, y: float) -> tuple[int, int]:
        fx, fy = (np.array([x, y, 1.0]) @ inverse.T).astype(int)
        return fy, fx

    try:
        swap.parser = None
        square = swap.swap(frame, LANDMARKS, identity)
        swap.parser = Parser()  # type: ignore[assignment]
        shaped = swap.swap(frame, LANDMARKS, identity)
    finally:
        swap.parser = None
    hair, cheek = at(64, 22), at(64, 80)
    assert not np.array_equal(square[hair], frame[hair])  # The square covered the hair...
    assert np.array_equal(shaped[hair], frame[hair])  # ...not the face's shape.
    assert not np.array_equal(shaped[cheek], frame[cheek])  # The face is swapped.


@pytest.fixture(scope="session")
def hyperswap(swap: FaceSwap) -> HyperSwap:
    swapper = swap.load("hyperswap")
    assert isinstance(swapper, HyperSwap)
    return swapper


@pytest.fixture
def hyper(swap: FaceSwap, hyperswap: HyperSwap) -> Iterator[FaceSwap]:
    """The (one) face swap, with HyperSwap for a test: the GPU is small."""
    inswapper = swap._swapper
    swap.use(hyperswap)
    yield swap
    swap.use(inswapper)


def test_hyperswap_is_the_default() -> None:
    assert inspect.signature(FaceSwap).parameters["model"].default == "hyperswap"


def test_hyperswap(hyper: FaceSwap) -> None:
    assert hyper.model == "hyperswap"
    frame = noise(10)
    rng = np.random.default_rng(0)
    identity = rng.standard_normal((1, 512)).astype(np.float32)
    identity /= np.linalg.norm(identity)
    out = hyper.swap(frame, LANDMARKS, identity)
    assert out.shape == frame.shape and out.dtype == np.uint8
    nose = LANDMARKS[2].astype(int)
    around = (slice(nose[1] - 20, nose[1] + 20), slice(nose[0] - 20, nose[0] + 20))
    assert not np.array_equal(out[around], frame[around])  # Redrawn...
    assert np.array_equal(out[:20, -20:], frame[:20, -20:])  # ...only the face.
    # Its own mask: 0 to 1, over the face.
    swapper = hyper._swapper
    assert isinstance(swapper, HyperSwap)
    matrix = alignment(LANDMARKS, swapper.size, swapper.template)
    crop = cv2.warpAffine(frame, matrix, (swapper.size,) * 2)
    face, mask = swapper.run(crop, identity)
    assert face is not None and face.shape == (256, 256, 3)
    assert mask is not None and 0 <= mask.min() and mask.max() <= 1


def test_switching_models_keeps_the_photo(swap: FaceSwap, hyperswap: HyperSwap) -> None:
    inswapper = swap._swapper
    # A "photo": noise has no face, so set what set_photo keeps by hand.
    image = noise(11)
    swap._photo = (image, LANDMARKS, swap.embedding(image, LANDMARKS))
    try:
        swap.use(inswapper)
        inswapper_identity = swap._identity
        swap.use(hyperswap)
        assert swap.model == "hyperswap" and swap._mask.shape == (256, 256)
        assert swap._identity is not None and inswapper_identity is not None
        # Each model wants its own identity, from the same photo.
        assert not np.allclose(swap._identity, inswapper_identity)
    finally:
        swap.use(inswapper)
        swap._photo, swap._identity = None, None


def test_face_model_setting() -> None:
    assert Effects().face_model == "hyperswap"
    assert Effects.from_json({"faceModel": "inswapper"}).face_model == "inswapper"
    assert Effects.from_json({}).face_model == "hyperswap"
    with pytest.raises(ValueError):
        Effects(face_model="deepfake9000")
