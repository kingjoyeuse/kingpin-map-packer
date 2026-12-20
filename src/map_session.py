"""Self-contained per-map workspace widget (one tab per loaded .bsp)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import APP_TITLE
from .asset_preview import (
    DEFAULT_MODEL_PITCH,
    DEFAULT_MODEL_YAW,
    DEFAULT_MODEL_ZOOM,
    AudioPreviewPlayer,
    InteractiveModel3DWidget,
    WavInfo,
    WaveformWidget,
    clear_preview_caches,
    get_cached_model_mesh,
    render_asset_preview,
)
from .bsp_scanner import (
    AssetEntry,
    ScanResult,
    apply_texture_name_fixes,
    detect_mod_dir_and_name,
    plan_texture_name_fixes,
    scan_bsp,
    strip_tb_keys_from_bsp,
)
from .pcx_validator import PcxValidationResult, load_pcx_rgba, validate_kingpin_pcx
from .retro_widgets import (
    PALETTE,
    BevelPanel,
    ClickableThumbnail,
    ElidedLabel,
    FileDropPanel,
    StatusLED,
    get_retro_qss,
)
from .stock_index import normalize_rel_path
from .thumbnail_dialog import ThumbnailMakerDialog
from .thumbnail_maker import SUPPORTED_IMAGE_EXTS
from .zip_packer import PackItem, sanitize_mod_prefix


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KB"
    return f"{num_bytes / (1024.0 * 1024.0):.2f} MB"


def format_time_ms(ms: int) -> str:
    sec = max(0.0, ms / 1000.0)
    mins = int(sec // 60)
    rem = sec - mins * 60
    return f"{mins:02d}:{rem:04.1f}"


def infer_extra_rel_path(file_path: Path, mod_dir: Optional[Path]) -> str:
    """Infer a sensible relative path inside <mod>/ for an arbitrary extra file."""
    if mod_dir and mod_dir.is_dir():
        try:
            rel = file_path.resolve().relative_to(mod_dir.resolve())
            return rel.as_posix()
        except ValueError:
            pass
    ext = file_path.suffix.lower()
    name = file_path.name
    if ext in (".cfg", ".loc", ".pnt", ".bsp", ".map"):
        return f"maps/{name}"
    if ext == ".nav":
        return f"navdata/{name}"
    if ext in (".tga", ".wal"):
        return f"textures/{name}"
    if ext == ".wav":
        return f"sound/{name}"
    if ext == ".txt":
        return f"txt/{name}"
    if ext == ".pcx":
        return f"pics/{name}"
    if ext in (".mdx", ".md2"):
        return f"models/{name}"
    if ext == ".sp2":
        return f"sprites/{name}"
    return name


def load_qpixmap_from_pcx(path: Path) -> Optional[QPixmap]:
    decoded = load_pcx_rgba(path)
    if decoded is None:
        return None
    w, h, raw = decoded
    qimg = QImage(raw, w, h, w * 4, QImage.Format_RGBA8888).copy()
    return QPixmap.fromImage(qimg)


@dataclass
class ExtraFileRow:
    source_path: Path
    rel_path_in_mod: str
    included: bool = True
    size_bytes: int = 0


class PcxPreviewDialog(QDialog):
    """Crisp 1:1 / 2x preview + diagnostic breakdown for the voting .pcx thumbnail."""

    def __init__(
        self,
        pcx_path: Path,
        validation: PcxValidationResult,
        pixmap: Optional[QPixmap],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"PCX Thumbnail Inspector — {pcx_path.name}")
        self.setStyleSheet(get_retro_qss())
        self.setMinimumWidth(440)
        self.edit_requested = False

        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        img_panel = BevelPanel(sunken=True, bg_color="#0D1116")
        img_lay = QVBoxLayout(img_panel)
        img_lay.setAlignment(Qt.AlignCenter)
        lbl = QLabel()
        lbl.setAlignment(Qt.AlignCenter)
        if pixmap and not pixmap.isNull():
            scaled = pixmap.scaled(
                min(384, pixmap.width() * 2),
                min(256, pixmap.height() * 2),
                Qt.KeepAspectRatio,
                Qt.FastTransformation,
            )
            lbl.setPixmap(scaled)
        else:
            lbl.setText("Unable to decode PCX preview.")
        img_lay.addWidget(lbl)
        lay.addWidget(img_panel)

        info = QPlainTextEdit()
        info.setReadOnly(True)
        info.setFixedHeight(125)
        lines = [
            f"File: {pcx_path}",
            f"Status: {validation.badge_text}",
            "-" * 52,
            *validation.details,
        ]
        info.setPlainText("\n".join(lines))
        lay.addWidget(info)

        btn_row = QHBoxLayout()
        edit_btn = QPushButton("OPEN IN THUMBNAIL STUDIO...")
        edit_btn.setObjectName("accentCyanBtn")
        edit_btn.clicked.connect(self._request_edit)
        btn_row.addWidget(edit_btn)
        btn_row.addStretch()
        close_btn = QPushButton("CLOSE")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

    def _request_edit(self) -> None:
        self.edit_requested = True
        self.accept()


class AssetLightboxDialog(QDialog):
    """Zoomed visual inspector for textures, skies, sprites, skins, and drag-to-orbit 3D MDX/MD2 models."""

    def __init__(
        self,
        asset: AssetEntry,
        mod_dir: Optional[Path],
        initial_yaw: float = DEFAULT_MODEL_YAW,
        initial_pitch: float = DEFAULT_MODEL_PITCH,
        initial_zoom: float = DEFAULT_MODEL_ZOOM,
        initial_pan: Tuple[float, float] = (0.0, 0.0),
        textured: bool = True,
        show_edges: bool = False,
        wireframe: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Asset Inspector — {asset.rel_path}")
        self.setStyleSheet(get_retro_qss())
        self.setMinimumWidth(468)
        self._asset = asset
        self._mod_dir = mod_dir
        self._is_3d = Path(asset.rel_path).suffix.lower() in (".mdx", ".md2")
        self.model_view: Optional[InteractiveModel3DWidget] = None

        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        hdr = QLabel(asset.rel_path)
        hdr.setStyleSheet("font-family: Consolas, monospace; font-weight: bold; color: #3EDAE8; font-size: 9.5pt;")
        lay.addWidget(hdr)

        frame = BevelPanel(sunken=True, bg_color="#0D1116")
        flay = QVBoxLayout(frame)
        flay.setAlignment(Qt.AlignCenter)

        if self._is_3d:
            mesh = get_cached_model_mesh(asset, mod_dir)
            self.model_view = InteractiveModel3DWidget(width=292, height=292, allow_zoom=True)
            self.model_view.set_model(
                mesh,
                yaw=initial_yaw,
                pitch=initial_pitch,
                zoom=initial_zoom,
                pan_x=initial_pan[0],
                pan_y=initial_pan[1],
                textured=textured,
                show_edges=show_edges,
                wireframe=wireframe,
            )
            self.model_view.setToolTip("Left-drag to rotate • Right-drag to pan • Scroll wheel to zoom")
            self.model_view.viewChanged.connect(self._on_view_changed)
            flay.addWidget(self.model_view)
            meta_base = mesh.meta if mesh else "3D Model"
            if mesh and mesh.loaded_skin_name:
                meta_base += f" • Skin: {mesh.loaded_skin_name}"
        else:
            self.img_lbl = QLabel()
            self.img_lbl.setFixedSize(292, 292)
            self.img_lbl.setAlignment(Qt.AlignCenter)
            pm, meta_base, _ = render_asset_preview(asset, mod_dir, size=(288, 288))
            self.img_lbl.setPixmap(pm)
            flay.addWidget(self.img_lbl)

        lay.addWidget(frame)

        self._meta_base = meta_base
        self.meta_lbl = QLabel("")
        self.meta_lbl.setStyleSheet("font-family: Consolas, monospace; color: #D4DCE6; font-size: 8.5pt;")
        self.meta_lbl.setWordWrap(True)
        lay.addWidget(self.meta_lbl)
        self._update_meta_label(initial_yaw, initial_pitch, initial_zoom)

        if self._is_3d:
            hint = QLabel("Left-drag: rotate  •  Right-drag: pan  •  Wheel: zoom")
            hint.setObjectName("mutedLabel")
            lay.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        if self._is_3d:
            self.textured_chk = QCheckBox("Textured")
            self.textured_chk.setChecked(textured)
            self.textured_chk.toggled.connect(self._on_options_changed)
            btn_row.addWidget(self.textured_chk)

            self.edges_chk = QCheckBox("Edges")
            self.edges_chk.setChecked(show_edges)
            self.edges_chk.setToolTip("Highlight triangle edges over the shaded/textured model")
            self.edges_chk.toggled.connect(self._on_options_changed)
            btn_row.addWidget(self.edges_chk)

            self.wireframe_chk = QCheckBox("Wireframe")
            self.wireframe_chk.setChecked(wireframe)
            self.wireframe_chk.setToolTip("Show hollow depth-cued wireframe mesh only")
            self.wireframe_chk.toggled.connect(self._on_options_changed)
            btn_row.addWidget(self.wireframe_chk)
            self._sync_option_states()

            reset_btn = QPushButton("Reset View")
            reset_btn.setObjectName("filterBtn")
            reset_btn.setToolTip("Reset model rotation, pan, and zoom to default")
            reset_btn.clicked.connect(self.model_view.reset_view)
            btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        close_btn = QPushButton("CLOSE")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

    def _sync_option_states(self) -> None:
        wf = self.wireframe_chk.isChecked()
        self.textured_chk.setEnabled(not wf)
        self.edges_chk.setEnabled(not wf)

    def _on_options_changed(self) -> None:
        if self.model_view is not None:
            self._sync_option_states()
            self.model_view.set_render_options(
                textured=self.textured_chk.isChecked(),
                show_edges=self.edges_chk.isChecked(),
                wireframe=self.wireframe_chk.isChecked(),
            )

    def _on_view_changed(self, yaw: float, pitch: float, zoom: float, _px: float, _py: float) -> None:
        self._update_meta_label(yaw, pitch, zoom)

    def _update_meta_label(self, yaw: float, pitch: float, zoom: float) -> None:
        reasons = "; ".join(self._asset.reasons)
        extra = f" | Yaw {int(yaw)}° Pitch {int(pitch)}° Zoom {int(round(zoom * 100))}%" if self._is_3d else ""
        self.meta_lbl.setText(f"{self._meta_base} • {format_bytes(self._asset.size_bytes)}{extra}\nReferenced by: {reasons}")


class MapSessionWidget(QWidget):
    """Independent per-map workspace: BSP header + asset tabs + preview/audio dock + release sidebar."""

    stateChanged = Signal()
    statusMessage = Signal(str, str)  # (text, mode)
    browseRequested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.scan_result: Optional[ScanResult] = None
        self.current_bsp: Optional[Path] = None
        self.mod_dir: Optional[Path] = None
        self.mod_prefix: str = "main"

        # Per-map release files
        self.pcx_path: Optional[Path] = None
        self.pcx_validation: Optional[PcxValidationResult] = None
        self.pcx_pixmap: Optional[QPixmap] = None
        self.txt_path: Optional[Path] = None
        self.map_path: Optional[Path] = None
        self.extra_files: List[ExtraFileRow] = []

        # Per-map preview & audio state
        self.audio_player = AudioPreviewPlayer(self)
        self.audio_player.stateChanged.connect(self._on_audio_state_changed)
        self.audio_player.positionUpdated.connect(self._on_audio_position_updated)
        self.audio_player.playbackError.connect(self._on_audio_error)

        self._inspected_asset: Optional[AssetEntry] = None
        self._inspected_wav: Optional[WavInfo] = None
        self._inspected_yaw: float = DEFAULT_MODEL_YAW
        self._inspected_pitch: float = DEFAULT_MODEL_PITCH
        self._inspected_zoom: float = DEFAULT_MODEL_ZOOM
        self._inspected_pan: Tuple[float, float] = (0.0, 0.0)
        self._model_textured: bool = True
        self._model_show_edges: bool = False
        self._model_wireframe: bool = False

        self._thumb_cache: Dict[str, Tuple[QPixmap, str, Optional[WavInfo]]] = {}
        self._thumb_queue: List[Tuple[str, int]] = []
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setInterval(0)
        self._thumb_timer.timeout.connect(self._process_thumb_batch)

        self._populating_tables = False
        self._active_category_filter = "ALL"

        self._build_ui()

    def stop_background_activity(self) -> None:
        """Stop audio playback and thumbnail timers cleanly when switching or closing tabs."""
        self._thumb_timer.stop()
        self.audio_player.stop()

    def _build_ui(self) -> None:
        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(6)

        # 1. Per-map BSP status strip + pre-flight notice bar
        self.top_bsp_panel = FileDropPanel(allowed_exts=[".bsp"], sunken=False)
        top_lay = QVBoxLayout(self.top_bsp_panel)
        top_lay.setContentsMargins(8, 5, 8, 5)
        top_lay.setSpacing(4)

        bsp_row = QHBoxLayout()
        bsp_row.setSpacing(8)

        self.bsp_led = StatusLED(12, "off")
        bsp_row.addWidget(self.bsp_led)

        bsp_text_col = QVBoxLayout()
        bsp_text_col.setSpacing(1)
        self.bsp_title_lbl = ElidedLabel("DRAG & DROP ONE OR MORE .BSP FILES ANYWHERE IN THIS WINDOW", Qt.ElideRight)
        self.bsp_title_lbl.setStyleSheet(
            "font-family: Consolas, 'Lucida Console', monospace; font-weight: bold; font-size: 9.5pt; color: #3EDAE8;"
        )
        self.bsp_meta_lbl = ElidedLabel(
            "Supports IBSP v38 & KPX QBSP v38 • Drop multiple .bsp files to build a map pack or batch individual ZIPs",
            Qt.ElideRight,
        )
        self.bsp_meta_lbl.setObjectName("mutedLabel")
        bsp_text_col.addWidget(self.bsp_title_lbl)
        bsp_text_col.addWidget(self.bsp_meta_lbl)
        bsp_row.addLayout(bsp_text_col, 1)

        self.add_bsp_btn = QPushButton("BROWSE .BSP...")
        self.add_bsp_btn.setObjectName("accentCyanBtn")
        self.add_bsp_btn.setToolTip("Open or add one or more .bsp maps (multiple maps open on separate tabs)")
        self.add_bsp_btn.clicked.connect(lambda _checked=False: self.browseRequested.emit())
        bsp_row.addWidget(self.add_bsp_btn)

        self.rescan_btn = QPushButton("RESCAN")
        self.rescan_btn.setEnabled(False)
        self.rescan_btn.clicked.connect(self.rescan)
        bsp_row.addWidget(self.rescan_btn)

        top_lay.addLayout(bsp_row)

        self.warn_strip = BevelPanel(sunken=True, bg_color=PALETTE["warn_bg"])
        wlay = QHBoxLayout(self.warn_strip)
        wlay.setContentsMargins(6, 3, 6, 3)
        wlay.setSpacing(6)
        wlay.addWidget(StatusLED(9, "amber"))
        self.warn_lbl = ElidedLabel("", Qt.ElideRight)
        self.warn_lbl.setStyleSheet("font-family: Consolas, monospace; font-size: 8pt; color: #FAD074; font-weight: bold;")
        wlay.addWidget(self.warn_lbl, 1)
        warn_btn_qss = (
            "padding: 2px 8px; font-size: 8pt; background-color: #7D4412; color: #FFF2D6; "
            "border-top: 2px solid #D98B38; border-left: 2px solid #D98B38; "
            "border-bottom: 2px solid #301704; border-right: 2px solid #301704;"
        )
        self.fix_tex_names_btn = QPushButton("FIX TEXTURE NAMES")
        self.fix_tex_names_btn.setObjectName("filterBtn")
        self.fix_tex_names_btn.setStyleSheet(warn_btn_qss)
        self.fix_tex_names_btn.setToolTip(
            "Rename uppercase/spaced textures to lowercase_underscored in loose files, .bsp, and .map (saves .bak backups first)"
        )
        self.fix_tex_names_btn.clicked.connect(self._fix_texture_names_clicked)
        self.fix_tex_names_btn.setVisible(False)
        wlay.addWidget(self.fix_tex_names_btn)

        self.strip_tb_btn = QPushButton("STRIP _tb_* KEYS")
        self.strip_tb_btn.setObjectName("filterBtn")
        self.strip_tb_btn.setStyleSheet(warn_btn_qss)
        self.strip_tb_btn.setToolTip(
            "Safely remove TrenchBroom '_tb_*' editor keys from LUMP_ENTITIES (saves a .bsp.bak backup first)"
        )
        self.strip_tb_btn.clicked.connect(self._strip_tb_keys_clicked)
        self.strip_tb_btn.setVisible(False)
        wlay.addWidget(self.strip_tb_btn)
        self.warn_strip.setVisible(False)
        top_lay.addWidget(self.warn_strip)

        main_lay.addWidget(self.top_bsp_panel)

        # 2. Split Workspace: Left = Asset Tabs + Preview/Audio Dock, Right = Per-Map Release Sidebar
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left_wrap = QWidget()
        left_lay = QVBoxLayout(left_wrap)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)

        self.tabs = QTabWidget()
        self._build_custom_tab()
        self._build_stock_tab()
        self._build_log_tab()
        left_lay.addWidget(self.tabs, 1)
        self._build_preview_audio_deck(left_lay)
        splitter.addWidget(left_wrap)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right_scroll.setMinimumWidth(355)

        right_container = QWidget()
        right_lay = QVBoxLayout(right_container)
        right_lay.setContentsMargins(2, 0, 2, 0)
        right_lay.setSpacing(5)

        self._build_pcx_card(right_lay)
        self._build_txt_card(right_lay)
        self._build_map_card(right_lay)
        self._build_extras_card(right_lay)

        right_scroll.setWidget(right_container)
        splitter.addWidget(right_scroll)

        splitter.setSizes([740, 410])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        main_lay.addWidget(splitter, 1)

    def _build_custom_tab(self) -> None:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(5)

        bar1 = QHBoxLayout()
        bar1.setSpacing(4)
        self.filter_buttons: Dict[str, QPushButton] = {}
        for key, label in [
            ("ALL", "All"),
            ("Texture", "Tex"),
            ("Skybox", "Sky"),
            ("Sound", "Snd"),
            ("Model", "Model"),
            ("MISSING", "Missing"),
        ]:
            btn = QPushButton(label)
            btn.setObjectName("filterBtn")
            btn.setCheckable(True)
            btn.setChecked(key == "ALL")
            btn.clicked.connect(lambda _checked, k=key: self._set_category_filter(k))
            self.filter_buttons[key] = btn
            bar1.addWidget(btn)

        bar1.addStretch(1)
        self.custom_search = QLineEdit()
        self.custom_search.setPlaceholderText("Filter path...")
        self.custom_search.setMinimumWidth(135)
        self.custom_search.setMaximumWidth(210)
        self.custom_search.textChanged.connect(self._apply_custom_filter)
        bar1.addWidget(self.custom_search)
        lay.addLayout(bar1)

        bar2 = QHBoxLayout()
        bar2.setSpacing(6)
        btn_all = QPushButton("Check All")
        btn_all.setObjectName("filterBtn")
        btn_all.clicked.connect(lambda: self._bulk_check_custom(True))
        bar2.addWidget(btn_all)

        btn_none = QPushButton("Uncheck All")
        btn_none.setObjectName("filterBtn")
        btn_none.clicked.connect(lambda: self._bulk_check_custom(False))
        bar2.addWidget(btn_none)

        bar2.addSpacing(8)
        self.companion_wal_chk = QCheckBox("Companion .wal (0)")
        self.companion_wal_chk.setChecked(True)
        self.companion_wal_chk.setToolTip("Include custom .wal files alongside custom .tga textures when both exist.")
        self.companion_wal_chk.toggled.connect(self._toggle_companion_wals)
        bar2.addWidget(self.companion_wal_chk)

        bar2.addSpacing(8)
        hint = ElidedLabel("Click to preview • Double-click sound to play or image to zoom", Qt.ElideRight)
        hint.setObjectName("mutedLabel")
        hint.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar2.addWidget(hint, 1)
        lay.addLayout(bar2)

        self.custom_table = QTableWidget(0, 6)
        self.custom_table.setAlternatingRowColors(True)
        self.custom_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.custom_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.custom_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.custom_table.verticalHeader().setVisible(False)
        self.custom_table.verticalHeader().setDefaultSectionSize(34)
        self.custom_table.setIconSize(QSize(30, 30))
        self.custom_table.setHorizontalHeaderLabels(
            ["", "PREV", "STATUS", "TYPE", "PATH (inside main/)", "SIZE"]
        )
        hdr = self.custom_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.Fixed)
        hdr.setSectionResizeMode(2, QHeaderView.Fixed)
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        hdr.setSectionResizeMode(4, QHeaderView.Stretch)
        hdr.setSectionResizeMode(5, QHeaderView.Fixed)
        self.custom_table.setColumnWidth(0, 28)
        self.custom_table.setColumnWidth(1, 46)
        self.custom_table.setColumnWidth(2, 76)
        self.custom_table.setColumnWidth(3, 76)
        self.custom_table.setColumnWidth(5, 68)
        self.custom_table.itemChanged.connect(self._on_custom_item_changed)
        self.custom_table.currentCellChanged.connect(self._on_custom_row_selected)
        self.custom_table.cellDoubleClicked.connect(self._on_custom_row_double_clicked)
        lay.addWidget(self.custom_table, 1)

        self.tabs.addTab(tab, "CUSTOM ASSETS (0)")

    def _build_stock_tab(self) -> None:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(5)

        self.stock_info_lbl = ElidedLabel("Retail Kingpin 1.21 stock files excluded by default (data/stock_files.txt).", Qt.ElideRight)
        self.stock_info_lbl.setObjectName("mutedLabel")
        lay.addWidget(self.stock_info_lbl)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.promote_stock_btn = QPushButton("PROMOTE SELECTED TO CUSTOM")
        self.promote_stock_btn.setToolTip(
            "If you intentionally replaced a stock texture/sound/model, move selected row(s) into Custom Assets."
        )
        self.promote_stock_btn.clicked.connect(self._promote_selected_stock)
        bar.addWidget(self.promote_stock_btn)
        bar.addStretch(1)

        self.stock_search = QLineEdit()
        self.stock_search.setPlaceholderText("Filter stock...")
        self.stock_search.setMinimumWidth(150)
        self.stock_search.setMaximumWidth(220)
        self.stock_search.textChanged.connect(self._apply_stock_filter)
        bar.addWidget(self.stock_search)
        lay.addLayout(bar)

        self.stock_table = QTableWidget(0, 5)
        self.stock_table.setAlternatingRowColors(True)
        self.stock_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.stock_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.stock_table.verticalHeader().setVisible(False)
        self.stock_table.verticalHeader().setDefaultSectionSize(34)
        self.stock_table.setIconSize(QSize(30, 30))
        self.stock_table.setHorizontalHeaderLabels(["PREV", "TYPE", "STOCK PATH", "LOCAL COPY", "REFERENCED BY"])
        hdr = self.stock_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.Fixed)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        hdr.setSectionResizeMode(4, QHeaderView.Interactive)
        self.stock_table.setColumnWidth(0, 46)
        self.stock_table.setColumnWidth(1, 76)
        self.stock_table.setColumnWidth(3, 82)
        self.stock_table.setColumnWidth(4, 170)
        self.stock_table.currentCellChanged.connect(self._on_stock_row_selected)
        self.stock_table.cellDoubleClicked.connect(self._on_stock_row_double_clicked)
        lay.addWidget(self.stock_table, 1)

        self.tabs.addTab(tab, "SKIPPED STOCK (0)")

    def _build_log_tab(self) -> None:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(5)

        bar = QHBoxLayout()
        lbl = QLabel("BSP Dependency Scanner & Archive Log")
        lbl.setObjectName("mutedLabel")
        bar.addWidget(lbl, 1)
        copy_btn = QPushButton("COPY LOG")
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.log_view.toPlainText()))
        bar.addWidget(copy_btn)
        lay.addLayout(bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        lay.addWidget(self.log_view, 1)

        self.tabs.addTab(tab, "SCAN LOG")

    def _build_preview_audio_deck(self, parent_lay: QVBoxLayout) -> None:
        deck = BevelPanel(sunken=False, bg_color="#252B33")
        deck.setFixedHeight(104)
        lay = QHBoxLayout(deck)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(10)

        self.media_stack = QStackedWidget()
        self.media_stack.setFixedHeight(88)

        vis_wrap = QWidget()
        vlay = QHBoxLayout(vis_wrap)
        vlay.setContentsMargins(0, 0, 0, 0)
        self.preview_thumb = ClickableThumbnail(82, 82)
        self.preview_thumb.setText("PREVIEW")
        self.preview_thumb.setToolTip("Click to open larger Asset Inspector")
        self.preview_thumb.clicked.connect(self._open_selected_asset_lightbox)
        vlay.addWidget(self.preview_thumb)
        self.media_stack.addWidget(vis_wrap)

        wav_wrap = QWidget()
        wlay = QVBoxLayout(wav_wrap)
        wlay.setContentsMargins(0, 6, 0, 6)
        self.waveform_widget = WaveformWidget()
        self.waveform_widget.setFixedWidth(210)
        self.waveform_widget.seekRequested.connect(self.audio_player.seek_fraction)
        wlay.addWidget(self.waveform_widget)
        self.media_stack.addWidget(wav_wrap)

        m3d_wrap = QWidget()
        mlay = QHBoxLayout(m3d_wrap)
        mlay.setContentsMargins(0, 0, 0, 0)
        self.dock_model_3d = InteractiveModel3DWidget(width=82, height=82, allow_zoom=True)
        self.dock_model_3d.setToolTip("Left-drag: rotate • Right-drag: pan • Wheel: zoom • Double-click: larger view")
        self.dock_model_3d.viewChanged.connect(self._on_dock_model_orbited)
        self.dock_model_3d.doubleClicked.connect(self._open_selected_asset_lightbox)
        mlay.addWidget(self.dock_model_3d)
        self.media_stack.addWidget(m3d_wrap)

        self.media_stack.setFixedWidth(88)
        lay.addWidget(self.media_stack)

        info_col = QVBoxLayout()
        info_col.setSpacing(3)

        top_info = QHBoxLayout()
        top_info.setSpacing(6)
        self.preview_led = StatusLED(10, "off")
        top_info.addWidget(self.preview_led)
        self.preview_title_lbl = ElidedLabel("ASSET INSPECTOR — Select any custom texture, sky, model, or sound", Qt.ElideMiddle)
        self.preview_title_lbl.setStyleSheet(
            "font-family: Consolas, monospace; font-weight: bold; font-size: 9pt; color: #3EDAE8;"
        )
        top_info.addWidget(self.preview_title_lbl, 1)
        info_col.addLayout(top_info)

        self.preview_meta_lbl = ElidedLabel("Inline thumbnails and playable WAV audio let you check assets before packing.", Qt.ElideRight)
        self.preview_meta_lbl.setStyleSheet("font-family: Consolas, monospace; font-size: 8pt; color: #D4DCE6;")
        info_col.addWidget(self.preview_meta_lbl)

        self.preview_reason_lbl = ElidedLabel("", Qt.ElideRight)
        self.preview_reason_lbl.setObjectName("mutedLabel")
        info_col.addWidget(self.preview_reason_lbl)

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(5)

        self.play_btn = QPushButton("▶ PLAY")
        self.play_btn.setObjectName("accentCyanBtn")
        self.play_btn.setStyleSheet("padding: 2px 9px; font-size: 8pt;")
        self.play_btn.clicked.connect(self._toggle_play_selected_sound)
        self.play_btn.setVisible(False)
        ctrl_row.addWidget(self.play_btn)

        self.stop_btn = QPushButton("■ STOP")
        self.stop_btn.setObjectName("filterBtn")
        self.stop_btn.clicked.connect(self.audio_player.stop)
        self.stop_btn.setVisible(False)
        ctrl_row.addWidget(self.stop_btn)

        self.loop_chk = QCheckBox("Loop")
        self.loop_chk.toggled.connect(self.audio_player.set_loop)
        self.loop_chk.setVisible(False)
        ctrl_row.addWidget(self.loop_chk)

        self.audio_time_lbl = QLabel("00:00.0 / 00:00.0")
        self.audio_time_lbl.setStyleSheet("font-family: Consolas, monospace; font-size: 8pt; color: #4EE87C;")
        self.audio_time_lbl.setVisible(False)
        ctrl_row.addWidget(self.audio_time_lbl)

        self.model_textured_chk = QCheckBox("Textured")
        self.model_textured_chk.setChecked(True)
        self.model_textured_chk.setToolTip("Render model with its UV-mapped skin texture")
        self.model_textured_chk.toggled.connect(self._on_model_render_toggled)
        self.model_textured_chk.setVisible(False)
        ctrl_row.addWidget(self.model_textured_chk)

        self.model_edges_chk = QCheckBox("Edges")
        self.model_edges_chk.setChecked(False)
        self.model_edges_chk.setToolTip("Highlight triangle edges over the 3D model")
        self.model_edges_chk.toggled.connect(self._on_model_render_toggled)
        self.model_edges_chk.setVisible(False)
        ctrl_row.addWidget(self.model_edges_chk)

        self.model_wireframe_chk = QCheckBox("Wireframe")
        self.model_wireframe_chk.setChecked(False)
        self.model_wireframe_chk.setToolTip("Show hollow depth-cued wireframe mesh only")
        self.model_wireframe_chk.toggled.connect(self._on_model_render_toggled)
        self.model_wireframe_chk.setVisible(False)
        ctrl_row.addWidget(self.model_wireframe_chk)

        self.model_reset_btn = QPushButton("Reset View")
        self.model_reset_btn.setObjectName("filterBtn")
        self.model_reset_btn.setToolTip("Reset model rotation, pan, and zoom to default")
        self.model_reset_btn.clicked.connect(self.dock_model_3d.reset_view)
        self.model_reset_btn.setVisible(False)
        ctrl_row.addWidget(self.model_reset_btn)

        self.inspect_zoom_btn = QPushButton("Zoom / Inspect...")
        self.inspect_zoom_btn.setObjectName("filterBtn")
        self.inspect_zoom_btn.clicked.connect(self._open_selected_asset_lightbox)
        self.inspect_zoom_btn.setVisible(False)
        ctrl_row.addWidget(self.inspect_zoom_btn)

        ctrl_row.addStretch(1)
        info_col.addLayout(ctrl_row)

        lay.addLayout(info_col, 1)
        parent_lay.addWidget(deck)

    def _build_pcx_card(self, parent_lay: QVBoxLayout) -> None:
        card = FileDropPanel(allowed_exts=sorted(SUPPORTED_IMAGE_EXTS), sunken=False)
        card.filesDropped.connect(self._on_pcx_dropped)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)

        self.pcx_chk = QCheckBox("VOTING THUMBNAIL (.PCX)")
        self.pcx_chk.setStyleSheet("font-weight: bold; color: #EA9A2E;")
        self.pcx_chk.toggled.connect(lambda _checked=False: self.stateChanged.emit())
        lay.addWidget(self.pcx_chk)

        self.pcx_target_lbl = ElidedLabel("→ main/pics/<map>.pcx", Qt.ElideMiddle)
        self.pcx_target_lbl.setObjectName("monoPath")
        lay.addWidget(self.pcx_target_lbl)

        body = QHBoxLayout()
        body.setSpacing(8)
        self.pcx_thumb = ClickableThumbnail(84, 56)
        self.pcx_thumb.setToolTip("Click to inspect voting .pcx (or drop any image on this card to crop)")
        self.pcx_thumb.clicked.connect(self._open_pcx_inspector)
        body.addWidget(self.pcx_thumb)

        right_col = QVBoxLayout()
        right_col.setSpacing(5)
        right_col.setAlignment(Qt.AlignVCenter)

        self.pcx_file_lbl = ElidedLabel("Not set — drop image/.pcx here", Qt.ElideRight)
        self.pcx_file_lbl.setObjectName("mutedLabel")
        right_col.addWidget(self.pcx_file_lbl)

        btns = QHBoxLayout()
        btns.setSpacing(4)
        b_br = QPushButton("Browse")
        b_br.setObjectName("filterBtn")
        b_br.setToolTip("Browse for an existing .pcx (or pick any image to crop)")
        b_br.clicked.connect(self._browse_pcx)
        b_make = QPushButton("Make/Crop")
        b_make.setObjectName("accentCyanBtn")
        b_make.setStyleSheet("padding: 2px 7px; font-size: 8pt;")
        b_make.setToolTip("Open Voting Thumbnail Studio to crop, zoom, pan, and add the Kingpin 2px border")
        b_make.clicked.connect(lambda: self.open_thumbnail_studio(initial_image=self.pcx_path))
        b_cl = QPushButton("Clear")
        b_cl.setObjectName("filterBtn")
        b_cl.clicked.connect(lambda: self.set_pcx_file(None))
        btns.addWidget(b_br)
        btns.addWidget(b_make)
        btns.addWidget(b_cl)
        btns.addStretch(1)
        right_col.addLayout(btns)

        body.addLayout(right_col, 1)
        lay.addLayout(body)

        badge_well = BevelPanel(sunken=True, bg_color="#10151B")
        badge_lay = QHBoxLayout(badge_well)
        badge_lay.setContentsMargins(6, 4, 6, 4)
        badge_lay.setSpacing(6)
        self.pcx_led = StatusLED(10, "off")
        badge_lay.addWidget(self.pcx_led)
        self.pcx_badge_lbl = ElidedLabel("Drop any image to make 192x128 PCX", Qt.ElideRight)
        self.pcx_badge_lbl.setStyleSheet("font-family: Consolas, monospace; font-size: 8pt; color: #8F9CAE;")
        badge_lay.addWidget(self.pcx_badge_lbl, 1)
        lay.addWidget(badge_well)

        parent_lay.addWidget(card)

    def _build_txt_card(self, parent_lay: QVBoxLayout) -> None:
        card = FileDropPanel(allowed_exts=[".txt"], sunken=False)
        card.filesDropped.connect(lambda paths: self.set_txt_file(paths[0]) if paths else None)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(3)

        self.txt_chk = QCheckBox("MAP README (.TXT)")
        self.txt_chk.setStyleSheet("font-weight: bold; color: #EA9A2E;")
        self.txt_chk.toggled.connect(lambda _checked=False: self.stateChanged.emit())
        lay.addWidget(self.txt_chk)

        self.txt_target_lbl = ElidedLabel("→ main/txt/<map>.txt", Qt.ElideMiddle)
        self.txt_target_lbl.setObjectName("monoPath")
        lay.addWidget(self.txt_target_lbl)

        row = QHBoxLayout()
        row.setSpacing(5)
        self.txt_file_lbl = ElidedLabel("Not set — drop .txt here or Browse", Qt.ElideRight)
        self.txt_file_lbl.setObjectName("mutedLabel")
        row.addWidget(self.txt_file_lbl, 1)

        b_br = QPushButton("Browse...")
        b_br.clicked.connect(self._browse_txt)
        b_cl = QPushButton("Clear")
        b_cl.clicked.connect(lambda: self.set_txt_file(None))
        row.addWidget(b_br)
        row.addWidget(b_cl)
        lay.addLayout(row)
        parent_lay.addWidget(card)

    def _build_map_card(self, parent_lay: QVBoxLayout) -> None:
        card = FileDropPanel(allowed_exts=[".map"], sunken=False)
        card.filesDropped.connect(lambda paths: self.set_map_file(paths[0]) if paths else None)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(3)

        self.map_chk = QCheckBox("SOURCE MAP (.MAP)")
        self.map_chk.setStyleSheet("font-weight: bold; color: #EA9A2E;")
        self.map_chk.toggled.connect(lambda _checked=False: self.stateChanged.emit())
        lay.addWidget(self.map_chk)

        self.map_target_lbl = ElidedLabel("→ main/maps/tb_source/<map>.map", Qt.ElideMiddle)
        self.map_target_lbl.setObjectName("monoPath")
        lay.addWidget(self.map_target_lbl)

        row1 = QHBoxLayout()
        row1.setSpacing(5)
        self.map_file_lbl = ElidedLabel("Not set — drop .map here or Browse", Qt.ElideRight)
        self.map_file_lbl.setObjectName("mutedLabel")
        row1.addWidget(self.map_file_lbl, 1)

        b_br = QPushButton("Browse...")
        b_br.clicked.connect(self._browse_map_source)
        b_cl = QPushButton("Clear")
        b_cl.clicked.connect(lambda: self.set_map_file(None))
        row1.addWidget(b_br)
        row1.addWidget(b_cl)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(5)
        lbl_dir = QLabel("Target folder:")
        lbl_dir.setObjectName("mutedLabel")
        row2.addWidget(lbl_dir)
        self.map_subdir_edit = QLineEdit("maps/tb_source")
        self.map_subdir_edit.setToolTip("Relative folder inside <mod>/ where the source .map is packed.")
        self.map_subdir_edit.textChanged.connect(self._update_release_target_labels)
        row2.addWidget(self.map_subdir_edit, 1)
        lay.addLayout(row2)
        parent_lay.addWidget(card)

    def _build_extras_card(self, parent_lay: QVBoxLayout) -> None:
        card = FileDropPanel(allowed_exts=None, sunken=False)
        card.filesDropped.connect(lambda paths: [self.append_extra_file(p) for p in paths])
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(5)

        hdr = QHBoxLayout()
        lbl = QLabel("EXTRA FILES (.cfg, .nav, .loc, ...)")
        lbl.setObjectName("sectionHeader")
        hdr.addWidget(lbl, 1)
        hint = QLabel("Drop files or Edit path")
        hint.setObjectName("mutedLabel")
        hdr.addWidget(hint)
        lay.addLayout(hdr)

        self.extras_table = QTableWidget(0, 3)
        self.extras_table.setAlternatingRowColors(True)
        self.extras_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.extras_table.verticalHeader().setVisible(False)
        self.extras_table.verticalHeader().setDefaultSectionSize(22)
        self.extras_table.setMinimumHeight(82)
        self.extras_table.setHorizontalHeaderLabels(["", "PATH (inside main/)", "SIZE"])
        ehdr = self.extras_table.horizontalHeader()
        ehdr.setSectionResizeMode(0, QHeaderView.Fixed)
        ehdr.setSectionResizeMode(1, QHeaderView.Stretch)
        ehdr.setSectionResizeMode(2, QHeaderView.Fixed)
        self.extras_table.setColumnWidth(0, 28)
        self.extras_table.setColumnWidth(2, 64)
        self.extras_table.itemChanged.connect(self._on_extra_item_changed)
        lay.addWidget(self.extras_table, 1)

        btns = QHBoxLayout()
        btns.setSpacing(4)
        add_btn = QPushButton("+ Add Files...")
        add_btn.clicked.connect(self._add_extra_files)
        edit_btn = QPushButton("Edit Path")
        edit_btn.clicked.connect(self._edit_selected_extra_path)
        rem_btn = QPushButton("Remove")
        rem_btn.clicked.connect(self._remove_selected_extras)
        btns.addWidget(add_btn)
        btns.addWidget(edit_btn)
        btns.addWidget(rem_btn)
        btns.addStretch(1)
        lay.addLayout(btns)
        parent_lay.addWidget(card, 1)

    # --- Map Loading & Scanning ---
    def current_mod_prefix(self) -> str:
        return sanitize_mod_prefix(self.mod_prefix)

    def current_map_name(self) -> str:
        return self.scan_result.map_name if self.scan_result else "<map>"

    def status_dot_color(self) -> str:
        if not self.scan_result:
            return "off"
        return "red" if self.scan_result.missing_count > 0 else "green"

    def tab_title(self) -> str:
        if not self.scan_result:
            return "Empty"
        if self.scan_result.missing_count > 0:
            return f"{self.scan_result.map_name} ({self.scan_result.missing_count}!)"
        return self.scan_result.map_name

    def append_log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    def load_bsp(self, bsp_path: Path, prompt_if_outside_maps: bool = True) -> bool:
        bsp_path = Path(bsp_path)
        if not bsp_path.is_file():
            QMessageBox.warning(self, APP_TITLE, f"File not found:\n{bsp_path}")
            return False

        self.stop_background_activity()
        detected_dir, detected_name, in_maps = detect_mod_dir_and_name(bsp_path)
        if not in_maps and prompt_if_outside_maps:
            chosen = QFileDialog.getExistingDirectory(
                self,
                "This .bsp is outside a maps/ folder — select your Kingpin mod folder (e.g. main)",
                str(detected_dir),
            )
            if chosen:
                detected_dir = Path(chosen)
                detected_name = detected_dir.name or "main"

        self.current_bsp = bsp_path
        self.mod_dir = detected_dir
        self.mod_prefix = detected_name
        self.extra_files.clear()
        self._rebuild_extras_table()
        return self._run_scan(auto_populate_release=True)

    def rescan(self) -> None:
        if self.current_bsp and self.current_bsp.is_file():
            self.audio_player.stop()
            self._run_scan(auto_populate_release=False)

    def _run_scan(self, auto_populate_release: bool) -> bool:
        assert self.current_bsp is not None
        self._thumb_timer.stop()
        self._thumb_cache.clear()
        if not auto_populate_release:
            clear_preview_caches()
        self._thumb_queue.clear()

        try:
            res = scan_bsp(bsp_path=self.current_bsp, mod_dir=self.mod_dir, mod_name=self.mod_prefix)
        except Exception as exc:
            self.bsp_led.set_state("red")
            self.statusMessage.emit(f"SCAN ERROR: {exc}", "red")
            QMessageBox.critical(self, "BSP Scan Error", f"Could not scan BSP:\n{exc}")
            return False

        self.scan_result = res
        self.mod_dir = res.mod_dir
        self.mod_prefix = res.mod_name
        self.add_bsp_btn.setText("+ ADD .BSP...")
        self.rescan_btn.setEnabled(True)

        self.bsp_led.set_state("red" if res.missing_count > 0 else "green")
        title_str = f"{res.bsp_path.name}"
        if res.worldspawn_message:
            title_str += f'  —  "{res.worldspawn_message}"'
        self.bsp_title_lbl.setText(title_str)
        self.bsp_title_lbl.setToolTip(str(res.bsp_path))
        self.bsp_meta_lbl.setText(
            f"{res.bsp_magic} v{res.bsp_version} • {format_bytes(res.bsp_size)} • "
            f"{res.entity_count} ents • {res.unique_texture_count} tex • sky: {res.sky_name} • "
            f"root: {res.mod_name}/ • scanned in {res.elapsed_ms:.0f} ms"
        )
        self.bsp_meta_lbl.setToolTip(f"Mod folder: {res.mod_dir}\nStock filter: {res.stock_index.summary_text}")

        if res.map_warnings:
            self.warn_lbl.setText("PRE-FLIGHT NOTICE: " + "  |  ".join(res.map_warnings))
            self.warn_lbl.setToolTip("\n".join(f"• {w}" for w in res.map_warnings))
            has_bad_tex = bool(res.uppercase_tex_names)
            self.fix_tex_names_btn.setVisible(has_bad_tex)
            if has_bad_tex:
                preview_names = ", ".join(res.uppercase_tex_names[:6])
                if len(res.uppercase_tex_names) > 6:
                    preview_names += f", +{len(res.uppercase_tex_names) - 6} more"
                self.fix_tex_names_btn.setToolTip(
                    f"Fix uppercase/spaced texture names in loose .tga/.wal files, .bsp, and .map:\n{preview_names}\n\n"
                    f"Saves .bsp.bak and .map.bak backups before modifying."
                )
            self.strip_tb_btn.setVisible(res.tb_key_entities > 0)
            self.warn_strip.setVisible(True)
        else:
            self.fix_tex_names_btn.setVisible(False)
            self.strip_tb_btn.setVisible(False)
            self.warn_strip.setVisible(False)

        self.stock_info_lbl.setText(f"Stock filter: {res.stock_index.summary_text}")

        self._update_mod_prefix_labels()
        self._populate_custom_table()
        self._populate_stock_table()
        self.log_view.setPlainText("\n".join(res.log_lines))

        if auto_populate_release:
            self.set_pcx_file(res.auto_release.pcx_path, emit_change=False)
            self.set_txt_file(res.auto_release.txt_path, emit_change=False)
            self.set_map_file(res.auto_release.map_path, emit_change=False)
            for comp_path, comp_rel in res.auto_release.extra_companions:
                self.append_extra_file(comp_path, rel_override=comp_rel, emit_change=False)
        else:
            self._update_release_target_labels()

        comp_count = sum(1 for a in res.custom_assets if a.is_companion_wal)
        self.companion_wal_chk.blockSignals(True)
        self.companion_wal_chk.setText(f"Companion .wal ({comp_count})")
        self.companion_wal_chk.setEnabled(comp_count > 0)
        self.companion_wal_chk.setChecked(True)
        self.companion_wal_chk.blockSignals(False)

        pick_row = 0
        for i, a in enumerate(res.custom_assets):
            if a.status == "custom" and a.category != "BSP":
                pick_row = i
                break
        if res.custom_assets:
            self.custom_table.selectRow(pick_row)
            self._inspect_asset(res.custom_assets[pick_row])
        else:
            self._clear_preview_dock()

        self.stateChanged.emit()
        return True

    def _update_mod_prefix_labels(self) -> None:
        pref = self.current_mod_prefix()
        self.custom_table.setHorizontalHeaderItem(4, QTableWidgetItem(f"PATH (inside {pref}/)"))
        self.extras_table.setHorizontalHeaderItem(1, QTableWidgetItem(f"PATH (inside {pref}/)"))
        self._update_release_target_labels()

    def _update_release_target_labels(self) -> None:
        pref = self.current_mod_prefix()
        mname = self.current_map_name()
        p_txt = f"→ {pref}/pics/{mname}.pcx"
        t_txt = f"→ {pref}/txt/{mname}.txt"
        sub = normalize_rel_path(self.map_subdir_edit.text()).strip("/") or "maps/tb_source"
        m_txt = f"→ {pref}/{sub}/{mname}.map"
        self.pcx_target_lbl.setText(p_txt)
        self.pcx_target_lbl.setToolTip(p_txt)
        self.txt_target_lbl.setText(t_txt)
        self.txt_target_lbl.setToolTip(t_txt)
        self.map_target_lbl.setText(m_txt)
        self.map_target_lbl.setToolTip(m_txt)

    def _strip_tb_keys_clicked(self) -> None:
        if not self.scan_result or not self.current_bsp:
            return
        bsp = self.current_bsp
        bak_note = (
            f"A backup will be saved first as:\n  {bsp.name}.bak"
            if not bsp.with_name(bsp.name + ".bak").exists()
            else f"(Existing backup {bsp.name}.bak will be kept untouched.)"
        )
        reply = QMessageBox.question(
            self,
            "Strip TrenchBroom '_tb_*' Keys?",
            f"Remove unnecessary TrenchBroom '_tb_*' editor keys (and empty TrenchBroom layer groups) "
            f"from {bsp.name}?\n\n"
            f"This patches only LUMP_ENTITIES in-place — geometry, lighting, VIS, textures, and all other "
            f"lumps remain untouched.\n\n{bak_note}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            res = strip_tb_keys_from_bsp(bsp, create_backup=True)
        except Exception as exc:
            QMessageBox.critical(self, "Strip Failed", f"Could not strip '_tb_*' keys:\n{exc}")
            return

        self.rescan()
        msg = (
            f"Removed {res.keys_removed} '_tb_*' key(s)"
            + (f" and {res.empty_groups_removed} empty TrenchBroom layer group(s)" if res.empty_groups_removed else "")
            + f" ({format_bytes(res.bytes_freed)} freed)."
        )
        if res.backup_path:
            msg += f"\nBackup saved: {res.backup_path.name}"
        self.log_view.appendPlainText(f"[STRIP _tb_*] {msg}")
        self.statusMessage.emit(f"STRIPPED {res.keys_removed} _tb_* KEYS FROM {bsp.name}", "green")

    def _fix_texture_names_clicked(self) -> None:
        if not self.scan_result or not self.current_bsp or not self.mod_dir:
            return
        bsp = self.current_bsp
        map_target = self.map_path if (self.map_path and self.map_path.is_file()) else self.scan_result.auto_release.map_path

        try:
            plan = plan_texture_name_fixes(bsp, self.mod_dir, map_path=map_target)
        except Exception as exc:
            QMessageBox.critical(self, "Texture Fix Error", f"Could not inspect texture names:\n{exc}")
            return

        if not plan.tex_renames:
            if plan.conflicts:
                QMessageBox.warning(
                    self,
                    "Texture Name Conflicts",
                    "Could not safely rename the offending textures because of naming conflicts:\n\n"
                    + "\n".join(f"• {c}" for c in plan.conflicts[:10]),
                )
            else:
                QMessageBox.information(self, APP_TITLE, "No uppercase or spaced texture names need fixing.")
            return

        rename_lines = [f"  {old}  →  {new}" for old, new in plan.tex_renames[:12]]
        if len(plan.tex_renames) > 12:
            rename_lines.append(f"  ... (+{len(plan.tex_renames) - 12} more)")

        file_renames = plan.actual_file_renames
        if file_renames:
            file_lines = [f"  {op.old_rel}  →  {op.new_rel}" for op in file_renames[:8]]
            if len(file_renames) > 8:
                file_lines.append(f"  ... (+{len(file_renames) - 8} more)")
            files_section = f"Loose files to rename on disk ({len(file_renames)}):\n" + "\n".join(file_lines)
        else:
            files_section = "Loose files to rename on disk: 0 (already lowercase on disk or inside Pak0.pak)"

        bsp_bak_note = (
            f"saves {bsp.name}.bak"
            if not bsp.with_name(bsp.name + ".bak").exists()
            else f"keeps existing {bsp.name}.bak"
        )
        bsp_section = f"Compiled BSP: {bsp.name} ({plan.bsp_texinfo_hits} texinfo entry/entries; {bsp_bak_note})"

        if plan.map_path is not None:
            mbak_note = (
                f"saves {plan.map_path.name}.bak"
                if not plan.map_path.with_name(plan.map_path.name + ".bak").exists()
                else f"keeps existing {plan.map_path.name}.bak"
            )
            map_section = f"Source MAP: {plan.map_path.name} ({plan.map_face_hits} brush/entity ref(s); {mbak_note})"
        else:
            map_section = "Source MAP: none attached (only loose files and .bsp will be updated)"

        conflict_section = ""
        if plan.conflicts:
            conflict_section = "\n\nSkipped due to conflicts:\n" + "\n".join(f"• {c}" for c in plan.conflicts[:5])

        reply = QMessageBox.question(
            self,
            "Fix Uppercase / Spaced Texture Names?",
            f"Normalize {len(plan.tex_renames)} texture name(s) to lowercase (spaces → '_')?\n\n"
            + "\n".join(rename_lines)
            + f"\n\n{files_section}\n\n{bsp_section}\n{map_section}{conflict_section}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        try:
            fix_res = apply_texture_name_fixes(plan, create_backups=True)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Texture Fix Failed",
                f"Could not finish renaming textures:\n{exc}\n\n"
                "Make sure Kingpin or TrenchBroom does not have the texture, .bsp, or .map locked.",
            )
            return

        self.rescan()

        parts = [f"Fixed {fix_res.textures_renamed} texture name(s)"]
        if fix_res.dirs_renamed:
            parts.append(f"{fix_res.dirs_renamed} folder(s)")
        if fix_res.files_renamed:
            parts.append(f"{fix_res.files_renamed} file(s) renamed")
        if fix_res.wal_headers_updated:
            parts.append(f"{fix_res.wal_headers_updated} .wal header(s)")
        parts.append(f"{fix_res.bsp_texinfos_updated} .bsp texinfo(s)")
        if fix_res.map_path is not None:
            parts.append(f"{fix_res.map_faces_updated} .map face(s)")
        summary = " • ".join(parts)

        self.log_view.appendPlainText(f"[FIX TEXTURES] {summary}")
        for old, new in plan.tex_renames:
            self.log_view.appendPlainText(f"  {old} -> {new}")
        if fix_res.bsp_backup:
            self.log_view.appendPlainText(f"  BSP backup: {fix_res.bsp_backup.name}")
        if fix_res.map_backup:
            self.log_view.appendPlainText(f"  MAP backup: {fix_res.map_backup.name}")

        self.statusMessage.emit(
            f"FIXED {fix_res.textures_renamed} TEXTURE NAME(S) ({fix_res.files_renamed} FILES, {fix_res.bsp_texinfos_updated} BSP, {fix_res.map_faces_updated} MAP)",
            "green",
        )

    # --- Tables & Inline Thumbnails ---
    def _populate_custom_table(self) -> None:
        self._thumb_timer.stop()
        self._thumb_queue.clear()
        self._populating_tables = True
        try:
            self.custom_table.setRowCount(0)
            if not self.scan_result:
                return
            assets = self.scan_result.custom_assets
            self.custom_table.setRowCount(len(assets))

            for row, asset in enumerate(assets):
                chk = QTableWidgetItem()
                chk.setData(Qt.UserRole, row)
                if asset.status == "missing":
                    chk.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                    chk.setCheckState(Qt.Unchecked)
                    chk.setToolTip("Missing asset cannot be packed until resolved.")
                elif asset.is_locked:
                    chk.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                    chk.setCheckState(Qt.Checked)
                    chk.setToolTip("Main BSP map file is always included.")
                else:
                    chk.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                    chk.setCheckState(Qt.Checked if asset.included else Qt.Unchecked)
                self.custom_table.setItem(row, 0, chk)

                it_prev = QTableWidgetItem()
                it_prev.setTextAlignment(Qt.AlignCenter)
                self.custom_table.setItem(row, 1, it_prev)

                if asset.status == "missing":
                    st_txt, st_col = "MISSING", QColor("#FF5C5C")
                elif asset.is_locked:
                    st_txt, st_col = "MAP BSP", QColor("#3EDAE8")
                elif asset.is_companion_wal:
                    st_txt, st_col = "COMP .WAL", QColor("#F0B44C")
                elif asset.pak_source is not None:
                    st_txt, st_col = "MOD PAK", QColor("#67D8FF")
                else:
                    st_txt, st_col = "CUSTOM", QColor("#4EE87C")

                it_status = QTableWidgetItem(st_txt)
                it_status.setForeground(QBrush(st_col))
                f = QFont("Consolas", 8)
                f.setBold(True)
                it_status.setFont(f)
                it_status.setTextAlignment(Qt.AlignCenter)
                self.custom_table.setItem(row, 2, it_status)

                it_cat = QTableWidgetItem(asset.category)
                it_cat.setTextAlignment(Qt.AlignCenter)
                self.custom_table.setItem(row, 3, it_cat)

                path_display = asset.rel_path
                if asset.bsp_tex_ref and not (any(c.isupper() for c in asset.rel_path) or " " in asset.rel_path):
                    path_display = f"{asset.rel_path}  [BSP: {asset.bsp_tex_ref}]"
                it_path = QTableWidgetItem(path_display)
                tip = f"Referenced by: {'; '.join(asset.reasons)}"
                if asset.warnings:
                    tip += "\nWarning: " + "; ".join(asset.warnings)
                if asset.disk_path:
                    tip += f"\nFile: {asset.disk_path}"
                it_path.setToolTip(tip)
                self.custom_table.setItem(row, 4, it_path)

                it_size = QTableWidgetItem("—" if asset.status == "missing" else format_bytes(asset.size_bytes))
                it_size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.custom_table.setItem(row, 5, it_size)

                if asset.status == "missing":
                    bg = QBrush(QColor(PALETTE["red_bg"]))
                    fg = QBrush(QColor("#FF7A7A"))
                    for c in range(6):
                        cell = self.custom_table.item(row, c)
                        if cell:
                            cell.setBackground(bg)
                            if c >= 3:
                                cell.setForeground(fg)
                elif asset.warnings:
                    bg = QBrush(QColor(PALETTE["warn_bg"]))
                    fg = QBrush(QColor("#FAD074"))
                    for c in range(6):
                        cell = self.custom_table.item(row, c)
                        if cell:
                            cell.setBackground(bg)
                            if c >= 3:
                                cell.setForeground(fg)

            immediate_limit = min(len(assets), 45)
            for r in range(immediate_limit):
                self._apply_row_thumbnail("custom", r)
            if len(assets) > immediate_limit:
                self._thumb_queue.extend(("custom", r) for r in range(immediate_limit, len(assets)))
                self._thumb_timer.start()
        finally:
            self._populating_tables = False

        self._apply_custom_filter()
        self._update_tab_labels()

    def _populate_stock_table(self) -> None:
        self._populating_tables = True
        try:
            self.stock_table.setRowCount(0)
            if not self.scan_result:
                return
            stocks = self.scan_result.stock_assets
            self.stock_table.setRowCount(len(stocks))
            for row, asset in enumerate(stocks):
                it_prev = QTableWidgetItem()
                it_prev.setTextAlignment(Qt.AlignCenter)
                it_prev.setData(Qt.UserRole, row)
                self.stock_table.setItem(row, 0, it_prev)

                it_cat = QTableWidgetItem(asset.category)
                it_cat.setTextAlignment(Qt.AlignCenter)
                self.stock_table.setItem(row, 1, it_cat)

                path_display = asset.rel_path
                if asset.bsp_tex_ref and not (any(c.isupper() for c in asset.rel_path) or " " in asset.rel_path):
                    path_display = f"{asset.rel_path}  [BSP: {asset.bsp_tex_ref}]"
                it_path = QTableWidgetItem(path_display)
                if asset.warnings:
                    it_path.setToolTip("\n".join(asset.warnings))
                self.stock_table.setItem(row, 2, it_path)

                if asset.disk_path:
                    loc_txt = format_bytes(asset.size_bytes)
                elif asset.pak_source:
                    loc_txt = f"Pak0 ({format_bytes(asset.size_bytes)})"
                else:
                    loc_txt = "Stock list"
                it_loc = QTableWidgetItem(loc_txt)
                it_loc.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.stock_table.setItem(row, 3, it_loc)

                it_reason = QTableWidgetItem("; ".join(asset.reasons[:2]))
                it_reason.setToolTip("\n".join(asset.reasons))
                self.stock_table.setItem(row, 4, it_reason)

                if asset.warnings:
                    bg = QBrush(QColor(PALETTE["warn_bg"]))
                    fg = QBrush(QColor("#FAD074"))
                    for c in range(5):
                        cell = self.stock_table.item(row, c)
                        if cell:
                            cell.setBackground(bg)
                            if c >= 1:
                                cell.setForeground(fg)

            immediate_limit = min(len(stocks), 35)
            for r in range(immediate_limit):
                self._apply_row_thumbnail("stock", r)
            if len(stocks) > immediate_limit:
                self._thumb_queue.extend(("stock", r) for r in range(immediate_limit, len(stocks)))
                self._thumb_timer.start()
        finally:
            self._populating_tables = False

        self._apply_stock_filter()
        self._update_tab_labels()

    def _apply_row_thumbnail(self, table_kind: str, row: int) -> None:
        if not self.scan_result:
            return
        if table_kind == "custom":
            assets, table, col = self.scan_result.custom_assets, self.custom_table, 1
        else:
            assets, table, col = self.scan_result.stock_assets, self.stock_table, 0
        if not (0 <= row < len(assets)):
            return
        asset = assets[row]
        key = f"{asset.rel_path.lower()}|{asset.disk_path or ''}|{asset.pak_source[0] if asset.pak_source else ''}"
        cached = self._thumb_cache.get(key)
        if cached is None:
            cached = render_asset_preview(asset, self.mod_dir, size=(30, 30))
            self._thumb_cache[key] = cached
        pm, meta, _ = cached
        item = table.item(row, col)
        if item is not None:
            item.setIcon(QIcon(pm))
            item.setToolTip(meta)

    def _process_thumb_batch(self) -> None:
        if not self._thumb_queue or not self.scan_result:
            self._thumb_timer.stop()
            return
        self._populating_tables = True
        try:
            batch = self._thumb_queue[:20]
            self._thumb_queue = self._thumb_queue[20:]
            for table_kind, row in batch:
                self._apply_row_thumbnail(table_kind, row)
        finally:
            self._populating_tables = False
        if not self._thumb_queue:
            self._thumb_timer.stop()

    def drain_thumbnails(self) -> None:
        while self._thumb_queue:
            self._process_thumb_batch()

    # --- Preview Dock & Audio ---
    def _on_custom_row_selected(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        if self._populating_tables or not self.scan_result:
            return
        if 0 <= row < len(self.scan_result.custom_assets):
            self._inspect_asset(self.scan_result.custom_assets[row])

    def _on_custom_row_double_clicked(self, row: int, col: int) -> None:
        if not self.scan_result or col == 0:
            return
        if 0 <= row < len(self.scan_result.custom_assets):
            asset = self.scan_result.custom_assets[row]
            self._inspect_asset(asset)
            if asset.status != "missing":
                if asset.category == "Sound" or asset.rel_path.lower().endswith(".wav"):
                    self._toggle_play_selected_sound()
                elif asset.category != "BSP":
                    self._open_selected_asset_lightbox()

    def _on_stock_row_selected(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        if not self.scan_result:
            return
        if 0 <= row < len(self.scan_result.stock_assets):
            self._inspect_asset(self.scan_result.stock_assets[row])

    def _on_stock_row_double_clicked(self, row: int, _col: int) -> None:
        if not self.scan_result:
            return
        if 0 <= row < len(self.scan_result.stock_assets):
            asset = self.scan_result.stock_assets[row]
            self._inspect_asset(asset)
            if asset.disk_path or asset.pak_source:
                if asset.category == "Sound" or asset.rel_path.lower().endswith(".wav"):
                    self._toggle_play_selected_sound()
                else:
                    self._open_selected_asset_lightbox()

    def _clear_preview_dock(self) -> None:
        self.audio_player.stop()
        self._inspected_asset = None
        self._inspected_wav = None
        self.media_stack.setCurrentIndex(0)
        self.media_stack.setFixedWidth(88)
        self.preview_thumb.set_preview_pixmap(None)
        self.preview_thumb.setText("PREVIEW")
        self.preview_led.set_state("off")
        self.preview_title_lbl.setText("ASSET INSPECTOR — Select any custom texture, sky, model, or sound")
        self.preview_meta_lbl.setText("Inline thumbnails and playable WAV audio let you check assets before packing.")
        self.preview_reason_lbl.setText("")
        for w in (
            self.play_btn,
            self.stop_btn,
            self.loop_chk,
            self.audio_time_lbl,
            self.model_textured_chk,
            self.model_edges_chk,
            self.model_wireframe_chk,
            self.model_reset_btn,
            self.inspect_zoom_btn,
        ):
            w.setVisible(False)

    def _inspect_asset(self, asset: AssetEntry) -> None:
        if self._inspected_asset is not asset and self.audio_player.is_playing():
            self.audio_player.stop()

        self._inspected_asset = asset
        self._inspected_wav = None
        self._inspected_yaw = DEFAULT_MODEL_YAW
        self._inspected_pitch = DEFAULT_MODEL_PITCH
        self._inspected_zoom = DEFAULT_MODEL_ZOOM
        self._inspected_pan = (0.0, 0.0)

        ext = Path(asset.rel_path).suffix.lower()
        is_sound = (asset.category == "Sound" or ext == ".wav") and (asset.disk_path is not None or asset.pak_source is not None)
        is_3d = ext in (".mdx", ".md2") and (asset.disk_path is not None or asset.pak_source is not None)
        has_file = asset.status != "missing" and (asset.disk_path is not None or asset.pak_source is not None)

        self.preview_title_lbl.setText(asset.rel_path)
        self.preview_title_lbl.setToolTip(str(asset.disk_path or asset.rel_path))
        self.preview_reason_lbl.setText("Referenced by: " + ("; ".join(asset.reasons) or "—"))

        if asset.status == "missing":
            self.preview_led.set_state("red")
        elif asset.status == "stock":
            self.preview_led.set_state("cyan")
        else:
            self.preview_led.set_state("green")

        if is_sound:
            _, meta, winfo = render_asset_preview(asset, self.mod_dir, size=(160, 74))
            self._inspected_wav = winfo
            self.media_stack.setFixedWidth(214)
            self.media_stack.setCurrentIndex(1)
            self.waveform_widget.set_waveform(winfo.peaks if winfo else [])
            self.preview_meta_lbl.setText(f"{meta} • {format_bytes(asset.size_bytes)}")
            dur_ms = int((winfo.duration_sec if winfo else 0.0) * 1000)
            self.audio_time_lbl.setText(f"00:00.0 / {format_time_ms(dur_ms)}")
            self.play_btn.setText("▶ PLAY")
            self.play_btn.setVisible(True)
            self.stop_btn.setVisible(True)
            self.loop_chk.setVisible(True)
            self.audio_time_lbl.setVisible(True)
            self.model_textured_chk.setVisible(False)
            self.model_edges_chk.setVisible(False)
            self.model_wireframe_chk.setVisible(False)
            self.model_reset_btn.setVisible(False)
            self.inspect_zoom_btn.setVisible(False)
            return

        if is_3d:
            mesh = get_cached_model_mesh(asset, self.mod_dir)
            self.media_stack.setFixedWidth(88)
            self.media_stack.setCurrentIndex(2)
            self.dock_model_3d.set_model(
                mesh,
                yaw=self._inspected_yaw,
                pitch=self._inspected_pitch,
                zoom=self._inspected_zoom,
                pan_x=self._inspected_pan[0],
                pan_y=self._inspected_pan[1],
                textured=self._model_textured,
                show_edges=self._model_show_edges,
                wireframe=self._model_wireframe,
            )
            meta = mesh.meta if mesh else "3D Model"
            if mesh and mesh.loaded_skin_name:
                meta += f" • Skin: {Path(mesh.loaded_skin_name).name}"
            self.preview_meta_lbl.setText(f"{meta} • {format_bytes(asset.size_bytes)}")
            self.play_btn.setVisible(False)
            self.stop_btn.setVisible(False)
            self.loop_chk.setVisible(False)
            self.audio_time_lbl.setVisible(False)
            self.model_textured_chk.setVisible(True)
            self.model_edges_chk.setVisible(True)
            self.model_wireframe_chk.setVisible(True)
            self._sync_model_option_states()
            self.model_reset_btn.setVisible(True)
            self.inspect_zoom_btn.setVisible(True)
            return

        self.media_stack.setFixedWidth(88)
        self.media_stack.setCurrentIndex(0)
        pm, meta, _ = render_asset_preview(asset, self.mod_dir, size=(82, 82))
        self.preview_thumb.set_preview_pixmap(pm)
        size_part = f" • {format_bytes(asset.size_bytes)}" if has_file else ""
        self.preview_meta_lbl.setText(f"{meta}{size_part}")

        self.play_btn.setVisible(False)
        self.stop_btn.setVisible(False)
        self.loop_chk.setVisible(False)
        self.audio_time_lbl.setVisible(False)
        self.model_textured_chk.setVisible(False)
        self.model_edges_chk.setVisible(False)
        self.model_wireframe_chk.setVisible(False)
        self.model_reset_btn.setVisible(False)
        self.inspect_zoom_btn.setVisible(has_file and asset.category not in ("BSP", "LightPaint"))

    def _on_dock_model_orbited(self, yaw: float, pitch: float, zoom: float, pan_x: float, pan_y: float) -> None:
        self._inspected_yaw = yaw
        self._inspected_pitch = pitch
        self._inspected_zoom = zoom
        self._inspected_pan = (pan_x, pan_y)

    def _sync_model_option_states(self) -> None:
        wf = self._model_wireframe
        self.model_textured_chk.setEnabled(not wf)
        self.model_edges_chk.setEnabled(not wf)

    def _on_model_render_toggled(self) -> None:
        self._model_textured = self.model_textured_chk.isChecked()
        self._model_show_edges = self.model_edges_chk.isChecked()
        self._model_wireframe = self.model_wireframe_chk.isChecked()
        self._sync_model_option_states()
        self.dock_model_3d.set_render_options(
            textured=self._model_textured,
            show_edges=self._model_show_edges,
            wireframe=self._model_wireframe,
        )

    def _open_selected_asset_lightbox(self) -> None:
        if not self._inspected_asset:
            return
        a = self._inspected_asset
        if a.status == "missing" or a.category in ("BSP", "LightPaint", "Sound"):
            return
        if a.disk_path is None and a.pak_source is None:
            return
        dlg = AssetLightboxDialog(
            a,
            self.mod_dir,
            initial_yaw=self._inspected_yaw,
            initial_pitch=self._inspected_pitch,
            initial_zoom=self._inspected_zoom,
            initial_pan=self._inspected_pan,
            textured=self._model_textured,
            show_edges=self._model_show_edges,
            wireframe=self._model_wireframe,
            parent=self,
        )
        dlg.exec()
        if dlg.model_view is not None:
            self._inspected_yaw = dlg.model_view.yaw()
            self._inspected_pitch = dlg.model_view.pitch()
            self._inspected_zoom = dlg.model_view.zoom()
            self._inspected_pan = dlg.model_view.pan()
            self._model_textured = dlg.model_view.textured()
            self._model_show_edges = dlg.model_view.show_edges()
            self._model_wireframe = dlg.model_view.wireframe()
            for chk, val in (
                (self.model_textured_chk, self._model_textured),
                (self.model_edges_chk, self._model_show_edges),
                (self.model_wireframe_chk, self._model_wireframe),
            ):
                chk.blockSignals(True)
                chk.setChecked(val)
                chk.blockSignals(False)
            self._sync_model_option_states()
            self.dock_model_3d.set_model(
                get_cached_model_mesh(a, self.mod_dir),
                yaw=self._inspected_yaw,
                pitch=self._inspected_pitch,
                zoom=self._inspected_zoom,
                pan_x=self._inspected_pan[0],
                pan_y=self._inspected_pan[1],
                textured=self._model_textured,
                show_edges=self._model_show_edges,
                wireframe=self._model_wireframe,
            )

    def _toggle_play_selected_sound(self) -> None:
        if not self._inspected_asset:
            return
        if self.audio_player.is_playing():
            self.audio_player.stop()
        else:
            self.audio_player.play_asset(self._inspected_asset)

    def _on_audio_state_changed(self, playing: bool) -> None:
        self.play_btn.setText("■ PLAYING" if playing else "▶ PLAY")
        if not playing:
            self.waveform_widget.set_playhead(0.0, False)

    def _on_audio_position_updated(self, pos_ms: int, dur_ms: int) -> None:
        total_ms = dur_ms if dur_ms > 0 else int((self._inspected_wav.duration_sec if self._inspected_wav else 0.0) * 1000)
        frac = (pos_ms / float(total_ms)) if total_ms > 0 else 0.0
        self.waveform_widget.set_playhead(frac, self.audio_player.is_playing())
        self.audio_time_lbl.setText(f"{format_time_ms(pos_ms)} / {format_time_ms(total_ms)}")

    def _on_audio_error(self, msg: str) -> None:
        self.log_view.appendPlainText(f"[AUDIO] {msg}")

    # --- Filters & Bulk Toggles ---
    def _update_tab_labels(self) -> None:
        if not self.scan_result:
            self.tabs.setTabText(0, "CUSTOM ASSETS (0)")
            self.tabs.setTabText(1, "SKIPPED STOCK (0)")
            return
        found = self.scan_result.found_custom_count
        miss = self.scan_result.missing_count
        if miss > 0:
            self.tabs.setTabText(0, f"CUSTOM ASSETS ({found} | {miss} MISSING!)")
        else:
            self.tabs.setTabText(0, f"CUSTOM ASSETS ({found})")
        self.tabs.setTabText(1, f"SKIPPED STOCK ({len(self.scan_result.stock_assets)})")

    def _set_category_filter(self, key: str) -> None:
        self._active_category_filter = key
        for k, btn in self.filter_buttons.items():
            btn.setChecked(k == key)
        self._apply_custom_filter()

    def _apply_custom_filter(self) -> None:
        if not self.scan_result:
            return
        query = self.custom_search.text().strip().lower()
        cat = self._active_category_filter
        for row, asset in enumerate(self.scan_result.custom_assets):
            show = True
            if cat == "MISSING":
                show = asset.status == "missing"
            elif cat == "Model":
                show = asset.category in ("Model", "Model Skin", "Sprite")
            elif cat != "ALL":
                show = asset.category == cat
            if show and query:
                hay = f"{asset.rel_path} {asset.category} {' '.join(asset.reasons)}".lower()
                show = query in hay
            self.custom_table.setRowHidden(row, not show)

    def _apply_stock_filter(self) -> None:
        if not self.scan_result:
            return
        query = self.stock_search.text().strip().lower()
        for row, asset in enumerate(self.scan_result.stock_assets):
            show = True
            if query:
                hay = f"{asset.rel_path} {asset.category} {' '.join(asset.reasons)}".lower()
                show = query in hay
            self.stock_table.setRowHidden(row, not show)

    def _on_custom_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_tables or not self.scan_result or item.column() != 0:
            return
        row = item.row()
        if 0 <= row < len(self.scan_result.custom_assets):
            asset = self.scan_result.custom_assets[row]
            if not asset.is_locked and asset.status == "custom":
                asset.included = item.checkState() == Qt.Checked
                self.stateChanged.emit()

    def _bulk_check_custom(self, checked: bool) -> None:
        if not self.scan_result:
            return
        self._populating_tables = True
        try:
            for row, asset in enumerate(self.scan_result.custom_assets):
                if self.custom_table.isRowHidden(row):
                    continue
                if asset.status != "custom" or asset.is_locked:
                    continue
                asset.included = checked
                it = self.custom_table.item(row, 0)
                if it:
                    it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        finally:
            self._populating_tables = False
        self.stateChanged.emit()

    def _toggle_companion_wals(self, checked: bool) -> None:
        if not self.scan_result:
            return
        self._populating_tables = True
        try:
            for row, asset in enumerate(self.scan_result.custom_assets):
                if asset.is_companion_wal and asset.status == "custom":
                    asset.included = checked
                    it = self.custom_table.item(row, 0)
                    if it:
                        it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        finally:
            self._populating_tables = False
        self.stateChanged.emit()

    def _promote_selected_stock(self) -> None:
        if not self.scan_result:
            return
        sel_rows = sorted({idx.row() for idx in self.stock_table.selectionModel().selectedRows()}, reverse=True)
        if not sel_rows:
            QMessageBox.information(self, APP_TITLE, "Select one or more rows in Skipped Stock first.")
            return
        moved = 0
        for row in sel_rows:
            asset = self.scan_result.stock_assets[row]
            if asset.disk_path is None and asset.pak_source is None:
                continue
            self.scan_result.stock_assets.pop(row)
            asset.status = "custom"
            asset.included = True
            asset.reasons.append("promoted from stock")
            self.scan_result.custom_assets.append(asset)
            moved += 1
        if moved == 0:
            QMessageBox.warning(self, APP_TITLE, "Selected stock item(s) have no local file in the map's folder to pack.")
            return
        self._populate_custom_table()
        self._populate_stock_table()
        self.log_view.appendPlainText(f"Promoted {moved} stock asset(s) to Custom Assets.")
        self.stateChanged.emit()

    # --- Release Files (PCX, TXT, MAP, Extras) ---
    def _default_pcx_output_path(self) -> Optional[Path]:
        if self.scan_result and self.mod_dir:
            return self.mod_dir / "pics" / f"{self.scan_result.map_name}.pcx"
        if self.mod_dir and self.mod_dir.is_dir():
            return self.mod_dir / "pics" / "map_thumb.pcx"
        return None

    def handle_thumbnail_input(self, path: Path) -> None:
        if path.suffix.lower() == ".pcx":
            val = validate_kingpin_pcx(path)
            if val.is_kingpin_ready:
                self.set_pcx_file(path)
                return
        self.open_thumbnail_studio(initial_image=path)

    def open_thumbnail_studio(self, initial_image: Optional[Path] = None) -> Optional[Path]:
        dlg = ThumbnailMakerDialog(
            initial_image=initial_image,
            default_output_pcx=self._default_pcx_output_path(),
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted and dlg.saved_pcx_path is not None:
            self.set_pcx_file(dlg.saved_pcx_path)
            self.log_view.appendPlainText(f"Created 192x128 voting thumbnail PCX: {dlg.saved_pcx_path}")
            return dlg.saved_pcx_path
        return None

    def _on_pcx_dropped(self, paths: List[Path]) -> None:
        if paths:
            self.handle_thumbnail_input(paths[0])

    def _browse_pcx(self) -> None:
        start = str(self.mod_dir / "pics") if self.mod_dir else ""
        fp, _ = QFileDialog.getOpenFileName(
            self,
            "Select Voting Thumbnail (.pcx) or Any Image to Crop",
            start,
            "PCX & Images (*.pcx *.png *.jpg *.jpeg *.tga *.bmp *.webp *.gif *.tif *.tiff);;PCX Images (*.pcx);;All Files (*.*)",
        )
        if fp:
            self.handle_thumbnail_input(Path(fp))

    def set_pcx_file(self, path: Optional[Path], emit_change: bool = True) -> None:
        self.pcx_path = path if (path and path.is_file()) else None
        self.pcx_validation = None
        self.pcx_pixmap = None

        self.pcx_chk.blockSignals(True)
        if self.pcx_path is None:
            self.pcx_chk.setChecked(False)
            self.pcx_file_lbl.setText("Not set — drop image/.pcx here")
            self.pcx_thumb.set_preview_pixmap(None)
            self.pcx_led.set_state("off")
            self.pcx_badge_lbl.setText("Drop any image to make 192x128 PCX")
            self.pcx_badge_lbl.setStyleSheet("font-family: Consolas, monospace; font-size: 8pt; color: #8F9CAE;")
            self.pcx_badge_lbl.setToolTip("")
        else:
            self.pcx_chk.setChecked(True)
            size_txt = format_bytes(self.pcx_path.stat().st_size)
            self.pcx_file_lbl.setText(f"{self.pcx_path.name}  ({size_txt})")
            self.pcx_file_lbl.setToolTip(str(self.pcx_path))

            val = validate_kingpin_pcx(self.pcx_path)
            self.pcx_validation = val
            self.pcx_pixmap = load_qpixmap_from_pcx(self.pcx_path)
            self.pcx_thumb.set_preview_pixmap(self.pcx_pixmap)

            if val.severity == "ok":
                self.pcx_led.set_state("green")
                color = "#4EE87C"
            elif val.severity == "warn":
                self.pcx_led.set_state("amber")
                color = "#F3B64B"
            else:
                self.pcx_led.set_state("red")
                color = "#FF6666"
            self.pcx_badge_lbl.setText(val.badge_text)
            self.pcx_badge_lbl.setStyleSheet(f"font-family: Consolas, monospace; font-size: 8pt; font-weight: bold; color: {color};")
            self.pcx_badge_lbl.setToolTip("\n".join(val.details))
        self.pcx_chk.blockSignals(False)
        self._update_release_target_labels()
        if emit_change:
            self.stateChanged.emit()

    def _open_pcx_inspector(self) -> None:
        if self.pcx_path and self.pcx_validation:
            dlg = PcxPreviewDialog(self.pcx_path, self.pcx_validation, self.pcx_pixmap, self)
            dlg.exec()
            if dlg.edit_requested:
                self.open_thumbnail_studio(initial_image=self.pcx_path)
        else:
            self.open_thumbnail_studio(initial_image=None)

    def _browse_txt(self) -> None:
        start = str(self.mod_dir / "txt") if self.mod_dir else ""
        fp, _ = QFileDialog.getOpenFileName(self, "Select Map Readme (.txt)", start, "Text Files (*.txt);;All Files (*.*)")
        if fp:
            self.set_txt_file(Path(fp))

    def set_txt_file(self, path: Optional[Path], emit_change: bool = True) -> None:
        self.txt_path = path if (path and path.is_file()) else None
        self.txt_chk.blockSignals(True)
        if self.txt_path is None:
            self.txt_chk.setChecked(False)
            self.txt_file_lbl.setText("Not set — drop .txt here or Browse")
            self.txt_file_lbl.setToolTip("")
        else:
            self.txt_chk.setChecked(True)
            sz = self.txt_path.stat().st_size
            try:
                lines = self.txt_path.read_text(encoding="utf-8", errors="replace").count("\n") + 1
                self.txt_file_lbl.setText(f"{self.txt_path.name}  ({format_bytes(sz)}, {lines} lines)")
            except OSError:
                self.txt_file_lbl.setText(f"{self.txt_path.name}  ({format_bytes(sz)})")
            self.txt_file_lbl.setToolTip(str(self.txt_path))
        self.txt_chk.blockSignals(False)
        self._update_release_target_labels()
        if emit_change:
            self.stateChanged.emit()

    def _browse_map_source(self) -> None:
        start = str(self.mod_dir / "maps") if self.mod_dir else ""
        fp, _ = QFileDialog.getOpenFileName(self, "Select Source Map (.map)", start, "Quake/Kingpin Source Maps (*.map);;All Files (*.*)")
        if fp:
            self.set_map_file(Path(fp))

    def set_map_file(self, path: Optional[Path], emit_change: bool = True) -> None:
        self.map_path = path if (path and path.is_file()) else None
        self.map_chk.blockSignals(True)
        if self.map_path is None:
            self.map_chk.setChecked(False)
            self.map_file_lbl.setText("Not set — drop .map here or Browse")
            self.map_file_lbl.setToolTip("")
        else:
            self.map_chk.setChecked(True)
            sz = self.map_path.stat().st_size
            self.map_file_lbl.setText(f"{self.map_path.name}  ({format_bytes(sz)})")
            self.map_file_lbl.setToolTip(str(self.map_path))
        self.map_chk.blockSignals(False)
        self._update_release_target_labels()
        if emit_change:
            self.stateChanged.emit()

    def _add_extra_files(self) -> None:
        start = str(self.mod_dir) if self.mod_dir else ""
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add Extra Files (.cfg, .nav, .loc, .tga, .wav, ...)", start, "All Files (*.*)"
        )
        for fp in files:
            self.append_extra_file(Path(fp))

    def append_extra_file(self, path: Path, rel_override: Optional[str] = None, emit_change: bool = True) -> None:
        if not path.is_file():
            return
        rel = rel_override or infer_extra_rel_path(path, self.mod_dir)
        for ex in self.extra_files:
            if ex.source_path.resolve() == path.resolve():
                return
        self.extra_files.append(
            ExtraFileRow(source_path=path, rel_path_in_mod=rel, included=True, size_bytes=path.stat().st_size)
        )
        self._rebuild_extras_table()
        if emit_change:
            self.stateChanged.emit()

    def _rebuild_extras_table(self) -> None:
        self._populating_tables = True
        try:
            self.extras_table.setRowCount(len(self.extra_files))
            for row, ex in enumerate(self.extra_files):
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                chk.setCheckState(Qt.Checked if ex.included else Qt.Unchecked)
                self.extras_table.setItem(row, 0, chk)

                it_rel = QTableWidgetItem(ex.rel_path_in_mod)
                it_rel.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsEditable)
                it_rel.setToolTip(f"Source: {ex.source_path}\nDouble-click to edit ZIP path inside <mod>/")
                self.extras_table.setItem(row, 1, it_rel)

                it_sz = QTableWidgetItem(format_bytes(ex.size_bytes))
                it_sz.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                it_sz.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.extras_table.setItem(row, 2, it_sz)
        finally:
            self._populating_tables = False

    def _on_extra_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_tables:
            return
        row = item.row()
        if not (0 <= row < len(self.extra_files)):
            return
        if item.column() == 0:
            self.extra_files[row].included = item.checkState() == Qt.Checked
            self.stateChanged.emit()
        elif item.column() == 1:
            cleaned = normalize_rel_path(item.text())
            if cleaned and ".." not in cleaned.split("/"):
                self.extra_files[row].rel_path_in_mod = cleaned
                self.stateChanged.emit()
            else:
                self._populating_tables = True
                item.setText(self.extra_files[row].rel_path_in_mod)
                self._populating_tables = False

    def _edit_selected_extra_path(self) -> None:
        rows = sorted({idx.row() for idx in self.extras_table.selectionModel().selectedRows()})
        if not rows:
            return
        row = rows[0]
        ex = self.extra_files[row]
        new_rel, ok = QInputDialog.getText(
            self,
            "Edit Relative Path in ZIP",
            f"Relative path inside {self.current_mod_prefix()}/ for {ex.source_path.name}:",
            text=ex.rel_path_in_mod,
        )
        if ok:
            cleaned = normalize_rel_path(new_rel)
            if cleaned and ".." not in cleaned.split("/"):
                ex.rel_path_in_mod = cleaned
                self._rebuild_extras_table()
                self.stateChanged.emit()

    def _remove_selected_extras(self) -> None:
        rows = sorted({idx.row() for idx in self.extras_table.selectionModel().selectedRows()}, reverse=True)
        if not rows:
            return
        for r in rows:
            self.extra_files.pop(r)
        self._rebuild_extras_table()
        self.stateChanged.emit()

    # --- Pack Collection ---
    def collect_pack_items(self) -> Tuple[List[PackItem], int]:
        """Collect all checked PackItems (tagged with this map's mod_prefix) and total raw bytes."""
        items: List[PackItem] = []
        total_bytes = 0
        if not self.scan_result:
            return items, 0

        pref = self.current_mod_prefix()
        for asset in self.scan_result.custom_assets:
            if asset.status == "custom" and asset.included:
                items.append(
                    PackItem(
                        rel_path_in_mod=asset.rel_path,
                        disk_path=asset.disk_path,
                        pak_source=asset.pak_source,
                        category=asset.category,
                        mod_prefix=pref,
                        size_bytes=asset.size_bytes,
                    )
                )
                total_bytes += asset.size_bytes

        mname = self.scan_result.map_name
        if self.pcx_chk.isChecked() and self.pcx_path and self.pcx_path.is_file():
            sz = self.pcx_path.stat().st_size
            items.append(PackItem(f"pics/{mname}.pcx", disk_path=self.pcx_path, category="Thumbnail", mod_prefix=pref, size_bytes=sz))
            total_bytes += sz

        if self.txt_chk.isChecked() and self.txt_path and self.txt_path.is_file():
            sz = self.txt_path.stat().st_size
            items.append(PackItem(f"txt/{mname}.txt", disk_path=self.txt_path, category="Readme", mod_prefix=pref, size_bytes=sz))
            total_bytes += sz

        if self.map_chk.isChecked() and self.map_path and self.map_path.is_file():
            sub = normalize_rel_path(self.map_subdir_edit.text()).strip("/") or "maps/tb_source"
            sz = self.map_path.stat().st_size
            items.append(PackItem(f"{sub}/{mname}.map", disk_path=self.map_path, category="Source .map", mod_prefix=pref, size_bytes=sz))
            total_bytes += sz

        for ex in self.extra_files:
            if ex.included and ex.source_path.is_file():
                sz = ex.source_path.stat().st_size
                items.append(PackItem(ex.rel_path_in_mod, disk_path=ex.source_path, category="Extra", mod_prefix=pref, size_bytes=sz))
                total_bytes += sz

        return items, total_bytes
