"""The fake microphone, on the real PipeWire, but isolated.

Every PipeWire device here has a unique name. The "real" microphone is the
monitor of a sink of ours, where the tests play a tone: we never open an
actual microphone.
"""

import asyncio
import contextlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest
from conftest import daemon_env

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


def null_sink(name: str) -> str:
    """A sink of ours, once PipeWire really has it (load-module returns before).

    Else, what plays into it fails, and what records its monitor records the
    default source instead: the actual microphone.
    """
    module = pactl(
        "load-module", "module-null-sink", f"sink_name={name}", "sink_properties=node.hidden=true"
    ).strip()
    deadline = time.monotonic() + 5
    while f"{name}.monitor" not in pactl("list", "short", "sources").split():
        assert time.monotonic() < deadline, f"No sink {name}"
        time.sleep(0.05)
    return module


@pytest.fixture
def ears() -> Iterator[str]:
    """A sink standing for your headphones: never play into the real ones."""
    sink = f"{NAME}-ears"
    module = null_sink(sink)
    yield sink
    pactl("unload-module", module)


@pytest.fixture
def real_microphone() -> Iterator[str]:
    """A sink standing for the room: its monitor is our "real" microphone."""
    sink = f"{NAME}-room"
    module = null_sink(sink)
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
    env = daemon_env(home)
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


# PipeWire streams that never fall back to the default device (the actual
# microphone, the actual headphones) when theirs isn't found (yet).
NO_FALLBACK = "{ node.dont-fallback = true node.dont-reconnect = true }"
RATE = 16000
SKIP = 0.25  # Seconds


def _target(source: str) -> list[str]:
    if source.endswith(".monitor"):  # A sink's monitor: capture the sink.
        sink = source.removesuffix(".monitor")
        return [f"--target={sink}", "-P", NO_FALLBACK.replace("}", "stream.capture.sink = true }")]
    return [f"--target={source}", "-P", NO_FALLBACK]


async def record(seconds: float = 1.5, source: str = f"{NAME}-mic") -> float:
    """Record from the fake microphone (or `source`): its level, in dB.

    Never from another source: if it's not there, the recording is empty. An
    empty recording (connected too late) is tried again, a few times.
    """
    for attempt in range(3):
        try:
            return await _record(seconds, source)
        except _Empty:
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


class _Empty(AssertionError):
    pass


async def _record(seconds: float, source: str) -> float:
    deadline = time.monotonic() + 10
    while source not in pactl("list", "short", "sources").split():
        assert time.monotonic() < deadline, f"No source {source}"
        await asyncio.sleep(0.1)
    process = await asyncio.create_subprocess_exec(
        "pw-record", *_target(source), "--rate", str(RATE), "--channels", "1",
        "--format", "s16", "--raw", "-",
        stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    assert process.stdout is not None
    chunks: list[bytes] = []

    async def read() -> None:
        assert process.stdout is not None
        while chunk := await process.stdout.read(4096):
            chunks.append(chunk)

    reading = asyncio.create_task(read())
    await asyncio.sleep(seconds)
    process.terminate()
    await process.wait()
    await reading
    samples = np.frombuffer(b"".join(chunks), np.int16).astype(np.float32) / 32768
    # A recording starts with a buffer of stale data (a click): skip it.
    samples = samples[int(SKIP * RATE) :]
    # pw-record takes about half a second to start.
    if len(samples) < 0.1 * seconds * RATE:
        raise _Empty(f"Recorded nothing from {source}")
    # Its level: what most of it sounds like (3/4 of its 0.1 s chunks), so that
    # one glitch (a pop when the graph changes, rare) doesn't count as sound.
    chunk = RATE // 10
    chunks = samples[: len(samples) // chunk * chunk].reshape(-1, chunk)
    rms = np.sqrt((chunks**2).mean(axis=1))
    level = float(np.percentile(rms, 75))
    return 20 * math.log10(level) if level > 0 else -math.inf


async def speak(room: str, seconds: float) -> asyncio.subprocess.Process:
    """Make noise in the room (heard by the "real" microphone)."""
    voice = tone(Path(tempfile.mkdtemp(prefix="fwtest-")) / "voice.wav", 440, seconds)
    return await asyncio.create_subprocess_exec(
        "pw-play", f"--target={room}", "-P", NO_FALLBACK, str(voice)
    )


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
        with contextlib.suppress(ProcessLookupError):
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
    assert await record(3) > SILENCE  # The video's sound takes a second to start.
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
        with contextlib.suppress(ProcessLookupError):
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
        with contextlib.suppress(ProcessLookupError):
            voice.terminate()
        await voice.wait()


def test_level_meters_are_not_consumers() -> None:
    from radium226.fake_webcam.audio.pulse import is_level_meter

    pavucontrol = {"properties": {"media.name": "Peak detect", "stream.monitor": "true"}}
    peaks = {"properties": {"resample.peaks": "true"}}
    meet = {"properties": {"application.name": "Firefox", "media.name": "AudioStream"}}
    assert is_level_meter(pavucontrol) and is_level_meter(peaks)
    assert not is_level_meter(meet) and not is_level_meter({})


async def test_never_forwards_another_microphone(home: Path) -> None:
    """The chosen microphone went away (unplugged): PipeWire would fall back
    to the default one (the actual microphone). Nothing is forwarded instead."""
    desk = f"{NAME}-desk"
    module = null_sink(desk)
    config = home / "config.toml"
    config.write_text(
        re.sub(r'microphone = ".*"', f'microphone = "{desk}.monitor"', config.read_text())
    )
    try:
        with running_daemon(home) as socket:
            async with await FakeWebcamClient.connect(socket) as client:
                await client.microphone.status()  # Started.
                pactl("unload-module", module)
                module = None
                recording = asyncio.create_task(record(2))  # Someone listens.
                await asyncio.sleep(1.5)
                status = await client.microphone.status()
                assert not status.microphone_open
                assert status.error is not None
                assert await recording < SILENCE
    finally:
        if module is not None:
            pactl("unload-module", module)
