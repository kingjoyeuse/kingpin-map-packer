"""Interactive 1999-cool Voting Thumbnail Studio dialog for Kingpin Map Packer.

Supports dropping or browsing any image, dragging to pan, wheel/slider/button zoom,
authentic 2px Kingpin border presets, live 1:1 192x128 preview, and direct export
to a validated 8-bit indexed PCX (palette slot 255 unused).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PIL import Image
from PySide6.QtCore import QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QFont,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .retro_widgets import PALETTE, BevelPanel, ElidedLabel, StatusLED, get_retro_qss
from .thumbnail_maker import (
    BORDER_PRESETS,
    MAX_ZOOM,
    MIN_ZOOM,
    SUPPORTED_IMAGE_EXTS,
    TARGET_H,
    TARGET_W,
    CropTransform,
    clamp_transform,
    export_kingpin_pcx,
    load_source_image,
    pan_by_output_pixels,
    quantize_kingpin_pcx,
    render_thumbnail_rgb,
    zoom_around_output_point,
)

CANVAS_SCALE = 3  # 576 x 384 interactive canvas = exact 3x of 192x128
CANVAS_W = TARGET_W * CANVAS_SCALE
CANVAS_H = TARGET_H * CANVAS_SCALE


def _pil_rgb_to_qpixmap(img: Image.Image) -> QPixmap:
    if img.mode != "RGB":
        img = img.convert("RGB")
    raw = img.tobytes("raw", "RGB")
    qimg = QImage(raw, img.width, img.height, img.width * 3, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


class ThumbnailCropCanvas(QWidget):
    """Interactive 576x384 (3x of 192x128) drag-to-pan and wheel-to-zoom viewport."""

    transformChanged = Signal()
    imageFileDropped = Signal(Path)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(CANVAS_W + 4, CANVAS_H + 4)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.OpenHandCursor)

        self._source_rgb: Optional[Image.Image] = None
        self._transform = CropTransform()
        self._border_preset = "classic"
        self._show_grid = False
        self._dragging = False
        self._last_pos: Optional[QPointF] = None
        self._drag_hover = False
        self._cached_preview: Optional[QPixmap] = None

    def set_source(self, source_rgb: Optional[Image.Image], transform: Optional[CropTransform] = None) -> None:
        self._source_rgb = source_rgb
        if source_rgb is not None:
            w, h = source_rgb.size
            self._transform = clamp_transform(transform, w, h) if transform else CropTransform.centered(w, h, 1.0)
        else:
            self._transform = CropTransform()
        self._rebuild_preview(high_quality=True)
        self.transformChanged.emit()

    def set_border_preset(self, preset: str) -> None:
        if preset != self._border_preset:
            self._border_preset = preset
            self.update()

    def set_show_grid(self, show: bool) -> None:
        if show != self._show_grid:
            self._show_grid = show
            self.update()

    def set_zoom_centered(self, zoom: float) -> None:
        if self._source_rgb is None:
            return
        w, h = self._source_rgb.size
        self._transform = zoom_around_output_point(
            self._transform, w, h, zoom, TARGET_W / 2.0, TARGET_H / 2.0
        )
        self._rebuild_preview(high_quality=True)
        self.transformChanged.emit()

    def reset_transform(self) -> None:
        if self._source_rgb is None:
            return
        w, h = self._source_rgb.size
        self._transform = CropTransform.centered(w, h, 1.0)
        self._rebuild_preview(high_quality=True)
        self.transformChanged.emit()

    def current_transform(self) -> CropTransform:
        return self._transform

    def is_dragging(self) -> bool:
        return self._dragging

    def _rebuild_preview(self, high_quality: bool = True) -> None:
        if self._source_rgb is None:
            self._cached_preview = None
        else:
            rendered = render_thumbnail_rgb(
                self._source_rgb,
                self._transform,
                border_preset="none",
                out_size=(CANVAS_W, CANVAS_H),
                high_quality=high_quality,
            )
            self._cached_preview = _pil_rgb_to_qpixmap(rendered)
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() in (Qt.LeftButton, Qt.RightButton) and self._source_rgb is not None:
            self._dragging = True
            self._last_pos = event.position()
            self.setCursor(Qt.ClosedHandCursor)
            self.setFocus()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and self._source_rgb is not None and self._last_pos is not None:
            cur = event.position()
            dx_out = (cur.x() - self._last_pos.x()) / float(CANVAS_SCALE)
            dy_out = (cur.y() - self._last_pos.y()) / float(CANVAS_SCALE)
            self._last_pos = cur
            w, h = self._source_rgb.size
            self._transform = pan_by_output_pixels(self._transform, w, h, dx_out, dy_out)
            self._rebuild_preview(high_quality=False)
            self.transformChanged.emit()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() in (Qt.LeftButton, Qt.RightButton) and self._dragging:
            self._dragging = False
            self._last_pos = None
            self.setCursor(Qt.OpenHandCursor)
            self._rebuild_preview(high_quality=True)
            self.transformChanged.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._source_rgb is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        steps = delta / 120.0
        factor = 1.12 ** steps
        new_z = max(MIN_ZOOM, min(MAX_ZOOM, self._transform.zoom * factor))
        pos = event.position()
        out_x = max(0.0, min(float(TARGET_W), (pos.x() - 2.0) / float(CANVAS_SCALE)))
        out_y = max(0.0, min(float(TARGET_H), (pos.y() - 2.0) / float(CANVAS_SCALE)))
        w, h = self._source_rgb.size
        self._transform = zoom_around_output_point(self._transform, w, h, new_z, out_x, out_y)
        self._rebuild_preview(high_quality=True)
        self.transformChanged.emit()
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._source_rgb is None:
            super().keyPressEvent(event)
            return
        w, h = self._source_rgb.size
        step = 8.0 if (event.modifiers() & Qt.ShiftModifier) else 1.0
        key = event.key()
        if key == Qt.Key_Left:
            self._transform = pan_by_output_pixels(self._transform, w, h, -step, 0.0)
        elif key == Qt.Key_Right:
            self._transform = pan_by_output_pixels(self._transform, w, h, step, 0.0)
        elif key == Qt.Key_Up:
            self._transform = pan_by_output_pixels(self._transform, w, h, 0.0, -step)
        elif key == Qt.Key_Down:
            self._transform = pan_by_output_pixels(self._transform, w, h, 0.0, step)
        elif key in (Qt.Key_Plus, Qt.Key_Equal):
            self.set_zoom_centered(self._transform.zoom * 1.15)
            return
        elif key == Qt.Key_Minus:
            self.set_zoom_centered(self._transform.zoom / 1.15)
            return
        elif key == Qt.Key_R:
            self.reset_transform()
            return
        else:
            super().keyPressEvent(event)
            return
        self._rebuild_preview(high_quality=True)
        self.transformChanged.emit()
        event.accept()

    def _first_image_url(self, event) -> Optional[Path]:
        mime = event.mimeData()
        if not mime or not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                    return p
        return None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._first_image_url(event) is not None:
            self._drag_hover = True
            self.update()
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drag_hover = False
        self.update()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self._drag_hover = False
        self.update()
        path = self._first_image_url(event)
        if path is not None:
            event.acceptProposedAction()
            self.imageFileDropped.emit(path)
        else:
            event.ignore()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        w, h = self.width(), self.height()

        # Sunken bevel surround
        p.fillRect(0, 0, w, h, QColor("#0B0F14"))
        p.setPen(QColor("#07090C"))
        p.drawLine(0, 0, w - 1, 0)
        p.drawLine(0, 0, 0, h - 1)
        p.setPen(QColor("#525E6E"))
        p.drawLine(0, h - 1, w - 1, h - 1)
        p.drawLine(w - 1, 0, w - 1, h - 1)

        inner = QRect(2, 2, CANVAS_W, CANVAS_H)

        if self._cached_preview is not None:
            p.drawPixmap(inner, self._cached_preview)

            # Rule-of-thirds optional composition guide (never baked into exported PCX)
            if self._show_grid:
                p.setPen(QPen(QColor(62, 218, 232, 115), 1, Qt.DashLine))
                for mult in (1, 2):
                    gx = inner.left() + (CANVAS_W * mult) // 3
                    gy = inner.top() + (CANVAS_H * mult) // 3
                    p.drawLine(gx, inner.top(), gx, inner.bottom())
                    p.drawLine(inner.left(), gy, inner.right(), gy)

            # Draw crisp scaled Kingpin 2px border overlay (each 1px output ring = 3px on 3x canvas)
            colors = BORDER_PRESETS.get(self._border_preset, BORDER_PRESETS["classic"])[1]
            if colors is not None:
                ring0, ring1 = colors
                p.setPen(Qt.NoPen)
                # Outer ring 0 (3px thick on 3x canvas)
                p.setBrush(QColor(*ring0))
                s = CANVAS_SCALE
                p.drawRect(inner.left(), inner.top(), CANVAS_W, s)
                p.drawRect(inner.left(), inner.top() + CANVAS_H - s, CANVAS_W, s)
                p.drawRect(inner.left(), inner.top(), s, CANVAS_H)
                p.drawRect(inner.left() + CANVAS_W - s, inner.top(), s, CANVAS_H)
                # Inner ring 1 (3px thick immediately inside ring 0)
                p.setBrush(QColor(*ring1))
                p.drawRect(inner.left() + s, inner.top() + s, CANVAS_W - 2 * s, s)
                p.drawRect(inner.left() + s, inner.top() + CANVAS_H - 2 * s, CANVAS_W - 2 * s, s)
                p.drawRect(inner.left() + s, inner.top() + s, s, CANVAS_H - 2 * s)
                p.drawRect(inner.left() + CANVAS_W - 2 * s, inner.top() + s, s, CANVAS_H - 2 * s)
        else:
            # Empty drop prompt
            p.setPen(QPen(QColor("#3E4957"), 2, Qt.DashLine))
            p.drawRect(inner.adjusted(18, 18, -18, -18))
            f = QFont("Consolas", 11)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor("#3EDAE8"))
            p.drawText(
                inner,
                Qt.AlignCenter,
                "DROP ANY IMAGE HERE\n(.PNG, .JPG, .TGA, .BMP, .WEBP, .PCX)\n\nAuto-crops to 192x128 + Kingpin border",
            )

        if self._drag_hover:
            p.setPen(QPen(QColor(PALETTE["cyan"]), 3, Qt.DashLine))
            p.drawRect(inner.adjusted(3, 3, -3, -3))


class ThumbnailMakerDialog(QDialog):
    """1999-cool interactive 192x128 Voting Thumbnail Studio dialog."""

    def __init__(
        self,
        initial_image: Optional[Path] = None,
        default_output_pcx: Optional[Path] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Kingpin Voting Thumbnail Studio (192x128 PCX)")
        self.setStyleSheet(get_retro_qss())
        self.setModal(True)

        self._source_path: Optional[Path] = None
        self._source_rgb: Optional[Image.Image] = None
        self._default_output = default_output_pcx
        self.saved_pcx_path: Optional[Path] = None
        self._syncing_slider = False
        self._last_quantized_preview: Optional[Image.Image] = None

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(50)
        self._preview_timer.timeout.connect(self._refresh_actual_preview_now)

        self._build_ui()
        if default_output_pcx is not None:
            self.out_path_edit.setText(str(default_output_pcx))

        if initial_image is not None and initial_image.is_file():
            self.load_image(initial_image)
        else:
            self._update_controls_state()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        # Compact industrial header strip
        hdr_panel = BevelPanel(sunken=False, bg_color="#262D36")
        hdr_lay = QHBoxLayout(hdr_panel)
        hdr_lay.setContentsMargins(8, 5, 8, 5)
        hdr_lay.setSpacing(8)

        self.studio_led = StatusLED(11, "cyan")
        hdr_lay.addWidget(self.studio_led)

        title = QLabel("VOTING THUMBNAIL STUDIO  •  192×128 8-BIT PCX")
        title.setStyleSheet("font-family: Consolas, monospace; font-weight: bold; font-size: 10pt; color: #EA9A2E;")
        hdr_lay.addWidget(title, 1)

        hint = QLabel("Left/Right-drag to pan • Scroll to zoom • Arrows nudge • R resets")
        hint.setObjectName("mutedLabel")
        hdr_lay.addWidget(hint)
        root.addWidget(hdr_panel)

        # Main workspace: Left = Interactive 3x Canvas, Right = 1:1 Preview + Controls
        body = QHBoxLayout()
        body.setSpacing(10)

        # Left column: 576x384 Canvas + zoom toolbar
        left_col = QVBoxLayout()
        left_col.setSpacing(6)

        self.canvas = ThumbnailCropCanvas()
        self.canvas.transformChanged.connect(self._on_canvas_transform_changed)
        self.canvas.imageFileDropped.connect(self.load_image)
        left_col.addWidget(self.canvas)

        # Zoom bar right underneath the canvas
        zoom_panel = BevelPanel(sunken=True, bg_color="#161B22")
        zoom_lay = QHBoxLayout(zoom_panel)
        zoom_lay.setContentsMargins(8, 4, 8, 4)
        zoom_lay.setSpacing(6)

        lbl_z = QLabel("ZOOM:")
        lbl_z.setObjectName("sectionHeader")
        zoom_lay.addWidget(lbl_z)

        self.zoom_out_btn = QPushButton("-")
        self.zoom_out_btn.setObjectName("miniBtn")
        self.zoom_out_btn.setFixedWidth(28)
        self.zoom_out_btn.clicked.connect(self._zoom_out_step)
        zoom_lay.addWidget(self.zoom_out_btn)

        self.zoom_slider = QSlider(Qt.Horizontal)
        self.zoom_slider.setRange(int(MIN_ZOOM * 100), int(MAX_ZOOM * 100))
        self.zoom_slider.setValue(100)
        self.zoom_slider.valueChanged.connect(self._on_zoom_slider_changed)
        zoom_lay.addWidget(self.zoom_slider, 1)

        self.zoom_in_btn = QPushButton("+")
        self.zoom_in_btn.setObjectName("miniBtn")
        self.zoom_in_btn.setFixedWidth(28)
        self.zoom_in_btn.clicked.connect(self._zoom_in_step)
        zoom_lay.addWidget(self.zoom_in_btn)

        self.zoom_val_lbl = QLabel("100%")
        self.zoom_val_lbl.setFixedWidth(44)
        self.zoom_val_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.zoom_val_lbl.setStyleSheet("font-family: Consolas, monospace; font-weight: bold; color: #3EDAE8;")
        zoom_lay.addWidget(self.zoom_val_lbl)

        self.reset_btn = QPushButton("RESET")
        self.reset_btn.clicked.connect(self.canvas.reset_transform)
        zoom_lay.addWidget(self.reset_btn)

        left_col.addWidget(zoom_panel)
        body.addLayout(left_col)

        # Right column: 1:1 actual-size preview + border/dither options + output file
        right_col = QVBoxLayout()
        right_col.setSpacing(8)

        # 1:1 Actual-Size Preview Box
        prev_card = BevelPanel(sunken=False)
        prev_lay = QVBoxLayout(prev_card)
        prev_lay.setContentsMargins(8, 6, 8, 8)
        prev_lay.setSpacing(6)

        lbl_prev = QLabel("ACTUAL 1:1 FINAL 8-BIT PCX PREVIEW (192×128)")
        lbl_prev.setObjectName("sectionHeader")
        prev_lay.addWidget(lbl_prev)

        self.actual_preview_lbl = QLabel("NO IMAGE")
        self.actual_preview_lbl.setFixedSize(TARGET_W + 4, TARGET_H + 4)
        self.actual_preview_lbl.setAlignment(Qt.AlignCenter)
        self.actual_preview_lbl.setStyleSheet(
            "background-color: #0D1116; color: #667385; font-family: Consolas; font-size: 8.5pt; "
            "border-top: 2px solid #080B0E; border-left: 2px solid #080B0E; "
            "border-bottom: 2px solid #4F5B6B; border-right: 2px solid #4F5B6B;"
        )
        prev_row = QHBoxLayout()
        prev_row.addStretch(1)
        prev_row.addWidget(self.actual_preview_lbl)
        prev_row.addStretch(1)
        prev_lay.addLayout(prev_row)

        self.pcx_preview_stats_lbl = ElidedLabel("Exact 255-color indexed output preview", Qt.ElideRight)
        self.pcx_preview_stats_lbl.setAlignment(Qt.AlignCenter)
        self.pcx_preview_stats_lbl.setStyleSheet("font-family: Consolas, monospace; font-size: 8pt; color: #4EE87C;")
        prev_lay.addWidget(self.pcx_preview_stats_lbl)

        src_row = QHBoxLayout()
        src_row.setSpacing(5)
        self.src_info_lbl = ElidedLabel("No source image loaded", Qt.ElideMiddle)
        self.src_info_lbl.setObjectName("mutedLabel")
        src_row.addWidget(self.src_info_lbl, 1)
        open_img_btn = QPushButton("Open Image...")
        open_img_btn.clicked.connect(self._browse_source_image)
        src_row.addWidget(open_img_btn)
        prev_lay.addLayout(src_row)
        right_col.addWidget(prev_card)

        # Border & Encoding Options Card
        opt_card = BevelPanel(sunken=False)
        opt_lay = QVBoxLayout(opt_card)
        opt_lay.setContentsMargins(8, 6, 8, 8)
        opt_lay.setSpacing(6)

        lbl_opt = QLabel("BORDER & 8-BIT PCX OPTIONS")
        lbl_opt.setObjectName("sectionHeader")
        opt_lay.addWidget(lbl_opt)

        border_row = QHBoxLayout()
        border_row.setSpacing(6)
        border_row.addWidget(QLabel("Border:"))
        self.border_combo = QComboBox()
        self.border_combo.setStyleSheet(
            "QComboBox { background-color: #11151A; color: #E5E9F0; padding: 3px 6px; "
            "border-top: 2px solid #0B0E12; border-left: 2px solid #0B0E12; "
            "border-bottom: 2px solid #4A5463; border-right: 2px solid #4A5463; }"
            "QComboBox QAbstractItemView { background-color: #151B22; color: #E5E9F0; selection-background-color: #224752; }"
        )
        for key, (label, _cols) in BORDER_PRESETS.items():
            self.border_combo.addItem(label, key)
        self.border_combo.currentIndexChanged.connect(self._on_border_changed)
        border_row.addWidget(self.border_combo, 1)
        opt_lay.addLayout(border_row)

        self.dither_chk = QCheckBox("Floyd-Steinberg dither (smoother 255-color gradients)")
        self.dither_chk.setChecked(True)
        self.dither_chk.toggled.connect(self._on_dither_changed)
        opt_lay.addWidget(self.dither_chk)

        self.grid_chk = QCheckBox("Show rule-of-thirds crop guide (preview only)")
        self.grid_chk.setChecked(False)
        self.grid_chk.toggled.connect(self.canvas.set_show_grid)
        opt_lay.addWidget(self.grid_chk)

        note = QLabel("Exports 192×128 8-bit indexed PCX with palette slot 255 (#FF00FF) guaranteed unused.")
        note.setObjectName("mutedLabel")
        note.setWordWrap(True)
        opt_lay.addWidget(note)
        right_col.addWidget(opt_card)

        right_col.addStretch(1)
        body.addLayout(right_col, 1)
        root.addLayout(body)

        # Bottom Save Deck
        save_panel = BevelPanel(sunken=False)
        save_lay = QHBoxLayout(save_panel)
        save_lay.setContentsMargins(8, 6, 8, 6)
        save_lay.setSpacing(6)

        lbl_out = QLabel("Save .PCX:")
        lbl_out.setObjectName("sectionHeader")
        save_lay.addWidget(lbl_out)

        self.out_path_edit = QLineEdit()
        self.out_path_edit.setPlaceholderText("Target output path (e.g. ...\\main\\pics\\mapname.pcx)")
        save_lay.addWidget(self.out_path_edit, 1)

        out_br = QPushButton("...")
        out_br.setObjectName("miniBtn")
        out_br.setFixedWidth(30)
        out_br.setToolTip("Choose output .pcx file path")
        out_br.clicked.connect(self._browse_output_pcx)
        save_lay.addWidget(out_br)

        self.cancel_btn = QPushButton("CANCEL")
        self.cancel_btn.clicked.connect(self.reject)
        save_lay.addWidget(self.cancel_btn)

        self.save_btn = QPushButton("SAVE .PCX && APPLY")
        self.save_btn.setObjectName("makeZipBtn")
        self.save_btn.clicked.connect(self._save_and_apply)
        save_lay.addWidget(self.save_btn)

        root.addWidget(save_panel)
        self.setFixedSize(self.sizeHint())

    def current_border_preset(self) -> str:
        return str(self.border_combo.currentData() or "classic")

    def load_image(self, path: Path) -> None:
        path = Path(path)
        if not path.is_file():
            QMessageBox.warning(self, "Image Not Found", f"Could not find image:\n{path}")
            return
        try:
            rgb = load_source_image(path)
        except Exception as exc:
            QMessageBox.critical(self, "Image Load Error", f"Could not open image:\n{path}\n\n{exc}")
            return

        self._source_path = path
        self._source_rgb = rgb
        w, h = rgb.size
        self.src_info_lbl.setText(f"{path.name} ({w}×{h})")
        self.src_info_lbl.setToolTip(str(path))
        self.studio_led.set_state("green")

        # Populate a sensible default output path if none is set yet
        if not self.out_path_edit.text().strip():
            if self._default_output is not None:
                self.out_path_edit.setText(str(self._default_output))
            else:
                self.out_path_edit.setText(str(path.with_name(f"{path.stem}_192x128.pcx")))

        self.canvas.set_border_preset(self.current_border_preset())
        self.canvas.set_source(rgb)
        self._update_controls_state()

    def _browse_source_image(self) -> None:
        start = str(self._source_path.parent) if self._source_path else ""
        fp, _ = QFileDialog.getOpenFileName(
            self,
            "Open Source Image for 192x128 Thumbnail",
            start,
            "Images (*.png *.jpg *.jpeg *.tga *.bmp *.webp *.gif *.pcx *.tif *.tiff);;All Files (*.*)",
        )
        if fp:
            self.load_image(Path(fp))

    def _browse_output_pcx(self) -> None:
        cur = self.out_path_edit.text().strip()
        if not cur and self._default_output is not None:
            cur = str(self._default_output)
        fp, _ = QFileDialog.getSaveFileName(self, "Save Voting Thumbnail (.pcx)", cur, "PCX Images (*.pcx)")
        if fp:
            if not fp.lower().endswith(".pcx"):
                fp += ".pcx"
            self.out_path_edit.setText(fp)

    def _on_zoom_slider_changed(self, value: int) -> None:
        if self._syncing_slider or self._source_rgb is None:
            return
        self.canvas.set_zoom_centered(value / 100.0)

    def _zoom_in_step(self) -> None:
        if self._source_rgb is None:
            return
        self.canvas.set_zoom_centered(self.canvas.current_transform().zoom * 1.15)

    def _zoom_out_step(self) -> None:
        if self._source_rgb is None:
            return
        self.canvas.set_zoom_centered(self.canvas.current_transform().zoom / 1.15)

    def closeEvent(self, event) -> None:
        self._preview_timer.stop()
        super().closeEvent(event)

    def _on_border_changed(self) -> None:
        self.canvas.set_border_preset(self.current_border_preset())
        self._refresh_actual_preview_now()

    def _on_dither_changed(self) -> None:
        self._refresh_actual_preview_now()

    def _on_canvas_transform_changed(self) -> None:
        t = self.canvas.current_transform()
        pct = int(round(t.zoom * 100))
        self.zoom_val_lbl.setText(f"{pct}%")
        self._syncing_slider = True
        self.zoom_slider.setValue(max(self.zoom_slider.minimum(), min(self.zoom_slider.maximum(), pct)))
        self._syncing_slider = False
        self._refresh_actual_preview()

    def _refresh_actual_preview(self) -> None:
        if self._source_rgb is None:
            self._preview_timer.stop()
            self._last_quantized_preview = None
            self.actual_preview_lbl.setPixmap(QPixmap())
            self.actual_preview_lbl.setText("NO IMAGE")
            self.pcx_preview_stats_lbl.setText("Exact 255-color indexed output preview")
            return
        if self.canvas.is_dragging():
            # Debounce quantization briefly while actively dragging so canvas stays silky smooth
            if not self._preview_timer.isActive():
                self._preview_timer.start()
        else:
            self._preview_timer.stop()
            self._refresh_actual_preview_now()

    def _refresh_actual_preview_now(self) -> None:
        if self._source_rgb is None:
            self._last_quantized_preview = None
            self.actual_preview_lbl.setPixmap(QPixmap())
            self.actual_preview_lbl.setText("NO IMAGE")
            return
        preset = self.current_border_preset()
        dither = self.dither_chk.isChecked()
        rgb_192 = render_thumbnail_rgb(
            self._source_rgb,
            self.canvas.current_transform(),
            border_preset=preset,
            out_size=(TARGET_W, TARGET_H),
            high_quality=True,
        )
        quantized_p = quantize_kingpin_pcx(rgb_192, border_preset=preset, dither=dither)
        self._last_quantized_preview = quantized_p
        hist = quantized_p.histogram()
        used_colors = sum(1 for c in hist[:255] if c > 0)
        d_txt = "dither ON" if dither else "dither OFF"
        self.pcx_preview_stats_lbl.setText(f"8-bit PCX • {used_colors} colors • {d_txt} • slot 255 clean")
        self.actual_preview_lbl.setText("")
        self.actual_preview_lbl.setPixmap(_pil_rgb_to_qpixmap(quantized_p.convert("RGB")))

    def _update_controls_state(self) -> None:
        has_img = self._source_rgb is not None
        self.zoom_slider.setEnabled(has_img)
        self.zoom_in_btn.setEnabled(has_img)
        self.zoom_out_btn.setEnabled(has_img)
        self.reset_btn.setEnabled(has_img)
        self.save_btn.setEnabled(has_img)
        self._refresh_actual_preview()

    def _save_and_apply(self) -> None:
        if self._source_rgb is None:
            return
        out_str = self.out_path_edit.text().strip()
        if not out_str:
            self._browse_output_pcx()
            out_str = self.out_path_edit.text().strip()
            if not out_str:
                return

        out_path = Path(out_str)
        if out_path.suffix.lower() != ".pcx":
            out_path = out_path.with_suffix(".pcx")
            self.out_path_edit.setText(str(out_path))

        if out_path.is_file():
            reply = QMessageBox.question(
                self,
                "Overwrite Existing PCX?",
                f"{out_path.name} already exists at:\n{out_path}\n\nOverwrite it with the new 192×128 thumbnail?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                return

        try:
            validation = export_kingpin_pcx(
                source_rgb=self._source_rgb,
                transform=self.canvas.current_transform(),
                output_path=out_path,
                border_preset=self.current_border_preset(),
                dither=self.dither_chk.isChecked(),
            )
        except Exception as exc:
            QMessageBox.critical(self, "PCX Export Failed", f"Could not save thumbnail PCX:\n{exc}")
            return

        if not validation.is_kingpin_ready:
            QMessageBox.warning(
                self,
                "PCX Validation Warning",
                f"Saved {out_path.name}, but validation reported:\n{validation.badge_text}",
            )

        self.saved_pcx_path = out_path
        self.accept()
