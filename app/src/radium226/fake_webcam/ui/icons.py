"""The tray icon, drawn: a camera whose colour says what the fake webcam shows."""

from enum import Enum

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap


class State(Enum):
    DISCONNECTED = "#8a8a8a"
    LIVE = "#3fb950"  # the real camera
    FAKE = "#f0883e"  # freeze, loop, video, image
    ERROR = "#f85149"


class Badge(Enum):
    NONE = None
    MUTED = "#f85149"
    PLAYING = "#58a6ff"


def icon(state: State, badge: Badge = Badge.NONE, size: int = 64) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(state.value))

    s = size / 64
    # Body, and the lens "cone" on the right.
    painter.drawRoundedRect(QRectF(4 * s, 18 * s, 38 * s, 28 * s), 6 * s, 6 * s)
    cone = QPainterPath(QPointF(44 * s, 32 * s))
    cone.lineTo(QPointF(60 * s, 20 * s))
    cone.lineTo(QPointF(60 * s, 44 * s))
    cone.closeSubpath()
    painter.drawPath(cone)

    if badge.value is not None:
        painter.setBrush(QColor(badge.value))
        painter.setPen(Qt.GlobalColor.white)
        painter.drawEllipse(QRectF(38 * s, 38 * s, 24 * s, 24 * s))

    painter.end()
    return QIcon(pixmap)
