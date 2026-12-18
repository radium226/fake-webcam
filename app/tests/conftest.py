"""The daemon, in a subprocess, writing to the "null" device, without audio.

(test_microphone.py has its own, with audio.)
"""

import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from radium226.fake_webcam.client import FakeWebcamClient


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
