"""Videos from the web (YouTube...), downloaded once with yt-dlp, then played from the disk.

Downloaded rather than streamed: a background loops, and a stream's address
expires; the file also lets the daemon restart with it, offline.
"""

import hashlib
import re
import shutil
import subprocess
from collections import deque
from collections.abc import Callable
from pathlib import Path

from .. import logs
from .models import EffectsUnavailable

log = logs.get(__name__)

PROGRESS = "progress "
DONE = "file "


class DownloadError(Exception):
    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"Can't download {url}: {reason}")
        self.url = url
        self.reason = reason


def is_url(text: str) -> bool:
    return text.startswith(("http://", "https://"))


def cached(cache: Path, url: str) -> Path | None:
    """The video already downloaded from `url`, if any."""
    for path in cache.glob(f"{_key(url)}.*"):
        if path.suffix not in (".part", ".ytdl", ".temp") and ".part" not in path.suffixes:
            return path
    return None


def download(
    cache: Path, url: str, *, max_height: int, progress: Callable[[float], None] = lambda _: None
) -> Path:
    """The video at `url` (without its sound, at most `max_height` high), as a file.

    `progress` gets the percentage downloaded. Raises EffectsUnavailable
    (no yt-dlp), DownloadError.
    """
    if (path := cached(cache, url)) is not None:
        log.debug("web_video.cached", url=url, path=str(path))
        return path
    if shutil.which("yt-dlp") is None:
        raise EffectsUnavailable("yt-dlp isn't installed")
    cache.mkdir(parents=True, exist_ok=True)
    h = max_height
    command = [
        "yt-dlp", "--no-playlist", "--quiet", "--no-warnings", "--progress", "--newline",
        # The video only (a background makes no sound), no larger than the webcam.
        "-f", f"bv*[height<={h}][ext=mp4]/bv*[height<={h}]/b[height<={h}]/bv*/b",
        "-o", str(cache / f"{_key(url)}.%(ext)s"),
        "--progress-template", f"download:{PROGRESS}%(progress._percent_str)s",
        "--print", f"after_move:{DONE}%(filepath)s",
        "--", url,
    ]  # fmt: skip
    log.info("web_video.downloading", url=url, max_height=max_height)
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert process.stdout is not None and process.stderr is not None
    path = None
    for line in process.stdout:
        line = line.strip()
        if line.startswith(PROGRESS):
            if match := re.search(r"([\d.]+)%", line):
                progress(float(match.group(1)))
        elif line.startswith(DONE):
            path = Path(line.removeprefix(DONE))
    errors = deque(process.stderr, maxlen=3)
    code = process.wait()
    if code != 0 or path is None or not path.is_file():
        reason = errors[-1].strip().removeprefix("ERROR: ") if errors else f"exit code {code}"
        log.warning("web_video.failed", url=url, exit_code=code, reason=reason)
        raise DownloadError(url, reason)
    log.info(
        "web_video.downloaded",
        url=url,
        path=str(path),
        megabytes=round(path.stat().st_size / (1 << 20), 1),
    )
    return path


def _key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16]
