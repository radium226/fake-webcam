"""The real daemon, in a subprocess, writing to the "null" device."""

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import cv2
import numpy as np
import pytest

from radium226.fake_webcam.client import FakeWebcamClient
from radium226.fake_webcam.model import Source, SourceKind
from radium226.fake_webcam.varlink import VarlinkError


@pytest.fixture
def home(tmp_path: Path) -> Path:
    # A camera that doesn't exist: tests must never turn on a real one.
    (tmp_path / "config.toml").write_text(
        'device = "null"\ncamera = "/nonexistent"\naudio = false\n'
    )
    return tmp_path


@pytest.fixture
def daemon(home: Path) -> Iterator[Path]:
    env = {**os.environ, "FAKE_WEBCAM_HOME": str(home)}
    process = subprocess.Popen([sys.executable, "-m", "radium226.fake_webcam", "daemon"], env=env)
    socket = home / "run" / "fake-webcam.sock"
    deadline = time.monotonic() + 10
    while not socket.exists():
        assert process.poll() is None, "The daemon died"
        assert time.monotonic() < deadline, "The daemon didn't start"
        time.sleep(0.05)
    yield socket
    process.terminate()
    assert process.wait(timeout=10) == 0


@pytest.fixture
async def client(daemon: Path) -> AsyncIterator[FakeWebcamClient]:
    async with await FakeWebcamClient.connect(daemon) as client:
        yield client


@pytest.fixture
def image(tmp_path: Path) -> Path:
    path = tmp_path / "image.png"
    cv2.imwrite(str(path), np.full((100, 200, 3), 255, np.uint8))
    return path


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240",
         "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )  # fmt: skip
    return path


async def test_status(client: FakeWebcamClient) -> None:
    status = await client.status()
    assert status.source == Source(SourceKind.CAMERA)
    assert status.device == "null"
    assert (status.width, status.height, status.fps) == (1280, 720, 30)


async def test_show_image(client: FakeWebcamClient, image: Path) -> None:
    await client.show(Source(SourceKind.IMAGE, path=str(image)))
    assert (await client.status()).source.kind == SourceKind.IMAGE


async def test_show_missing_file(client: FakeWebcamClient, tmp_path: Path) -> None:
    with pytest.raises(VarlinkError) as e:
        await client.show(Source(SourceKind.IMAGE, path=str(tmp_path / "nope.png")))
    assert e.value.error == "io.radium226.FakeWebcam.FileNotFound"


async def test_nothing_to_loop(client: FakeWebcamClient) -> None:
    with pytest.raises(VarlinkError) as e:
        await client.show(Source(SourceKind.LOOP, seconds=2))
    assert e.value.error == "io.radium226.FakeWebcam.NothingToLoop"


async def test_freeze(client: FakeWebcamClient, image: Path) -> None:
    await client.show(Source(SourceKind.IMAGE, path=str(image)))
    await asyncio.sleep(0.2)
    await client.show(Source(SourceKind.FREEZE))
    assert (await client.status()).source.kind == SourceKind.FREEZE


async def test_video_once_goes_back_to_camera(daemon: Path, video: Path) -> None:
    async with await FakeWebcamClient.connect(daemon) as control:
        await control.show(Source(SourceKind.VIDEO, path=str(video), once=True))
    async with await FakeWebcamClient.connect(daemon) as watcher:
        kinds = []
        async with asyncio.timeout(10):
            async for status in watcher.watch():
                kinds.append(status.source.kind)
                if status.source.kind == SourceKind.CAMERA:
                    break
        assert kinds[0] == SourceKind.VIDEO
        assert kinds[-1] == SourceKind.CAMERA
