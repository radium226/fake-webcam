"""What the daemon and its clients talk about, and its JSON (Varlink) form.

Mirrors the types of the io.radium226.FakeWebcam interface.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Self


class SourceKind(StrEnum):
    CAMERA = "camera"
    FREEZE = "freeze"
    LOOP = "loop"
    VIDEO = "video"
    IMAGE = "image"


@dataclass(frozen=True)
class Source:
    kind: SourceKind
    path: str | None = None
    seconds: float | None = None
    once: bool = False
    # Play the video's sound into the fake microphone.
    audio: bool = True

    def __post_init__(self) -> None:
        if self.kind in (SourceKind.VIDEO, SourceKind.IMAGE) and not self.path:
            raise ValueError(f"A {self.kind} source needs a path")
        if self.kind == SourceKind.LOOP and self.seconds is not None and self.seconds <= 0:
            raise ValueError("A loop needs a positive duration")

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind.value}
        if self.path is not None:
            data["path"] = self.path
        if self.seconds is not None:
            data["seconds"] = self.seconds
        if self.once:
            data["once"] = True
        if not self.audio:
            data["audio"] = False
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        seconds = data.get("seconds")
        return cls(
            kind=SourceKind(data["kind"]),
            path=data.get("path"),
            seconds=float(seconds) if seconds is not None else None,
            once=bool(data.get("once", False)),
            audio=bool(data.get("audio", True)),
        )


@dataclass(frozen=True)
class Camera:
    path: str
    name: str

    def to_json(self) -> dict[str, Any]:
        return {"path": self.path, "name": self.name}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        return cls(path=data["path"], name=data["name"])


@dataclass(frozen=True)
class Status:
    source: Source
    device: str
    width: int
    height: int
    fps: int
    camera: Camera | None
    camera_open: bool
    consumers: int
    error: str | None = None
    # Something that keeps apps from seeing the fake webcam, and how to fix it.
    warning: str | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source.to_json(),
            "device": self.device,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "cameraOpen": self.camera_open,
            "consumers": self.consumers,
        }
        if self.camera is not None:
            data["camera"] = self.camera.to_json()
        if self.error is not None:
            data["error"] = self.error
        if self.warning is not None:
            data["warning"] = self.warning
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        camera = data.get("camera")
        return cls(
            source=Source.from_json(data["source"]),
            device=data["device"],
            width=data["width"],
            height=data["height"],
            fps=data["fps"],
            camera=Camera.from_json(camera) if camera else None,
            camera_open=data["cameraOpen"],
            consumers=data["consumers"],
            error=data.get("error"),
            warning=data.get("warning"),
        )


# --- Fake microphone (io.radium226.FakeMicrophone) ----------------------------


@dataclass(frozen=True)
class Microphone:
    name: str
    description: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        return cls(name=data["name"], description=data["description"])


@dataclass(frozen=True)
class Playback:
    id: int
    path: str
    volume: float
    loop: bool
    # The real microphone is muted while this plays.
    replace: bool

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "volume": self.volume,
            "loop": self.loop,
            "replace": self.replace,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        return cls(
            id=data["id"],
            path=data["path"],
            volume=data["volume"],
            loop=data["loop"],
            replace=data["replace"],
        )


@dataclass(frozen=True)
class Sound:
    name: str
    path: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "path": self.path}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        return cls(name=data["name"], path=data["path"])


@dataclass(frozen=True)
class MicrophoneStatus:
    # The PipeWire source that apps use as their microphone.
    source: str
    microphone: Microphone | None
    # Whether the real microphone is being forwarded right now.
    microphone_open: bool
    muted: bool
    volume: float
    consumers: int
    playing: tuple[Playback, ...] = ()
    # Whether you hear what plays into the microphone.
    monitor: bool = False
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source,
            "microphoneOpen": self.microphone_open,
            "muted": self.muted,
            "volume": self.volume,
            "monitor": self.monitor,
            "consumers": self.consumers,
            "playing": [p.to_json() for p in self.playing],
        }
        if self.microphone is not None:
            data["microphone"] = self.microphone.to_json()
        if self.error is not None:
            data["error"] = self.error
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        microphone = data.get("microphone")
        return cls(
            source=data["source"],
            microphone=Microphone.from_json(microphone) if microphone else None,
            microphone_open=data["microphoneOpen"],
            muted=data["muted"],
            volume=data["volume"],
            consumers=data["consumers"],
            playing=tuple(Playback.from_json(p) for p in data["playing"]),
            monitor=data.get("monitor", False),
            error=data.get("error"),
        )
