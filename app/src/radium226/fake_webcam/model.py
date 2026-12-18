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
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        seconds = data.get("seconds")
        return cls(
            kind=SourceKind(data["kind"]),
            path=data.get("path"),
            seconds=float(seconds) if seconds is not None else None,
            once=bool(data.get("once", False)),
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
        )
