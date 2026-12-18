"""The fake microphone, made of PipeWire modules:

    real microphone ----(loopback)-------------> {name}-mix --(remap)--> {name}-mic
    sounds, music, video -> {name}-sounds --(loopback)--^                "Fake Microphone"
                                          `-(loopback)--> your headphones ("monitor")

`{name}-mix` is a hidden sink where everything is mixed, `{name}-mic` is the
source apps pick as their microphone. What we play goes through `{name}-sounds`
so that you can hear it too (your own voice, you don't). Like the camera, the real microphone is
only forwarded while some app records from the fake one, and never while muted
(nor while a sound plays in "replace" mode): muting closes it.
"""

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import logs
from ..model import Microphone, MicrophoneStatus, Playback, Sound
from . import pulse

log = logs.get(__name__)

SOUND_EXTENSIONS = {".wav", ".flac", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac"}
# How often we look for apps recording from the fake microphone.
POLL_EVERY = 1.0


@dataclass
class _Player:
    playback: Playback
    process: asyncio.subprocess.Process


class FakeMicrophone:
    def __init__(
        self,
        *,
        name: str,
        microphone: str,
        sounds_dir: Path,
        release_after: float,
        monitor: bool = True,
        monitor_sink: str = "",
        on_change: Callable[[], None] = lambda: None,
    ) -> None:
        self.name = name
        self.mix = f"{name}-mix"
        self.source = f"{name}-mic"
        # Where to play sounds, music and video audio.
        self.sounds_sink = f"{name}-sounds"
        self._monitor = monitor
        # Where we hear them; empty means the default output, following it.
        self._monitor_sink = monitor_sink
        self._monitor_module: int | None = None
        self._wanted_microphone = microphone
        self._sounds_dir = sounds_dir
        self._release_after = release_after
        self._on_change = on_change

        self._modules: list[int] = []
        self._source_index: int | None = None
        self._microphone: Microphone | None = None
        self._loopback: int | None = None
        self._consumers = 0
        self._last_consumed = float("-inf")
        self._muted = False
        self._volume = 1.0
        self._players: dict[int, _Player] = {}
        self._next_id = 1
        self._error: str | None = None
        self._lock = asyncio.Lock()
        self._poller: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopping = False

    # --- Lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        await self._unload_leftovers()
        description = "Fake Microphone" + ("" if self.name == "fake-webcam" else f" ({self.name})")
        self._modules.append(
            await pulse.load_module(
                "module-null-sink",
                f"sink_name={self.mix}",
                f'sink_properties=device.description="{description} mix" node.hidden=true',
                "channels=2",
                "rate=48000",
            )
        )
        self._modules.append(
            await pulse.load_module(
                "module-remap-source",
                f"master={self.mix}.monitor",
                f"source_name={self.source}",
                f'source_properties=device.description="{description}"'
                " device.icon_name=audio-input-microphone",
            )
        )
        self._modules.append(
            await pulse.load_module(
                "module-null-sink",
                f"sink_name={self.sounds_sink}",
                f'sink_properties=device.description="{description} sounds" node.hidden=true',
                "channels=2",
                "rate=48000",
            )
        )
        self._modules.append(
            await pulse.load_module(
                "module-loopback",
                f"source={self.sounds_sink}.monitor",
                f"sink={self.mix}",
                "latency_msec=20",
                "source_dont_move=true",
                "sink_dont_move=true",
                f"sink_input_properties=media.name={self.name}-sounds-to-mix",
            )
        )
        if self._monitor:
            await self._open_monitor()
        sources = {s.name: s for s in await pulse.sources()}
        self._source_index = sources[self.source].index
        self._microphone = await self._pick_microphone(self._wanted_microphone)
        self._poller = asyncio.create_task(self._poll())
        log.info(
            "microphone.ready",
            source=self.source,
            source_index=self._source_index,
            real=self._microphone.name if self._microphone else None,
            real_description=self._microphone.description if self._microphone else None,
            monitor=self._monitor_module is not None,
            modules=self._modules,
        )

    async def stop(self) -> None:
        # From now on, nothing opens anything (a player ending would reopen
        # the real microphone, for instance).
        self._stopping = True
        log.info("microphone.stopping", playing=len(self._players), modules=len(self._modules))
        if self._poller is not None:
            self._poller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poller
        for player in list(self._players.values()):
            await self._kill(player)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._close_loopback()
        await self._close_monitor()
        for index in reversed(self._modules):
            with contextlib.suppress(pulse.PulseError):
                await pulse.unload_module(index)
        self._modules.clear()

    async def _unload_leftovers(self) -> None:
        """Modules of ours left by a daemon that didn't stop cleanly."""
        for module in await pulse.modules():
            argument = module.argument
            tokens = set(argument.split())
            if tokens & {
                f"sink_name={self.mix}",
                f"sink_name={self.sounds_sink}",
                f"source_name={self.source}",
                f"sink={self.mix}",
                f"source={self.sounds_sink}.monitor",
            }:
                log.info(
                    "microphone.leftover",
                    index=module.index,
                    module=module.name,
                    arguments=module.argument,
                )
                with contextlib.suppress(pulse.PulseError):
                    await pulse.unload_module(module.index)

    # --- Hearing what we play ----------------------------------------------------

    async def _open_monitor(self) -> None:
        args = [f"sink={self._monitor_sink}"] if self._monitor_sink else []
        self._monitor_module = await pulse.load_module(
            "module-loopback",
            f"source={self.sounds_sink}.monitor",
            *args,
            "latency_msec=20",
            "source_dont_move=true",
            f"sink_input_properties=media.name={self.name}-monitor",
        )

    async def _close_monitor(self) -> None:
        if self._monitor_module is not None:
            with contextlib.suppress(pulse.PulseError):
                await pulse.unload_module(self._monitor_module)
            self._monitor_module = None

    async def set_monitor(self, monitor: bool) -> None:
        log.info("microphone.monitor", on=monitor, to=self._monitor_sink or "default output")
        async with self._lock:
            self._monitor = monitor
            if monitor and self._monitor_module is None:
                await self._open_monitor()
            elif not monitor:
                await self._close_monitor()
        self._on_change()

    # --- Status ----------------------------------------------------------------

    def status(self) -> MicrophoneStatus:
        return MicrophoneStatus(
            source=self.source,
            microphone=self._microphone,
            microphone_open=self._loopback is not None,
            muted=self._muted,
            volume=self._volume,
            monitor=self._monitor_module is not None,
            consumers=self._consumers,
            playing=tuple(p.playback for p in self._players.values()),
            error=self._error,
        )

    # --- The real microphone ---------------------------------------------------

    async def microphones(self) -> list[Microphone]:
        return [
            Microphone(s.name, s.description)
            for s in await pulse.sources()
            if not s.monitor and not s.name.startswith(self.name)
        ]

    async def _pick_microphone(self, name: str) -> Microphone | None:
        sources = {s.name: s for s in await pulse.sources()}
        if name:
            # Any source works, even a monitor (handy for tests).
            if name not in sources:
                log.warning("microphone.not_found", name=name, found=sorted(sources))
                raise LookupError(name)
            return Microphone(name, sources[name].description)
        default = await pulse.default_source()
        if default in sources and not default.startswith(self.name):
            log.info("microphone.picked", name=default, why="the default source")
            return Microphone(default, sources[default].description)
        microphones = await self.microphones()
        picked = microphones[0] if microphones else None
        log.info(
            "microphone.picked",
            name=picked.name if picked else None,
            why="the first one" if picked else "none found",
            default=default,
        )
        return picked

    async def set_microphone(self, name: str) -> None:
        microphone = await self._pick_microphone(name)
        log.info(
            "microphone.selected",
            name=microphone.name if microphone else None,
            previous=self._microphone.name if self._microphone else None,
        )
        async with self._lock:
            self._microphone = microphone
            await self._close_loopback()
            await self._update()
        self._on_change()

    async def set_muted(self, muted: bool) -> None:
        log.info("microphone.muted" if muted else "microphone.unmuted")
        async with self._lock:
            self._muted = muted
            await self._update()
        self._on_change()

    async def set_volume(self, volume: float) -> None:
        log.info("microphone.volume", volume=volume, previous=self._volume)
        async with self._lock:
            self._volume = max(0.0, volume)
            await self._apply_volume()
        self._on_change()

    def _silenced(self) -> bool:
        """Whether the real microphone must not be heard right now."""
        return self._muted or any(p.playback.replace for p in self._players.values())

    async def _apply_volume(self) -> None:
        if self._loopback is None:
            return
        for sink_input in await pulse.sink_inputs():
            if sink_input.get("owner_module") == self._loopback:
                await pulse.set_sink_input_volume(sink_input["index"], self._volume)
                log.debug("microphone.volume.applied", sink_input=sink_input["index"])

    async def _open_loopback(self) -> None:
        assert self._microphone is not None
        # If its source isn't there, a loopback captures from the default
        # source instead: another microphone than the one chosen. Never.
        chosen = {s.name: s.index for s in await pulse.sources()}.get(self._microphone.name)
        if chosen is None:
            self._error = f"Microphone {self._microphone.name} not found"
            log.warning("microphone.missing", name=self._microphone.name)
            return
        log.info(
            "microphone.opening",
            name=self._microphone.name,
            description=self._microphone.description,
            source_index=chosen,
            listeners=self._consumers,
        )
        try:
            self._loopback = await pulse.load_module(
                "module-loopback",
                f"source={self._microphone.name}",
                f"sink={self.mix}",
                # If the source isn't found, don't capture the default one.
                "source_output_properties=node.dont-fallback=true",
                "latency_msec=30",
                "source_dont_move=true",
                "sink_dont_move=true",
                f"sink_input_properties=media.name={self.name}-microphone",
            )
        except pulse.PulseError as e:
            self._error = f"Can't forward microphone {self._microphone.name}: {e}"
            log.warning("microphone.open.failed", name=self._microphone.name, error=str(e))
            return
        captured = await self._loopback_source()
        if captured != chosen:
            await self._close_loopback()
            self._error = (
                f"Microphone {self._microphone.name} went away: not forwarding another one"
            )
            log.warning(
                "microphone.wrong_source",
                name=self._microphone.name,
                expected=chosen,
                captured=captured,
                action="closed, not forwarding another microphone",
            )
            return
        self._error = None
        log.info("microphone.opened", name=self._microphone.name, loopback=self._loopback)
        if self._volume != 1.0:
            # The loopback's stream shows up asynchronously.
            for _ in range(20):
                inputs = await pulse.sink_inputs()
                if any(i.get("owner_module") == self._loopback for i in inputs):
                    break
                await asyncio.sleep(0.05)
            await self._apply_volume()

    async def _loopback_source(self) -> int | None:
        """The index of the source the loopback really captures from."""
        for _ in range(40):  # Its stream shows up asynchronously.
            for output in await pulse.source_outputs():
                if output.get("owner_module") == self._loopback:
                    return output.get("source")
            await asyncio.sleep(0.025)
        return None

    async def _close_loopback(self) -> None:
        if self._loopback is None:
            return
        log.info(
            "microphone.closing",
            loopback=self._loopback,
            listeners=self._consumers,
            muted=self._muted,
            replaced=any(p.playback.replace for p in self._players.values()),
        )
        with contextlib.suppress(pulse.PulseError):
            await pulse.unload_module(self._loopback)
        self._loopback = None

    async def _poll(self) -> None:
        while True:
            try:
                async with self._lock:
                    changed = await self._update()
                if changed:
                    self._on_change()
            except pulse.PulseError as e:
                log.warning("microphone.poll.failed", error=str(e))
            await asyncio.sleep(POLL_EVERY)

    async def _update(self) -> bool:
        """Open or close the real microphone depending on who listens. Under the lock."""
        if self._stopping:
            return False
        now = time.monotonic()
        recording = [
            o
            for o in await pulse.source_outputs()
            if o.get("source") == self._source_index and not pulse.is_level_meter(o)
        ]
        consumers = len(recording)
        changed = consumers != self._consumers
        if changed:
            log.info(
                "microphone.listeners",
                count=consumers,
                previous=self._consumers,
                apps=sorted(_app_name(o) for o in recording),
            )
        self._consumers = consumers
        if consumers:
            self._last_consumed = now
        wanted = (
            self._microphone is not None
            and not self._silenced()
            and (consumers > 0 or now - self._last_consumed < self._release_after)
        )
        if wanted and self._loopback is None and self._error is None:
            await self._open_loopback()
            changed = True
        elif not wanted and self._loopback is not None:
            await self._close_loopback()
            changed = True
        elif not wanted:
            self._error = None  # Try again next time someone listens.
        return changed

    # --- Playing sounds into the microphone --------------------------------------

    async def play(
        self, path: Path, *, volume: float = 1.0, loop: bool = False, replace: bool = False
    ) -> int:
        if not path.is_file():
            raise FileNotFoundError(path)
        playback = Playback(self._next_id, str(path), volume, loop, replace)
        self._next_id += 1
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-re", *(["-stream_loop", "-1"] if loop else []), "-i", str(path),
            "-vn", "-af", f"volume={volume}",
            "-f", "pulse", "-name", self.name, "-device", self.sounds_sink,
            f"{self.name}-play-{playback.id}",
        ]  # fmt: skip
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        log.info(
            "sound.playing",
            id=playback.id,
            path=str(path),
            volume=volume,
            loop=loop,
            replace=replace,
            pid=process.pid,
        )
        player = _Player(playback, process)
        async with self._lock:
            self._players[playback.id] = player
            await self._update()
        task = asyncio.create_task(self._wait(player))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._on_change()
        return playback.id

    async def _wait(self, player: _Player) -> None:
        started = time.monotonic()
        _, stderr = await player.process.communicate()
        code = player.process.returncode
        log.info(
            "sound.ended",
            id=player.playback.id,
            exit_code=code,
            stopped=code == -15,
            seconds=round(time.monotonic() - started, 1),
        )
        if code not in (0, -15) and stderr:
            self._error = f"Can't play {player.playback.path}: {stderr.decode().strip()}"
            log.warning("sound.failed", id=player.playback.id, error=stderr.decode().strip())
        async with self._lock:
            if self._players.pop(player.playback.id, None) is not None:
                await self._update()
        self._on_change()

    async def _kill(self, player: _Player) -> None:
        if player.process.returncode is None:
            player.process.terminate()
            with contextlib.suppress(ProcessLookupError):
                await player.process.wait()

    async def stop_playback(self, playback_id: int | None = None) -> None:
        if playback_id is not None and playback_id not in self._players:
            raise LookupError(playback_id)
        players = (
            [self._players[playback_id]] if playback_id is not None else self._players.values()
        )
        log.info("sound.stopping", id=playback_id or "all", count=len(players))
        for player in list(players):
            await self._kill(player)

    # --- Soundboard --------------------------------------------------------------

    def sounds(self) -> list[Sound]:
        if not self._sounds_dir.is_dir():
            return []
        return [
            Sound(p.stem, str(p))
            for p in sorted(self._sounds_dir.iterdir())
            if p.suffix.lower() in SOUND_EXTENSIONS and p.is_file()
        ]

    async def play_sound(self, name: str, volume: float = 1.0) -> int:
        sound = next((s for s in self.sounds() if s.name == name), None)
        if sound is None:
            log.warning("sound.not_found", name=name, folder=str(self._sounds_dir))
            raise LookupError(name)
        return await self.play(Path(sound.path), volume=volume)


def _app_name(output: dict[str, Any]) -> str:
    """Who records: the app's name (and process id), as PipeWire knows it."""
    properties = output.get("properties") or {}
    name = (
        properties.get("application.name")
        or properties.get("application.process.binary")
        or properties.get("node.name")
        or "?"
    )
    pid = properties.get("application.process.id")
    return f"{name} ({pid})" if pid else name
