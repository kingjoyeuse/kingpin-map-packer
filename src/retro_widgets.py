"""Custom 1999-cool industrial Qt widgets (chiseled 3D bevels, hardware LEDs,
engraved steel title banner, Winamp/Quake segmented LED progress bar, and drop zones)."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Callable, List, Optional, Sequence

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QPolygon,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import APP_VERSION, BANNER_ATTRIBUTION, BANNER_TITLE

# --- 1999 Industrial Gunmetal / Kingpin Amber / CRT Cyan Palette ---
PALETTE = {
    "chassis": "#21252B",
    "panel": "#2B313A",
    "panel_alt": "#262C34",
    "well": "#11151A",
    "well_alt": "#161B22",
    "bevel_hi": "#5A6575",
    "bevel_hi_soft": "#404956",
    "bevel_lo": "#0B0E12",
    "bevel_lo_soft": "#171C23",
    "text": "#E5E9F0",
    "text_muted": "#9AA6B6",
    "amber": "#EA9A2E",
    "amber_dark": "#B55220",
    "amber_hi": "#F7C574",
    "cyan": "#3EDAE8",
    "cyan_dim": "#1F7C86",
    "green": "#39E66D",
    "red": "#FF4D4D",
    "red_bg": "#3E1519",
    "warn_bg": "#3A2B12",
}

RETRO_QSS = """
QMainWindow, QDialog {
    background-color: #21252B;
    color: #E5E9F0;
    font-family: "Tahoma", "Segoe UI", sans-serif;
    font-size: 9pt;
}

QWidget {
    color: #E5E9F0;
    font-family: "Tahoma", "Segoe UI", sans-serif;
    font-size: 9pt;
}

QLabel {
    background: transparent;
}

QLabel#sectionHeader {
    color: #EA9A2E;
    font-weight: bold;
    font-size: 8.5pt;
    letter-spacing: 0.6px;
}

QLabel#mutedLabel {
    color: #9AA6B6;
    font-size: 8.5pt;
}

QLabel#monoPath {
    font-family: "Consolas", "Lucida Console", monospace;
    font-size: 8.5pt;
    color: #3EDAE8;
}

QLineEdit {
    background-color: #11151A;
    color: #E5E9F0;
    font-family: "Consolas", "Lucida Console", monospace;
    font-size: 8.5pt;
    padding: 3px 6px;
    border-top: 2px solid #0B0E12;
    border-left: 2px solid #0B0E12;
    border-bottom: 2px solid #4A5463;
    border-right: 2px solid #4A5463;
    selection-background-color: #B55220;
    selection-color: #FFFFFF;
}

QLineEdit:focus {
    border-top: 2px solid #1E6D77;
    border-left: 2px solid #1E6D77;
    border-bottom: 2px solid #3EDAE8;
    border-right: 2px solid #3EDAE8;
}

QPushButton {
    background-color: #343B46;
    color: #E8ECF2;
    font-weight: bold;
    font-size: 8.5pt;
    padding: 4px 10px;
    border-top: 2px solid #5D6878;
    border-left: 2px solid #5D6878;
    border-bottom: 2px solid #0C0F14;
    border-right: 2px solid #0C0F14;
}

QPushButton:hover {
    background-color: #3E4754;
    color: #FFFFFF;
}

QPushButton:pressed {
    background-color: #252B33;
    border-top: 2px solid #0C0F14;
    border-left: 2px solid #0C0F14;
    border-bottom: 2px solid #545E6D;
    border-right: 2px solid #545E6D;
    padding-top: 5px;
    padding-left: 11px;
    padding-bottom: 3px;
    padding-right: 9px;
}

QPushButton:disabled {
    background-color: #262B32;
    color: #66707E;
    border-top: 2px solid #38404B;
    border-left: 2px solid #38404B;
    border-bottom: 2px solid #14181D;
    border-right: 2px solid #14181D;
}

QPushButton#miniBtn {
    padding: 2px 4px;
    font-size: 8.5pt;
}

QPushButton#miniBtn:pressed {
    padding-top: 3px;
    padding-left: 5px;
    padding-bottom: 1px;
    padding-right: 3px;
}

QPushButton#filterBtn {
    padding: 2px 7px;
    font-size: 8pt;
    background-color: #2A3038;
}

QPushButton#filterBtn:checked {
    background-color: #163038;
    color: #3EDAE8;
    border-top: 2px solid #0B0E12;
    border-left: 2px solid #0B0E12;
    border-bottom: 2px solid #3EDAE8;
    border-right: 2px solid #3EDAE8;
}

QPushButton#makeZipBtn {
    background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #EDA43A, stop:1 #C76F19);
    color: #11151A;
    font-weight: bold;
    font-size: 9.5pt;
    letter-spacing: 0.7px;
    padding: 6px 16px;
    border-top: 2px solid #FAD28C;
    border-left: 2px solid #FAD28C;
    border-bottom: 2px solid #4A2306;
    border-right: 2px solid #4A2306;
}

QPushButton#makeZipBtn:hover {
    background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #F6B64E, stop:1 #D97E22);
}

QPushButton#makeZipBtn:pressed {
    background-color: #B46014;
    border-top: 2px solid #4A2306;
    border-left: 2px solid #4A2306;
    border-bottom: 2px solid #F2BF6A;
    border-right: 2px solid #F2BF6A;
}

QPushButton#makeZipBtn:disabled {
    background-color: #3C3832;
    color: #777168;
    border-top: 2px solid #4D4840;
    border-left: 2px solid #4D4840;
    border-bottom: 2px solid #1C1A17;
    border-right: 2px solid #1C1A17;
}

QPushButton#makeIndivBtn {
    background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #35B6C4, stop:1 #1B7682);
    color: #0B1216;
    font-weight: bold;
    font-size: 9.5pt;
    letter-spacing: 0.7px;
    padding: 6px 14px;
    border-top: 2px solid #8CEEF7;
    border-left: 2px solid #8CEEF7;
    border-bottom: 2px solid #092B30;
    border-right: 2px solid #092B30;
}

QPushButton#makeIndivBtn:hover {
    background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #4AC9D6, stop:1 #228B99);
}

QPushButton#makeIndivBtn:pressed {
    background-color: #165E68;
    border-top: 2px solid #092B30;
    border-left: 2px solid #092B30;
    border-bottom: 2px solid #75E2EC;
    border-right: 2px solid #75E2EC;
}

QPushButton#makeIndivBtn:disabled {
    background-color: #263136;
    color: #5E6D75;
    border-top: 2px solid #36454C;
    border-left: 2px solid #36454C;
    border-bottom: 2px solid #12181C;
    border-right: 2px solid #12181C;
}

QPushButton#accentCyanBtn {
    background-color: #1F4750;
    color: #BDF6FC;
    border-top: 2px solid #479AA8;
    border-left: 2px solid #479AA8;
    border-bottom: 2px solid #0B1D22;
    border-right: 2px solid #0B1D22;
}

QPushButton#accentCyanBtn:hover {
    background-color: #275A66;
    color: #FFFFFF;
}

QPushButton#accentCyanBtn:disabled {
    background-color: #242B30;
    color: #5E6B75;
    border-top: 2px solid #363F47;
    border-left: 2px solid #363F47;
    border-bottom: 2px solid #12161A;
    border-right: 2px solid #12161A;
}

QCheckBox {
    spacing: 5px;
    color: #E5E9F0;
    background: transparent;
}

QCheckBox:disabled {
    color: #5C6776;
}

QCheckBox::indicator {
    width: 13px;
    height: 13px;
    background-color: #11151A;
    border-top: 2px solid #0A0D10;
    border-left: 2px solid #0A0D10;
    border-bottom: 2px solid #4C5666;
    border-right: 2px solid #4C5666;
}

QCheckBox::indicator:checked {
    background-color: #30CEDE;
    image: url("__CHECK_CYAN__");
    border: none;
}

QCheckBox::indicator:disabled {
    background-color: #181C22;
    border: 1px solid #2E3641;
    image: none;
}

QCheckBox::indicator:checked:disabled {
    background-color: #262C34;
    image: url("__CHECK_DISABLED__");
    border: none;
}

QTabWidget::pane {
    background-color: #262C34;
    border-top: 2px solid #566170;
    border-left: 2px solid #566170;
    border-bottom: 2px solid #0B0E12;
    border-right: 2px solid #0B0E12;
    top: -1px;
}

QTabBar::tab {
    background-color: #1D2229;
    color: #96A2B2;
    font-weight: bold;
    font-size: 8.5pt;
    padding: 5px 12px;
    margin-right: 2px;
    border-top: 2px solid #414A57;
    border-left: 2px solid #414A57;
    border-right: 2px solid #0B0E12;
    border-bottom: 1px solid #0B0E12;
}

QTabBar::tab:selected {
    background-color: #2C333D;
    color: #F4F7FA;
    border-top: 2px solid #EA9A2E;
    border-left: 2px solid #5A6575;
    border-right: 2px solid #0B0E12;
    border-bottom: 2px solid #2C333D;
}

QTabBar::tab:hover:!selected {
    background-color: #252B33;
    color: #D5DCE6;
}

QTabWidget#mapTabs::pane {
    background-color: transparent;
    border: none;
    top: 0px;
}

QTabWidget#mapTabs[multiMode="true"]::pane {
    background-color: transparent;
    border-top: 2px solid #3EDAE8;
    border-left: none;
    border-right: none;
    border-bottom: none;
    padding-top: 5px;
    top: -1px;
}

QTabWidget#mapTabs > QTabBar::tab {
    background-color: #191E24;
    color: #93A2B3;
    font-family: "Consolas", "Tahoma", monospace;
    font-weight: bold;
    font-size: 8.5pt;
    padding: 5px 10px;
    margin-right: 3px;
    border-top: 2px solid #3C4654;
    border-left: 2px solid #3C4654;
    border-right: 2px solid #0B0E12;
    border-bottom: 1px solid #0B0E12;
}

QTabWidget#mapTabs > QTabBar::tab:selected {
    background-color: #28323D;
    color: #F2FAFC;
    border-top: 2px solid #3EDAE8;
    border-left: 2px solid #59697D;
    border-right: 2px solid #0B0E12;
    border-bottom: 2px solid #28323D;
}

QTabWidget#mapTabs > QTabBar::tab:hover:!selected {
    background-color: #222933;
    color: #DCE6F0;
}

QToolButton#mapTabCloseBtn {
    background-color: #222933;
    color: #9AA8B8;
    font-family: "Consolas", monospace;
    font-weight: bold;
    font-size: 9pt;
    border-top: 1px solid #495464;
    border-left: 1px solid #495464;
    border-bottom: 1px solid #0B0E12;
    border-right: 1px solid #0B0E12;
    margin-right: 4px;
    padding: 0px;
}

QToolButton#mapTabCloseBtn:hover {
    background-color: #7D232A;
    color: #FFFFFF;
    border-top: 1px solid #D96C75;
    border-left: 1px solid #D96C75;
}

QToolButton#mapTabCloseBtn:pressed {
    background-color: #54151A;
}

QTableWidget {
    background-color: #11151A;
    alternate-background-color: #161B22;
    color: #DCE2EB;
    gridline-color: #222933;
    font-family: "Consolas", "Lucida Console", monospace;
    font-size: 8.5pt;
    border-top: 2px solid #090C10;
    border-left: 2px solid #090C10;
    border-bottom: 2px solid #4B5564;
    border-right: 2px solid #4B5564;
    selection-background-color: #224752;
    selection-color: #FFFFFF;
}

QTableWidget::indicator {
    width: 13px;
    height: 13px;
    background-color: #0E1217;
    border-top: 2px solid #07090C;
    border-left: 2px solid #07090C;
    border-bottom: 2px solid #4C5666;
    border-right: 2px solid #4C5666;
}

QTableWidget::indicator:checked {
    background-color: #EA9A2E;
    image: url("__CHECK_AMBER__");
    border: none;
}

QTableWidget::indicator:disabled {
    background-color: #181C22;
    border: 1px solid #2E3641;
    image: none;
}

QTableWidget::indicator:checked:disabled {
    background-color: #262C34;
    image: url("__CHECK_DISABLED__");
    border: none;
}

QHeaderView::section {
    background-color: #2E3540;
    color: #D7DFE9;
    font-family: "Tahoma", "Segoe UI", sans-serif;
    font-weight: bold;
    font-size: 8pt;
    padding: 3px 6px;
    border-top: 2px solid #5A6575;
    border-left: 1px solid #5A6575;
    border-bottom: 2px solid #0B0E12;
    border-right: 2px solid #0B0E12;
}

QPlainTextEdit {
    background-color: #0F1318;
    color: #B7E4E8;
    font-family: "Consolas", "Lucida Console", monospace;
    font-size: 8.5pt;
    border-top: 2px solid #090C10;
    border-left: 2px solid #090C10;
    border-bottom: 2px solid #4B5564;
    border-right: 2px solid #4B5564;
    selection-background-color: #B55220;
}

QSplitter::handle {
    background-color: #21252B;
    width: 6px;
}

QSplitter::handle:hover {
    background-color: #EA9A2E;
}

QScrollArea {
    background: transparent;
    border: none;
}

QScrollBar:vertical {
    background: #14181E;
    width: 14px;
    border-left: 1px solid #0A0D10;
}

QScrollBar::handle:vertical {
    background: #3A424E;
    min-height: 24px;
    border-top: 2px solid #5C6778;
    border-left: 2px solid #5C6778;
    border-bottom: 2px solid #0C0F14;
    border-right: 2px solid #0C0F14;
}

QScrollBar::handle:vertical:hover {
    background: #485261;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

QScrollBar:horizontal {
    background: #14181E;
    height: 14px;
    border-top: 1px solid #0A0D10;
}

QScrollBar::handle:horizontal {
    background: #3A424E;
    min-width: 24px;
    border-top: 2px solid #5C6778;
    border-left: 2px solid #5C6778;
    border-bottom: 2px solid #0C0F14;
    border-right: 2px solid #0C0F14;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}

QToolTip {
    background-color: #151A20;
    color: #F0F4F8;
    border: 1px solid #EA9A2E;
    padding: 4px 6px;
    font-family: "Consolas", "Tahoma", monospace;
    font-size: 8.5pt;
}
"""


def get_retro_qss() -> str:
    """Return the retro stylesheet with resolved checkbox icon asset paths."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    cyan_path = (base / "assets" / "check_cyan.png").as_posix()
    amber_path = (base / "assets" / "check_amber.png").as_posix()
    disabled_path = (base / "assets" / "check_disabled.png").as_posix()
    return (
        RETRO_QSS.replace("__CHECK_CYAN__", cyan_path)
        .replace("__CHECK_AMBER__", amber_path)
        .replace("__CHECK_DISABLED__", disabled_path)
    )


class ElidedLabel(QLabel):
    """Single-line label that elides gracefully without expanding parent cards or clipping sibling buttons."""

    def __init__(self, text: str = "", mode: Qt.TextElideMode = Qt.ElideMiddle, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self._elide_mode = mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(40)
        super().setText(text)

    def setText(self, text: str) -> None:
        self._full_text = text
        self._update_elided()

    def fullText(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        avail = max(20, self.width() - 2)
        elided = QFontMetrics(self.font()).elidedText(self._full_text, self._elide_mode, avail)
        super().setText(elided)


class StatusLED(QWidget):
    """Recessed 1999 hardware rack-unit status LED with metallic bezel & glowing specular core."""

    COLOR_MAP = {
        "green": (QColor("#7BFF9E"), QColor("#2BE062"), QColor("#0E4A22")),
        "amber": (QColor("#FFE08A"), QColor("#EA9A2E"), QColor("#573208")),
        "red": (QColor("#FF9494"), QColor("#FF3B3B"), QColor("#5A0F12")),
        "cyan": (QColor("#B8FAFF"), QColor("#3EDAE8"), QColor("#0E4B54")),
        "off": (QColor("#525B68"), QColor("#2D333C"), QColor("#15191E")),
    }

    def __init__(self, diameter: int = 12, state: str = "off", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._diameter = diameter
        self._state = state
        self.setFixedSize(diameter + 4, diameter + 4)

    def set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state if state in self.COLOR_MAP else "off"
            self.update()

    def state(self) -> str:
        return self._state

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        r = self._diameter / 2.0

        # Sunken metallic bezel ring
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#0B0E12"))
        p.drawEllipse(QPoint(int(cx), int(cy)), int(r + 1), int(r + 1))

        hi, mid, dark = self.COLOR_MAP.get(self._state, self.COLOR_MAP["off"])
        grad = QRadialGradient(cx - r * 0.28, cy - r * 0.28, r * 1.15)
        grad.setColorAt(0.0, hi)
        grad.setColorAt(0.55, mid)
        grad.setColorAt(1.0, dark)
        p.setBrush(QBrush(grad))
        p.drawEllipse(QRect(int(cx - r), int(cy - r), int(self._diameter), int(self._diameter)))

        # Crisp specular glint
        if self._state != "off":
            p.setBrush(QColor(255, 255, 255, 195))
            glint = max(2, int(self._diameter * 0.22))
            p.drawEllipse(int(cx - r * 0.48), int(cy - r * 0.48), glint, glint)


class BevelPanel(QFrame):
    """Authentic 2px 3D chiseled raised or sunken gunmetal bevel panel."""

    def __init__(self, sunken: bool = False, bg_color: Optional[str] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._sunken = sunken
        self._bg = QColor(bg_color or (PALETTE["well"] if sunken else PALETTE["panel"]))
        self._highlight_border: Optional[QColor] = None
        self.setContentsMargins(6, 6, 6, 6)

    def set_highlight_border(self, color: Optional[str]) -> None:
        self._highlight_border = QColor(color) if color else None
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        r = self.rect()
        p.fillRect(r, self._bg)

        x0, y0, x1, y1 = r.left(), r.top(), r.right(), r.bottom()
        if self._sunken:
            tl_out, tl_in = QColor("#090C10"), QColor("#171C23")
            br_out, br_in = QColor("#545F6E"), QColor("#363E4A")
        else:
            tl_out, tl_in = QColor("#5D6878"), QColor("#3E4652")
            br_out, br_in = QColor("#0A0D11"), QColor("#181D24")

        # Outer bevel
        p.setPen(tl_out)
        p.drawLine(x0, y0, x1, y0)
        p.drawLine(x0, y0, x0, y1)
        p.setPen(br_out)
        p.drawLine(x0, y1, x1, y1)
        p.drawLine(x1, y0, x1, y1)

        # Inner bevel
        p.setPen(tl_in)
        p.drawLine(x0 + 1, y0 + 1, x1 - 1, y0 + 1)
        p.drawLine(x0 + 1, y0 + 1, x0 + 1, y1 - 1)
        p.setPen(br_in)
        p.drawLine(x0 + 1, y1 - 1, x1 - 1, y1 - 1)
        p.drawLine(x1 - 1, y0 + 1, x1 - 1, y1 - 1)

        # Active drag-over dashed accent
        if self._highlight_border is not None:
            pen = QPen(self._highlight_border, 2, Qt.DashLine)
            p.setPen(pen)
            p.drawRect(r.adjusted(3, 3, -3, -3))


class TitleBannerWidget(QWidget):
    """Compact 1999 industrial brushed-steel header plate with rivets, hazard trim,
    engraved 'KINGPIN MAP PACKER — by Joyeuse & Gravitas' title, and sunken CRT telemetry box."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(58)
        self._format_tag = "NO BSP"
        self._status_line = "DROP A .BSP TO SCAN"
        self._led_bsp = "off"
        self._led_stock = "off"
        self._led_ready = "off"

    def set_telemetry(
        self,
        format_tag: str,
        status_line: str,
        led_bsp: str = "off",
        led_stock: str = "off",
        led_ready: str = "off",
    ) -> None:
        self._format_tag = format_tag
        self._status_line = status_line
        self._led_bsp = led_bsp
        self._led_stock = led_stock
        self._led_ready = led_ready
        self.update()

    def _draw_rivet(self, p: QPainter, x: int, y: int) -> None:
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#0B0E12"))
        p.drawEllipse(x - 4, y - 4, 8, 8)
        p.setBrush(QColor("#697586"))
        p.drawEllipse(x - 3, y - 3, 6, 6)
        p.setPen(QColor("#232830"))
        p.drawLine(x - 2, y, x + 2, y)

    def _draw_mini_led(self, p: QPainter, x: int, y: int, state: str, label: str) -> None:
        hi, mid, dark = StatusLED.COLOR_MAP.get(state, StatusLED.COLOR_MAP["off"])
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#090C10"))
        p.drawEllipse(x - 5, y - 5, 10, 10)
        grad = QRadialGradient(x - 1.5, y - 1.5, 5.5)
        grad.setColorAt(0.0, hi)
        grad.setColorAt(0.6, mid)
        grad.setColorAt(1.0, dark)
        p.setBrush(QBrush(grad))
        p.drawEllipse(x - 4, y - 4, 8, 8)

        lbl_font = QFont("Consolas", 7)
        lbl_font.setBold(True)
        p.setFont(lbl_font)
        p.setPen(QColor("#9BA8B8"))
        p.drawText(QRect(x - 22, y + 7, 44, 12), Qt.AlignCenter, label)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()

        # Brushed steel vertical gradient
        bg = QLinearGradient(0, 0, 0, h)
        bg.setColorAt(0.0, QColor("#363E49"))
        bg.setColorAt(0.45, QColor("#2A3039"))
        bg.setColorAt(1.0, QColor("#1E232A"))
        p.fillRect(0, 0, w, h, bg)

        # Subtle CRT/machined horizontal micro-lines
        p.setPen(QColor(15, 19, 24, 55))
        for y in range(2, h - 2, 3):
            p.drawLine(2, y, w - 3, y)

        # Outer 2px 3D raised bevel
        p.setPen(QColor("#616D7E"))
        p.drawLine(0, 0, w - 1, 0)
        p.drawLine(0, 0, 0, h - 1)
        p.setPen(QColor("#0A0D11"))
        p.drawLine(0, h - 1, w - 1, h - 1)
        p.drawLine(w - 1, 0, w - 1, h - 1)

        # Left industrial amber-rust hazard accent bar
        bar_rect = QRect(4, 4, 12, h - 8)
        bar_grad = QLinearGradient(4, 4, 4, h - 4)
        bar_grad.setColorAt(0.0, QColor("#F2A83B"))
        bar_grad.setColorAt(1.0, QColor("#B24A1C"))
        p.fillRect(bar_rect, bar_grad)
        p.save()
        p.setClipRect(bar_rect)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#1A1E24"))
        for sy in range(-12, h + 12, 12):
            poly = QPolygon([QPoint(4, sy), QPoint(16, sy - 6), QPoint(16, sy - 1), QPoint(4, sy + 5)])
            p.drawPolygon(poly)
        p.restore()
        p.setPen(QColor("#0D1015"))
        p.drawRect(bar_rect)

        # Corner rivets
        self._draw_rivet(p, 24, 10)
        self._draw_rivet(p, 24, h - 10)
        self._draw_rivet(p, w - 10, 10)
        self._draw_rivet(p, w - 10, h - 10)

        # Engraved Title & Attribution ("KINGPIN MAP PACKER — by Joyeuse & Gravitas")
        title_x = 36
        title_font = QFont("Tahoma", 13)
        title_font.setBold(True)
        title_font.setLetterSpacing(QFont.AbsoluteSpacing, 1.2)
        p.setFont(title_font)

        # Drop shadow (engraved effect)
        p.setPen(QColor("#090C10"))
        p.drawText(title_x + 1, 25, BANNER_TITLE)
        p.setPen(QColor("#F2F5F9"))
        p.drawText(title_x, 24, BANNER_TITLE)

        # Amber attribution line right below + subtle version tag (exact matched shadow offsets)
        sub_font = QFont("Consolas", 9)
        sub_font.setBold(True)
        p.setFont(sub_font)
        attr_text = f"— {BANNER_ATTRIBUTION}"
        ver_text = f"[v{APP_VERSION} • IBSP/QBSP v38]"
        tag_x = title_x + p.fontMetrics().horizontalAdvance(attr_text + "  ")

        p.setPen(QColor("#090C10"))
        p.drawText(title_x + 1, 45, attr_text)
        p.setPen(QColor("#F0A63A"))
        p.drawText(title_x, 44, attr_text)

        p.setPen(QColor("#090C10"))
        p.drawText(tag_x + 1, 45, ver_text)
        p.setPen(QColor("#8090A4"))
        p.drawText(tag_x, 44, ver_text)

        # Right-side sunken LCD telemetry readout + 3 hardware LEDs
        lcd_w = min(355, max(240, w - 455))
        if w > 640:
            lcd_x = w - lcd_w - 22
            lcd_rect = QRect(lcd_x, 7, lcd_w, h - 14)
            p.fillRect(lcd_rect, QColor("#0D1217"))
            # Sunken bevel on LCD
            p.setPen(QColor("#07090C"))
            p.drawLine(lcd_rect.left(), lcd_rect.top(), lcd_rect.right(), lcd_rect.top())
            p.drawLine(lcd_rect.left(), lcd_rect.top(), lcd_rect.left(), lcd_rect.bottom())
            p.setPen(QColor("#4F5A6A"))
            p.drawLine(lcd_rect.left(), lcd_rect.bottom(), lcd_rect.right(), lcd_rect.bottom())
            p.drawLine(lcd_rect.right(), lcd_rect.top(), lcd_rect.right(), lcd_rect.bottom())

            # LCD text on left half of LCD box
            text_w = lcd_w - 134
            f1 = QFont("Consolas", 8)
            f1.setBold(True)
            p.setFont(f1)
            p.setPen(QColor("#3EDAE8"))
            p.drawText(QRect(lcd_x + 8, 10, text_w, 16), Qt.AlignVCenter | Qt.AlignLeft, self._format_tag)

            f2 = QFont("Consolas", 8)
            p.setFont(f2)
            p.setPen(QColor("#A7F3B5") if self._led_ready == "green" else QColor("#F0C26C"))
            elided = p.fontMetrics().elidedText(self._status_line, Qt.ElideRight, text_w)
            p.drawText(QRect(lcd_x + 8, 28, text_w, 16), Qt.AlignVCenter | Qt.AlignLeft, elided)

            # Vertical divider inside LCD
            div_x = lcd_x + lcd_w - 124
            p.setPen(QColor("#222B35"))
            p.drawLine(div_x, 12, div_x, h - 12)

            # 3 Hardware LEDs
            self._draw_mini_led(p, div_x + 22, 22, self._led_bsp, "BSP")
            self._draw_mini_led(p, div_x + 62, 22, self._led_stock, "STOCK")
            self._draw_mini_led(p, div_x + 102, 22, self._led_ready, "PACK")


class SegmentedProgressBar(QWidget):
    """Retro 1999 Winamp / industrial discrete-segment LED progress bar."""

    def __init__(self, segments: int = 28, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._segments = segments
        self._value = 0.0  # 0.0 .. 1.0
        self._label = "IDLE — DROP A .BSP TO BEGIN"
        self._mode = "cyan"  # "cyan", "green", "amber", "red"
        self.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_progress(self, fraction: float, label: str = "", mode: str = "cyan") -> None:
        self._value = max(0.0, min(1.0, float(fraction)))
        if label:
            self._label = label
        self._mode = mode
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        w, h = self.width(), self.height()

        # Sunken obsidian trough
        p.fillRect(0, 0, w, h, QColor("#0C1015"))
        p.setPen(QColor("#07090C"))
        p.drawLine(0, 0, w - 1, 0)
        p.drawLine(0, 0, 0, h - 1)
        p.setPen(QColor("#525D6C"))
        p.drawLine(0, h - 1, w - 1, h - 1)
        p.drawLine(w - 1, 0, w - 1, h - 1)

        inner_x, inner_y = 4, 4
        inner_w, inner_h = max(10, w - 8), h - 8
        gap = 2
        seg_count = max(12, min(40, inner_w // 12))
        seg_w = (inner_w - gap * (seg_count - 1)) / seg_count
        lit_count = int(round(self._value * seg_count))

        for i in range(seg_count):
            sx = int(inner_x + i * (seg_w + gap))
            sw = max(3, int(seg_w))
            if i < lit_count:
                if self._mode == "green":
                    col_top, col_bot = QColor("#6BFF94"), QColor("#23B850")
                elif self._mode == "red":
                    col_top, col_bot = QColor("#FF7A7A"), QColor("#C92A2A")
                elif self._mode == "amber":
                    col_top, col_bot = QColor("#FAD074"), QColor("#D47B1B")
                else:
                    # Classic cyan -> emerald -> amber meter sweep
                    ratio = i / max(1, seg_count - 1)
                    if ratio < 0.65:
                        col_top, col_bot = QColor("#6AF0FA"), QColor("#1FA5B5")
                    elif ratio < 0.88:
                        col_top, col_bot = QColor("#6BFF94"), QColor("#24B350")
                    else:
                        col_top, col_bot = QColor("#FAD074"), QColor("#D47B1B")
                g = QLinearGradient(sx, inner_y, sx, inner_y + inner_h)
                g.setColorAt(0.0, col_top)
                g.setColorAt(1.0, col_bot)
                p.fillRect(sx, inner_y, sw, inner_h, g)
            else:
                p.fillRect(sx, inner_y, sw, inner_h, QColor("#182029"))

        # Crisp centered monospace status overlay with subtle dark backing plate for legibility
        font = QFont("Consolas", 8)
        font.setBold(True)
        p.setFont(font)
        text = self._label
        tw = p.fontMetrics().horizontalAdvance(text) + 14
        pill_x = max(6, (w - tw) // 2)
        pill_w = min(w - 12, tw)
        p.fillRect(pill_x, 5, pill_w, h - 10, QColor(11, 15, 20, 210))
        p.setPen(QColor("#EFF5FA"))
        elided = p.fontMetrics().elidedText(text, Qt.ElideRight, pill_w - 8)
        p.drawText(QRect(pill_x + 4, 4, pill_w - 8, h - 8), Qt.AlignCenter, elided)


class FileDropPanel(BevelPanel):
    """BevelPanel that accepts native Windows drag-and-drop of local files matching optional extensions."""

    filesDropped = Signal(list)  # List[Path]

    def __init__(
        self,
        allowed_exts: Optional[Sequence[str]] = None,
        sunken: bool = False,
        bg_color: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(sunken=sunken, bg_color=bg_color, parent=parent)
        self._allowed = {e.lower() for e in allowed_exts} if allowed_exts else None
        self.setAcceptDrops(True)

    def _extract_matching_paths(self, event) -> List[Path]:
        mime = event.mimeData()
        if not mime or not mime.hasUrls():
            return []
        matched: List[Path] = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            p = Path(url.toLocalFile())
            if not p.is_file():
                continue
            if self._allowed is None or p.suffix.lower() in self._allowed:
                matched.append(p)
        return matched

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._extract_matching_paths(event):
            self.set_highlight_border(PALETTE["cyan"])
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.set_highlight_border(None)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self.set_highlight_border(None)
        paths = self._extract_matching_paths(event)
        if paths:
            event.acceptProposedAction()
            self.filesDropped.emit(paths)
        else:
            event.ignore()


class ClickableThumbnail(QLabel):
    """Beveled sunken preview label for voting .pcx thumbnails; click to inspect 1:1."""

    clicked = Signal()

    def __init__(self, width: int = 96, height: int = 64, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(width + 4, height + 4)
        self.setAlignment(Qt.AlignCenter)
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet(
            "background-color: #0D1116; color: #667385; font-family: Consolas; font-size: 7.5pt; "
            "border-top: 2px solid #080B0E; border-left: 2px solid #080B0E; "
            "border-bottom: 2px solid #4F5B6B; border-right: 2px solid #4F5B6B;"
        )
        self.setText("NO PCX\n192x128")

    def set_preview_pixmap(self, pixmap: Optional[QPixmap]) -> None:
        if pixmap is None or pixmap.isNull():
            self.setPixmap(QPixmap())
            self.setText("NO PCX\n192x128")
        else:
            self.setText("")
            scaled = pixmap.scaled(
                self.width() - 4,
                self.height() - 4,
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            self.setPixmap(scaled)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)
