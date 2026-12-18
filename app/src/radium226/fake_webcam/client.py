"""A typed client for the daemon, used by the CLI and the tray app."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import TracebackType
from typing import Self

from .model import Camera, Source, Status
from .varlink import Client

INTERFACE = "io.radium226.FakeWebcam"


class FakeWebcamClient:
    def __init__(self, client: Client) -> None:
        self._client = client

    @classmethod
    async def connect(cls, socket: Path) -> Self:
        return cls(await Client.connect(socket))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._client.close()

    async def status(self) -> Status:
        reply = await self._client.call(f"{INTERFACE}.GetStatus")
        return Status.from_json(reply["status"])

    async def watch(self) -> AsyncIterator[Status]:
        async for reply in self._client.call_more(f"{INTERFACE}.Watch"):
            if "status" in reply:
                yield Status.from_json(reply["status"])

    async def show(self, source: Source) -> None:
        await self._client.call(f"{INTERFACE}.Show", {"source": source.to_json()})

    async def cameras(self) -> list[Camera]:
        reply = await self._client.call(f"{INTERFACE}.ListCameras")
        return [Camera.from_json(c) for c in reply["cameras"]]

    async def set_camera(self, path: str) -> None:
        await self._client.call(f"{INTERFACE}.SetCamera", {"path": path})
