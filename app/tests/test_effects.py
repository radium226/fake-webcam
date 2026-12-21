import json
import subprocess
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from radium226.fake_webcam.client import FakeWebcamClient
from radium226.fake_webcam.effects import compositor as compositor_module
from radium226.fake_webcam.effects import models as effect_models
from radium226.fake_webcam.effects.background import BackgroundVideo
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


def make_video(path: Path, color: str, seconds: float = 2.0, size: str = "640x240") -> Path:
    """A plain `color` video (wider than SIZE: it's cropped to fill it)."""
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", f"color=c={color}:s={size}:d={seconds}:r=30", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )  # fmt: skip
    return path


def wait_for(condition, timeout: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


ORANGE = (0, 165, 255)  # BGR


def test_video_background(models: Path, tmp_path: Path) -> None:
    video = make_video(tmp_path / "beach.mp4", "orange")
    compositor = Compositor(SIZE, models, gpu=False)
    compositor.set_effects(Effects(background=Background.VIDEO, background_video=str(video)))
    try:
        # No person in a gradient: (almost) all background, once the video plays.
        def orange() -> bool:
            out = compositor.apply(gradient(), person=True).astype(int)
            return np.abs(out - ORANGE).mean() < 40

        assert wait_for(orange)
    finally:
        compositor.close()


def test_video_background_loops(tmp_path: Path) -> None:
    video = BackgroundVideo(
        str(make_video(tmp_path / "short.mp4", "orange", seconds=0.3)),
        loop=True, size=SIZE, fps=30, hwaccel="none",
    )  # fmt: skip
    try:
        assert wait_for(lambda: video.frame() is not None)
        time.sleep(1)  # Over 3 times its length: still playing.
        assert video._reader is not None and video._reader.frames > 20
        assert not video._done
    finally:
        video.close()


def test_video_background_once_keeps_its_last_frame(tmp_path: Path) -> None:
    video = BackgroundVideo(
        str(make_video(tmp_path / "short.mp4", "orange", seconds=0.3)),
        loop=False, size=SIZE, fps=30, hwaccel="none",
    )  # fmt: skip
    try:
        assert wait_for(lambda: video.frame() is not None and video._done)
        frame = video.frame()
        assert frame is not None and frame.shape == (SIZE[1], SIZE[0], 3)
        assert np.abs(frame.astype(int) - ORANGE).mean() < 20
    finally:
        video.close()


def test_video_background_pauses(tmp_path: Path) -> None:
    video = BackgroundVideo(
        str(make_video(tmp_path / "beach.mp4", "orange")),
        loop=True, size=SIZE, fps=30, hwaccel="none",
    )  # fmt: skip
    try:
        assert wait_for(lambda: video.frame() is not None)
        video.pause()
        assert video._reader is None
        assert video.frame() is not None  # Its frame stays, while it starts again.
        assert video._reader is not None
    finally:
        video.close()


def test_not_a_video(tmp_path: Path) -> None:
    text = tmp_path / "notes.txt"
    text.write_text("Not a video")
    with pytest.raises(ValueError):
        BackgroundVideo(str(text), loop=True, size=SIZE, fps=30, hwaccel="none")
    with pytest.raises(ValueError):
        BackgroundVideo(str(tmp_path / "nope.mp4"), loop=True, size=SIZE, fps=30, hwaccel="none")


def test_video_background_setting() -> None:
    effects = Effects(background=Background.VIDEO, background_video="/b.mp4", background_loop=False)
    assert Effects.from_json(effects.to_json()) == effects
    assert "backgroundLoop" not in Effects().to_json()
    with pytest.raises(ValueError):
        Effects(background=Background.VIDEO)


async def test_video_background_api(client: FakeWebcamClient, home: Path, daemon: Path) -> None:
    with pytest.raises(VarlinkError) as e:
        await client.set_effects(
            Effects(background=Background.VIDEO, background_video=str(home / "nope.mp4"))
        )
    assert e.value.error.endswith(".FileNotFound")
