"""The smiley over your head: its pose from the landmarks, and the ball drawn with it."""

from pathlib import Path

import cv2
import numpy as np
import pytest

from radium226.fake_webcam.effects import models as effect_models
from radium226.fake_webcam.effects.compositor import Compositor
from radium226.fake_webcam.effects.smiley import (
    FACE_3D,
    TEXTURE_SIZE,
    Smiley,
    UnknownSmileyError,
    camera_matrix,
    draw_ball,
    emoji_codes,
    emoji_picture,
    head_pose,
    is_image_path,
    texture,
)
from radium226.fake_webcam.model import Effects

SIZE = (640, 360)
YELLOW, RED = (0, 220, 255), (0, 0, 255)


def landmarks(degrees: tuple[float, float, float], distance: float = 500.0) -> np.ndarray:
    """Where the 5 landmarks of a head turned by `degrees` (x, y, z axes) are seen."""
    rvec = np.radians(np.array(degrees, np.float64))
    points, _ = cv2.projectPoints(
        FACE_3D, rvec, np.array([0.0, 0.0, distance]), camera_matrix(SIZE), None
    )
    return points[:, 0].astype(np.float32)


def rotation(degrees: tuple[float, float, float]) -> np.ndarray:
    return cv2.Rodrigues(np.radians(np.array(degrees, np.float64)))[0]


def disc(dot: tuple[int, int] = (50, 50)) -> np.ndarray:
    """A yellow disc with a red dot (in its middle), on transparent: as BGRA."""
    color = np.zeros((100, 100, 3), np.uint8)
    cv2.circle(color, (50, 50), 48, YELLOW, -1)
    cv2.circle(color, dot, 8, RED, -1)
    alpha = np.zeros((100, 100), np.uint8)
    cv2.circle(alpha, (50, 50), 48, 255, -1)
    return np.dstack([color, alpha])


def red_center(frame: np.ndarray) -> np.ndarray:
    red = np.argwhere((frame[:, :, 2] > 200) & (frame[:, :, 1] < 80))
    return red.mean(0)[::-1]  # x, y


def test_emoji_codes() -> None:
    assert emoji_codes("😎") == ["1f60e"]
    assert emoji_codes("❤️") == ["2764_fe0f", "2764"]
    assert emoji_codes("🧑‍💻") == ["1f9d1_200d_1f4bb"]


def test_image_path_or_emoji() -> None:
    assert is_image_path("/home/me/smiley.png")
    assert is_image_path("~/smiley.png")
    assert is_image_path("smiley.webp")
    assert not is_image_path("😎")
    assert not is_image_path("🧑‍💻")


@pytest.mark.parametrize("degrees", [(0, 0, 0), (0, 35, 0), (20, 0, 0), (0, 0, 30), (15, -30, 10)])
def test_head_pose(degrees: tuple[float, float, float]) -> None:
    pose = head_pose(landmarks(degrees), SIZE)
    assert pose is not None
    found, translation = pose
    assert np.degrees(np.arccos((np.trace(found.T @ rotation(degrees)) - 1) / 2)) < 2
    assert abs(translation[2] - 500) < 10


def test_texture_fills_a_square() -> None:
    image = np.zeros((60, 200, 4), np.uint8)
    image[10:50, 80:120] = (*YELLOW, 255)  # 40×40, in a wide image.
    out = texture(image)
    assert out.shape == (TEXTURE_SIZE, TEXTURE_SIZE, 4) and out.dtype == np.uint8
    assert out[:, :, 3].min() > 250  # All of it, the drawing.


def test_texture_without_transparency() -> None:
    out = texture(np.full((10, 20, 3), 128, np.uint8))
    assert out.shape == (TEXTURE_SIZE, TEXTURE_SIZE, 4)


def test_transparent_texture() -> None:
    with pytest.raises(ValueError):
        texture(np.zeros((10, 10, 4), np.uint8))


def test_ball_facing_the_camera() -> None:
    frame = np.zeros((SIZE[1], SIZE[0], 3), np.uint8)
    out = draw_ball(frame, texture(disc()), np.eye(3), np.array([320.0, 180.0]), 100)
    assert np.allclose(red_center(out), (320, 180), atol=1.5)
    # Round, yellow, nothing drawn outside.
    assert (out[180, 320 + 90] == frame[180, 320 + 90]).sum() < 3
    assert out[10, 10].sum() == 0 and out[180, 320 + 105].sum() == 0


@pytest.mark.parametrize("degrees", [(0, 40, 0), (0, -40, 0), (30, 0, 0), (-25, 20, 0)])
def test_ball_turns_with_the_head(degrees: tuple[float, float, float]) -> None:
    """The picture's middle is where the head's front faces."""
    frame = np.zeros((SIZE[1], SIZE[0], 3), np.uint8)
    turned = rotation(degrees)
    out = draw_ball(frame, texture(disc()), turned, np.array([320.0, 180.0]), 100)
    front = turned @ (0, 0, -1)
    assert np.allclose(red_center(out), np.array([320, 180]) + 100 * front[:2], atol=3)


def test_ball_rolls_with_the_head() -> None:
    picture = disc(dot=(50, 15))  # At the top.
    frame = np.zeros((SIZE[1], SIZE[0], 3), np.uint8)
    out = draw_ball(frame, texture(picture), rotation((0, 0, 90)), np.array([320.0, 180.0]), 100)
    x, y = red_center(out)
    # Turned a quarter clockwise (as seen): on the right.
    assert x > 380 and abs(y - 180) < 5


def test_ball_out_of_the_frame() -> None:
    frame = np.zeros((SIZE[1], SIZE[0], 3), np.uint8)
    out = draw_ball(frame, texture(disc()), np.eye(3), np.array([-500.0, 180.0]), 100)
    assert out is frame


@pytest.fixture(scope="session")
def models() -> Path:
    cache = Path.home() / ".cache" / "fake-webcam-tests"
    effect_models.ensure(cache, effect_models.YUNET)
    return cache


@pytest.fixture
def smiley(models: Path, tmp_path: Path) -> Smiley:
    path = tmp_path / "smiley.png"
    cv2.imwrite(str(path), disc())
    smiley = Smiley(models)
    smiley.set_smiley(str(path))
    return smiley


def test_smiley_follows_the_head(smiley: Smiley, monkeypatch: pytest.MonkeyPatch) -> None:
    frame = np.full((SIZE[1], SIZE[0], 3), 60, np.uint8)
    dots = []
    for yaw in (-25, 25):
        seen = landmarks((0, yaw, 0))
        monkeypatch.setattr(smiley._detector, "largest", lambda _, seen=seen: seen)
        smiley.reset()
        out = smiley.apply(frame)
        # Over the face: the nose is in the ball.
        nose = seen[2].round().astype(int)
        assert not np.array_equal(out[nose[1], nose[0]], frame[nose[1], nose[0]])
        dots.append(red_center(out))
    # The picture's middle goes where the nose goes.
    assert dots[0][0] - dots[1][0] > 30


def test_smiley_without_a_face(smiley: Smiley, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(smiley._detector, "largest", lambda _: None)
    frame = np.full((SIZE[1], SIZE[0], 3), 60, np.uint8)
    assert np.array_equal(smiley.apply(frame), frame)


def test_unreadable_smiley(models: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Smiley(models).set_smiley(str(tmp_path / "nope.png"))


def test_emoji_picture(tmp_path: Path) -> None:
    """Downloaded once (Noto Emoji), then from the cache."""
    path = emoji_picture(tmp_path, "😎")
    assert path.name == "1f60e.png"
    image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    assert image is not None and image.shape[2] == 4
    assert emoji_picture(tmp_path, "😎") == path


def test_unknown_emoji(tmp_path: Path) -> None:
    with pytest.raises(UnknownSmileyError):
        emoji_picture(tmp_path, "zz")


def test_compositor_smiley(models: Path, tmp_path: Path) -> None:
    path = tmp_path / "smiley.png"
    cv2.imwrite(str(path), disc())
    compositor = Compositor(SIZE, models, gpu=False)
    compositor.set_effects(Effects(smiley=str(path)))
    # No face in a flat frame: as it is.
    frame = np.full((SIZE[1], SIZE[0], 3), 60, np.uint8)
    assert np.array_equal(compositor.apply(frame, person=True), frame)


def test_smiley_setting() -> None:
    assert Effects.from_json(Effects(smiley="😎").to_json()).smiley == "😎"
    assert "smiley" not in Effects().to_json()
