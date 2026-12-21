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
    effects: Effects | None = None
    # Where effects run: "cuda", "cpu" (or "none").
    effects_device: str = "none"
    # Milliseconds spent on effects per frame.
    frame_time: float = 0.0
    # What effects are loading (a model download...), if anything.
    effects_loading: str | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source.to_json(),
            "effects": (self.effects or Effects()).to_json(),
            "effectsDevice": self.effects_device,
            "frameTime": self.frame_time,
            **({"effectsLoading": self.effects_loading} if self.effects_loading else {}),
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
            effects=Effects.from_json(data.get("effects") or {}),
            effects_device=data.get("effectsDevice", "none"),
            frame_time=data.get("frameTime", 0.0),
            effects_loading=data.get("effectsLoading"),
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


# --- Effects (io.radium226.FakeWebcam) ------------------------------------------


FACE_MODELS = ("hyperswap", "inswapper")


class Background(StrEnum):
    NONE = "none"
    BLUR = "blur"
    IMAGE = "image"
    VIDEO = "video"


@dataclass(frozen=True)
class Effects:
    background: Background = Background.NONE
    background_image: str | None = None
    # A video behind you, looped (or played once, then its last frame): a
    # file, or a web address (YouTube...), downloaded with yt-dlp.
    background_video: str | None = None
    background_loop: bool = True
    # How blurry the background is, 1 to 100.
    blur: int = 25
    mirror: bool = False
    # A banner at the bottom ("Be right back").
    text: str | None = None
    # A photo: your face is swapped with the face in it.
    face: str | None = None
    # How much of your real mouth shows through the swapped face, 0 to 100.
    mouth: int = 0
    # The face swap model: hyperswap (256×256, sharper) or inswapper (128×128).
    face_model: str = "hyperswap"
    # A smiley over your head, turning with it: an emoji ("😎") or an image's path.
    smiley: str | None = None

    def __post_init__(self) -> None:
        if self.background == Background.IMAGE and not self.background_image:
            raise ValueError("An image background needs an image")
        if self.background == Background.VIDEO and not self.background_video:
            raise ValueError("A video background needs a video")
        if not 1 <= self.blur <= 100:
            raise ValueError("blur goes from 1 to 100")
        if not 0 <= self.mouth <= 100:
            raise ValueError("mouth goes from 0 to 100")
        if self.face_model not in FACE_MODELS:
            raise ValueError(f"face model is one of {', '.join(FACE_MODELS)}")

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "background": self.background.value,
            "blur": self.blur,
            "mirror": self.mirror,
        }
        if self.background_image is not None:
            data["backgroundImage"] = self.background_image
        if self.background_video is not None:
            data["backgroundVideo"] = self.background_video
        if not self.background_loop:
            data["backgroundLoop"] = False
        if self.text:
            data["text"] = self.text
        if self.face:
            data["face"] = self.face
        if self.mouth:
            data["mouth"] = self.mouth
        data["faceModel"] = self.face_model
        if self.smiley:
            data["smiley"] = self.smiley
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        return cls(
            background=Background(data.get("background", "none")),
            background_image=data.get("backgroundImage"),
            background_video=data.get("backgroundVideo"),
            background_loop=bool(data.get("backgroundLoop", True)),
            blur=int(data.get("blur", 25)),
            mirror=bool(data.get("mirror", False)),
            text=data.get("text") or None,
            face=data.get("face") or None,
            mouth=int(data.get("mouth", 0)),
            face_model=data.get("faceModel") or "hyperswap",
            smiley=data.get("smiley") or None,
        )
