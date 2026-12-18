"""A typed client for the daemon, used by the CLI and the tray app."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import TracebackType
from typing import Self

from .model import Camera, Effects, Microphone, MicrophoneStatus, Sound, Source, Status
from .varlink import Client

WEBCAM = "io.radium226.FakeWebcam"
MICROPHONE = "io.radium226.FakeMicrophone"


class MicrophoneClient:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def status(self) -> MicrophoneStatus:
        reply = await self._client.call(f"{MICROPHONE}.GetStatus")
        return MicrophoneStatus.from_json(reply["status"])

    async def watch(self) -> AsyncIterator[MicrophoneStatus]:
        async for reply in self._client.call_more(f"{MICROPHONE}.Watch"):
            if "status" in reply:
                yield MicrophoneStatus.from_json(reply["status"])

    async def microphones(self) -> list[Microphone]:
        reply = await self._client.call(f"{MICROPHONE}.ListMicrophones")
        return [Microphone.from_json(m) for m in reply["microphones"]]

    async def set_microphone(self, name: str) -> None:
        await self._client.call(f"{MICROPHONE}.SetMicrophone", {"name": name})

    async def set_muted(self, muted: bool) -> None:
        await self._client.call(f"{MICROPHONE}.SetMuted", {"muted": muted})

    async def set_volume(self, volume: float) -> None:
        await self._client.call(f"{MICROPHONE}.SetVolume", {"volume": volume})

    async def set_monitor(self, monitor: bool) -> None:
        await self._client.call(f"{MICROPHONE}.SetMonitor", {"monitor": monitor})

    async def play(
        self, path: str, *, volume: float = 1.0, loop: bool = False, replace: bool = False
    ) -> int:
        reply = await self._client.call(
            f"{MICROPHONE}.Play",
            {"path": path, "volume": volume, "loop": loop, "replace": replace},
        )
        return reply["id"]

    async def stop(self, playback_id: int | None = None) -> None:
        await self._client.call(
            f"{MICROPHONE}.Stop", {} if playback_id is None else {"id": playback_id}
        )

    async def sounds(self) -> list[Sound]:
        reply = await self._client.call(f"{MICROPHONE}.ListSounds")
        return [Sound.from_json(s) for s in reply["sounds"]]

    async def play_sound(self, name: str) -> int:
        return (await self._client.call(f"{MICROPHONE}.PlaySound", {"name": name}))["id"]


class FakeWebcamClient:
    def __init__(self, client: Client) -> None:
        self._client = client
        self.microphone = MicrophoneClient(client)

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
        reply = await self._client.call(f"{WEBCAM}.GetStatus")
        return Status.from_json(reply["status"])

    async def watch(self) -> AsyncIterator[Status]:
        async for reply in self._client.call_more(f"{WEBCAM}.Watch"):
            if "status" in reply:
                yield Status.from_json(reply["status"])

    async def show(self, source: Source) -> None:
        await self._client.call(f"{WEBCAM}.Show", {"source": source.to_json()})

    async def cameras(self) -> list[Camera]:
        reply = await self._client.call(f"{WEBCAM}.ListCameras")
        return [Camera.from_json(c) for c in reply["cameras"]]

    async def set_effects(self, effects: Effects) -> None:
        await self._client.call(f"{WEBCAM}.SetEffects", {"effects": effects.to_json()})

    async def set_camera(self, path: str) -> None:
        await self._client.call(f"{WEBCAM}.SetCamera", {"path": path})
