"""The tray app: an icon in the panel (waybar, KDE...), its menu, and the popup."""

import signal
import sys

from PySide6.QtCore import QTimer
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .. import logs
from ..config import Paths
from ..model import MicrophoneStatus, Source, SourceKind, Status
from .bridge import Bridge
from .icons import Badge, State, icon
from .popup import Popup

log = logs.get(__name__)


class Tray:
    def __init__(self, app: QApplication, paths: Paths) -> None:
        self._bridge = Bridge(paths.socket)
        self._popup = Popup(self._bridge, paths.data_dir / "sounds")
        self._connected = False
        self._webcam: Status | None = None
        self._microphone: MicrophoneStatus | str | None = None
        self._shown: tuple[State, Badge] | None = None

        self._icon = QSystemTrayIcon(icon(State.DISCONNECTED))
        self._icon.setToolTip("Fake Webcam")
        self._icon.activated.connect(self._on_activated)
        self._icon.setContextMenu(self._build_menu(app))

        self._bridge.connected.connect(self._on_connected)
        self._bridge.webcam.connect(self._on_webcam)
        self._bridge.microphone.connect(self._on_microphone)
        self._bridge.failed.connect(self._on_failed)

    def _build_menu(self, app: QApplication) -> QMenu:
        menu = QMenu()
        menu.addAction("Open…", self._popup.toggle)
        menu.addSeparator()
        menu.addAction("Camera", lambda: self._show(Source(SourceKind.CAMERA)))
        menu.addAction("Freeze", lambda: self._show(Source(SourceKind.FREEZE)))
        menu.addAction("Loop (5 s)", lambda: self._show(Source(SourceKind.LOOP, seconds=5)))
        menu.addSeparator()
        self._mute = QAction("Mute microphone", menu, checkable=True)
        self._mute.triggered.connect(
            lambda checked: self._bridge.do(lambda c: c.microphone.set_muted(checked))
        )
        menu.addAction(self._mute)
        menu.addAction("Stop sounds", lambda: self._bridge.do(lambda c: c.microphone.stop()))
        menu.addSeparator()
        menu.addAction("Quit", app.quit)
        return menu

    def start(self) -> None:
        log.info("tray.starting", platform=QGuiApplication.platformName())
        self._bridge.start()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._icon.show()
        else:
            log.warning("tray.unavailable", hint="is waybar's tray module on?", fallback="window")
            self._popup.toggle()

    def stop(self) -> None:
        log.info("tray.stopping")
        self._icon.hide()
        self._bridge.stop()

    def _show(self, source: Source) -> None:
        log.info("menu.show", **{k: v for k, v in source.to_json().items() if v is not None})
        self._bridge.do(lambda c: c.show(source))

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._popup.toggle()

    def _on_failed(self, message: str) -> None:
        log.warning("tray.notified", message=message, popup_open=self._popup.isVisible())
        if not self._popup.isVisible():
            self._icon.showMessage(
                "Fake Webcam", message, QSystemTrayIcon.MessageIcon.Warning, 5000
            )

    def _on_connected(self, connected: bool) -> None:
        self._connected = connected
        self._refresh()

    def _on_webcam(self, status: Status) -> None:
        self._webcam = status
        self._refresh()

    def _on_microphone(self, status: MicrophoneStatus | str) -> None:
        self._microphone = status
        if isinstance(status, MicrophoneStatus):
            self._mute.setChecked(status.muted)
        self._mute.setEnabled(isinstance(status, MicrophoneStatus))
        self._refresh()

    def _refresh(self) -> None:
        state, badge = State.DISCONNECTED, Badge.NONE
        tooltip = ["Fake Webcam: the daemon isn't running"]
        if self._connected and self._webcam is not None:
            webcam = self._webcam
            if webcam.error or webcam.warning:
                state = State.ERROR
            elif webcam.source.kind == SourceKind.CAMERA:
                state = State.LIVE
            else:
                state = State.FAKE
            tooltip = [f"Fake Webcam: {webcam.source.kind.value} ({webcam.consumers} apps)"]
            mic = self._microphone
            if isinstance(mic, MicrophoneStatus):
                if mic.muted:
                    badge = Badge.MUTED
                elif mic.playing:
                    badge = Badge.PLAYING
                tooltip.append(
                    "Microphone: "
                    + ("muted" if mic.muted else "on" if mic.microphone_open else "off")
                    + (f", {len(mic.playing)} playing" if mic.playing else "")
                )
        if (state, badge) != self._shown:
            log.info("tray.icon", state=state.name.lower(), badge=badge.name.lower())
            self._shown = (state, badge)
        self._icon.setIcon(icon(state, badge))
        self._icon.setToolTip("\n".join(tooltip))


def run(paths: Paths) -> int:
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Fake Webcam")
    # The Wayland app_id: sway rules can match it.
    QGuiApplication.setDesktopFileName("fake-webcam-tray")
    app.setQuitOnLastWindowClosed(False)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())

    tray = Tray(app, paths)
    tray.start()
    # Let Python handle signals now and then (Qt's loop would hide them).
    ticker = QTimer(interval=250)
    ticker.timeout.connect(lambda: None)
    ticker.start()
    try:
        code = app.exec()
        log.info("tray.exited", exit_code=code)
        return code
    finally:
        tray.stop()
