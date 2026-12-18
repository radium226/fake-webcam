"""Where things live, and the daemon's settings.

By default we follow the XDG base directories. Setting FAKE_WEBCAM_HOME puts
everything (socket, config, data) under that one folder instead: that's what
`mise run dev` does, with `.dev/` in the repository.
"""

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Self

APP = "fake-webcam"


def _xdg(variable: str, default: str) -> Path:
    return Path(os.environ.get(variable) or Path.home() / default)


@dataclass(frozen=True)
class Paths:
    socket: Path
    config_file: Path
    data_dir: Path

    @classmethod
    def from_env(cls) -> Self:
        if home := os.environ.get("FAKE_WEBCAM_HOME"):
            root = Path(home).absolute()
            return cls(
                socket=root / "run" / f"{APP}.sock",
                config_file=root / "config.toml",
                data_dir=root / "data",
            )
        runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        return cls(
            socket=runtime_dir / f"{APP}.sock",
            config_file=_xdg("XDG_CONFIG_HOME", ".config") / APP / "config.toml",
            data_dir=_xdg("XDG_DATA_HOME", ".local/share") / APP,
        )


@dataclass(frozen=True)
class Config:
    # Where we write the fake video: a v4l2loopback device, or "preview" to
    # show it in a window instead (handy without the kernel module).
    device: str = "/dev/video10"
    # The real camera; empty means the first one found.
    camera: str = ""
    width: int = 1280
    height: int = 720
    fps: int = 30
    # ffmpeg -hwaccel for decoding: "none", "auto", "cuda", "vaapi"...
    hwaccel: str = "none"
    # How much of the camera we keep around for `show loop`.
    loop_max_seconds: float = 30.0
    # Seconds of cross-fade when switching what the fake webcam shows (0: cut).
    transition: float = 0.3
    # Restart WirePlumber when it doesn't see the fake webcam as a camera (it
    # cuts the sound for a second): for development, where the device is often
    # created while WirePlumber runs. Otherwise, we only say how to fix it.
    fix_wireplumber: bool = False
    # Use the GPU (CUDA) for effects when there's one.
    gpu: bool = True
    # Seconds without any app reading the fake webcam (or the fake microphone)
    # before we release the real camera (or microphone).
    release_after: float = 3.0

    # The fake microphone (needs PipeWire).
    audio: bool = True
    # Prefix of the PipeWire devices we create: {audio_name}-mic, {audio_name}-mix.
    audio_name: str = "fake-webcam"
    # The real microphone (a PipeWire source name); empty means the default one.
    microphone: str = ""
    # Soundboard: the audio files of this folder; empty means <data>/sounds.
    sounds_dir: str = ""
    # Volume of the soundboard (1.0 = unchanged).
    sound_volume: float = 1.0
    # Hear what plays into the fake microphone (sounds, music, videos)...
    monitor: bool = True
    # ...in this PipeWire sink; empty means the default output.
    monitor_sink: str = ""

    @classmethod
    def load(cls, path: Path, env: Mapping[str, str] = os.environ) -> Self:
        """Defaults, then `path` (TOML), then FAKE_WEBCAM_<SETTING> variables."""
        values: dict[str, Any] = {}
        if path.exists():
            with path.open("rb") as f:
                values = tomllib.load(f)
        types = {f.name: f.type for f in fields(cls)}
        if unknown := set(values) - set(types):
            raise ValueError(f"Unknown settings in {path}: {', '.join(sorted(unknown))}")
        for name, kind in types.items():
            if (raw := env.get(f"FAKE_WEBCAM_{name.upper()}")) is not None:
                values[name] = _parse(raw, kind)
        return cls(**values)

    def override(self, **values: Any) -> Self:
        return replace(self, **{k: v for k, v in values.items() if v is not None})


def _parse(raw: str, kind: Any) -> Any:
    if kind in (bool, "bool"):
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"Not a boolean: {raw}")
    if kind in (int, "int"):
        return int(raw)
    if kind in (float, "float"):
        return float(raw)
    return raw
