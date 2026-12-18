"""Between Qt and the daemon.

Qt has its own event loop, our Varlink client is asyncio: the bridge runs an
asyncio loop in a thread, watches the daemon (reconnecting when it restarts),
and reports through Qt signals, which Qt delivers in the UI thread.
"""

import asyncio
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from .. import logs
from ..client import FakeWebcamClient
from ..model import Camera, Microphone, MicrophoneStatus, Sound
from ..varlink import VarlinkError

log = logs.get(__name__)

RECONNECT_EVERY = 2.0


class Bridge(QObject):
    # The daemon is reachable (or not anymore).
    connected = Signal(bool)
    # A Status.
    webcam = Signal(object)
    # A MicrophoneStatus, or a str saying why there's no fake microphone.
    microphone = Signal(object)
    cameras = Signal(list)
    microphones = Signal(list)
    sounds = Signal(list)
    # Something the user asked for failed.
    failed = Signal(str)

    def __init__(self, socket: Path) -> None:
        super().__init__()
        self._socket = socket
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="bridge", daemon=True)
        self._stopping = asyncio.Event()

    # --- Lifecycle (UI thread) ---------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._stopping.set)
            self._thread.join(timeout=3)
        # Late actions (sent while stopping) never started: don't leave them dangling.
        for task in asyncio.all_tasks(self._loop):
            task.cancel()

    def _run(self) -> None:
        asyncio.run(self._main(), loop_factory=lambda: self._loop)

    async def _main(self) -> None:
        watching = asyncio.create_task(self._watch_forever())  # noqa: F841 (keep a reference)
        await self._stopping.wait()
        # The watch, and any action still in flight.
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in others:
            task.cancel()
        await asyncio.gather(*others, return_exceptions=True)

    # --- Actions (UI thread) -----------------------------------------------------

    def do(self, action: Callable[[FakeWebcamClient], Awaitable[Any]]) -> Future[Any] | None:
        """Run `action` with a fresh connection; failures go to `failed`."""
        if self._stopping.is_set() or not self._thread.is_alive():
            return None

        async def run() -> Any:
            try:
                async with await FakeWebcamClient.connect(self._socket) as client:
                    return await action(client)
            except VarlinkError as e:
                name = e.error.rpartition(".")[2]
                details = ", ".join(f"{v}" for v in e.parameters.values())
                log.warning("action.failed", error=e.error, parameters=e.parameters)
                self.failed.emit(f"{name}: {details}" if details else name)
            except OSError as e:
                log.warning(
                    "action.failed", error="daemon unreachable", reason=e.strerror or str(e)
                )
                self.failed.emit(f"The daemon isn't running ({e.strerror or e})")

        return asyncio.run_coroutine_threadsafe(run(), self._loop)

    def refresh_lists(self) -> None:
        """Ask again for the cameras, microphones and sounds."""

        async def lists(client: FakeWebcamClient) -> None:
            await self._lists(client)

        self.do(lists)

    # --- Watching (bridge thread) ------------------------------------------------

    async def _lists(self, client: FakeWebcamClient) -> None:
        cameras: list[Camera] = await client.cameras()
        self.cameras.emit(cameras)
        try:
            microphones: list[Microphone] = await client.microphone.microphones()
            sounds: list[Sound] = await client.microphone.sounds()
        except VarlinkError as e:
            log.debug("lists.no_microphone", error=e.error)
            microphones, sounds = [], []
        log.debug(
            "lists.loaded", cameras=len(cameras), microphones=len(microphones), sounds=len(sounds)
        )
        self.microphones.emit(microphones)
        self.sounds.emit(sounds)

    async def _watch_forever(self) -> None:
        connected: bool | None = None
        while True:
            try:
                async with asyncio.TaskGroup() as tasks:
                    webcam = await FakeWebcamClient.connect(self._socket)
                    if connected is not True:
                        connected = True
                        log.info("daemon.connected", socket=str(self._socket))
                        self.connected.emit(True)
                    async with webcam:
                        await self._lists(webcam)
                        tasks.create_task(self._watch_webcam())
                        tasks.create_task(self._watch_microphone())
            except* (OSError, ConnectionError) as group:
                log.debug("daemon.unreachable", errors=[str(e) for e in group.exceptions])
            except* VarlinkError as group:
                log.warning("daemon.unexpected_error", errors=[str(e) for e in group.exceptions])
            if connected is not False:
                connected = False
                log.info("daemon.disconnected", retry_every_s=RECONNECT_EVERY)
                self.connected.emit(False)
            await asyncio.sleep(RECONNECT_EVERY)

    async def _watch_webcam(self) -> None:
        async with await FakeWebcamClient.connect(self._socket) as client:
            async for status in client.watch():
                self.webcam.emit(status)
        raise ConnectionError("The daemon stopped")

    async def _watch_microphone(self) -> None:
        async with await FakeWebcamClient.connect(self._socket) as client:
            try:
                status: MicrophoneStatus
                async for status in client.microphone.watch():
                    self.microphone.emit(status)
            except VarlinkError as e:
                if not e.error.endswith(".Unavailable"):
                    raise
                reason = str(e.parameters.get("reason", "unavailable"))
                log.info("microphone.unavailable", reason=reason)
                self.microphone.emit(reason)
                # It may be starting: look again in a while (by reconnecting).
                await asyncio.sleep(RECONNECT_EVERY * 2)
                raise ConnectionError("Microphone unavailable") from e
