"""Main 1999-cool desktop window for Kingpin Map Packer by Joyeuse & Gravitas.

Supports single-map releases and multi-map tabs with:
- Map Pack ZIP (one combined archive with zero duplicate shared files)
- Individual ZIPs (batch export of one separate <mapname>.zip per open map tab)
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QPainter,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTabBar,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import APP_TITLE
from .bsp_scanner import ScanResult
from .map_session import (
    AssetLightboxDialog,
    ExtraFileRow,
    MapSessionWidget,
    PcxPreviewDialog,
    format_bytes,
)
from .retro_widgets import (
    PALETTE,
    BevelPanel,
    ElidedLabel,
    SegmentedProgressBar,
    StatusLED,
    TitleBannerWidget,
    get_retro_qss,
)
from .thumbnail_maker import SCREENSHOT_DROP_EXTS
from .zip_packer import PackItem, PackResult, create_map_zip, dedupe_pack_items

__all__ = [
    "AssetLightboxDialog",
    "ExtraFileRow",
    "KingpinMapPackerWindow",
    "MapSessionWidget",
    "PcxPreviewDialog",
    "format_bytes",
]


def _make_led_icon(state: str) -> QIcon:
    """Render a crisp 10x10 glossy hardware status LED icon for map tabs."""
    pm = QPixmap(12, 12)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    hi, mid, dark = StatusLED.COLOR_MAP.get(state, StatusLED.COLOR_MAP["off"])
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#090C10"))
    p.drawEllipse(1, 1, 10, 10)
    grad = QRadialGradient(4.5, 4.5, 5.2)
    grad.setColorAt(0.0, hi)
    grad.setColorAt(0.55, mid)
    grad.setColorAt(1.0, dark)
    p.setBrush(QBrush(grad))
    p.drawEllipse(2, 2, 8, 8)
    if state != "off":
        p.setBrush(QColor(255, 255, 255, 200))
        p.drawEllipse(3, 3, 2, 2)
    p.end()
    return QIcon(pm)


def _suggest_pack_zip_name(sessions: Sequence[MapSessionWidget]) -> str:
    """Suggest a sensible default filename for a multi-map pack ZIP."""
    names = [s.scan_result.map_name for s in sessions if s.scan_result]
    if not names:
        return "kingpin_mappack.zip"
    prefixes = {n.split("_", 1)[0].lower() for n in names if "_" in n}
    if len(prefixes) == 1:
        pref = next(iter(prefixes))
        if len(pref) >= 3 and pref not in ("map", "dm", "kp", "team"):
            return f"{pref}_mappack.zip"
    return "kingpin_mappack.zip"


class KingpinMapPackerWindow(QMainWindow):
    """Standalone Windows GUI for Kingpin Map Packer by Joyeuse & Gravitas."""

    def __init__(
        self,
        initial_bsp: Optional[Path] = None,
        initial_bsps: Optional[Sequence[Path]] = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(1180, 820)
        self.setMinimumSize(960, 660)
        self.setAcceptDrops(True)
        self.setStyleSheet(get_retro_qss())

        self._load_app_icon()
        self._led_icons: Dict[str, QIcon] = {
            k: _make_led_icon(k) for k in ("green", "red", "amber", "cyan", "off")
        }

        self.last_pack_result: Optional[PackResult] = None
        self.last_batch_results: List[PackResult] = []
        self._last_save_dir: Optional[Path] = None
        self._last_browse_dir: Optional[Path] = None
        self._last_output_zip: Optional[Path] = None
        self._last_output_dir: Optional[Path] = None
        self._pack_status_fresh: bool = False

        self._build_ui()
        self._install_window_bsp_drop_filter()

        # Start with one clean idle session (tab bar hidden until 2+ maps are loaded)
        self._create_and_add_session()
        self._update_multi_map_chrome()
        self._refresh_summary_and_telemetry()

        startup_paths: List[Path] = []
        if initial_bsp is not None:
            startup_paths.append(Path(initial_bsp))
        if initial_bsps:
            startup_paths.extend(Path(p) for p in initial_bsps)
        valid_startup = [p for p in startup_paths if p.is_file() and p.suffix.lower() == ".bsp"]
        if valid_startup:
            self.add_bsps(valid_startup)

    def _load_app_icon(self) -> None:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
        for candidate in (base / "assets" / "app_icon.ico", base / "assets" / "app_icon.png"):
            if candidate.is_file():
                self.setWindowIcon(QIcon(str(candidate)))
                break

    def closeEvent(self, event) -> None:
        for s in self.sessions():
            s.stop_background_activity()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        super().closeEvent(event)

    # --- Session Helpers & Ergonomic Accessors ---
    def sessions(self) -> List[MapSessionWidget]:
        out: List[MapSessionWidget] = []
        for i in range(self.map_tabs.count()):
            w = self.map_tabs.widget(i)
            if isinstance(w, MapSessionWidget):
                out.append(w)
        return out

    def loaded_sessions(self) -> List[MapSessionWidget]:
        return [s for s in self.sessions() if s.scan_result is not None]

    def current_session(self) -> Optional[MapSessionWidget]:
        w = self.map_tabs.currentWidget()
        return w if isinstance(w, MapSessionWidget) else None

    @property
    def scan_result(self) -> Optional[ScanResult]:
        cur = self.current_session()
        return cur.scan_result if cur else None

    @property
    def current_bsp(self) -> Optional[Path]:
        cur = self.current_session()
        return cur.current_bsp if cur else None

    @property
    def mod_dir(self) -> Optional[Path]:
        cur = self.current_session()
        return cur.mod_dir if cur else None

    def is_multi_map_mode(self) -> bool:
        return len(self.loaded_sessions()) >= 2

    # --- Window-Wide .BSP Drag-and-Drop Filter ---
    def _install_window_bsp_drop_filter(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def _extract_bsp_drop_files(self, event) -> List[Path]:
        mime = event.mimeData() if hasattr(event, "mimeData") else None
        if not mime or not mime.hasUrls():
            return []
        files = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile() and Path(u.toLocalFile()).is_file()]
        if any(p.suffix.lower() == ".bsp" for p in files):
            return files
        return []

    def _set_all_drop_highlights(self, color: Optional[str]) -> None:
        for s in self.sessions():
            s.top_bsp_panel.set_highlight_border(color)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Guarantee dropping one or more .bsp files ANYWHERE inside this window always opens them."""
        etype = event.type()
        if etype in (QEvent.DragEnter, QEvent.DragMove, QEvent.DragLeave, QEvent.Drop):
            if isinstance(obj, QWidget) and obj.window() is self:
                if etype == QEvent.DragLeave:
                    self._set_all_drop_highlights(None)
                    return False
                files = self._extract_bsp_drop_files(event)
                if files:
                    cur = self.current_session()
                    if etype in (QEvent.DragEnter, QEvent.DragMove):
                        if cur:
                            cur.top_bsp_panel.set_highlight_border(PALETTE["cyan"])
                        event.acceptProposedAction()
                        return True
                    if etype == QEvent.Drop:
                        self._set_all_drop_highlights(None)
                        event.acceptProposedAction()
                        self._handle_dropped_files(files)
                        return True
        return super().eventFilter(obj, event)

    # --- UI Construction ---
    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        main_lay = QVBoxLayout(root)
        main_lay.setContentsMargins(6, 6, 6, 6)
        main_lay.setSpacing(6)

        # 1. Title Banner ("KINGPIN MAP PACKER — by Joyeuse & Gravitas")
        self.banner = TitleBannerWidget()
        main_lay.addWidget(self.banner)

        # 2. Outer Multi-Map Tab Container (tab bar hidden automatically when <= 1 map is loaded)
        self.map_tabs = QTabWidget()
        self.map_tabs.setObjectName("mapTabs")
        self.map_tabs.setMovable(True)
        self.map_tabs.setUsesScrollButtons(True)
        self.map_tabs.setElideMode(Qt.ElideNone)
        self.map_tabs.tabBar().setExpanding(False)
        self.map_tabs.currentChanged.connect(self._on_map_tab_changed)
        self.map_tabs.tabCloseRequested.connect(self._close_map_tab)

        # Compact right-corner controls visible only in multi-map mode
        self.tab_corner_widget = QWidget()
        corner_lay = QHBoxLayout(self.tab_corner_widget)
        corner_lay.setContentsMargins(6, 1, 2, 2)
        corner_lay.setSpacing(5)

        self.tab_count_lbl = QLabel("0 MAPS")
        self.tab_count_lbl.setStyleSheet(
            "font-family: Consolas, monospace; font-weight: bold; font-size: 8pt; color: #3EDAE8; padding-right: 2px;"
        )
        corner_lay.addWidget(self.tab_count_lbl)

        self.corner_add_btn = QPushButton("+ Add")
        self.corner_add_btn.setObjectName("filterBtn")
        self.corner_add_btn.setToolTip("Add one or more .bsp maps as new tabs")
        self.corner_add_btn.clicked.connect(self._browse_bsps)
        corner_lay.addWidget(self.corner_add_btn)

        self.corner_close_all_btn = QPushButton("Close All")
        self.corner_close_all_btn.setObjectName("filterBtn")
        self.corner_close_all_btn.setToolTip("Close all open map tabs and start fresh")
        self.corner_close_all_btn.clicked.connect(self._close_all_tabs)
        corner_lay.addWidget(self.corner_close_all_btn)

        self.map_tabs.setCornerWidget(self.tab_corner_widget, Qt.TopRightCorner)
        main_lay.addWidget(self.map_tabs, 1)

        # 3. Bottom Industrial Action Deck (Summary + Segmented LED Bar + Open Folder + Make Zip / Split Buttons)
        deck = BevelPanel(sunken=False)
        deck_lay = QVBoxLayout(deck)
        deck_lay.setContentsMargins(8, 6, 8, 6)
        deck_lay.setSpacing(5)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        self.last_zip_lbl = ElidedLabel("Click MAKE ZIP to choose where to save the release archive", Qt.ElideMiddle)
        self.last_zip_lbl.setObjectName("mutedLabel")
        out_row.addWidget(self.last_zip_lbl, 1)

        self.pack_stats_lbl = QLabel("0 files selected • 0 B")
        self.pack_stats_lbl.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 8.5pt; color: #3EDAE8; padding-left: 6px;"
        )
        out_row.addWidget(self.pack_stats_lbl)
        deck_lay.addLayout(out_row)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)

        self.progress_bar = SegmentedProgressBar()
        action_row.addWidget(self.progress_bar, 1)

        self.open_folder_btn = QPushButton("OPEN FOLDER")
        self.open_folder_btn.setEnabled(False)
        self.open_folder_btn.setMinimumHeight(32)
        self.open_folder_btn.clicked.connect(self._open_output_folder)
        action_row.addWidget(self.open_folder_btn)

        # Single-map launch button (visible when 0 or 1 map is loaded)
        self.make_zip_btn = QPushButton("MAKE ZIP...")
        self.make_zip_btn.setObjectName("makeZipBtn")
        self.make_zip_btn.setEnabled(False)
        self.make_zip_btn.setMinimumHeight(32)
        self.make_zip_btn.setMinimumWidth(134)
        self.make_zip_btn.clicked.connect(self._make_zip)
        action_row.addWidget(self.make_zip_btn)

        # Split buttons for 2+ maps: Combined Map Pack ZIP + Batch Individual ZIPs
        self.make_pack_zip_btn = QPushButton("MAKE MAP PACK ZIP...")
        self.make_pack_zip_btn.setObjectName("makeZipBtn")
        self.make_pack_zip_btn.setEnabled(False)
        self.make_pack_zip_btn.setVisible(False)
        self.make_pack_zip_btn.setMinimumHeight(32)
        self.make_pack_zip_btn.setToolTip(
            "Combine all open map tabs into ONE .zip archive (shared textures, sounds, models, and skies are never duplicated)"
        )
        self.make_pack_zip_btn.clicked.connect(self._make_map_pack_zip)
        action_row.addWidget(self.make_pack_zip_btn)

        self.make_indiv_zips_btn = QPushButton("MAKE INDIVIDUAL ZIPS...")
        self.make_indiv_zips_btn.setObjectName("makeIndivBtn")
        self.make_indiv_zips_btn.setEnabled(False)
        self.make_indiv_zips_btn.setVisible(False)
        self.make_indiv_zips_btn.setMinimumHeight(32)
        self.make_indiv_zips_btn.setToolTip(
            "Choose a folder and export one separate <mapname>.zip for each open map tab"
        )
        self.make_indiv_zips_btn.clicked.connect(self._make_individual_zips)
        action_row.addWidget(self.make_indiv_zips_btn)

        deck_lay.addLayout(action_row)
        main_lay.addWidget(deck)

    # --- Tab Creation, Switching & Closing ---
    def _create_and_add_session(self) -> MapSessionWidget:
        session = MapSessionWidget(self)
        session.stateChanged.connect(self._on_session_state_changed)
        session.statusMessage.connect(self._on_session_status_message)
        session.browseRequested.connect(self._browse_bsps)
        idx = self.map_tabs.addTab(session, self._led_icons["off"], "Empty")
        self._attach_tab_close_button(idx, session)
        return session

    def _attach_tab_close_button(self, idx: int, session: MapSessionWidget) -> None:
        btn = QToolButton(self.map_tabs.tabBar())
        btn.setObjectName("mapTabCloseBtn")
        btn.setText("×")
        btn.setFixedSize(16, 16)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip("Close this map tab")
        btn.clicked.connect(lambda _checked=False, s=session: self._close_session_widget(s))
        self.map_tabs.tabBar().setTabButton(idx, QTabBar.RightSide, btn)

    def _close_session_widget(self, session: MapSessionWidget) -> None:
        idx = self.map_tabs.indexOf(session)
        if idx >= 0:
            self._close_map_tab(idx)

    def _close_map_tab(self, index: int) -> None:
        if not (0 <= index < self.map_tabs.count()):
            return
        w = self.map_tabs.widget(index)
        if isinstance(w, MapSessionWidget):
            w.stop_background_activity()
        self.map_tabs.removeTab(index)
        if w is not None:
            w.deleteLater()

        if self.map_tabs.count() == 0:
            self._create_and_add_session()
            self.progress_bar.set_progress(0.0, "IDLE — DROP ONE OR MORE .BSP FILES TO BEGIN", "cyan")

        self._pack_status_fresh = False
        self._update_multi_map_chrome()
        self._refresh_summary_and_telemetry()

    def _close_all_tabs(self) -> None:
        for s in self.sessions():
            s.stop_background_activity()
        while self.map_tabs.count() > 0:
            w = self.map_tabs.widget(0)
            self.map_tabs.removeTab(0)
            if w is not None:
                w.deleteLater()
        self._create_and_add_session()
        self._pack_status_fresh = False
        self.progress_bar.set_progress(0.0, "IDLE — DROP ONE OR MORE .BSP FILES TO BEGIN", "cyan")
        self._update_multi_map_chrome()
        self._refresh_summary_and_telemetry()

    def _on_map_tab_changed(self, _new_idx: int) -> None:
        active = self.current_session()
        for s in self.sessions():
            if s is not active:
                s.audio_player.stop()
        self._refresh_summary_and_telemetry()

    def _on_session_state_changed(self) -> None:
        self._pack_status_fresh = False
        self._update_multi_map_chrome()
        self._refresh_summary_and_telemetry()

    def _on_session_status_message(self, text: str, mode: str) -> None:
        self.progress_bar.set_progress(1.0 if mode == "green" else 0.0, text, mode)

    def _update_multi_map_chrome(self) -> None:
        loaded = self.loaded_sessions()
        is_multi = len(loaded) >= 2

        for i in range(self.map_tabs.count()):
            w = self.map_tabs.widget(i)
            if not isinstance(w, MapSessionWidget):
                continue
            self.map_tabs.setTabText(i, w.tab_title())
            self.map_tabs.setTabIcon(i, self._led_icons.get(w.status_dot_color(), self._led_icons["off"]))
            if w.scan_result:
                res = w.scan_result
                tip = (
                    f"{res.bsp_path}\n"
                    f"{res.found_custom_count} custom • {res.missing_count} missing • {len(res.stock_assets)} stock"
                )
                self.map_tabs.setTabToolTip(i, tip)
            else:
                self.map_tabs.setTabToolTip(i, "Drop a .bsp file to load")

        self.map_tabs.tabBar().setVisible(is_multi)
        self.tab_corner_widget.setVisible(is_multi)
        if is_multi:
            self.tab_count_lbl.setText(f"{len(loaded)} MAPS")

        if self.map_tabs.property("multiMode") != is_multi:
            self.map_tabs.setProperty("multiMode", is_multi)
            st = self.map_tabs.style()
            if st is not None:
                st.unpolish(self.map_tabs)
                st.polish(self.map_tabs)
            self.map_tabs.update()

        self.make_zip_btn.setVisible(not is_multi)
        self.make_pack_zip_btn.setVisible(is_multi)
        self.make_indiv_zips_btn.setVisible(is_multi)

        if not self._last_output_zip and not self._last_output_dir:
            if is_multi:
                self.last_zip_lbl.setText(
                    "Map Pack ZIP merges all open maps (no duplicates) • Individual ZIPs exports one .zip per tab"
                )
            else:
                self.last_zip_lbl.setText("Click MAKE ZIP to choose where to save the release archive")

    # --- Drag-and-Drop on Window Background (non-.bsp files) ---
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime and mime.hasUrls() and any(u.isLocalFile() for u in mime.urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self._handle_dropped_files(paths)
            event.acceptProposedAction()

    def _handle_dropped_files(self, paths: List[Path]) -> None:
        bsps = [p for p in paths if p.is_file() and p.suffix.lower() == ".bsp"]
        others = [p for p in paths if p.is_file() and p.suffix.lower() != ".bsp"]

        if bsps:
            self.add_bsps(bsps, prompt_if_outside_maps=len(bsps) == 1)

        cur = self.current_session()
        if cur is None:
            return
        for p in others:
            ext = p.suffix.lower()
            if ext == ".pcx" or ext in SCREENSHOT_DROP_EXTS:
                cur.handle_thumbnail_input(p)
            elif ext == ".txt":
                cur.set_txt_file(p)
            elif ext == ".map":
                cur.set_map_file(p)
            else:
                cur.append_extra_file(p)

    # --- Map Loading & Adding ---
    def _browse_bsps(self) -> None:
        cur = self.current_session()
        start = ""
        if cur and cur.mod_dir and (cur.mod_dir / "maps").is_dir():
            start = str(cur.mod_dir / "maps")
        elif self._last_browse_dir and self._last_browse_dir.is_dir():
            start = str(self._last_browse_dir)
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Select One or More Kingpin .BSP Map Files",
            start,
            "Kingpin BSP Maps (*.bsp);;All Files (*.*)",
        )
        if files:
            paths = [Path(f) for f in files]
            self._last_browse_dir = paths[0].parent
            self.add_bsps(paths, prompt_if_outside_maps=len(paths) == 1)

    def load_bsp(self, bsp_path: Path, prompt_if_outside_maps: bool = True) -> bool:
        """Replace open tabs with a single map session loaded from bsp_path."""
        bsp_path = Path(bsp_path)
        if not bsp_path.is_file():
            QMessageBox.warning(self, APP_TITLE, f"File not found:\n{bsp_path}")
            return False

        # Keep tab 0 and cleanly close any extra tabs
        for s in self.sessions():
            s.stop_background_activity()
        while self.map_tabs.count() > 1:
            w = self.map_tabs.widget(1)
            self.map_tabs.removeTab(1)
            if w is not None:
                w.deleteLater()
        if self.map_tabs.count() == 0:
            self._create_and_add_session()

        session = self.sessions()[0]
        self.map_tabs.setCurrentIndex(0)
        ok = session.load_bsp(bsp_path, prompt_if_outside_maps=prompt_if_outside_maps)
        if ok:
            self._last_browse_dir = bsp_path.parent
        self._update_multi_map_chrome()
        self._refresh_summary_and_telemetry()
        return ok

    def add_bsps(self, bsp_paths: Sequence[Path], prompt_if_outside_maps: bool = True) -> int:
        """Open one or more .bsp files (each on its own tab; re-scans if already open)."""
        deduped_paths: List[Path] = []
        seen_resolved = set()
        for raw_p in bsp_paths:
            p = Path(raw_p)
            if not p.is_file() or p.suffix.lower() != ".bsp":
                continue
            try:
                key = str(p.resolve()).lower()
            except OSError:
                key = str(p).lower()
            if key in seen_resolved:
                continue
            seen_resolved.add(key)
            deduped_paths.append(p)

        if not deduped_paths:
            return 0

        self._last_browse_dir = deduped_paths[0].parent
        loaded_count = 0
        last_focus_idx = self.map_tabs.currentIndex()

        for p in deduped_paths:
            try:
                target_resolved = str(p.resolve()).lower()
            except OSError:
                target_resolved = str(p).lower()

            # Check if this exact .bsp is already open -> focus and rescan it
            existing_idx = -1
            for i, s in enumerate(self.sessions()):
                if s.current_bsp is not None:
                    try:
                        s_res = str(s.current_bsp.resolve()).lower()
                    except OSError:
                        s_res = str(s.current_bsp).lower()
                    if s_res == target_resolved:
                        existing_idx = i
                        break

            if existing_idx >= 0:
                existing = self.sessions()[existing_idx]
                existing.rescan()
                last_focus_idx = existing_idx
                loaded_count += 1
                continue

            # Reuse initial empty tab if it has no map loaded yet
            sessions = self.sessions()
            if len(sessions) == 1 and sessions[0].scan_result is None:
                if sessions[0].load_bsp(p, prompt_if_outside_maps=prompt_if_outside_maps):
                    last_focus_idx = 0
                    loaded_count += 1
                continue

            # Create a brand-new tab for this map
            new_session = MapSessionWidget(self)
            new_session.stateChanged.connect(self._on_session_state_changed)
            new_session.statusMessage.connect(self._on_session_status_message)
            new_session.browseRequested.connect(self._browse_bsps)
            if new_session.load_bsp(p, prompt_if_outside_maps=prompt_if_outside_maps):
                idx = self.map_tabs.addTab(
                    new_session,
                    self._led_icons.get(new_session.status_dot_color(), self._led_icons["off"]),
                    new_session.tab_title(),
                )
                self._attach_tab_close_button(idx, new_session)
                last_focus_idx = idx
                loaded_count += 1
            else:
                new_session.stop_background_activity()
                new_session.deleteLater()

        if 0 <= last_focus_idx < self.map_tabs.count():
            self.map_tabs.setCurrentIndex(last_focus_idx)

        self._update_multi_map_chrome()
        self._refresh_summary_and_telemetry()
        return loaded_count

    # --- Pack Collection & Live Telemetry ---
    def collect_pack_items(self) -> Tuple[List[PackItem], int]:
        """Collect checked PackItems for the currently active map tab."""
        cur = self.current_session()
        if not cur:
            return [], 0
        return cur.collect_pack_items()

    def collect_all_pack_items(self) -> Tuple[List[Tuple[str, PackItem]], List[str], int]:
        """Collect and strictly deduplicate PackItems across all loaded map tabs."""
        merged: List[PackItem] = []
        for s in self.loaded_sessions():
            items, _ = s.collect_pack_items()
            merged.extend(items)
        return dedupe_pack_items(merged, default_mod_prefix="main")

    def _refresh_summary_and_telemetry(self) -> None:
        loaded = self.loaded_sessions()
        if not loaded:
            self.pack_stats_lbl.setText("0 files selected • 0 B")
            self.pack_stats_lbl.setToolTip("")
            self.pack_stats_lbl.setStyleSheet(
                "font-family: Consolas, monospace; font-size: 8.5pt; color: #3EDAE8; padding-left: 6px;"
            )
            self.make_zip_btn.setEnabled(False)
            self.make_pack_zip_btn.setEnabled(False)
            self.make_indiv_zips_btn.setEnabled(False)
            self.banner.set_telemetry("NO BSP", "DROP A .BSP TO SCAN", "off", "off", "off")
            return

        if len(loaded) == 1:
            session = loaded[0]
            res = session.scan_result
            assert res is not None
            items, total_bytes = session.collect_pack_items()
            # Dedupe through the same function used by create_map_zip so counts match 100%
            plan, _dups, unique_bytes = dedupe_pack_items(items, default_mod_prefix=session.current_mod_prefix())
            miss = res.missing_count

            stats = f"{len(plan)} file(s) • {format_bytes(unique_bytes)} raw"
            if miss > 0:
                stats += f"  •  {miss} MISSING"
                self.pack_stats_lbl.setStyleSheet(
                    "font-family: Consolas, monospace; font-size: 8.5pt; font-weight: bold; color: #FF6666; padding-left: 6px;"
                )
            else:
                self.pack_stats_lbl.setStyleSheet(
                    "font-family: Consolas, monospace; font-size: 8.5pt; color: #3EDAE8; padding-left: 6px;"
                )
            self.pack_stats_lbl.setText(stats)
            self.pack_stats_lbl.setToolTip("")
            self.make_zip_btn.setEnabled(len(plan) > 0)
            self.make_pack_zip_btn.setEnabled(False)
            self.make_indiv_zips_btn.setEnabled(False)

            stock_led = "green" if len(res.stock_index.paths) > 0 else "amber"
            ready_led = "red" if miss > 0 else ("green" if len(plan) > 0 else "amber")
            status_line = f"{miss} MISSING ASSET(S)" if miss > 0 else f"READY • {len(plan)} FILES"
            self.banner.set_telemetry(f"{res.bsp_magic} v{res.bsp_version}", status_line, "green", stock_led, ready_led)

            if not self._pack_status_fresh:
                self.progress_bar.set_progress(
                    1.0 if miss == 0 else 0.35,
                    f"{res.map_name.upper()} — {res.found_custom_count} CUSTOM, {len(res.stock_assets)} STOCK, {miss} MISSING",
                    "red" if miss > 0 else "cyan",
                )
            return

        # Multi-map mode (2+ maps loaded)
        plan, dups, unique_bytes = self.collect_all_pack_items()
        total_missing = sum(s.scan_result.missing_count for s in loaded if s.scan_result)
        any_stock_ok = all(len(s.scan_result.stock_index.paths) > 0 for s in loaded if s.scan_result)

        dup_part = f" ({len(dups)} shared)" if dups else ""
        stats = f"{len(loaded)} maps • {len(plan)} unique files{dup_part} • {format_bytes(unique_bytes)} raw"
        if total_missing > 0:
            stats += f"  •  {total_missing} MISSING"
            self.pack_stats_lbl.setStyleSheet(
                "font-family: Consolas, monospace; font-size: 8.5pt; font-weight: bold; color: #FF6666; padding-left: 6px;"
            )
        else:
            self.pack_stats_lbl.setStyleSheet(
                "font-family: Consolas, monospace; font-size: 8.5pt; color: #3EDAE8; padding-left: 6px;"
            )
        self.pack_stats_lbl.setText(stats)

        tip_lines = []
        for s in loaded:
            if not s.scan_result:
                continue
            s_items, _ = s.collect_pack_items()
            s_plan, _, _ = dedupe_pack_items(s_items, default_mod_prefix=s.current_mod_prefix())
            m_txt = f", {s.scan_result.missing_count} missing" if s.scan_result.missing_count else ""
            tip_lines.append(f"• {s.scan_result.map_name}: {len(s_plan)} file(s){m_txt}")
        if dups:
            tip_lines.append(f"Shared files deduplicated in Map Pack ZIP: {len(dups)}")
        self.pack_stats_lbl.setToolTip("\n".join(tip_lines))

        can_pack = len(plan) > 0
        self.make_zip_btn.setEnabled(False)
        self.make_pack_zip_btn.setEnabled(can_pack)
        self.make_indiv_zips_btn.setEnabled(can_pack)

        stock_led = "green" if any_stock_ok else "amber"
        ready_led = "red" if total_missing > 0 else ("green" if can_pack else "amber")
        status_line = (
            f"{total_missing} MISSING • {len(loaded)} MAPS"
            if total_missing > 0
            else f"READY • {len(plan)} UNIQUE"
        )
        self.banner.set_telemetry(f"PACK • {len(loaded)} MAPS", status_line, "green", stock_led, ready_led)

        if not self._pack_status_fresh:
            self.progress_bar.set_progress(
                1.0 if total_missing == 0 else 0.35,
                f"MAP PACK READY — {len(loaded)} MAPS, {len(plan)} UNIQUE FILES"
                + (f", {len(dups)} SHARED DEDUPED" if dups else "")
                + (f", {total_missing} MISSING" if total_missing else ""),
                "red" if total_missing > 0 else "cyan",
            )

    # --- Shared Pre-Pack Helpers ---
    def _default_save_dir(self, fallback_session: Optional[MapSessionWidget] = None) -> Path:
        if self._last_save_dir and self._last_save_dir.is_dir():
            return self._last_save_dir
        s = fallback_session or self.current_session()
        if s and s.mod_dir:
            return s.mod_dir.parent if s.mod_dir.parent.is_dir() else s.mod_dir
        return Path.home()

    def _confirm_missing_assets(self, sessions: Sequence[MapSessionWidget]) -> bool:
        offenders = [s for s in sessions if s.scan_result and s.scan_result.missing_count > 0]
        if not offenders:
            return True
        if len(offenders) == 1:
            res = offenders[0].scan_result
            assert res is not None
            msg = (
                f"{res.map_name}.bsp has {res.missing_count} MISSING asset(s) highlighted in red.\n\n"
                "Missing files cannot be packed and players may see missing textures/sounds in-game.\n\n"
                "Create the ZIP anyway with the remaining checked files?"
            )
        else:
            lines = [
                f"• {s.scan_result.map_name}.bsp: {s.scan_result.missing_count} missing"
                for s in offenders
                if s.scan_result
            ]
            msg = (
                "Some open maps have MISSING assets highlighted in red:\n\n"
                + "\n".join(lines[:10])
                + ("\n..." if len(lines) > 10 else "")
                + "\n\nMissing files cannot be packed. Continue creating ZIP(s) with the remaining checked files?"
            )
        reply = QMessageBox.warning(
            self,
            "Missing Assets Detected",
            msg,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return reply == QMessageBox.Yes

    # --- Packing Actions: Single ZIP, Combined Map Pack ZIP, Batch Individual ZIPs ---
    def _make_zip(self, show_completion_dialog: bool = True) -> Optional[PackResult]:
        """Build a release ZIP for a single loaded map."""
        loaded = self.loaded_sessions()
        if not loaded:
            return None
        session = self.current_session()
        if session is None or session.scan_result is None:
            session = loaded[0]
        res = session.scan_result
        assert res is not None

        if show_completion_dialog and not self._confirm_missing_assets([session]):
            return None

        items, _ = session.collect_pack_items()
        if not items:
            if show_completion_dialog:
                QMessageBox.information(self, APP_TITLE, "No files are checked to pack.")
            return None

        suggested_path = self._default_save_dir(session) / f"{res.map_name}.zip"
        picked, _ = QFileDialog.getSaveFileName(
            self,
            "Save Kingpin Map Release ZIP",
            str(suggested_path),
            "ZIP Archives (*.zip);;All Files (*.*)",
        )
        if not picked:
            return None

        out_zip = Path(picked)
        if out_zip.suffix.lower() != ".zip":
            out_zip = out_zip.with_suffix(".zip")
        self._last_save_dir = out_zip.parent

        mod_pref = session.current_mod_prefix()
        self.make_zip_btn.setEnabled(False)
        self.progress_bar.set_progress(0.05, f"PACKING {out_zip.name}...", "amber")
        QApplication.processEvents()

        def on_prog(idx: int, total: int, arcname: str) -> None:
            self.progress_bar.set_progress(idx / max(1, total), f"PACKING {idx}/{total}: {arcname}", "amber")
            QApplication.processEvents()

        try:
            result = create_map_zip(out_zip, mod_pref, items, progress_cb=on_prog)
        except Exception as exc:
            self.progress_bar.set_progress(0.0, f"PACK FAILED: {exc}", "red")
            self.make_zip_btn.setEnabled(True)
            if show_completion_dialog:
                QMessageBox.critical(self, "ZIP Creation Failed", str(exc))
            return None

        self.last_pack_result = result
        self.last_batch_results = []
        self._last_output_zip = result.output_zip
        self._last_output_dir = result.output_zip.parent
        self._pack_status_fresh = True
        self.open_folder_btn.setEnabled(True)
        self.make_zip_btn.setEnabled(True)

        ratio = (1.0 - result.compressed_bytes / max(1, result.uncompressed_bytes)) * 100.0
        self.progress_bar.set_progress(
            1.0,
            f"PACKED {result.file_count} FILES → {result.output_zip.name} ({format_bytes(result.compressed_bytes)})",
            "green",
        )
        self.last_zip_lbl.setText(f"Saved: {result.output_zip}")
        self.last_zip_lbl.setToolTip(str(result.output_zip))

        session.append_log("")
        session.append_log(f"=== ZIP CREATED: {result.output_zip} ===")
        session.append_log(
            f"Packed {result.file_count} files ({format_bytes(result.uncompressed_bytes)} raw → "
            f"{format_bytes(result.compressed_bytes)} zip, {ratio:.1f}% saved) in {result.elapsed_ms:.0f} ms."
        )
        for e in result.entries:
            session.append_log(f"  + {e}")

        if show_completion_dialog:
            QMessageBox.information(
                self,
                f"{APP_TITLE} — ZIP Ready!",
                f"Created clean Kingpin release archive:\n\n"
                f"File: {result.output_zip}\n"
                f"Packed files: {result.file_count}\n"
                f"Size: {format_bytes(result.compressed_bytes)} compressed "
                f"({format_bytes(result.uncompressed_bytes)} raw)\n\n"
                f"Extracting this ZIP into a player's Kingpin root folder puts every file directly under {mod_pref}/.",
            )
        return result

    def _make_map_pack_zip(self, show_completion_dialog: bool = True) -> Optional[PackResult]:
        """Combine all open map tabs into ONE deduplicated map pack ZIP."""
        loaded = self.loaded_sessions()
        if not loaded:
            return None
        if show_completion_dialog and not self._confirm_missing_assets(loaded):
            return None

        merged: List[PackItem] = []
        for s in loaded:
            items, _ = s.collect_pack_items()
            merged.extend(items)
        if not merged:
            if show_completion_dialog:
                QMessageBox.information(self, APP_TITLE, "No files are checked to pack across open maps.")
            return None

        suggested_path = self._default_save_dir(loaded[0]) / _suggest_pack_zip_name(loaded)
        picked, _ = QFileDialog.getSaveFileName(
            self,
            "Save Kingpin Map Pack ZIP (Combined)",
            str(suggested_path),
            "ZIP Archives (*.zip);;All Files (*.*)",
        )
        if not picked:
            return None

        out_zip = Path(picked)
        if out_zip.suffix.lower() != ".zip":
            out_zip = out_zip.with_suffix(".zip")
        self._last_save_dir = out_zip.parent

        self.make_pack_zip_btn.setEnabled(False)
        self.make_indiv_zips_btn.setEnabled(False)
        self.progress_bar.set_progress(0.05, f"BUILDING MAP PACK {out_zip.name}...", "amber")
        QApplication.processEvents()

        def on_prog(idx: int, total: int, arcname: str) -> None:
            self.progress_bar.set_progress(idx / max(1, total), f"MAP PACK {idx}/{total}: {arcname}", "amber")
            QApplication.processEvents()

        try:
            result = create_map_zip(out_zip, "main", merged, progress_cb=on_prog)
        except Exception as exc:
            self.progress_bar.set_progress(0.0, f"MAP PACK FAILED: {exc}", "red")
            self.make_pack_zip_btn.setEnabled(True)
            self.make_indiv_zips_btn.setEnabled(True)
            if show_completion_dialog:
                QMessageBox.critical(self, "Map Pack ZIP Failed", str(exc))
            return None

        self.last_pack_result = result
        self.last_batch_results = []
        self._last_output_zip = result.output_zip
        self._last_output_dir = result.output_zip.parent
        self._pack_status_fresh = True
        self.open_folder_btn.setEnabled(True)
        self.make_pack_zip_btn.setEnabled(True)
        self.make_indiv_zips_btn.setEnabled(True)

        dedup_count = len(result.duplicates_skipped)
        ratio = (1.0 - result.compressed_bytes / max(1, result.uncompressed_bytes)) * 100.0
        self.progress_bar.set_progress(
            1.0,
            f"MAP PACK: {len(loaded)} MAPS • {result.file_count} UNIQUE FILES"
            + (f" ({dedup_count} SHARED DEDUPED)" if dedup_count else "")
            + f" → {result.output_zip.name} ({format_bytes(result.compressed_bytes)})",
            "green",
        )
        self.last_zip_lbl.setText(f"Saved map pack: {result.output_zip}")
        self.last_zip_lbl.setToolTip(str(result.output_zip))

        map_names = [s.scan_result.map_name for s in loaded if s.scan_result]
        for s in loaded:
            s.append_log("")
            s.append_log(f"=== MAP PACK ZIP CREATED: {result.output_zip} ===")
            s.append_log(
                f"Maps ({len(map_names)}): {', '.join(map_names)} | "
                f"{result.file_count} unique files ({dedup_count} shared duplicates skipped) | "
                f"{format_bytes(result.uncompressed_bytes)} raw → {format_bytes(result.compressed_bytes)} zip "
                f"({ratio:.1f}% saved) in {result.elapsed_ms:.0f} ms."
            )

        if show_completion_dialog:
            dedup_note = (
                f"Shared files deduplicated: {dedup_count} (packed once, zero duplicates)\n"
                if dedup_count
                else "Shared duplicates skipped: 0\n"
            )
            QMessageBox.information(
                self,
                f"{APP_TITLE} — Map Pack ZIP Ready!",
                f"Created combined Kingpin map pack archive:\n\n"
                f"File: {result.output_zip}\n"
                f"Maps included ({len(map_names)}): {', '.join(map_names)}\n"
                f"Unique files packed: {result.file_count}\n"
                f"{dedup_note}"
                f"Size: {format_bytes(result.compressed_bytes)} compressed "
                f"({format_bytes(result.uncompressed_bytes)} raw)\n\n"
                f"Extracting this ZIP into a player's Kingpin root folder installs every map and shared asset cleanly.",
            )
        return result

    def _make_individual_zips(self, show_completion_dialog: bool = True) -> Optional[List[PackResult]]:
        """Export one separate <mapname>.zip per open map tab into a user-chosen folder."""
        loaded = self.loaded_sessions()
        if not loaded:
            return None
        if show_completion_dialog and not self._confirm_missing_assets(loaded):
            return None

        # Pre-collect per-map plans
        jobs: List[Tuple[MapSessionWidget, Path, List[PackItem], int]] = []
        used_names: Dict[str, int] = {}
        for s in loaded:
            if not s.scan_result:
                continue
            items, _ = s.collect_pack_items()
            if not items:
                continue
            plan, _, _ = dedupe_pack_items(items, default_mod_prefix=s.current_mod_prefix())
            base_name = s.scan_result.map_name
            key = base_name.lower()
            used_names[key] = used_names.get(key, 0) + 1
            zip_stem = base_name if used_names[key] == 1 else f"{base_name}_{used_names[key]}"
            jobs.append((s, Path(f"{zip_stem}.zip"), items, len(plan)))

        if not jobs:
            if show_completion_dialog:
                QMessageBox.information(self, APP_TITLE, "No files are checked to pack across open maps.")
            return None

        picked_dir = QFileDialog.getExistingDirectory(
            self,
            f"Choose Folder to Save {len(jobs)} Individual Map ZIPs",
            str(self._default_save_dir(loaded[0])),
        )
        if not picked_dir:
            return None

        out_dir = Path(picked_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        self._last_save_dir = out_dir

        existing_targets = [(out_dir / zname).name for _, zname, _, _ in jobs if (out_dir / zname).exists()]
        if existing_targets and show_completion_dialog:
            reply = QMessageBox.question(
                self,
                "Overwrite Existing ZIPs?",
                f"The following ZIP file(s) already exist in {out_dir}:\n\n"
                + "\n".join(f"• {n}" for n in existing_targets[:10])
                + ("\n..." if len(existing_targets) > 10 else "")
                + "\n\nOverwrite them?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                return None

        self.make_pack_zip_btn.setEnabled(False)
        self.make_indiv_zips_btn.setEnabled(False)
        total_files_all = sum(cnt for _, _, _, cnt in jobs)
        done_files_before = 0
        results: List[PackResult] = []

        try:
            for job_idx, (session, zname, items, count_expected) in enumerate(jobs, 1):
                out_zip = out_dir / zname
                mod_pref = session.current_mod_prefix()

                def on_prog(idx: int, _total: int, _arcname: str, j_i=job_idx, zn=zname.name, base_done=done_files_before) -> None:
                    frac = (base_done + idx) / max(1, total_files_all)
                    self.progress_bar.set_progress(frac, f"[{j_i}/{len(jobs)}] {zn} ({idx}/{count_expected})", "amber")
                    QApplication.processEvents()

                pr = create_map_zip(out_zip, mod_pref, items, progress_cb=on_prog)
                done_files_before += pr.file_count
                results.append(pr)

                session.append_log("")
                session.append_log(f"=== INDIVIDUAL ZIP CREATED: {pr.output_zip} ===")
                session.append_log(
                    f"Packed {pr.file_count} files ({format_bytes(pr.uncompressed_bytes)} raw → "
                    f"{format_bytes(pr.compressed_bytes)} zip) in {pr.elapsed_ms:.0f} ms."
                )
        except Exception as exc:
            self.progress_bar.set_progress(0.0, f"BATCH PACK FAILED: {exc}", "red")
            self.make_pack_zip_btn.setEnabled(True)
            self.make_indiv_zips_btn.setEnabled(True)
            if show_completion_dialog:
                QMessageBox.critical(self, "Individual ZIPs Failed", str(exc))
            return None

        self.last_batch_results = results
        self.last_pack_result = results[-1] if results else None
        self._last_output_zip = None
        self._last_output_dir = out_dir
        self._pack_status_fresh = True
        self.open_folder_btn.setEnabled(True)
        self.make_pack_zip_btn.setEnabled(True)
        self.make_indiv_zips_btn.setEnabled(True)

        total_comp = sum(r.compressed_bytes for r in results)
        self.progress_bar.set_progress(
            1.0,
            f"CREATED {len(results)} INDIVIDUAL ZIPS ({format_bytes(total_comp)} TOTAL) → {out_dir.name}/",
            "green",
        )
        self.last_zip_lbl.setText(f"Saved {len(results)} individual ZIPs in: {out_dir}")
        self.last_zip_lbl.setToolTip(str(out_dir))

        if show_completion_dialog:
            summary_lines = [
                f"• {r.output_zip.name} — {r.file_count} files ({format_bytes(r.compressed_bytes)})"
                for r in results
            ]
            QMessageBox.information(
                self,
                f"{APP_TITLE} — {len(results)} Individual ZIPs Ready!",
                f"Exported {len(results)} separate Kingpin map release archives to:\n{out_dir}\n\n"
                + "\n".join(summary_lines[:12])
                + ("\n..." if len(summary_lines) > 12 else "")
                + f"\n\nTotal compressed size: {format_bytes(total_comp)}",
            )
        return results

    def _open_output_folder(self) -> None:
        if self._last_output_zip and self._last_output_zip.is_file():
            if os.name == "nt":
                subprocess.Popen(["explorer", f"/select,{self._last_output_zip}"])
            else:
                os.startfile(str(self._last_output_zip.parent))  # type: ignore[attr-defined]
        elif self._last_output_dir and self._last_output_dir.is_dir():
            if os.name == "nt":
                subprocess.Popen(["explorer", str(self._last_output_dir)])
            else:
                os.startfile(str(self._last_output_dir))  # type: ignore[attr-defined]
