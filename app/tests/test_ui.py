"""The popup, off-screen, against a real daemon."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from radium226.fake_webcam.model import SourceKind, Status  # noqa: E402
from radium226.fake_webcam.ui.bridge import Bridge  # noqa: E402
from radium226.fake_webcam.ui.popup import Popup  # noqa: E402


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication([])  # type: ignore[return-value]


def wait_until(condition, timeout_ms: int = 5000) -> bool:  # type: ignore[no-untyped-def]
    loop = QEventLoop()
    deadline = QTimer(singleShot=True, interval=timeout_ms)
    deadline.timeout.connect(loop.quit)
    poll = QTimer(interval=20)
    poll.timeout.connect(lambda: condition() and loop.quit())
    deadline.start()
    poll.start()
    loop.exec()
    return bool(condition())


@pytest.fixture
def popup(app: QApplication, daemon: Path, home: Path) -> Iterator[tuple[Popup, list[Status]]]:
    bridge = Bridge(daemon)
    popup = Popup(bridge, home / "data" / "sounds")
    seen: list[Status] = []
    bridge.webcam.connect(seen.append)
    bridge.start()
    popup.toggle()
    yield popup, seen
    popup.hide()
    bridge.stop()


def test_follows_the_daemon(popup: tuple[Popup, list[Status]]) -> None:
    window, seen = popup
    assert wait_until(lambda: bool(seen)), "No status from the daemon"
    assert window._source_buttons[SourceKind.CAMERA].isChecked()
    # The test camera doesn't exist: it's listed as such.
    assert window._camera_combo.currentText() == "/nonexistent (not found)"


def test_freeze_button(popup: tuple[Popup, list[Status]]) -> None:
    window, seen = popup
    assert wait_until(lambda: bool(seen))
    window._source_buttons[SourceKind.FREEZE].click()
    assert wait_until(lambda: seen[-1].source.kind == SourceKind.FREEZE)
    assert "frozen" in window._webcam_label.text()


def test_microphone_unavailable(popup: tuple[Popup, list[Status]]) -> None:
    window, _ = popup
    # audio = false in the test configuration.
    assert wait_until(lambda: "Unavailable" in window._microphone_label.text())
    assert not window._mute.isEnabled()
