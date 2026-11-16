"""Reliable, package-relative Qt icons with a visible fallback."""

from pathlib import Path

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import QPushButton

from core.paths import RESOURCES_DIR


_FALLBACK_TEXT = {
    "back.svg": "<",
    "start.svg": ">",
    "abort.svg": "!",
    "graphs.svg": "G",
    "logs.svg": "L",
    "unlock.svg": "U",
    "save.svg": "S",
    "discard.svg": "X",
    "warning.svg": "!",
}


def _fallback_icon(label: str) -> QIcon:
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor("#1a5da8"), 2))
    painter.setBrush(QColor("#eaf2fb"))
    painter.drawEllipse(2, 2, 28, 28)
    painter.setPen(QColor("#1a5da8"))
    painter.setFont(QFont("Arial", 15, QFont.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignCenter, label[:1] or "?")
    painter.end()
    return QIcon(pixmap)


def load_ui_icon(asset_name: str) -> QIcon:
    """Load an icon from bundled resources, never returning a null icon."""
    path = Path(RESOURCES_DIR) / asset_name
    icon = QIcon(str(path)) if path.is_file() else QIcon()
    if icon.isNull():
        print(f"[UI] Icon unavailable: {path}; using generated fallback")
        return _fallback_icon(_FALLBACK_TEXT.get(asset_name, "?"))
    return icon


def set_labeled_button_icon(button: QPushButton, asset_name: str, label: str,
                            *, size: int = 18) -> None:
    """Set a stable text label and a bundled icon on a functional control."""
    button.setText(label)
    button.setIcon(load_ui_icon(asset_name))
    button.setIconSize(QSize(size, size))
    button.setProperty("uiIconAsset", asset_name)
