"""The fake microphone, on the real PipeWire, but isolated.

Every PipeWire device here has a unique name. The "real" microphone is the
monitor of a sink of ours, where the tests play a tone: we never open an
actual microphone.
"""

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from radium226.fake_webcam.client import FakeWebcamClient
from radium226.fake_webcam.model import Source, SourceKind
from radium226.fake_webcam.varlink import VarlinkError


def _pipewire() -> bool:
    if shutil.which("pactl") is None:
        return False
    return subprocess.run(["pactl", "info"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _pipewire(), reason="needs PipeWire (or PulseAudio)")

NAME = f"fwtest-{os.getpid()}"
SILENCE = -60.0  # dB


def pactl(*args: str) -> str:
    return subprocess.run(["pactl", *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def ears() -> Iterator[str]:
    """A sink standing for your headphones: never play into the real ones."""
    sink = f"{NAME}-ears"
    module = pactl(
        "load-module", "module-null-sink", f"sink_name={sink}", "sink_properties=node.hidden=true"
    ).strip()
    yield sink
    pactl("unload-module", module)


@pytest.fixture
def real_microphone() -> Iterator[str]:
    """A sink standing for the room: its monitor is our "real" microphone."""
    sink = f"{NAME}-room"
    module = pactl(
        "load-module", "module-null-sink", f"sink_name={sink}", "sink_properties=node.hidden=true"
    ).strip()
    yield sink
    pactl("unload-module", module)


def tone(path: Path, frequency: int, seconds: float) -> Path:
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", f"sine=frequency={frequency}:duration={seconds}", str(path)],
        check=True,
    )  # fmt: skip
    return path


@pytest.fixture
def home(tmp_path: Path, real_microphone: str, ears: str) -> Path:
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    tone(sounds / "beep.wav", 1000, 3)
    (tmp_path / "config.toml").write_text(
        'device = "null"\n'
        'camera = "/nonexistent"\n'
        f'audio_name = "{NAME}"\n'
        f'microphone = "{real_microphone}.monitor"\n'
        f'sounds_dir = "{sounds}"\n'
        "release_after = 0.5\n"
        f'monitor_sink = "{ears}"\n'
    )
    return tmp_path


@contextmanager
def running_daemon(home: Path) -> Iterator[Path]:
    env = {**os.environ, "FAKE_WEBCAM_HOME": str(home)}
    for name in list(env):
        if name.startswith("FAKE_WEBCAM_") and name != "FAKE_WEBCAM_HOME":
            del env[name]  # e.g. FAKE_WEBCAM_AUDIO_NAME, set by mise
    process = subprocess.Popen([sys.executable, "-m", "radium226.fake_webcam", "daemon"], env=env)
    try:
        socket = home / "run" / "fake-webcam.sock"
        deadline = time.monotonic() + 10
        while not socket.exists():
            assert process.poll() is None, "The daemon died"
            assert time.monotonic() < deadline, "The daemon didn't start"
            time.sleep(0.05)
        yield socket
    finally:
        process.terminate()
        assert process.wait(timeout=10) == 0
    # Everything we loaded into PipeWire is gone.
    assert NAME + "-mic" not in pactl("list", "short", "sources")
    modules = pactl("list", "short", "modules")
    assert f"{NAME}-mix" not in modules and f"{NAME}-mic" not in modules


@pytest.fixture
def daemon(home: Path) -> Iterator[Path]:
    with running_daemon(home) as socket:
        yield socket


@pytest.fixture
async def client(daemon: Path) -> AsyncIterator[FakeWebcamClient]:
    async with await FakeWebcamClient.connect(daemon) as client:
        yield client


async def record(seconds: float = 1.5, source: str = f"{NAME}-mic") -> float:
    """Record from the fake microphone (or `source`): its mean volume, in dB."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-f", "pulse", "-i", source, "-t", str(seconds),
        "-af", "volumedetect", "-f", "null", "-",
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    _, stderr = await process.communicate()
    match = re.search(r"mean_volume: (-?[\d.]+|-inf) dB", stderr.decode())
    assert match, stderr.decode()
    return float(match.group(1))


async def speak(room: str, seconds: float) -> asyncio.subprocess.Process:
    """Make noise in the room (heard by the "real" microphone)."""
    return await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-re", "-f", "lavfi",
        "-i", f"sine=frequency=440:duration={seconds}",
        "-f", "pulse", "-device", room, "voice",
    )  # fmt: skip


async def test_status(client: FakeWebcamClient, real_microphone: str) -> None:
    status = await client.microphone.status()
    assert status.source == f"{NAME}-mic"
    assert status.microphone is not None
    assert status.microphone.name == f"{real_microphone}.monitor"
    # Nobody listens: the real microphone is closed.
    assert (status.microphone_open, status.consumers, status.playing) == (False, 0, ())


async def test_silent_by_default(client: FakeWebcamClient) -> None:
    assert await record() < SILENCE


async def test_soundboard(client: FakeWebcamClient) -> None:
    assert [s.name for s in await client.microphone.sounds()] == ["beep"]
    await client.microphone.play_sound("beep")
    assert len((await client.microphone.status()).playing) == 1
    assert await record() > SILENCE
    with pytest.raises(VarlinkError) as e:
        await client.microphone.play_sound("nope")
    assert e.value.error.endswith(".SoundNotFound")


async def test_stop(client: FakeWebcamClient, tmp_path: Path) -> None:
    playback = await client.microphone.play(str(tone(tmp_path / "t.wav", 500, 2)), loop=True)
    await client.microphone.stop(playback)
    await asyncio.sleep(0.3)
    assert (await client.microphone.status()).playing == ()
    assert await record() < SILENCE


async def test_forwards_the_real_microphone(client: FakeWebcamClient, real_microphone: str) -> None:
    voice = await speak(real_microphone, 6)
    try:
        # Recording makes the daemon open the real microphone (within ~1s).
        recording = asyncio.create_task(record(3))
        await asyncio.sleep(2)
        status = await client.microphone.status()
        assert status.microphone_open and status.consumers == 1
        assert await recording > SILENCE

        await client.microphone.set_muted(True)
        assert await record(1.5) < SILENCE
    finally:
        voice.terminate()
        await voice.wait()


@pytest.fixture
def video(tmp_path: Path) -> Path:
    """A video with sound."""
    path = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=5:size=320x240",
         "-f", "lavfi", "-i", "sine=frequency=700:duration=5", "-shortest",
         "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )  # fmt: skip
    return path


async def test_video_sound_goes_to_the_microphone(client: FakeWebcamClient, video: Path) -> None:
    await client.show(Source(SourceKind.VIDEO, path=str(video)))
    assert await record() > SILENCE
    await client.show(Source(SourceKind.VIDEO, path=str(video), audio=False))
    await asyncio.sleep(0.5)
    assert await record() < SILENCE


async def test_replace_closes_the_real_microphone(
    client: FakeWebcamClient, real_microphone: str, tmp_path: Path
) -> None:
    voice = await speak(real_microphone, 8)
    try:
        recording = asyncio.create_task(record(4))
        await asyncio.sleep(1.5)
        assert (await client.microphone.status()).microphone_open
        await client.microphone.play(str(tone(tmp_path / "t.wav", 500, 5)), replace=True)
        status = await client.microphone.status()
        assert not status.microphone_open
        await recording
    finally:
        voice.terminate()
        await voice.wait()


def test_cleans_up_after_a_crash(home: Path) -> None:
    """Devices left by a daemon that died are removed by the next one."""
    pactl(
        "load-module", "module-null-sink", f"sink_name={NAME}-mix",
        "sink_properties=node.hidden=true",
    )  # fmt: skip
    with running_daemon(home) as socket:

        async def wait_for_the_microphone() -> None:
            async with await FakeWebcamClient.connect(socket) as client:
                await client.microphone.status()

        asyncio.run(wait_for_the_microphone())
        modules = pactl("list", "short", "modules")
        # Only the daemon's own (PipeWire may give it the leftover's index back).
        assert modules.count(f"sink_name={NAME}-mix") == 1
        assert f'description="Fake Microphone ({NAME}) mix"' in modules


async def test_you_hear_what_plays(client: FakeWebcamClient, ears: str, tmp_path: Path) -> None:
    assert (await client.microphone.status()).monitor
    # Looped: it must outlive all the recordings below.
    await client.microphone.play(str(tone(tmp_path / "t.wav", 600, 1)), loop=True)
    assert await record(source=f"{ears}.monitor") > SILENCE

    await client.microphone.set_monitor(False)
    assert not (await client.microphone.status()).monitor
    assert await record(1, source=f"{ears}.monitor") < SILENCE
    # The fake microphone still gets it.
    assert await record(1) > SILENCE


async def test_you_dont_hear_yourself(
    client: FakeWebcamClient, real_microphone: str, ears: str
) -> None:
    voice = await speak(real_microphone, 4)
    try:
        recording = asyncio.create_task(record(3))  # someone listens: the mic opens
        await asyncio.sleep(1.5)
        assert await record(1, source=f"{ears}.monitor") < SILENCE
        assert await recording > SILENCE
    finally:
        voice.terminate()
        await voice.wait()


def test_level_meters_are_not_consumers() -> None:
    from radium226.fake_webcam.audio.pulse import is_level_meter

    pavucontrol = {"properties": {"media.name": "Peak detect", "stream.monitor": "true"}}
    peaks = {"properties": {"resample.peaks": "true"}}
    meet = {"properties": {"application.name": "Firefox", "media.name": "AudioStream"}}
    assert is_level_meter(pavucontrol) and is_level_meter(peaks)
    assert not is_level_meter(meet) and not is_level_meter({})
