"""Where things live, and the daemon's settings.

By default we follow the XDG base directories. Setting FAKE_WEBCAM_HOME puts
everything (socket, config, data) under that one folder instead: that's what
`mise run dev` does, with `.dev/` in the repository.
"""

import os
import tomllib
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
    # Seconds without any app reading the fake webcam before we release the camera.
    release_after: float = 3.0

    @classmethod
    def load(cls, path: Path) -> Self:
        values: dict[str, Any] = {}
        if path.exists():
            with path.open("rb") as f:
                values = tomllib.load(f)
        known = {f.name for f in fields(cls)}
        if unknown := set(values) - known:
            raise ValueError(f"Unknown settings in {path}: {', '.join(sorted(unknown))}")
        return cls(**values)

    def override(self, **values: Any) -> Self:
        return replace(self, **{k: v for k, v in values.items() if v is not None})
