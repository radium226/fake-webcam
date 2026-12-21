"""Videos from the web as background, with a fake yt-dlp (no network)."""

import os
import stat
import sys
from pathlib import Path

import pytest

from radium226.fake_webcam.effects import models as effect_models
from radium226.fake_webcam.effects.compositor import Compositor
from radium226.fake_webcam.effects.models import EffectsUnavailable
from radium226.fake_webcam.effects.web_video import DownloadError, cached, download, is_url
from radium226.fake_webcam.model import Background, Effects

URL = "https://www.youtube.com/watch?v=abc"

# Prints progress like yt-dlp's template, "downloads" the video in
# FAKE_VIDEO (or fails), and prints where it put it.
FAKE_YT_DLP = """#!{python}
import os, shutil, sys
args = sys.argv[1:]
output = args[args.index("-o") + 1]
with open(os.environ["FAKE_YT_DLP_CALLS"], "a") as calls:
    calls.write(" ".join(args) + "\\n")
if os.environ.get("FAKE_YT_DLP_FAIL"):
    print("ERROR: [youtube] abc: Video unavailable", file=sys.stderr)
    sys.exit(1)
for percent in ("  0.0%", " 42.5%", "100.0%"):
    print("progress " + percent, flush=True)
path = output.replace("%(ext)s", "mp4")
shutil.copy(os.environ["FAKE_VIDEO"], path)
print("file " + path)
"""


@pytest.fixture
def yt_dlp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake yt-dlp first on the PATH; returns the file listing its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "yt-dlp"
    script.write_text(FAKE_YT_DLP.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    calls = tmp_path / "calls.txt"
    calls.touch()
    video = tmp_path / "source.mp4"
    from test_effects import make_video

    make_video(video, "orange")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_YT_DLP_CALLS", str(calls))
    monkeypatch.setenv("FAKE_VIDEO", str(video))
    return calls


def test_is_url() -> None:
    assert is_url("https://youtu.be/abc") and is_url("http://example.com/a.mp4")
    assert not is_url("/home/me/beach.mp4") and not is_url("beach.mp4")


def test_download_once(yt_dlp: Path, tmp_path: Path) -> None:
    cache = tmp_path / "videos"
    seen: list[float] = []
    path = download(cache, URL, max_height=720, progress=seen.append)
    assert path.is_file() and path.parent == cache
    assert seen == [0.0, 42.5, 100.0]
    assert "height<=720" in yt_dlp.read_text() and URL in yt_dlp.read_text()
    # Then from the disk.
    assert cached(cache, URL) == path
    assert download(cache, URL, max_height=720) == path
    assert len(yt_dlp.read_text().splitlines()) == 1


def test_download_fails(yt_dlp: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_YT_DLP_FAIL", "1")
    with pytest.raises(DownloadError) as e:
        download(tmp_path / "videos", URL, max_height=720)
    assert e.value.url == URL and e.value.reason == "[youtube] abc: Video unavailable"


def test_without_yt_dlp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(EffectsUnavailable):
        download(tmp_path / "videos", URL, max_height=720)


def test_compositor_downloads_the_background(yt_dlp: Path, tmp_path: Path) -> None:
    models = Path.home() / ".cache" / "fake-webcam-tests"  # test_effects's, with RVM.
    effect_models.ensure(models, effect_models.RVM)
    compositor = Compositor((320, 180), models, gpu=False, videos_dir=tmp_path / "v")
    loading: list[str | None] = []
    compositor.on_change = lambda: loading.append(compositor.loading)
    try:
        compositor.set_effects(Effects(background=Background.VIDEO, background_video=URL))
        assert compositor._background_video is not None
        assert compositor._background_video.source == URL
        assert Path(compositor._background_video.path).parent == tmp_path / "v"
        assert "Downloading the video: 42%" in loading
        # The same address again: nothing downloaded, the same video.
        video = compositor._background_video
        compositor.set_effects(Effects(background=Background.VIDEO, background_video=URL))
        assert compositor._background_video is video
        assert len(yt_dlp.read_text().splitlines()) == 1
    finally:
        compositor.close()
