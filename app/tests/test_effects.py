import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from radium226.fake_webcam.client import FakeWebcamClient
from radium226.fake_webcam.effects import compositor as compositor_module
from radium226.fake_webcam.effects import models as effect_models
from radium226.fake_webcam.effects.compositor import Compositor, banner, blur, cover
from radium226.fake_webcam.effects.matting import Matting
from radium226.fake_webcam.model import Background, Effects
from radium226.fake_webcam.varlink import VarlinkError

SIZE = (320, 180)


@pytest.fixture(scope="session")
def models() -> Path:
    """The segmentation model, downloaded once for all test runs."""
    cache = Path.home() / ".cache" / "fake-webcam-tests"
    effect_models.ensure(cache, effect_models.RVM)
    return cache


def gradient() -> np.ndarray:
    w, h = SIZE
    frame = np.zeros((h, w, 3), np.uint8)
    frame[:, :, 0] = np.linspace(0, 255, w, dtype=np.uint8)[None, :]
    frame[:, :, 1] = np.linspace(0, 255, h, dtype=np.uint8)[:, None]
    return frame


def test_helpers() -> None:
    frame = gradient()
    assert blur(frame, 50).shape == frame.shape
    assert not np.array_equal(blur(frame, 50), frame)
    assert banner(frame, "Be right back").shape == frame.shape
    wide = np.zeros((100, 400, 3), np.uint8)
    assert cover(wide, SIZE).shape == (SIZE[1], SIZE[0], 3)


def test_no_effects(tmp_path: Path) -> None:
    compositor = Compositor(SIZE, tmp_path, gpu=False)
    frame = gradient()
    assert np.array_equal(compositor.apply(frame, person=True), frame)


def test_mirror_only_on_the_person(tmp_path: Path) -> None:
    compositor = Compositor(SIZE, tmp_path, gpu=False)
    compositor.set_effects(Effects(mirror=True))
    frame = gradient()
    assert np.array_equal(compositor.apply(frame, person=True), frame[:, ::-1])
    # Not on videos and images.
    assert np.array_equal(compositor.apply(frame, person=False), frame)


def test_text_everywhere(tmp_path: Path) -> None:
    compositor = Compositor(SIZE, tmp_path, gpu=False)
    compositor.set_effects(Effects(text="BRB"))
    frame = gradient()
    assert not np.array_equal(compositor.apply(frame, person=False), frame)


def test_matting(models: Path) -> None:
    matting = Matting(models, gpu=False)
    alpha = matting.alpha(gradient())
    assert alpha.shape == (SIZE[1], SIZE[0])
    assert alpha.dtype == np.float32
    assert 0 <= alpha.min() and alpha.max() <= 1


def test_blurred_background(models: Path) -> None:
    compositor = Compositor(SIZE, models, gpu=False)
    compositor.set_effects(Effects(background=Background.BLUR, blur=60))
    out = compositor.apply(gradient(), person=True)
    assert out.shape == (SIZE[1], SIZE[0], 3) and out.dtype == np.uint8
    assert compositor.matting_device == "cpu"


def test_image_background(models: Path, tmp_path: Path) -> None:
    image = tmp_path / "beach.png"
    cv2.imwrite(str(image), np.full((50, 50, 3), (0, 200, 255), np.uint8))
    compositor = Compositor(SIZE, models, gpu=False)
    compositor.set_effects(Effects(background=Background.IMAGE, background_image=str(image)))
    # No person in a gradient: (almost) all background.
    out = compositor.apply(gradient(), person=True).astype(int)
    assert np.abs(out - (0, 200, 255)).mean() < 40


def test_gpu_blend_matches_cpu(tmp_path: Path) -> None:
    xp, device = compositor_module._array_module(gpu=True)
    if device != "cuda":
        pytest.skip("No CUDA")
    gpu, cpu = Compositor(SIZE, tmp_path, gpu=True), Compositor(SIZE, tmp_path, gpu=False)
    person, background = gradient(), np.full((SIZE[1], SIZE[0], 3), 90, np.uint8)
    alpha = np.random.default_rng(0).random((SIZE[1], SIZE[0]), dtype=np.float32)
    assert np.array_equal(
        gpu._blend(person, background, alpha), cpu._blend(person, background, alpha)
    )


async def test_effects_api(client: FakeWebcamClient, home: Path, daemon: Path) -> None:
    await client.set_effects(Effects(mirror=True, text="BRB"))
    status = await client.status()
    assert status.effects == Effects(mirror=True, text="BRB")
    # Kept for the next start.
    saved = json.loads((home / "data" / "effects.json").read_text())
    assert saved["mirror"] is True and saved["text"] == "BRB"

    with pytest.raises(VarlinkError) as e:
        await client.set_effects(
            Effects(background=Background.IMAGE, background_image=str(home / "nope.png"))
        )
    assert e.value.error.endswith(".FileNotFound")
