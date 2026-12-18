"""The daemon: the video pipeline behind the io.radium226.FakeWebcam Varlink interface."""

import asyncio
import logging
import signal
from collections.abc import AsyncIterator
from importlib.resources import files
from typing import Any

from . import __version__, systemd
from .config import Config, Paths
from .model import Source
from .varlink import Interface, InvalidParameter, Server, ServiceInfo, VarlinkError
from .video.pipeline import NothingToLoopError, Pipeline

log = logging.getLogger(__name__)

INTERFACE = "io.radium226.FakeWebcam"


def interface_description(name: str) -> str:
    return files(__package__).joinpath("interfaces", f"{name}.varlink").read_text()


class FakeWebcamService:
    def __init__(self, pipeline: Pipeline, loop: asyncio.AbstractEventLoop) -> None:
        self._pipeline = pipeline
        self._loop = loop
        self._watchers: set[asyncio.Queue[None]] = set()

    def changed(self) -> None:
        """Called from any thread when the status may have changed."""
        self._loop.call_soon_threadsafe(self._notify)

    def _notify(self) -> None:
        for queue in self._watchers:
            if queue.empty():
                queue.put_nowait(None)

    def interface(self) -> Interface:
        return Interface(
            INTERFACE,
            interface_description(INTERFACE),
            {
                "GetStatus": self.get_status,
                "Watch": self.watch,
                "Show": self.show,
                "ListCameras": self.list_cameras,
                "SetCamera": self.set_camera,
            },
        )

    async def get_status(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"status": self._pipeline.status().to_json()}

    async def watch(self, _: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        self._watchers.add(queue)
        try:
            last = None
            while True:
                status = self._pipeline.status().to_json()
                if status != last:
                    yield {"status": status}
                    last = status
                await queue.get()
        finally:
            self._watchers.discard(queue)

    async def show(self, parameters: dict[str, Any]) -> dict[str, Any]:
        try:
            source = Source.from_json(parameters["source"])
        except (KeyError, TypeError, ValueError) as e:
            raise InvalidParameter("source") from e
        try:
            # Starting a source can spawn ffmpeg or read a file: not on the loop.
            await asyncio.to_thread(self._pipeline.show, source)
        except FileNotFoundError as e:
            raise VarlinkError(f"{INTERFACE}.FileNotFound", {"path": source.path}) from e
        except NothingToLoopError as e:
            raise VarlinkError(f"{INTERFACE}.NothingToLoop") from e
        except ValueError as e:  # e.g. an unreadable image
            raise InvalidParameter("source") from e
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
            raise VarlinkError(f"{INTERFACE}.CameraNotFound", {"path": path}) from e
        return {}


async def run(config: Config, paths: Paths) -> None:
    loop = asyncio.get_running_loop()
    service: FakeWebcamService | None = None
    pipeline = Pipeline(config, on_change=lambda: service.changed() if service else None)
    service = FakeWebcamService(pipeline, loop)
    server = Server(
        ServiceInfo(
            vendor="radium226",
            product="fake-webcam",
            version=__version__,
            url="https://git.sr.ht/~radium226/fake-webcam",
        ),
        [service.interface()],
    )

    sock = systemd.listen_socket()
    if sock is None:
        sock = systemd.bind_socket(paths.socket)
        log.info("Listening on %s", paths.socket)
    else:
        log.info("Listening on the socket passed by systemd")

    pipeline.start()
    serving = asyncio.create_task(server.serve(sock))
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    systemd.notify("READY=1")
    log.info("Writing to %s (%dx%d@%d)", config.device, config.width, config.height, config.fps)

    await stop.wait()
    log.info("Stopping")
    systemd.notify("STOPPING=1")
    serving.cancel()
    await asyncio.to_thread(pipeline.stop)
