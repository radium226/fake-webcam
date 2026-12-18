"""Video4Linux devices: the real cameras, the loopback device, and who reads it."""

import fcntl
import os
import struct
from dataclasses import dataclass
from pathlib import Path

# struct v4l2_capability:
#   driver[16] card[32] bus_info[32] version capabilities device_caps reserved[3]
_CAPABILITY = struct.Struct("16s32s32sIII3I")
_VIDIOC_QUERYCAP = (2 << 30) | (_CAPABILITY.size << 16) | (ord("V") << 8) | 0
_V4L2_CAP_VIDEO_CAPTURE = 0x00000001
_V4L2_CAP_DEVICE_CAPS = 0x80000000

LOOPBACK_DRIVER = "v4l2 loopback"


@dataclass(frozen=True)
class VideoDevice:
    path: str
    name: str
    driver: str
    capture: bool

    @property
    def loopback(self) -> bool:
        return self.driver == LOOPBACK_DRIVER


def query(path: str) -> VideoDevice | None:
    # O_NONBLOCK: querying a camera doesn't start it (no LED).
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        buffer = fcntl.ioctl(fd, _VIDIOC_QUERYCAP, bytes(_CAPABILITY.size))
    except OSError:
        return None
    finally:
        os.close(fd)
    driver, card, _, _, capabilities, device_caps, *_ = _CAPABILITY.unpack(buffer)
    caps = device_caps if capabilities & _V4L2_CAP_DEVICE_CAPS else capabilities

    def text(raw: bytes) -> str:
        return raw.split(b"\0", 1)[0].decode(errors="replace")

    return VideoDevice(path, text(card), text(driver), bool(caps & _V4L2_CAP_VIDEO_CAPTURE))


def _video_nodes() -> list[str]:
    nodes = Path("/dev").glob("video[0-9]*")
    return [str(p) for p in sorted(nodes, key=lambda p: int(p.name.removeprefix("video")))]


def list_cameras() -> list[VideoDevice]:
    """Real cameras we can capture from (loopback devices excluded)."""
    devices = (query(path) for path in _video_nodes())
    return [d for d in devices if d is not None and d.capture and not d.loopback]


def readers(device: str, exclude: set[int]) -> set[int]:
    """PIDs of the processes (of our user) that have `device` open, but `exclude`."""
    found = set()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit() or (pid := int(entry.name)) in exclude:
            continue
        try:
            for fd in os.scandir(f"/proc/{pid}/fd"):
                if os.readlink(fd.path) == device:
                    found.add(pid)
                    break
        except OSError:
            continue  # gone, or not ours
    return found
