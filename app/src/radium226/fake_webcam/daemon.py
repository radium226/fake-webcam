"""The daemon: the video pipeline and the fake microphone, behind two Varlink interfaces."""

import asyncio
import contextlib
import dataclasses
import json
import os
import signal
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

from . import __version__, logs, systemd
from .audio import pulse
from .audio.microphone import FakeMicrophone
from .config import Config, Paths
from .effects.compositor import (
    Compositor,
    DownloadError,
    EffectsUnavailable,
    NoFaceError,
    UnknownSmileyError,
)
from .effects.smiley import is_image_path
from .model import Effects, Source
from .varlink import Interface, InvalidParameter, Server, ServiceInfo, VarlinkError
from .video.pipeline import VIRTUAL_DEVICES, NothingToLoopError, Pipeline

log = logs.get(__name__)

WEBCAM = "io.radium226.FakeWebcam"
MICROPHONE = "io.radium226.FakeMicrophone"
MICROPHONE_START_TIMEOUT = 10.0


def interface_description(name: str) -> str:
    return files(__package__).joinpath("interfaces", f"{name}.varlink").read_text()


class Notifier:
    """Lets Watch() calls wait for changes, which can come from any thread."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._queues: set[asyncio.Queue[None]] = set()

    def changed(self) -> None:
        self._loop.call_soon_threadsafe(self._notify)

    def _notify(self) -> None:
        for queue in self._queues:
            if queue.empty():
                queue.put_nowait(None)

    async def watch(self, status: Callable[[], dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        """`status()` now, then again each time it changes."""
        log.debug("watch.started", watchers=len(self._queues) + 1)
        queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        self._queues.add(queue)
        try:
            last = None
            while True:
                current = status()
                if current != last:
                    yield {"status": current}
                    last = current
                await queue.get()
        finally:
            self._queues.discard(queue)
            log.debug("watch.ended", watchers=len(self._queues))


class FakeWebcamService:
    def __init__(self, pipeline: Pipeline, notifier: Notifier, effects_file: Path) -> None:
        self._pipeline = pipeline
        self._notifier = notifier
        self._effects_file = effects_file

    def interface(self) -> Interface:
        return Interface(
            WEBCAM,
            interface_description(WEBCAM),
            {
                "GetStatus": self.get_status,
                "Watch": self.watch,
                "Show": self.show,
                "ListCameras": self.list_cameras,
                "SetCamera": self.set_camera,
                "SetEffects": self.set_effects,
            },
        )

    async def get_status(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"status": self._pipeline.status().to_json()}

    async def watch(self, _: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        async for reply in self._notifier.watch(lambda: self._pipeline.status().to_json()):
            yield reply

    async def show(self, parameters: dict[str, Any]) -> dict[str, Any]:
        try:
            source = Source.from_json(parameters["source"])
        except (KeyError, TypeError, ValueError) as e:
            raise InvalidParameter("source") from e
        try:
            # Starting a source can spawn ffmpeg or read a file: not on the loop.
            await asyncio.to_thread(self._pipeline.show, source)
        except FileNotFoundError as e:
            raise VarlinkError(f"{WEBCAM}.FileNotFound", {"path": source.path}) from e
        except NothingToLoopError as e:
            raise VarlinkError(f"{WEBCAM}.NothingToLoop") from e
        except ValueError as e:  # e.g. an unreadable image
            raise InvalidParameter("source") from e
        return {}

    async def set_effects(self, parameters: dict[str, Any]) -> dict[str, Any]:
        try:
            effects = Effects.from_json(parameters["effects"])
        except (KeyError, TypeError, ValueError) as e:
            raise InvalidParameter("effects") from e
        try:
            # Can download the segmentation model, the first time.
            await off_loop(self._pipeline.set_effects, effects)
        except EffectsUnavailable as e:
            raise VarlinkError(f"{WEBCAM}.EffectsUnavailable", {"reason": str(e)}) from e
        except NoFaceError as e:
            raise VarlinkError(f"{WEBCAM}.NoFaceInPhoto", {"path": e.path}) from e
        except UnknownSmileyError as e:
            raise VarlinkError(f"{WEBCAM}.UnknownSmiley", {"smiley": e.smiley}) from e
        except DownloadError as e:
            raise VarlinkError(
                f"{WEBCAM}.DownloadFailed", {"url": e.url, "reason": e.reason}
            ) from e
        except ValueError as e:
            smiley = effects.smiley if effects.smiley and is_image_path(effects.smiley) else None
            unreadable = [effects.background_image, effects.background_video, effects.face, smiley]
            path = next((p for p in unreadable if p and not Path(p).expanduser().is_file()), None)
            raise VarlinkError(f"{WEBCAM}.FileNotFound", {"path": path or str(e)}) from e
        save_effects(self._effects_file, effects)
        log.info("effects.saved", path=str(self._effects_file))
        return {}

    async def list_cameras(self, _: dict[str, Any]) -> dict[str, Any]:
        cameras = await asyncio.to_thread(self._pipeline.cameras)
        return {"cameras": [c.to_json() for c in cameras]}

    async def set_camera(self, parameters: dict[str, Any]) -> dict[str, Any]:
        path = parameters.get("path")
        if not isinstance(path, str):
            raise InvalidParameter("path")
        try:
            await asyncio.to_thread(self._pipeline.set_camera, path)
        except LookupError as e:
            raise VarlinkError(f"{WEBCAM}.CameraNotFound", {"path": path}) from e
        return {}


class FakeMicrophoneService:
    def __init__(
        self,
        microphone: FakeMicrophone | None,
        unavailable: str,
        notifier: Notifier,
        sound_volume: float,
    ) -> None:
        self._microphone = microphone
        self._unavailable = unavailable
        self._notifier = notifier
        self._sound_volume = sound_volume
        self._attached = asyncio.Event()

    def interface(self) -> Interface:
        return Interface(
            MICROPHONE,
            interface_description(MICROPHONE),
            {
                "GetStatus": self.get_status,
                "Watch": self.watch,
                "ListMicrophones": self.list_microphones,
                "SetMicrophone": self.set_microphone,
                "SetMuted": self.set_muted,
                "SetVolume": self.set_volume,
                "SetMonitor": self.set_monitor,
                "Play": self.play,
                "Stop": self.stop,
                "ListSounds": self.list_sounds,
                "PlaySound": self.play_sound,
            },
        )

    def attach(self, microphone: FakeMicrophone | None, unavailable: str) -> None:
        """The fake microphone starts after the daemon is ready."""
        self._microphone, self._unavailable = microphone, unavailable
        self._attached.set()

    async def _mic(self) -> FakeMicrophone:
        # Calls made while the microphone starts wait for it.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._attached.wait(), MICROPHONE_START_TIMEOUT)
        if self._microphone is None:
            raise VarlinkError(f"{MICROPHONE}.Unavailable", {"reason": self._unavailable})
        return self._microphone

    async def get_status(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"status": (await self._mic()).status().to_json()}

    async def watch(self, _: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        mic = await self._mic()
        async for reply in self._notifier.watch(lambda: mic.status().to_json()):
            yield reply

    async def list_microphones(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"microphones": [m.to_json() for m in await (await self._mic()).microphones()]}

    async def set_microphone(self, parameters: dict[str, Any]) -> dict[str, Any]:
        name = _get(parameters, "name", str)
        try:
            await (await self._mic()).set_microphone(name)
        except LookupError as e:
            raise VarlinkError(f"{MICROPHONE}.MicrophoneNotFound", {"name": name}) from e
        return {}

    async def set_muted(self, parameters: dict[str, Any]) -> dict[str, Any]:
        await (await self._mic()).set_muted(_get(parameters, "muted", bool))
        return {}

    async def set_volume(self, parameters: dict[str, Any]) -> dict[str, Any]:
        await (await self._mic()).set_volume(float(_get(parameters, "volume", (int, float))))
        return {}

    async def set_monitor(self, parameters: dict[str, Any]) -> dict[str, Any]:
        await (await self._mic()).set_monitor(_get(parameters, "monitor", bool))
        return {}

    async def play(self, parameters: dict[str, Any]) -> dict[str, Any]:
        path = _get(parameters, "path", str)
        try:
            playback_id = await (await self._mic()).play(
                Path(path).expanduser(),
                volume=float(v) if (v := parameters.get("volume")) is not None else 1.0,
                loop=bool(parameters.get("loop")),
                replace=bool(parameters.get("replace")),
            )
        except FileNotFoundError as e:
            raise VarlinkError(f"{MICROPHONE}.FileNotFound", {"path": path}) from e
        return {"id": playback_id}

    async def stop(self, parameters: dict[str, Any]) -> dict[str, Any]:
        playback_id = parameters.get("id")
        try:
            await (await self._mic()).stop_playback(playback_id)
        except LookupError as e:
            raise VarlinkError(f"{MICROPHONE}.PlaybackNotFound", {"id": playback_id}) from e
        return {}

    async def list_sounds(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"sounds": [s.to_json() for s in (await self._mic()).sounds()]}

    async def play_sound(self, parameters: dict[str, Any]) -> dict[str, Any]:
        name = _get(parameters, "name", str)
        try:
            return {"id": await (await self._mic()).play_sound(name, self._sound_volume)}
        except LookupError as e:
            raise VarlinkError(f"{MICROPHONE}.SoundNotFound", {"name": name}) from e


def _get(parameters: dict[str, Any], name: str, kind: type | tuple[type, ...]) -> Any:
    value = parameters.get(name)
    if not isinstance(value, kind):
        raise InvalidParameter(name)
    return value


async def _start_microphone(
    config: Config, paths: Paths, notifier: Notifier
) -> tuple[FakeMicrophone | None, str]:
    if not config.audio:
        return None, "Disabled in the configuration (audio = false)"
    microphone = FakeMicrophone(
        name=config.audio_name,
        microphone=config.microphone,
        sounds_dir=Path(config.sounds_dir).expanduser()
        if config.sounds_dir
        else paths.data_dir / "sounds",
        release_after=config.release_after,
        monitor=config.monitor,
        monitor_sink=config.monitor_sink,
        on_change=notifier.changed,
    )
    try:
        with logs.timed(log, "microphone.started", name=config.audio_name):
            await microphone.start()
    except (pulse.PulseError, OSError, LookupError) as e:
        log.warning("microphone.unavailable", reason=str(e))
        await microphone.stop()
        return None, str(e)
    return microphone, ""


WIREPLUMBER_HINT = (
    "PipeWire doesn't see {device} as a camera (WirePlumber looked at it before we wrote "
    "to it), so Firefox and others can't use it: run `systemctl --user restart wireplumber`"
)
CHECK_VISIBLE_EVERY = 10.0
FIX_WIREPLUMBER_EVERY = 60.0


async def _pipewire_cameras() -> set[str] | None:
    """The V4L2 devices PipeWire offers as cameras, or None if we can't tell."""
    try:
        process = await asyncio.create_subprocess_exec(
            "pw-dump", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except FileNotFoundError:
        log.debug("pipewire.check.skipped", reason="no pw-dump")
        return None
    stdout, _ = await process.communicate()
    if process.returncode != 0:
        return None
    paths = set()
    for item in json.loads(stdout or b"[]"):
        props = (item.get("info") or {}).get("props") or {}
        if props.get("media.class") == "Video/Source" and props.get("api.v4l2.path"):
            paths.add(props["api.v4l2.path"])
    return paths


async def restart_wireplumber() -> None:
    process = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "restart", "wireplumber.service"
    )
    with logs.timed(log, "wireplumber.restarted"):
        code = await process.wait()
    if code != 0:
        log.warning("wireplumber.restart.failed", exit_code=code)


async def _check_visible(
    pipeline: Pipeline,
    device: str,
    *,
    fix: Callable[[], Awaitable[None]] | None = None,
    cameras: Callable[[], Awaitable[set[str] | None]] = _pipewire_cameras,
    every: float = CHECK_VISIBLE_EVERY,
    fix_every: float = FIX_WIREPLUMBER_EVERY,
) -> None:
    """Warn when WirePlumber missed the fake webcam (see the systemd unit).

    With `fix` (dev mode), restart WirePlumber instead: it looks again, and
    now that we write to the device, sees a camera. At most every `fix_every`
    seconds, in case that doesn't help.
    """
    last_fix = float("-inf")
    while True:
        found = await cameras()
        if found is not None:
            visible = device in found
            log.debug("pipewire.cameras", visible=visible, cameras=sorted(found))
            now = time.monotonic()
            if not visible and fix is not None and now - last_fix >= fix_every:
                log.info("pipewire.camera.missing", device=device, fix="restarting wireplumber")
                last_fix = now
                await fix()
                await asyncio.sleep(min(every, 2.0))  # Give it time to look, then check.
                continue
            # Logged by the pipeline when the warning comes or goes, not every check.
            pipeline.set_warning(None if visible else WIREPLUMBER_HINT.format(device=device))
        await asyncio.sleep(every)


async def off_loop[T](function: Callable[..., T], *args: object) -> T:
    """Like asyncio.to_thread, but the daemon doesn't wait for it to stop.

    For what can take long (downloading a model on a slow network): with
    asyncio.to_thread, stopping waits for it.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def settle(result: T | None, error: BaseException | None) -> None:
        if future.done():  # Cancelled meanwhile.
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def run() -> None:
        try:
            outcome: tuple[T | None, BaseException | None] = (function(*args), None)
        except BaseException as e:
            outcome = (None, e)
        try:
            loop.call_soon_threadsafe(settle, *outcome)
        except RuntimeError:  # The loop is closed: the daemon stopped.
            pass

    threading.Thread(
        target=run, name=getattr(function, "__name__", "off-loop"), daemon=True
    ).start()
    return await future


def save_effects(path: Path, effects: Effects) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(effects.to_json()))


async def _restore_effects(pipeline: Pipeline, path: Path) -> None:
    if not path.exists():
        log.debug("effects.restore.skipped", reason="none saved")
        return
    try:
        effects = Effects.from_json(json.loads(path.read_text()))
        log.info("effects.restoring", **effects.to_json())
        with logs.timed(log, "effects.restored"):
            await off_loop(pipeline.set_effects, effects)
    except (ValueError, EffectsUnavailable) as e:
        log.warning("effects.restore.failed", reason=str(e))


async def run(config: Config, paths: Paths) -> None:
    started = time.monotonic()
    log.info(
        "daemon.starting",
        version=__version__,
        pid=os.getpid(),
        config=str(paths.config_file),
        **{k: v for k, v in dataclasses.asdict(config).items() if v not in ("", None)},
    )
    loop = asyncio.get_running_loop()
    notifier = Notifier(loop)
    pipeline = Pipeline(config, on_change=notifier.changed)
    pipeline.compositor = Compositor(
        (config.width, config.height),
        paths.data_dir / "models",
        gpu=config.gpu,
        fps=config.fps,
        hwaccel=config.hwaccel,
        videos_dir=paths.data_dir / "videos",
    )
    pipeline.compositor.on_change = notifier.changed
    effects_file = paths.data_dir / "effects.json"
    microphone_service = FakeMicrophoneService(None, "Starting", notifier, config.sound_volume)

    server = Server(
        ServiceInfo(
            vendor="radium226",
            product="fake-webcam",
            version=__version__,
            url="https://git.sr.ht/~radium226/fake-webcam",
        ),
        [
            FakeWebcamService(pipeline, notifier, effects_file).interface(),
            microphone_service.interface(),
        ],
    )

    sock = systemd.listen_socket()
    if sock is None:
        sock = systemd.bind_socket(paths.socket)
        log.info("socket.bound", path=str(paths.socket))
    else:
        log.info("socket.inherited", source="systemd")

    pipeline.start()
    serving = asyncio.create_task(server.serve(sock))
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    # Ready once the device has a writer: WirePlumber (ordered after us) then
    # sees a camera, not an output-only device.
    if not await asyncio.to_thread(pipeline.first_frame.wait, 5):
        log.warning("device.no_frame_yet", device=config.device, waited_s=5)
    systemd.notify("READY=1")
    log.info("daemon.ready", ms=round((time.monotonic() - started) * 1000))

    restoring = asyncio.create_task(_restore_effects(pipeline, effects_file))
    microphone, unavailable = await _start_microphone(config, paths, notifier)
    microphone_service.attach(microphone, unavailable)
    if microphone is not None:
        pipeline.audio_sink = microphone.sounds_sink
    notifier.changed()
    log.info(
        "daemon.started",
        microphone=microphone.source if microphone else None,
        microphone_unavailable=unavailable or None,
        ms=round((time.monotonic() - started) * 1000),
    )

    checking = None
    if config.device not in VIRTUAL_DEVICES:
        fix = restart_wireplumber if config.fix_wireplumber else None
        checking = asyncio.create_task(_check_visible(pipeline, config.device, fix=fix))

    await stop.wait()
    stopping = time.monotonic()
    log.info("daemon.stopping", uptime_s=round(stopping - started))
    systemd.notify("STOPPING=1")
    serving.cancel()
    restoring.cancel()
    if checking is not None:
        checking.cancel()
    with logs.timed(log, "pipeline.stopped"):
        await asyncio.to_thread(pipeline.stop)
    if microphone is not None:
        with logs.timed(log, "microphone.stopped"):
            await microphone.stop()
    log.info("daemon.stopped", ms=round((time.monotonic() - stopping) * 1000))
