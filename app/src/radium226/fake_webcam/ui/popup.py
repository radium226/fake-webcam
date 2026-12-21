"""The small window opened from the tray: everything the daemon can do, one click away."""

import dataclasses
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .. import logs
from ..model import (
    Background,
    Camera,
    Effects,
    Microphone,
    MicrophoneStatus,
    Sound,
    Source,
    SourceKind,
    Status,
)
from .bridge import Bridge

log = logs.get(__name__)

VIDEO_FILTER = "Videos (*.mp4 *.mkv *.webm *.mov *.avi *.gif);;All files (*)"
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.bmp);;All files (*)"
AUDIO_FILTER = "Audio (*.mp3 *.ogg *.oga *.opus *.flac *.wav *.m4a);;All files (*)"
SOUND_COLUMNS = 3
# The smileys one click away (any other emoji: `fake-webcam effects --smiley`).
SMILEYS = ["😀", "😎", "😂", "🙂", "😉", "🤓", "🥸", "😴", "🤡", "🤖", "👽", "💀", "🐶", "🐱", "🐵"]


class Popup(QWidget):
    def __init__(self, bridge: Bridge, sounds_hint: Path) -> None:
        super().__init__()
        self._bridge = bridge
        self._sounds_hint = sounds_hint
        self._webcam: Status | None = None
        self._microphone: MicrophoneStatus | str | None = None
        self._last_dir = str(Path.home())

        self.setWindowTitle("Fake Webcam")
        layout = QVBoxLayout(self)
        # Fixed size: sway floats it instead of tiling it.
        layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

        self._connection = QLabel()
        layout.addWidget(self._connection)
        layout.addWidget(self._build_webcam())
        layout.addWidget(self._build_effects())
        layout.addWidget(self._build_microphone())
        layout.addWidget(self._build_soundboard())

        self._error = QLabel()
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #f85149")
        self._error.setFixedWidth(360)
        self._error.hide()
        layout.addWidget(self._error)
        self._error_timer = QTimer(self, singleShot=True, interval=6000)
        self._error_timer.timeout.connect(self._error.hide)

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, self.hide)

        bridge.connected.connect(self._on_connected)
        bridge.webcam.connect(self._on_webcam)
        bridge.microphone.connect(self._on_microphone)
        bridge.cameras.connect(self._on_cameras)
        bridge.microphones.connect(self._on_microphones)
        bridge.sounds.connect(self._on_sounds)
        bridge.failed.connect(self.show_error)
        self._on_connected(False)

    # --- Building ----------------------------------------------------------------

    def _build_webcam(self) -> QGroupBox:
        box = QGroupBox("Webcam")
        layout = QVBoxLayout(box)
        self._webcam_label = QLabel()
        self._webcam_label.setWordWrap(True)
        layout.addWidget(self._webcam_label)

        row = QHBoxLayout()
        self._sources = QButtonGroup(self)
        self._source_buttons: dict[SourceKind, QPushButton] = {}
        for kind, text, tip in [
            (SourceKind.CAMERA, "Camera", "The real camera"),
            (SourceKind.FREEZE, "Freeze", "The current frame, frozen"),
            (SourceKind.LOOP, "Loop", "The last seconds of camera, back and forth"),
        ]:
            button = QPushButton(text, checkable=True, toolTip=tip)
            self._sources.addButton(button)
            self._source_buttons[kind] = button
            row.addWidget(button)
        self._loop_seconds = QDoubleSpinBox(
            minimum=1, maximum=30, value=5, suffix=" s", decimals=0, toolTip="Loop length"
        )
        row.addWidget(self._loop_seconds)
        layout.addLayout(row)
        self._source_buttons[SourceKind.CAMERA].clicked.connect(
            lambda: self._show(Source(SourceKind.CAMERA))
        )
        self._source_buttons[SourceKind.FREEZE].clicked.connect(
            lambda: self._show(Source(SourceKind.FREEZE))
        )
        self._source_buttons[SourceKind.LOOP].clicked.connect(
            lambda: self._show(Source(SourceKind.LOOP, seconds=self._loop_seconds.value()))
        )

        row = QHBoxLayout()
        for kind, text in [(SourceKind.VIDEO, "Video…"), (SourceKind.IMAGE, "Image…")]:
            button = QPushButton(text, checkable=True)
            self._sources.addButton(button)
            self._source_buttons[kind] = button
            row.addWidget(button)
        self._video_sound = QCheckBox("With its sound", checked=True)
        row.addWidget(self._video_sound)
        layout.addLayout(row)
        self._source_buttons[SourceKind.VIDEO].clicked.connect(self._pick_video)
        self._source_buttons[SourceKind.IMAGE].clicked.connect(self._pick_image)

        self._camera_combo = QComboBox(toolTip="The real camera")
        self._camera_combo.activated.connect(self._pick_camera)
        layout.addWidget(self._camera_combo)
        return box

    def _build_effects(self) -> QGroupBox:
        box = QGroupBox("Effects")
        layout = QVBoxLayout(box)
        row = QHBoxLayout()
        self._backgrounds = QButtonGroup(self)
        self._background_buttons: dict[Background, QPushButton] = {}
        for background, text in [
            (Background.NONE, "Real background"),
            (Background.BLUR, "Blur"),
            (Background.IMAGE, "Image…"),
            (Background.VIDEO, "Video…"),
        ]:
            button = QPushButton(text, checkable=True)
            self._backgrounds.addButton(button)
            self._background_buttons[background] = button
            row.addWidget(button)
        layout.addLayout(row)
        self._background_buttons[Background.NONE].clicked.connect(
            lambda: self._change_effects(background=Background.NONE)
        )
        self._background_buttons[Background.BLUR].clicked.connect(
            lambda: self._change_effects(background=Background.BLUR)
        )
        self._background_buttons[Background.IMAGE].clicked.connect(self._pick_background)
        self._background_buttons[Background.VIDEO].clicked.connect(self._pick_background_video)
        web = QPushButton("YouTube…")
        web.setToolTip("A video from the web as background (YouTube..., downloaded once)")
        web.clicked.connect(self._pick_background_url)
        row.addWidget(web)

        row = QHBoxLayout()
        row.addWidget(QLabel("Blur"))
        self._blur = QSlider(Qt.Orientation.Horizontal, minimum=1, maximum=100, value=25)
        self._blur.sliderReleased.connect(lambda: self._change_effects(blur=self._blur.value()))
        row.addWidget(self._blur)
        self._loop_background = QCheckBox("Loop", checked=True)
        self._loop_background.setToolTip(
            "Loop the background video; else play it once, then keep its last frame"
        )
        self._loop_background.clicked.connect(
            lambda checked: self._change_effects(background_loop=checked)
        )
        row.addWidget(self._loop_background)
        self._mirror = QCheckBox("Mirror")
        self._mirror.clicked.connect(lambda checked: self._change_effects(mirror=checked))
        row.addWidget(self._mirror)
        layout.addLayout(row)

        row = QHBoxLayout()
        self._text = QLineEdit(placeholderText="Banner, e.g. Be right back")
        self._text.returnPressed.connect(
            lambda: self._change_effects(text=self._text.text().strip() or None)
        )
        row.addWidget(self._text)
        clear = QPushButton("Clear")
        clear.clicked.connect(lambda: self._change_effects(text=None))
        row.addWidget(clear)
        layout.addLayout(row)

        row = QHBoxLayout()
        self._face = QLabel()
        self._face.setStyleSheet("color: gray")
        row.addWidget(self._face, 1)
        face = QPushButton("Face…")
        face.setToolTip("Swap your face with the face in a photo")
        face.clicked.connect(self._pick_face)
        row.addWidget(face)
        real = QPushButton("Real face")
        real.clicked.connect(lambda: self._change_effects(face=None))
        row.addWidget(real)
        layout.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Model"))
        self._face_model = QComboBox()
        self._face_model.addItem("HyperSwap (sharper)", "hyperswap")
        self._face_model.addItem("InSwapper", "inswapper")
        self._face_model.activated.connect(
            lambda: self._change_effects(face_model=self._face_model.currentData())
        )
        row.addWidget(self._face_model)
        row.addWidget(QLabel("Real mouth"))
        self._mouth = QSlider(Qt.Orientation.Horizontal, minimum=0, maximum=100, value=0)
        self._mouth.setToolTip("How much of your real mouth shows: lips that follow yours")
        self._mouth.sliderReleased.connect(lambda: self._change_effects(mouth=self._mouth.value()))
        row.addWidget(self._mouth)
        layout.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Smiley"))
        self._smiley = QComboBox(toolTip="A smiley over your head, turning with it")
        self._smiley.addItem("None", None)
        for smiley in SMILEYS:
            self._smiley.addItem(smiley, smiley)
        self._smiley.activated.connect(
            lambda: self._change_effects(smiley=self._smiley.currentData())
        )
        row.addWidget(self._smiley, 1)
        image = QPushButton("Image…")
        image.setToolTip("Your own smiley: an image, best round, with transparency")
        image.clicked.connect(self._pick_smiley)
        row.addWidget(image)
        layout.addLayout(row)

        self._effects_label = QLabel()
        self._effects_label.setStyleSheet("color: gray")
        layout.addWidget(self._effects_label)
        return box

    def _build_microphone(self) -> QGroupBox:
        box = QGroupBox("Microphone")
        layout = QVBoxLayout(box)
        self._microphone_label = QLabel()
        self._microphone_label.setWordWrap(True)
        layout.addWidget(self._microphone_label)

        self._microphone_combo = QComboBox(toolTip="The real microphone")
        self._microphone_combo.activated.connect(self._pick_microphone)
        layout.addWidget(self._microphone_combo)

        row = QHBoxLayout()
        self._mute = QPushButton("Mute", checkable=True, toolTip="Close the real microphone")
        self._mute.clicked.connect(
            lambda checked: self._bridge.do(lambda c: c.microphone.set_muted(checked))
        )
        row.addWidget(self._mute)
        self._volume = QSlider(Qt.Orientation.Horizontal, minimum=0, maximum=200, value=100)
        self._volume.setToolTip("Volume of the real microphone")
        self._volume.sliderReleased.connect(
            lambda: self._bridge.do(lambda c: c.microphone.set_volume(self._volume.value() / 100))
        )
        row.addWidget(self._volume)
        layout.addLayout(row)

        row = QHBoxLayout()
        play = QPushButton("Play…", toolTip="Play an audio file into the microphone")
        play.clicked.connect(self._pick_audio)
        row.addWidget(play)
        self._replace = QCheckBox("Instead of me", toolTip="Mute the real microphone meanwhile")
        row.addWidget(self._replace)
        self._loop_audio = QCheckBox("Loop")
        row.addWidget(self._loop_audio)
        self._hear = QCheckBox("Hear it", toolTip="Hear what plays, in your own output")
        self._hear.clicked.connect(
            lambda checked: self._bridge.do(lambda c: c.microphone.set_monitor(checked))
        )
        row.addWidget(self._hear)
        self._stop = QPushButton("Stop", toolTip="Stop all the sounds")
        self._stop.clicked.connect(lambda: self._bridge.do(lambda c: c.microphone.stop()))
        row.addWidget(self._stop)
        layout.addLayout(row)

        self._playing_label = QLabel()
        self._playing_label.setWordWrap(True)
        layout.addWidget(self._playing_label)
        self._microphone_box = box
        return box

    def _build_soundboard(self) -> QGroupBox:
        box = QGroupBox("Soundboard")
        self._sounds_layout = QGridLayout(box)
        self._soundboard_box = box
        return box

    # --- Actions -----------------------------------------------------------------

    def _show(self, source: Source) -> None:
        log.info("ui.show", **{k: v for k, v in source.to_json().items() if v is not None})
        self._bridge.do(lambda c: c.show(source))

    def _open(self, title: str, filters: str) -> str | None:
        path, _ = QFileDialog.getOpenFileName(self, title, self._last_dir, filters)
        log.debug("ui.file_picked", dialog=title, path=path or None)
        if path:
            self._last_dir = str(Path(path).parent)
        return path or None

    def _pick_video(self) -> None:
        if path := self._open("Show a video", VIDEO_FILTER):
            self._show(Source(SourceKind.VIDEO, path=path, audio=self._video_sound.isChecked()))
        else:
            self._sync_source()

    def _pick_image(self) -> None:
        if path := self._open("Show an image", IMAGE_FILTER):
            self._show(Source(SourceKind.IMAGE, path=path))
        else:
            self._sync_source()

    def _change_effects(self, **changes: object) -> None:
        current = (self._webcam.effects if self._webcam else None) or Effects()
        try:
            effects = dataclasses.replace(current, **changes)  # type: ignore[arg-type]
        except ValueError as e:
            log.warning("ui.effects.invalid", changes=changes, error=str(e))
            self.show_error(str(e))
            return
        log.info("ui.effects", changes={k: str(v) for k, v in changes.items()})
        self._effects_label.setText("Applying…")
        self._bridge.do(lambda c: c.set_effects(effects))

    def _pick_face(self) -> None:
        if path := self._open("Photo of the face", IMAGE_FILTER):
            self._change_effects(face=path)

    def _pick_smiley(self) -> None:
        if path := self._open("Smiley", IMAGE_FILTER):
            self._change_effects(smiley=path)

    def _pick_background(self) -> None:
        if path := self._open("Background image", IMAGE_FILTER):
            self._change_effects(background=Background.IMAGE, background_image=path)
        else:
            self._sync_background()

    def _pick_background_video(self) -> None:
        if path := self._open("Background video", VIDEO_FILTER):
            self._change_effects(background=Background.VIDEO, background_video=path)
        else:
            self._sync_background()

    def _pick_background_url(self) -> None:
        url, ok = QInputDialog.getText(
            self, "Background video", "Address of the video (YouTube...):"
        )
        url = url.strip()
        if ok and url:
            if not url.startswith(("http://", "https://")):
                self.show_error(f"Not a web address: {url}")
                return
            self._change_effects(background=Background.VIDEO, background_video=url)

    def _sync_background(self) -> None:
        """The button of the background in use (after a cancelled pick)."""
        if self._webcam is not None and self._webcam.effects is not None:
            self._background_buttons[self._webcam.effects.background].setChecked(True)

    def _pick_audio(self) -> None:
        if path := self._open("Play into the microphone", AUDIO_FILTER):
            replace, loop = self._replace.isChecked(), self._loop_audio.isChecked()
            log.info("ui.play", path=path, loop=loop, replace=replace)
            self._bridge.do(lambda c: c.microphone.play(path, loop=loop, replace=replace))

    def _pick_camera(self, index: int) -> None:
        path = self._camera_combo.itemData(index)
        log.info("ui.camera", path=path)
        self._bridge.do(lambda c: c.set_camera(path))

    def _pick_microphone(self, index: int) -> None:
        name = self._microphone_combo.itemData(index)
        log.info("ui.microphone", name=name)
        self._bridge.do(lambda c: c.microphone.set_microphone(name))

    def _play_sound(self, name: str) -> None:
        log.info("ui.sound", name=name)
        self._bridge.do(lambda c: c.microphone.play_sound(name))

    def show_error(self, message: str) -> None:
        log.debug("ui.error_shown", message=message)
        self._error.setText(message)
        self._error.show()
        self._error_timer.start()

    # --- Updates -----------------------------------------------------------------

    def _on_connected(self, connected: bool) -> None:
        self._connection.setText(
            "" if connected else "⚠ The daemon isn't running: start fake-webcam.service"
        )
        self._connection.setVisible(not connected)
        for box in self.findChildren(QGroupBox):
            box.setEnabled(connected)

    def _on_webcam(self, status: Status) -> None:
        self._webcam = status
        source = status.source
        what = {
            SourceKind.CAMERA: "the camera",
            SourceKind.FREEZE: "a frozen frame",
            SourceKind.LOOP: f"a {source.seconds or 5:g} s loop",
            SourceKind.VIDEO: f"the video {Path(source.path or '').name}",
            SourceKind.IMAGE: f"the image {Path(source.path or '').name}",
        }[source.kind]
        apps = f"{status.consumers} app{'s' if status.consumers != 1 else ''}"
        camera = "on" if status.camera_open else "off"
        text = f"Showing <b>{what}</b> to {apps} · camera {camera}"
        if status.error:
            text += f"<br><span style='color:#f85149'>{status.error}</span>"
        if status.warning:
            text += f"<br><span style='color:#f0883e'>⚠ {status.warning}</span>"
        self._webcam_label.setText(text)
        self._sync_source()
        self._select(self._camera_combo, status.camera.path if status.camera else None)
        effects = status.effects or Effects()
        self._background_buttons[effects.background].setChecked(True)
        if not self._blur.isSliderDown():
            self._blur.setValue(effects.blur)
        self._blur.setEnabled(effects.background == Background.BLUR)
        self._loop_background.setChecked(effects.background_loop)
        self._loop_background.setEnabled(effects.background == Background.VIDEO)
        self._mirror.setChecked(effects.mirror)
        self._face.setText(f"Face: {Path(effects.face).name}" if effects.face else "Your face")
        if not self._mouth.isSliderDown():
            self._mouth.setValue(effects.mouth)
        self._mouth.setEnabled(effects.face is not None)
        self._face_model.setCurrentIndex(max(0, self._face_model.findData(effects.face_model)))
        self._face_model.setEnabled(effects.face is not None)
        index = self._smiley.findData(effects.smiley)
        if index < 0:  # An image, or an emoji from the CLI.
            assert effects.smiley is not None
            label = Path(effects.smiley).name if "/" in effects.smiley else effects.smiley
            self._smiley.addItem(label, effects.smiley)
            index = self._smiley.count() - 1
        self._smiley.setCurrentIndex(index)
        if not self._text.hasFocus():
            self._text.setText(effects.text or "")
        busy = effects.background != Background.NONE or effects.mirror or effects.text
        busy = busy or effects.face or effects.smiley
        if status.effects_loading:
            self._effects_label.setText(status.effects_loading)
        else:
            self._effects_label.setText(
                f"{status.frame_time:g} ms per frame, on {status.effects_device}" if busy else ""
            )

    def _sync_source(self) -> None:
        if self._webcam is not None:
            self._source_buttons[self._webcam.source.kind].setChecked(True)

    def _on_microphone(self, status: MicrophoneStatus | str) -> None:
        self._microphone = status
        if isinstance(status, str):
            self._microphone_label.setText(f"Unavailable: {status}")
            for child in self._microphone_box.findChildren(QWidget):
                if child is not self._microphone_label:
                    child.setEnabled(False)
            self._soundboard_box.setEnabled(False)
            return
        for child in self._microphone_box.findChildren(QWidget):
            child.setEnabled(True)
        self._soundboard_box.setEnabled(True)
        apps = f"{status.consumers} app{'s' if status.consumers != 1 else ''}"
        real = "muted" if status.muted else ("on" if status.microphone_open else "off")
        text = f"Heard by {apps} · microphone {real}"
        if status.error:
            text += f"<br><span style='color:#f85149'>{status.error}</span>"
        self._microphone_label.setText(text)
        self._mute.setChecked(status.muted)
        self._hear.setChecked(status.monitor)
        self._mute.setText("Unmute" if status.muted else "Mute")
        if not self._volume.isSliderDown():
            self._volume.setValue(round(status.volume * 100))
        self._stop.setEnabled(bool(status.playing))
        self._playing_label.setText(
            "<br>".join(
                f"▶ {Path(p.path).name}" + (" (instead of me)" if p.replace else "")
                for p in status.playing
            )
        )
        self._playing_label.setVisible(bool(status.playing))
        self._select(self._microphone_combo, status.microphone.name if status.microphone else None)

    def _on_cameras(self, cameras: list[Camera]) -> None:
        self._fill(self._camera_combo, [(c.name, c.path) for c in cameras])
        if self._webcam is not None and self._webcam.camera is not None:
            self._select(self._camera_combo, self._webcam.camera.path)

    def _on_microphones(self, microphones: list[Microphone]) -> None:
        self._fill(self._microphone_combo, [(m.description, m.name) for m in microphones])
        status = self._microphone
        if isinstance(status, MicrophoneStatus) and status.microphone is not None:
            self._select(self._microphone_combo, status.microphone.name)

    def _on_sounds(self, sounds: list[Sound]) -> None:
        while (item := self._sounds_layout.takeAt(0)) is not None:
            if widget := item.widget():
                widget.deleteLater()
        if not sounds:
            hint = QLabel(f"Put audio files in<br><code>{self._sounds_hint}</code>")
            hint.setWordWrap(True)
            self._sounds_layout.addWidget(hint, 0, 0)
            return
        for i, s in enumerate(sounds):
            button = QPushButton(s.name)
            button.clicked.connect(partial(self._play_sound, s.name))
            self._sounds_layout.addWidget(button, i // SOUND_COLUMNS, i % SOUND_COLUMNS)

    @staticmethod
    def _fill(combo: QComboBox, items: list[tuple[str, str]]) -> None:
        combo.clear()
        for text, data in items:
            combo.addItem(text, data)

    @staticmethod
    def _select(combo: QComboBox, data: str | None) -> None:
        """Select the item for `data`, adding one if the daemon uses something unlisted."""
        if data is None:
            combo.setCurrentIndex(-1)
            return
        index = combo.findData(data)
        if index < 0:
            combo.addItem(f"{data} (not found)", data)
            index = combo.count() - 1
        combo.setCurrentIndex(index)

    # --- Window ------------------------------------------------------------------

    def toggle(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self._bridge.refresh_lists()
            self.show()
            self.raise_()
            self.activateWindow()
