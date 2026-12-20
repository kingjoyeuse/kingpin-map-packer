"""Comprehensive unit, edge-case, real-map, and live-GUI tests for Kingpin Map Packer."""

from __future__ import annotations

import os
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from src.asset_preview import (
    DEFAULT_MODEL_PITCH,
    DEFAULT_MODEL_YAW,
    DEFAULT_MODEL_ZOOM,
    InteractiveModel3DWidget,
    inspect_wav_bytes,
    parse_model_mesh,
    render_asset_preview,
    render_model_3d_preview,
    render_model_mesh,
)
from src.bsp_scanner import (
    apply_texture_name_fixes,
    extract_model_asset_refs,
    parse_entity_lump,
    plan_texture_name_fixes,
    scan_bsp,
    strip_tb_keys_from_bsp,
)
from src.main_window import AssetLightboxDialog, KingpinMapPackerWindow
from src.pcx_validator import validate_kingpin_pcx
from src.stock_index import clear_stock_cache, get_stock_list_path
from src.thumbnail_dialog import ThumbnailMakerDialog
from src.thumbnail_maker import (
    CropTransform,
    crop_box_in_source,
    export_kingpin_pcx,
    load_source_image,
    pan_by_output_pixels,
    zoom_around_output_point,
)
from src.zip_packer import PackItem, build_zip_arcname, create_map_zip


def _build_synthetic_bsp(
    path: Path,
    magic: bytes = b"IBSP",
    entities: str = "",
    texinfos: list[tuple[str, int]] | None = None,
) -> None:
    texinfos = texinfos or []
    ent_bytes = entities.encode("latin1") + b"\x00"
    tex_bytes = bytearray()
    for name, flags in texinfos:
        raw_name = name.encode("latin1")[:31].ljust(32, b"\x00")
        tex_bytes += struct.pack("<8fii32si", *([0.0] * 8), flags, 0, raw_name, -1)

    hdr_size = 8 + 19 * 8
    ent_off = hdr_size
    tex_off = ent_off + len(ent_bytes)
    lumps = [(0, 0)] * 19
    lumps[0] = (ent_off, len(ent_bytes))
    lumps[5] = (tex_off, len(tex_bytes))

    hdr = bytearray(magic + struct.pack("<i", 38))
    for off, length in lumps:
        hdr += struct.pack("<ii", off, length)

    path.write_bytes(bytes(hdr) + ent_bytes + bytes(tex_bytes))


def _build_synthetic_sp2(path: Path, frame_paths: list[str]) -> None:
    data = bytearray(b"IDS2" + struct.pack("<ii", 2, len(frame_paths)))
    for fp in frame_paths:
        raw = fp.encode("latin1")[:63].ljust(64, b"\x00")
        data += struct.pack("<4i64s", 32, 32, 16, 16, raw)
    path.write_bytes(bytes(data))


def _build_synthetic_pcx(path: Path, size: tuple[int, int], use_index_255: bool = False) -> None:
    img = Image.new("P", size, color=12)
    palette = [0] * 768
    for i in range(255):
        palette[i * 3 : i * 3 + 3] = [i, (i * 2) % 256, (255 - i)]
    palette[255 * 3 : 255 * 3 + 3] = [255, 0, 255]
    img.putpalette(palette)
    if use_index_255:
        img.putpixel((5, 5), 255)
        img.putpixel((6, 5), 255)
    img.save(path, format="PCX")


class CoreScannerAndPackerTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_stock_cache()

    def test_real_team_stackedwater_scan_and_zip(self) -> None:
        bsp = Path(r"C:\Games\kingpin2\main\maps\team_stackedwater.bsp")
        if not bsp.is_file():
            self.skipTest("team_stackedwater.bsp not present on disk")

        res = scan_bsp(bsp)
        self.assertEqual(res.bsp_magic, "IBSP")
        self.assertEqual(res.bsp_version, 38)
        self.assertEqual(res.mod_name.lower(), "main")
        self.assertEqual(res.sky_name, "sr")
        self.assertEqual(res.missing_count, 0)
        self.assertGreater(len(res.stock_assets), 50)

        rel_paths = sorted(a.rel_path.lower() for a in res.custom_assets if a.status == "custom")
        expected = sorted([
            "maps/team_stackedwater.bsp",
            "textures/stackedwater/cont_olive.tga",
            "textures/stackedwater/cont_rust.tga",
            "textures/stackedwater/cont_white.tga",
            "textures/stackedwater/geyser_flow.tga",
            "textures/stackedwater/hydro_trim.tga",
            "textures/stackedwater/pool_tile.tga",
            "textures/stackedwater/water_clear.tga",
            "textures/stackedwater/water_deep.tga",
            "textures/stackedwater/water_flow.tga",
            "sound/stackedwater/geyser_far.wav",
            "sound/stackedwater/geyser_loop.wav",
        ])
        self.assertEqual(rel_paths, expected)

        # Auto release detection + PCX badge validation
        self.assertIsNotNone(res.auto_release.pcx_path)
        self.assertIsNotNone(res.auto_release.txt_path)
        self.assertIsNotNone(res.auto_release.map_path)

        pcx_val = validate_kingpin_pcx(res.auto_release.pcx_path)
        self.assertEqual(pcx_val.severity, "ok")
        self.assertEqual((pcx_val.width, pcx_val.height), (192, 128))
        self.assertEqual(pcx_val.index_255_pixels, 0)

        # Build ZIP and verify entries
        items = [PackItem(a.rel_path, disk_path=a.disk_path) for a in res.custom_assets if a.included]
        items.append(PackItem("pics/team_stackedwater.pcx", disk_path=res.auto_release.pcx_path))
        items.append(PackItem("txt/team_stackedwater.txt", disk_path=res.auto_release.txt_path))
        items.append(PackItem("maps/tb_source/team_stackedwater.map", disk_path=res.auto_release.map_path))

        with tempfile.TemporaryDirectory() as td:
            out_zip = Path(td) / "team_stackedwater.zip"
            pr = create_map_zip(out_zip, "main", items)
            self.assertEqual(pr.file_count, 15)
            self.assertEqual(pr.duplicates_skipped, [])
            with zipfile.ZipFile(out_zip) as zf:
                names = zf.namelist()
            self.assertEqual(len(names), len(set(n.lower() for n in names)))
            self.assertTrue(all("\\" not in n for n in names))
            self.assertIn("main/maps/team_stackedwater.bsp", names)
            self.assertIn("main/textures/stackedwater/water_flow.tga", names)
            self.assertIn("main/sound/stackedwater/geyser_loop.wav", names)
            self.assertIn("main/pics/team_stackedwater.pcx", names)
            self.assertIn("main/txt/team_stackedwater.txt", names)
            self.assertIn("main/maps/tb_source/team_stackedwater.map", names)

    def test_real_stock_map_has_zero_custom_deps(self) -> None:
        bsp = Path(r"C:\games\kingpin-default\main\maps\kpdm1.bsp")
        if not bsp.is_file():
            self.skipTest("kpdm1.bsp not present on disk")
        res = scan_bsp(bsp)
        self.assertEqual(res.missing_count, 0)
        self.assertEqual([a.rel_path.lower() for a in res.custom_assets], ["maps/kpdm1.bsp"])
        self.assertGreater(len(res.stock_assets), 100)

    def test_real_community_maps_models_skies_and_missing(self) -> None:
        m_mdx = Path(r"C:\Games\kingpin2\main\maps\3dmark_05.bsp")
        if m_mdx.is_file():
            res = scan_bsp(m_mdx)
            custom_paths = {a.rel_path.lower(): a for a in res.custom_assets}
            self.assertIn("models/objects/joycommon/joy_x.mdx", custom_paths)
            self.assertIn("models/objects/joycommon/joy_x.tga", custom_paths)
            self.assertGreater(res.missing_count, 0)  # missing '3dmark' sky faces flagged

        m_md2 = Path(r"C:\Games\kingpin2\main\maps\bom_sneak_b10.bsp")
        if m_md2.is_file():
            res = scan_bsp(m_md2)
            custom_paths = {a.rel_path.lower(): a for a in res.custom_assets}
            self.assertIn("models/props/czero/mach_static/mach_static.md2", custom_paths)
            self.assertIn("models/props/czero/mach_static/mach_static_d3.tga", custom_paths)

    def test_synthetic_qbsp_sp2_model2_wal_variants_and_stock_wal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod = Path(td) / "bagman"
            for sub in ("maps", "textures/mycustom", "textures/bricks", "env", "sound/fx", "sprites", "models/props"):
                (mod / sub).mkdir(parents=True, exist_ok=True)

            # Compiler .wal shadowing a stock texture MUST NOT be treated as custom!
            (mod / "textures/bricks/c_mf_v3.wal").write_bytes(b"WALDATA")
            # Custom .wal-only texture
            (mod / "textures/mycustom/onlywal.wal").write_bytes(b"WALONLY")
            # Custom .tga + .wal pair
            (mod / "textures/mycustom/both.tga").write_bytes(b"TGADATA")
            (mod / "textures/mycustom/both.wal").write_bytes(b"WALPAIR")
            # Custom sky (.pcx + .tga mix + winrefl)
            for face in ("bk", "dn", "ft", "lf", "rt"):
                (mod / f"env/neon{face}.tga").write_bytes(b"SKY")
            (mod / "env/neonup.pcx").write_bytes(b"SKYPCX")
            (mod / "env/neonwinrefl.tga").write_bytes(b"REFL")
            # Custom sound without ext & via "sound" key
            (mod / "sound/fx/buzz.wav").write_bytes(b"RIFF")
            # Custom sprite .sp2 referencing custom frame .tga
            _build_synthetic_sp2(mod / "sprites/spark.sp2", ["sprites/spark_f0.tga"])
            (mod / "sprites/spark_f0.tga").write_bytes(b"SPRTEX")

            ent_text = """
            { "classname" "worldspawn" "sky" "neon" "message" "Test QBSP" }
            { "classname" "target_speaker" "sound" "fx/buzz" }
            { "classname" "misc_model" "model2" "sprites/spark.sp2" }
            { "classname" "func_wall" "model" "*1" }
            { "classname" "target_speaker" "noise" "fx/does_not_exist" }
            """
            bsp_path = mod / "maps/test_qbsp.bsp"
            _build_synthetic_bsp(
                bsp_path,
                magic=b"QBSP",
                entities=ent_text,
                texinfos=[
                    ("bricks/c_mf_v3", 0),
                    ("mycustom/onlywal", 0),
                    ("mycustom/both", 0x4000),  # SURF_WNDW33
                    ("common/nodraw", 0x80),
                ],
            )

            res = scan_bsp(bsp_path)
            self.assertEqual(res.bsp_magic, "QBSP")
            self.assertEqual(res.mod_name, "bagman")

            found = {a.rel_path.lower(): a for a in res.custom_assets if a.status == "custom"}
            missing = {a.rel_path.lower() for a in res.custom_assets if a.status == "missing"}

            # Stock texture's local .wal MUST be filtered as stock, not packed!
            self.assertNotIn("textures/bricks/c_mf_v3.wal", found)
            self.assertIn("textures/mycustom/onlywal.wal", found)
            self.assertIn("textures/mycustom/both.tga", found)
            self.assertIn("textures/mycustom/both.wal", found)
            self.assertTrue(found["textures/mycustom/both.wal"].is_companion_wal)
            self.assertIn("env/neonup.pcx", found)
            self.assertIn("env/neonwinrefl.tga", found)
            self.assertIn("sound/fx/buzz.wav", found)
            self.assertIn("sprites/spark.sp2", found)
            self.assertIn("sprites/spark_f0.tga", found)
            self.assertEqual(missing, {"sound/fx/does_not_exist.wav"})

    def test_pcx_validator_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_ok = Path(td) / "ok.pcx"
            _build_synthetic_pcx(p_ok, (192, 128), use_index_255=False)
            v_ok = validate_kingpin_pcx(p_ok)
            self.assertEqual(v_ok.severity, "ok")
            self.assertEqual(v_ok.index_255_pixels, 0)

            p_255 = Path(td) / "bad255.pcx"
            _build_synthetic_pcx(p_255, (192, 128), use_index_255=True)
            v_255 = validate_kingpin_pcx(p_255)
            self.assertEqual(v_255.severity, "warn")
            self.assertEqual(v_255.index_255_pixels, 2)

            p_size = Path(td) / "wrongsize.pcx"
            _build_synthetic_pcx(p_size, (128, 128), use_index_255=False)
            v_size = validate_kingpin_pcx(p_size)
            self.assertEqual(v_size.severity, "warn")
            self.assertIn("128x128", v_size.badge_text)

            p_bad = Path(td) / "corrupt.pcx"
            p_bad.write_bytes(b"NOTAPCX")
            v_bad = validate_kingpin_pcx(p_bad)
            self.assertEqual(v_bad.severity, "error")

    def test_zip_dedup_and_traversal_safety(self) -> None:
        with self.assertRaises(ValueError):
            build_zip_arcname("main", "../escape.txt")

        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "a.txt"
            f1.write_text("hello", encoding="utf-8")
            out_zip = Path(td) / "dedup.zip"
            pr = create_map_zip(
                out_zip,
                "main",
                [
                    PackItem(r"txt\Foo.txt", disk_path=f1),
                    PackItem("txt/foo.txt", disk_path=f1),
                ],
            )
            self.assertEqual(pr.file_count, 1)
            self.assertEqual(len(pr.duplicates_skipped), 1)
            self.assertEqual(pr.entries, ["main/txt/Foo.txt"])


class LiveGuiWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_gui_load_transition_edit_and_pack(self) -> None:
        bsp_a = Path(r"C:\Games\kingpin2\main\maps\team_stackedwater.bsp")
        bsp_b = Path(r"C:\Games\kingpin2\main\maps\3dmark_05.bsp")
        if not (bsp_a.is_file() and bsp_b.is_file()):
            self.skipTest("Test maps not present on disk")

        win = KingpinMapPackerWindow()
        try:
            # 1. Load Map A (auto-detects pcx, txt, map, and companion team_stackedwater.cfg)
            win.load_bsp(bsp_a, prompt_if_outside_maps=False)
            s = win.current_session()
            self.assertIsNotNone(s)
            self.assertFalse(win.is_multi_map_mode())
            self.assertTrue(win.map_tabs.tabBar().isHidden())
            self.assertFalse(win.make_zip_btn.isHidden())
            self.assertTrue(win.make_pack_zip_btn.isHidden())
            self.assertTrue(win.make_indiv_zips_btn.isHidden())

            self.assertEqual(s.scan_result.map_name, "team_stackedwater")
            self.assertTrue(s.pcx_chk.isChecked())
            self.assertTrue(s.txt_chk.isChecked())
            self.assertTrue(s.map_chk.isChecked())
            self.assertEqual(s.pcx_led.state(), "green")

            cfg = Path(r"C:\Games\kingpin2\main\maps\team_stackedwater.cfg")
            expected_extras = 1 if cfg.is_file() else 0
            self.assertEqual(len(s.extra_files), expected_extras)
            if cfg.is_file():
                self.assertEqual(s.extra_files[0].rel_path_in_mod, "maps/team_stackedwater.cfg")

            # Verify inline thumbnails populated and switching inspector to a Sound shows waveform + audio controls
            sound_row = next(
                (i for i, a in enumerate(s.scan_result.custom_assets) if a.category == "Sound"),
                None,
            )
            self.assertIsNotNone(sound_row)
            s.custom_table.selectRow(sound_row)
            s._inspect_asset(s.scan_result.custom_assets[sound_row])
            self.assertEqual(s.media_stack.currentIndex(), 1)
            self.assertIsNotNone(s._inspected_wav)
            self.assertGreater(s._inspected_wav.duration_sec, 0.5)
            self.assertTrue(any(p > 0.05 for p in s._inspected_wav.peaks))

            # Verify stock table also renders inline thumbnails (textures, skybox from Pak0, sounds)
            s.drain_thumbnails()
            self.assertEqual(s.stock_table.columnCount(), 5)
            self.assertGreater(s.stock_table.rowCount(), 50)
            for check_row in (0, 1, s.stock_table.rowCount() - 1):
                it = s.stock_table.item(check_row, 0)
                self.assertIsNotNone(it)
                self.assertFalse(it.icon().isNull(), f"Stock row {check_row} missing thumbnail icon")

            # Verify dropping a .bsp onto ANY child widget (search input, extras table, banner) opens it in a new tab!
            mime_b = QMimeData()
            mime_b.setUrls([QUrl.fromLocalFile(str(bsp_b))])
            for target_name in ("custom_search", "extras_table", "banner"):
                win.load_bsp(bsp_a, prompt_if_outside_maps=False)
                cur = win.current_session()
                target_widget = win.banner if target_name == "banner" else getattr(cur, target_name)
                de = QDragEnterEvent(QPoint(10, 10), Qt.CopyAction, mime_b, Qt.LeftButton, Qt.NoModifier)
                self.app.sendEvent(target_widget, de)
                self.assertTrue(de.isAccepted(), f"DragEnter rejected on {target_name}")
                dp = QDropEvent(QPointF(10, 10), Qt.CopyAction, mime_b, Qt.LeftButton, Qt.NoModifier)
                self.app.sendEvent(target_widget, dp)
                self.assertTrue(dp.isAccepted(), f"Drop rejected on {target_name}")
                self.assertEqual(win.scan_result.map_name, "3dmark_05")
                self.assertEqual(len(win.loaded_sessions()), 2)

            # 2. Transition A -> B (single-map replace): ensure Map A extras & PCX don't leak into Map B
            win.load_bsp(bsp_b, prompt_if_outside_maps=False)
            s = win.current_session()
            self.assertEqual(s.scan_result.map_name, "3dmark_05")
            self.assertEqual(len(s.extra_files), 0)
            self.assertIsNone(s.pcx_path)
            self.assertEqual(s.bsp_led.state(), "red")  # 3dmark_05 has missing skybox
            # Toggle companion .wal off & verify item count drops
            before_items, _ = s.collect_pack_items()
            s.companion_wal_chk.setChecked(False)
            after_items, _ = s.collect_pack_items()
            self.assertLess(len(after_items), len(before_items))

            # Inspect 3D MDX model on 3dmark_05 -> Textured ON / Edges OFF / Wireframe OFF defaults + Reset View!
            mdx_asset = next((a for a in s.scan_result.custom_assets if a.rel_path.lower().endswith(".mdx")), None)
            self.assertIsNotNone(mdx_asset)
            s._inspect_asset(mdx_asset)
            self.assertEqual(s.media_stack.currentIndex(), 2)
            self.assertTrue(s.model_textured_chk.isChecked())
            self.assertFalse(s.model_edges_chk.isChecked())
            self.assertFalse(s.model_wireframe_chk.isChecked())
            self.assertFalse(s.model_textured_chk.isHidden())
            self.assertFalse(s.model_edges_chk.isHidden())
            self.assertFalse(s.model_wireframe_chk.isHidden())
            self.assertFalse(s.model_reset_btn.isHidden())
            self.assertFalse(s.strip_tb_btn.isHidden())  # 3dmark_05 has _tb_* keys!

            # Verify model skin textures are automatically included in pack items for 3dmark_05
            pack_3d, _ = s.collect_pack_items()
            pack_paths = {it.rel_path_in_mod.lower() for it in pack_3d}
            self.assertIn("models/objects/joycommon/joy_x.mdx", pack_paths)
            self.assertIn("models/objects/joycommon/joy_x.tga", pack_paths)

            # 3. Transition B -> A and pack into temp ZIP
            win.load_bsp(bsp_a, prompt_if_outside_maps=False)
            s = win.current_session()
            self.assertEqual(s.scan_result.map_name, "team_stackedwater")
            self.assertEqual(s.bsp_led.state(), "green")

            s.map_subdir_edit.setText("maps/tb_source")
            items, total_b = win.collect_pack_items()
            self.assertEqual(len(items), 15 + expected_extras)
            expected_bytes = sum(it.disk_path.stat().st_size for it in items if it.disk_path)
            self.assertEqual(total_b, expected_bytes)

            with tempfile.TemporaryDirectory() as td:
                out_zip = Path(td) / "picked_release.zip"
                # 1. Cancel in Save picker -> writes nothing, keeps open_folder_btn disabled
                with patch("src.main_window.QFileDialog.getSaveFileName", return_value=("", "")):
                    self.assertIsNone(win._make_zip(show_completion_dialog=False))
                self.assertFalse(out_zip.exists())
                self.assertFalse(win.open_folder_btn.isEnabled())

                # 2. Choose destination in Save picker -> writes ZIP and remembers save folder
                with patch("src.main_window.QFileDialog.getSaveFileName", return_value=(str(out_zip), "ZIP Archives (*.zip)")):
                    pr = win._make_zip(show_completion_dialog=False)
                self.assertIsNotNone(pr)
                self.assertEqual(pr.file_count, 15 + expected_extras)
                self.assertTrue(out_zip.is_file())
                self.assertTrue(win.open_folder_btn.isEnabled())
                self.assertEqual(win._last_save_dir, out_zip.parent)
        finally:
            win.close()

    def test_multi_map_tabs_dedup_pack_and_individual_zips(self) -> None:
        bsp_sw = Path(r"C:\Games\kingpin2\main\maps\team_stackedwater.bsp")
        bsp_05 = Path(r"C:\Games\kingpin2\main\maps\3dmark_05.bsp")
        bsp_18 = Path(r"C:\Games\kingpin2\main\maps\3dmark_18.bsp")
        if not (bsp_sw.is_file() and bsp_05.is_file() and bsp_18.is_file()):
            self.skipTest("Multi-map real test BSPs not present on disk")

        win = KingpinMapPackerWindow()
        try:
            # 1. Drop all 3 BSPs at once anywhere in the window -> 3 tabs, tab bar visible, split Make Zip buttons!
            mime_multi = QMimeData()
            mime_multi.setUrls([
                QUrl.fromLocalFile(str(bsp_sw)),
                QUrl.fromLocalFile(str(bsp_05)),
                QUrl.fromLocalFile(str(bsp_18)),
            ])
            de = QDragEnterEvent(QPoint(20, 20), Qt.CopyAction, mime_multi, Qt.LeftButton, Qt.NoModifier)
            self.app.sendEvent(win.banner, de)
            self.assertTrue(de.isAccepted())
            dp = QDropEvent(QPointF(20, 20), Qt.CopyAction, mime_multi, Qt.LeftButton, Qt.NoModifier)
            self.app.sendEvent(win.banner, dp)
            self.assertTrue(dp.isAccepted())

            self.assertTrue(win.is_multi_map_mode())
            self.assertEqual(len(win.loaded_sessions()), 3)
            self.assertEqual(win.map_tabs.count(), 3)
            self.assertFalse(win.map_tabs.tabBar().isHidden())
            self.assertTrue(win.make_zip_btn.isHidden())
            self.assertFalse(win.make_pack_zip_btn.isHidden())
            self.assertFalse(win.make_indiv_zips_btn.isHidden())
            self.assertTrue(win.make_pack_zip_btn.isEnabled())
            self.assertTrue(win.make_indiv_zips_btn.isEnabled())

            # 2. Dropping an already-open BSP must NOT create a 4th duplicate tab
            win.add_bsps([bsp_05], prompt_if_outside_maps=False)
            self.assertEqual(win.map_tabs.count(), 3)
            self.assertEqual(win.current_session().scan_result.map_name, "3dmark_05")

            # 3. Verify per-tab sidebar isolation (PCX/TXT/MAP/extras stay scoped per map tab)
            sess_sw, sess_05, sess_18 = win.loaded_sessions()
            self.assertEqual(sess_sw.scan_result.map_name, "team_stackedwater")
            self.assertEqual(sess_05.scan_result.map_name, "3dmark_05")
            self.assertEqual(sess_18.scan_result.map_name, "3dmark_18")
            self.assertTrue(sess_sw.pcx_chk.isChecked())
            self.assertFalse(sess_05.pcx_chk.isChecked())
            self.assertFalse(sess_18.pcx_chk.isChecked())

            # Toggle off .map on team_stackedwater -> live UI count drops by 1 and 3dmark_18's .map stays untouched
            ui_plan_before, _, _ = win.collect_all_pack_items()
            sess_18_map_before = sess_18.map_chk.isChecked()
            sess_sw.map_chk.setChecked(False)
            self.assertEqual(sess_18.map_chk.isChecked(), sess_18_map_before)
            self.assertIn(f"{len(ui_plan_before) - 1} unique files", win.pack_stats_lbl.text())
            sess_sw.map_chk.setChecked(True)
            self.assertIn(f"{len(ui_plan_before)} unique files", win.pack_stats_lbl.text())

            # 4. Verify live UI dedup counts match Map Pack ZIP output 100% (3dmark_05 + 3dmark_18 share textures/sounds!)
            ui_plan, ui_dups, _ui_bytes = win.collect_all_pack_items()
            self.assertGreater(len(ui_dups), 15, "Expected shared 3dmark textures/sounds to be deduplicated")
            self.assertIn(f"{len(ui_plan)} unique files", win.pack_stats_lbl.text())
            self.assertIn(f"({len(ui_dups)} shared)", win.pack_stats_lbl.text())

            with tempfile.TemporaryDirectory() as td:
                pack_zip = Path(td) / "triple_pack.zip"
                # Cancel in Map Pack Save picker -> writes nothing
                with patch("src.main_window.QFileDialog.getSaveFileName", return_value=("", "")):
                    self.assertIsNone(win._make_map_pack_zip(show_completion_dialog=False))
                self.assertFalse(pack_zip.exists())

                # Build combined Map Pack ZIP
                with patch("src.main_window.QFileDialog.getSaveFileName", return_value=(str(pack_zip), "ZIP Archives (*.zip)")):
                    pr_pack = win._make_map_pack_zip(show_completion_dialog=False)
                self.assertIsNotNone(pr_pack)
                self.assertTrue(pack_zip.is_file())
                self.assertEqual(pr_pack.file_count, len(ui_plan))
                self.assertEqual(len(pr_pack.duplicates_skipped), len(ui_dups))

                with zipfile.ZipFile(pack_zip) as zf:
                    names = zf.namelist()
                self.assertEqual(len(names), len(ui_plan))
                self.assertEqual(len(names), len({n.lower() for n in names}), "Map Pack ZIP had duplicate paths!")
                self.assertTrue(all("\\" not in n for n in names))
                lower_names = {n.lower() for n in names}
                # All 3 BSPs + unique assets from each map present once
                self.assertIn("main/maps/team_stackedwater.bsp", lower_names)
                self.assertIn("main/maps/3dmark_05.bsp", lower_names)
                self.assertIn("main/maps/3dmark_18.bsp", lower_names)
                self.assertIn("main/pics/team_stackedwater.pcx", lower_names)
                self.assertIn("main/models/objects/joycommon/joy_x.mdx", lower_names)
                self.assertIn("main/models/objects/joycommon/joy_x.tga", lower_names)
                self.assertIn("main/models/props/3dmark/redchair.md2", lower_names)
                self.assertIn("main/sound/3dmark/metald_alarm.wav", lower_names)

                # 5. Build Individual ZIPs into a temp output directory
                indiv_dir = Path(td) / "individual_out"
                # Cancel in folder picker -> writes nothing
                with patch("src.main_window.QFileDialog.getExistingDirectory", return_value=""):
                    self.assertIsNone(win._make_individual_zips(show_completion_dialog=False))
                self.assertFalse(indiv_dir.exists())

                with patch("src.main_window.QFileDialog.getExistingDirectory", return_value=str(indiv_dir)):
                    indiv_results = win._make_individual_zips(show_completion_dialog=False)
                self.assertIsNotNone(indiv_results)
                self.assertEqual(len(indiv_results), 3)
                z_sw = indiv_dir / "team_stackedwater.zip"
                z_05 = indiv_dir / "3dmark_05.zip"
                z_18 = indiv_dir / "3dmark_18.zip"
                self.assertTrue(z_sw.is_file())
                self.assertTrue(z_05.is_file())
                self.assertTrue(z_18.is_file())

                with zipfile.ZipFile(z_sw) as zf:
                    sw_names = {n.lower() for n in zf.namelist()}
                self.assertIn("main/maps/team_stackedwater.bsp", sw_names)
                self.assertIn("main/pics/team_stackedwater.pcx", sw_names)
                self.assertNotIn("main/maps/3dmark_05.bsp", sw_names)

                with zipfile.ZipFile(z_05) as zf:
                    n05 = {n.lower() for n in zf.namelist()}
                self.assertIn("main/maps/3dmark_05.bsp", n05)
                self.assertIn("main/models/objects/joycommon/joy_x.mdx", n05)
                self.assertNotIn("main/maps/3dmark_18.bsp", n05)
                self.assertNotIn("main/maps/team_stackedwater.bsp", n05)

                with zipfile.ZipFile(z_18) as zf:
                    n18 = {n.lower() for n in zf.namelist()}
                self.assertIn("main/maps/3dmark_18.bsp", n18)
                self.assertIn("main/models/props/3dmark/redchair.md2", n18)
                self.assertNotIn("main/maps/3dmark_05.bsp", n18)

            # 6. Close tabs down from 3 -> 2 -> 1 -> verifies clean teardown & return to single MAKE ZIP mode!
            win._close_map_tab(2)  # close 3dmark_18
            self.assertEqual(win.map_tabs.count(), 2)
            self.assertTrue(win.is_multi_map_mode())

            win._close_map_tab(1)  # close 3dmark_05 -> 1 map left (team_stackedwater)
            self.assertEqual(win.map_tabs.count(), 1)
            self.assertFalse(win.is_multi_map_mode())
            self.assertTrue(win.map_tabs.tabBar().isHidden())
            self.assertFalse(win.make_zip_btn.isHidden())
            self.assertTrue(win.make_pack_zip_btn.isHidden())
            self.assertTrue(win.make_indiv_zips_btn.isHidden())
            self.assertEqual(win.scan_result.map_name, "team_stackedwater")

            # 7. Close All returns cleanly to idle state
            win._close_all_tabs()
            self.assertEqual(len(win.loaded_sessions()), 0)
            self.assertEqual(win.map_tabs.count(), 1)
            self.assertFalse(win.make_zip_btn.isEnabled())
        finally:
            win.close()

    def test_multi_mod_prefix_pack_dedup(self) -> None:
        """Combining maps from two different mod folders (e.g. main/ + bagman/) keeps each mod prefix intact."""
        with tempfile.TemporaryDirectory() as td:
            f_main = Path(td) / "m.tga"
            f_bag = Path(td) / "b.tga"
            f_main.write_bytes(b"MAIN")
            f_bag.write_bytes(b"BAG")
            out_zip = Path(td) / "cross_mod.zip"
            pr = create_map_zip(
                out_zip,
                "main",
                [
                    PackItem("textures/shared/wall.tga", disk_path=f_main, mod_prefix="main"),
                    PackItem("textures/shared/WALL.TGA", disk_path=f_main, mod_prefix="main"),
                    PackItem("textures/shared/wall.tga", disk_path=f_bag, mod_prefix="bagman"),
                ],
            )
            self.assertEqual(pr.file_count, 2)
            self.assertEqual(len(pr.duplicates_skipped), 1)
            self.assertEqual(sorted(pr.entries), ["bagman/textures/shared/wall.tga", "main/textures/shared/wall.tga"])

    def test_stock_file_list_and_asset_previews(self) -> None:
        # Plain-text stock_files.txt must exist and have > 5000 entries
        sfile = get_stock_list_path()
        self.assertIsNotNone(sfile)
        self.assertEqual(sfile.name, "stock_files.txt")
        lines = [ln.strip() for ln in sfile.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
        self.assertGreater(len(lines), 5000)

        # Real TGA, WAL, WAV, MD2 previews render non-null QPixmaps + valid metadata
        tga = Path(r"C:\Games\kingpin2\main\textures\stackedwater\water_flow.tga")
        if tga.is_file():
            from src.bsp_scanner import AssetEntry
            pm, meta, _ = render_asset_preview(
                AssetEntry("textures/stackedwater/water_flow.tga", "Texture", "custom", True, tga.stat().st_size, tga),
                Path(r"C:\Games\kingpin2\main"),
                size=(64, 64),
            )
            self.assertFalse(pm.isNull())
            self.assertIn("128×128", meta)

        wal = Path(r"C:\Games\kingpin2\main\textures\3dmark\3dmark_logo.wal")
        if wal.is_file():
            from src.bsp_scanner import AssetEntry
            pm, meta, _ = render_asset_preview(
                AssetEntry("textures/3dmark/3dmark_logo.wal", "Texture", "custom", True, wal.stat().st_size, wal),
                Path(r"C:\Games\kingpin2\main"),
                size=(64, 64),
            )
            self.assertFalse(pm.isNull())
            self.assertIn("WAL 8-bit", meta)

        md2 = Path(r"C:\Games\kingpin2\main\models\props\3dmark\redchair.md2")
        if md2.is_file():
            mesh = parse_model_mesh(
                md2.read_bytes(),
                model_rel_path="models/props/3dmark/redchair.md2",
                mod_dir=Path(r"C:\Games\kingpin2\main"),
                model_disk_path=md2,
            )
            self.assertIsNotNone(mesh)
            self.assertIsNotNone(mesh.skin_rgb)  # Real skin texture loaded!
            self.assertIn("MD2 v8", mesh.meta)
            self.assertIn("836 tris", mesh.meta)

            im_tex_noedges = render_model_mesh(mesh, out_w=128, out_h=128, textured=True, show_edges=False, wireframe=False)
            im_tex_edges = render_model_mesh(mesh, out_w=128, out_h=128, textured=True, show_edges=True, wireframe=False)
            im_clay = render_model_mesh(mesh, out_w=128, out_h=128, textured=False, show_edges=False, wireframe=False)
            im_wire = render_model_mesh(mesh, out_w=128, out_h=128, textured=True, show_edges=False, wireframe=True)
            # Confirm Textured, Edges, Clay, and Wireframe all render distinct outputs
            self.assertNotEqual(im_tex_noedges.tobytes(), im_clay.tobytes())
            self.assertNotEqual(im_tex_noedges.tobytes(), im_tex_edges.tobytes())
            self.assertNotEqual(im_tex_noedges.tobytes(), im_wire.tobytes())

            # Verify left-drag orbit, right-drag pan, mousewheel zoom, and Reset View
            view = InteractiveModel3DWidget(width=128, height=128, allow_zoom=True)
            view.set_model(mesh, yaw=DEFAULT_MODEL_YAW, pitch=DEFAULT_MODEL_PITCH, zoom=DEFAULT_MODEL_ZOOM)
            # Left-drag orbit
            view.mousePressEvent(QMouseEvent(QMouseEvent.MouseButtonPress, QPointF(64, 64), QPointF(64, 64), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            view.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPointF(104, 44), QPointF(104, 44), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
            view.mouseReleaseEvent(QMouseEvent(QMouseEvent.MouseButtonRelease, QPointF(104, 44), QPointF(104, 44), Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
            self.assertNotAlmostEqual(view.yaw(), DEFAULT_MODEL_YAW, places=1)
            self.assertNotAlmostEqual(view.pitch(), DEFAULT_MODEL_PITCH, places=1)
            # Right-drag pan
            view.mousePressEvent(QMouseEvent(QMouseEvent.MouseButtonPress, QPointF(64, 64), QPointF(64, 64), Qt.RightButton, Qt.RightButton, Qt.NoModifier))
            view.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPointF(96, 80), QPointF(96, 80), Qt.NoButton, Qt.RightButton, Qt.NoModifier))
            view.mouseReleaseEvent(QMouseEvent(QMouseEvent.MouseButtonRelease, QPointF(96, 80), QPointF(96, 80), Qt.RightButton, Qt.NoButton, Qt.NoModifier))
            px, py = view.pan()
            self.assertGreater(px, 0.1)
            self.assertGreater(py, 0.05)
            # Mousewheel zoom in
            we = QWheelEvent(QPointF(64, 64), QPointF(64, 64), QPoint(0, 0), QPoint(0, 240), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
            view.wheelEvent(we)
            self.assertGreater(view.zoom(), DEFAULT_MODEL_ZOOM)
            # Reset View restores yaw, pitch, zoom, and pan cleanly
            view.reset_view()
            self.assertAlmostEqual(view.yaw(), DEFAULT_MODEL_YAW, places=3)
            self.assertAlmostEqual(view.pitch(), DEFAULT_MODEL_PITCH, places=3)
            self.assertAlmostEqual(view.zoom(), DEFAULT_MODEL_ZOOM, places=3)
            self.assertEqual(view.pan(), (0.0, 0.0))
            view.close()

        mdx = Path(r"C:\Games\kingpin2\main\models\objects\joycommon\joy_x.mdx")
        if mdx.is_file():
            mesh_x = parse_model_mesh(
                mdx.read_bytes(),
                model_rel_path="models/objects/joycommon/joy_x.mdx",
                mod_dir=Path(r"C:\Games\kingpin2\main"),
                model_disk_path=mdx,
            )
            self.assertIsNotNone(mesh_x)
            self.assertIsNotNone(mesh_x.skin_rgb)
            self.assertGreater(len(mesh_x.tris_v), 0)

        wav = Path(r"C:\Games\kingpin2\main\sound\stackedwater\geyser_loop.wav")
        if wav.is_file():
            winfo = inspect_wav_bytes(wav.read_bytes(), num_bins=120)
            self.assertEqual(winfo.error, "")
            self.assertGreater(winfo.duration_sec, 2.0)
            self.assertEqual(len(winfo.peaks), 120)

    def test_strip_tb_keys_preserves_bsp_integrity(self) -> None:
        src_bsp = Path(r"C:\Games\kingpin2\main\maps\3dmark_18.bsp")
        if not src_bsp.is_file():
            self.skipTest("3dmark_18.bsp not present on disk")

        with tempfile.TemporaryDirectory() as td:
            # Copy BSP to temp dir (never mutate real game files in tests!)
            tmp_bsp = Path(td) / "3dmark_18.bsp"
            shutil.copy2(src_bsp, tmp_bsp)
            orig_bytes = tmp_bsp.read_bytes()
            orig_lumps = [struct.unpack_from("<ii", orig_bytes, 8 + i * 8) for i in range(19)]

            before = scan_bsp(tmp_bsp, mod_dir=Path(r"C:\Games\kingpin2\main"))
            self.assertGreater(before.tb_key_entities, 100)

            res = strip_tb_keys_from_bsp(tmp_bsp, create_backup=True)
            self.assertGreater(res.keys_removed, 200)
            self.assertGreater(res.empty_groups_removed, 20)
            self.assertGreater(res.bytes_freed, 1000)
            self.assertIsNotNone(res.backup_path)
            self.assertTrue(res.backup_path.is_file())

            # Verify ALL 18 non-entity lumps remain bit-for-bit identical at exact original offsets
            new_bytes = tmp_bsp.read_bytes()
            self.assertEqual(len(new_bytes), len(orig_bytes))
            new_lumps = [struct.unpack_from("<ii", new_bytes, 8 + i * 8) for i in range(19)]
            self.assertEqual(new_lumps[1:], orig_lumps[1:])
            for i in range(1, 19):
                off, ln = orig_lumps[i]
                self.assertEqual(new_bytes[off : off + ln], orig_bytes[off : off + ln])

            # Rescan cleaned BSP -> 0 _tb_* keys left, exact same custom assets & textures!
            after = scan_bsp(tmp_bsp, mod_dir=Path(r"C:\Games\kingpin2\main"))
            self.assertEqual(after.tb_key_entities, 0)
            self.assertEqual(after.unique_texture_count, before.unique_texture_count)
            self.assertEqual(after.sky_name, before.sky_name)
            self.assertEqual(
                sorted(a.rel_path.lower() for a in after.custom_assets),
                sorted(a.rel_path.lower() for a in before.custom_assets),
            )

    def test_fix_texture_names_real_3dmark68_gui_and_backups(self) -> None:
        src_bsp = Path(r"C:\Games\kingpin2\main\maps\3dmark_68.bsp")
        src_map = Path(r"C:\Games\kingpin2\main\maps\3dmark_68.map")
        src_tex_dir = Path(r"C:\Games\kingpin2\main\textures\3dmark")
        if not (src_bsp.is_file() and src_map.is_file() and src_tex_dir.is_dir()):
            self.skipTest("3dmark_68 test assets not present on disk")

        with tempfile.TemporaryDirectory() as td:
            mod = Path(td) / "main"
            (mod / "maps").mkdir(parents=True)
            (mod / "textures" / "3dmark").mkdir(parents=True)

            tmp_bsp = mod / "maps" / "3dmark_68.bsp"
            tmp_map = mod / "maps" / "3dmark_68.map"
            shutil.copy2(src_bsp, tmp_bsp)
            shutil.copy2(src_map, tmp_map)
            for fname in ("3dmark_skyB.tga", "3dmark_skyB.wal", "ComputerScreen01.tga", "ComputerScreen01.wal"):
                src_f = src_tex_dir / fname
                if src_f.is_file():
                    shutil.copy2(src_f, mod / "textures" / "3dmark" / fname)

            orig_bsp = tmp_bsp.read_bytes()
            orig_lumps = [struct.unpack_from("<ii", orig_bsp, 8 + i * 8) for i in range(19)]

            win = KingpinMapPackerWindow()
            try:
                win.load_bsp(tmp_bsp, prompt_if_outside_maps=False)
                s = win.current_session()
                self.assertEqual(s.scan_result.uppercase_tex_names, ["3dmark/3dmark_skyB", "3dmark/ComputerScreen01"])
                self.assertFalse(s.fix_tex_names_btn.isHidden())

                # Verify offending texture rows are highlighted with amber warning background before fix
                warn_rows = [
                    r for r, a in enumerate(s.scan_result.custom_assets) if a.warnings
                ]
                self.assertEqual(len(warn_rows), 4)  # skyB.tga, skyB.wal, ComputerScreen01.tga, ComputerScreen01.wal
                for r in warn_rows:
                    self.assertEqual(s.custom_table.item(r, 4).background().color().name().lower(), "#3a2b12")

                # Click FIX TEXTURE NAMES -> confirm Yes in dialog
                with patch("src.map_session.QMessageBox.question", return_value=QMessageBox.Yes):
                    s._fix_texture_names_clicked()

                # 1. Rescan cleared uppercase warning, cleared row highlights, and hid FIX TEXTURE NAMES button!
                self.assertEqual(s.scan_result.uppercase_tex_names, [])
                self.assertTrue(s.fix_tex_names_btn.isHidden())
                self.assertEqual([a for a in s.scan_result.custom_assets if a.warnings], [])

                # 2. Verify TRUE NTFS on-disk casing is now all lowercase
                actual_names = sorted(os.listdir(mod / "textures" / "3dmark"))
                self.assertEqual(
                    actual_names,
                    ["3dmark_skyb.tga", "3dmark_skyb.wal", "computerscreen01.tga", "computerscreen01.wal"],
                )

                # 3. Verify .wal internal header name[32] was also lowercased
                wal_hdr = (mod / "textures" / "3dmark" / "computerscreen01.wal").read_bytes()[:32]
                self.assertEqual(wal_hdr.split(b"\x00", 1)[0].decode("latin1"), "3dmark/computerscreen01")

                # 4. Verify .bsp backups + bit-for-bit preservation of all 18 non-texinfo lumps
                self.assertTrue((mod / "maps" / "3dmark_68.bsp.bak").is_file())
                self.assertTrue((mod / "maps" / "3dmark_68.map.bak").is_file())
                new_bsp = tmp_bsp.read_bytes()
                self.assertEqual(len(new_bsp), len(orig_bsp))
                new_lumps = [struct.unpack_from("<ii", new_bsp, 8 + i * 8) for i in range(19)]
                self.assertEqual(new_lumps, orig_lumps)
                for i in range(19):
                    if i == 5:
                        continue
                    off, ln = orig_lumps[i]
                    self.assertEqual(new_bsp[off : off + ln], orig_bsp[off : off + ln])

                # 5. Verify .map updated all 12 brush faces cleanly (8 skyB + 4 ComputerScreen01)
                new_map_txt = tmp_map.read_text(encoding="latin1", errors="replace")
                self.assertNotIn("3dmark/3dmark_skyB", new_map_txt)
                self.assertNotIn("3dmark/ComputerScreen01", new_map_txt)
                self.assertIn("3dmark/3dmark_skyb", new_map_txt)
                self.assertIn("3dmark/computerscreen01", new_map_txt)
            finally:
                win.close()

    def test_fix_texture_names_spaces_folders_stock_and_collision_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod = Path(td) / "main"
            (mod / "maps").mkdir(parents=True)
            (mod / "textures" / "My Folder").mkdir(parents=True)
            (mod / "textures" / "Max_Misc").mkdir(parents=True)
            (mod / "textures" / "collide").mkdir(parents=True)

            # Spaced folder + spaced file (plus unrelated file that must stay safe in 'My Folder')
            (mod / "textures" / "My Folder" / "Brick Wall 01.tga").write_bytes(b"TGA_SPACE")
            (mod / "textures" / "My Folder" / "unrelated.tga").write_bytes(b"KEEP_ME")
            # Case-only folder + uppercase file + uppercase extension
            (mod / "textures" / "Max_Misc" / "PipeA.TGA").write_bytes(b"TGA_PIPE")
            # Collision pair: 'Wall 1.tga' would collide with existing separate 'wall_1.tga'
            (mod / "textures" / "collide" / "Wall 1.tga").write_bytes(b"SPACE_WALL")
            (mod / "textures" / "collide" / "wall_1.tga").write_bytes(b"EXISTING_WALL")

            bsp_path = mod / "maps" / "test_fix.bsp"
            _build_synthetic_bsp(
                bsp_path,
                entities='{ "classname" "worldspawn" "message" "Keep My Folder Untouched" }',
                texinfos=[
                    ("My Folder/Brick Wall 01", 0),
                    ("Max_Misc/PipeA", 0),
                    ("WOOD/WD_SY_M1", 0),  # stock texture referenced uppercase in BSP
                    ("collide/Wall 1", 0),  # collides on disk -> must be safely skipped!
                ],
            )
            map_path = mod / "maps" / "test_fix.map"
            map_path.write_text(
                '// Game: Kingpin\r\n'
                '{\r\n'
                '"classname" "worldspawn"\r\n'
                '"message" "Keep My Folder/Brick Wall 01 Untouched"\r\n'
                '{\r\n'
                '( 0 0 0 ) ( 0 64 0 ) ( 64 0 0 ) "My Folder/Brick Wall 01" [ 1 0 0 0 ] [ 0 -1 0 0 ] 0 1 1 0 0 0\r\n'
                '( 0 0 0 ) ( 64 0 0 ) ( 0 0 64 ) Max_Misc/PipeA 0 0 0 1 1\r\n'
                '( 0 0 0 ) ( 0 0 64 ) ( 0 64 0 ) WOOD/WD_SY_M1 [ 1 0 0 0 ] [ 0 0 -1 0 ] 0 1 1 0 0 0\r\n'
                '( 0 0 64 ) ( 64 0 64 ) ( 0 64 64 ) "collide/Wall 1" [ 1 0 0 0 ] [ 0 -1 0 0 ] 0 1 1 0 0 0\r\n'
                '}\r\n'
                '}\r\n',
                encoding="latin1",
            )

            plan = plan_texture_name_fixes(bsp_path, mod, map_path=map_path)
            self.assertEqual(len(plan.conflicts), 1)
            self.assertIn("collide/Wall 1", plan.conflicts[0])
            self.assertEqual(
                plan.tex_renames,
                [
                    ("Max_Misc/PipeA", "max_misc/pipea"),
                    ("My Folder/Brick Wall 01", "my_folder/brick_wall_01"),
                    ("WOOD/WD_SY_M1", "wood/wd_sy_m1"),
                ],
            )
            self.assertEqual(plan.bsp_texinfo_hits, 3)
            self.assertEqual(plan.map_face_hits, 3)

            fx = apply_texture_name_fixes(plan, create_backups=True)
            self.assertEqual(fx.textures_renamed, 3)
            self.assertEqual(fx.dirs_renamed, 1)  # Max_Misc -> max_misc
            self.assertEqual(fx.files_renamed, 2)  # Brick Wall 01.tga + PipeA.TGA
            self.assertEqual(fx.bsp_texinfos_updated, 3)
            self.assertEqual(fx.map_faces_updated, 3)

            # Verify true on-disk folder & file names
            top_dirs = sorted(os.listdir(mod / "textures"))
            self.assertIn("max_misc", top_dirs)
            self.assertIn("my_folder", top_dirs)
            self.assertIn("My Folder", top_dirs)  # preserved because unrelated.tga lives there!
            self.assertEqual(os.listdir(mod / "textures" / "max_misc"), ["pipea.tga"])
            self.assertEqual(os.listdir(mod / "textures" / "my_folder"), ["brick_wall_01.tga"])
            self.assertEqual(os.listdir(mod / "textures" / "My Folder"), ["unrelated.tga"])

            # Verify colliding file was NOT clobbered!
            self.assertEqual((mod / "textures" / "collide" / "wall_1.tga").read_bytes(), b"EXISTING_WALL")
            self.assertEqual((mod / "textures" / "collide" / "Wall 1.tga").read_bytes(), b"SPACE_WALL")

            # Verify .map preserved CRLF, preserved entity string message, and updated all 3 brush faces
            raw_map = map_path.read_bytes().decode("latin1")
            self.assertIn("\r\n", raw_map)
            self.assertIn('"message" "Keep My Folder/Brick Wall 01 Untouched"', raw_map)
            self.assertIn(") my_folder/brick_wall_01 [ 1 0 0 0 ]", raw_map)
            self.assertIn(") max_misc/pipea 0 0 0 1 1", raw_map)
            self.assertIn(") wood/wd_sy_m1 [ 1 0 0 0 ]", raw_map)
            self.assertIn(') "collide/Wall 1" [ 1 0 0 0 ]', raw_map)

    def test_thumbnail_maker_crop_borders_and_pcx_compliance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Widescreen 1920x1080 gradient + magenta stress pixels
            src = Image.new("RGB", (1920, 1080))
            px = src.load()
            for y in range(1080):
                for x in range(1920):
                    if 400 <= x <= 600 and 300 <= y <= 500:
                        px[x, y] = (255, 0, 255)  # Pure magenta stress block
                    else:
                        px[x, y] = ((x * 255) // 1920, (y * 255) // 1080, ((x + y) * 127) // 3000)

            # Verify zoom & pan clamping + cursor anchor stability
            t0 = CropTransform.centered(1920, 1080, zoom=1.0)
            l0, top0, r0, b0 = crop_box_in_source(t0, 1920, 1080)
            self.assertAlmostEqual(top0, 0.0, places=3)
            self.assertAlmostEqual(b0, 1080.0, places=3)
            self.assertAlmostEqual((r0 - l0) / (b0 - top0), 192.0 / 128.0, places=3)

            # Pan far off-edge -> must stay strictly within [0, 1920] x [0, 1080]
            t_pan = pan_by_output_pixels(t0, 1920, 1080, dx_out=5000.0, dy_out=-5000.0)
            lp, tp, rp, bp = crop_box_in_source(t_pan, 1920, 1080)
            self.assertGreaterEqual(lp, -1e-6)
            self.assertGreaterEqual(tp, -1e-6)
            self.assertLessEqual(rp, 1920.0 + 1e-6)
            self.assertLessEqual(bp, 1080.0 + 1e-6)

            # Cursor-anchored zoom: pixel under (140, 90) stays fixed in source coords
            t_z1 = CropTransform.centered(1920, 1080, zoom=2.0)
            l1, top1, r1, b1 = crop_box_in_source(t_z1, 1920, 1080)
            ax1 = l1 + (140.0 / 192.0) * (r1 - l1)
            ay1 = top1 + (90.0 / 128.0) * (b1 - top1)
            t_z2 = zoom_around_output_point(t_z1, 1920, 1080, new_zoom=3.5, out_x=140.0, out_y=90.0)
            l2, top2, r2, b2 = crop_box_in_source(t_z2, 1920, 1080)
            ax2 = l2 + (140.0 / 192.0) * (r2 - l2)
            ay2 = top2 + (90.0 / 128.0) * (b2 - top2)
            self.assertAlmostEqual(ax1, ax2, places=2)
            self.assertAlmostEqual(ay1, ay2, places=2)

            # Export all 3 border presets and verify exact border RGB + PCX validator OK
            for preset, expected_rings in [
                ("classic", ((255, 255, 255), (167, 170, 167))),
                ("soft", ((221, 221, 221), (167, 170, 167))),
                ("none", None),
            ]:
                out_pcx = Path(td) / f"thumb_{preset}.pcx"
                val = export_kingpin_pcx(src, t_z2, out_pcx, border_preset=preset, dither=True)
                self.assertEqual(val.severity, "ok", f"preset={preset} failed: {val.badge_text}")
                self.assertEqual((val.width, val.height), (192, 128))
                self.assertEqual(val.index_255_pixels, 0)
                self.assertEqual(val.palette_255_rgb, (255, 0, 255))

                with Image.open(out_pcx) as im:
                    rgb = im.convert("RGB")
                    p = rgb.load()
                    if expected_rings is not None:
                        r0_col, r1_col = expected_rings
                        # Every corner and midpoint on ring 0 and ring 1 must match exact RGB
                        for x, y in [(0, 0), (96, 0), (191, 0), (0, 64), (191, 64), (0, 127), (96, 127), (191, 127)]:
                            self.assertEqual(p[x, y], r0_col, f"{preset} ring0 at ({x},{y})")
                        for x, y in [(1, 1), (96, 1), (190, 1), (1, 64), (190, 64), (1, 126), (96, 126), (190, 126)]:
                            self.assertEqual(p[x, y], r1_col, f"{preset} ring1 at ({x},{y})")

            # Pure all-magenta source image stress test -> STILL 0 pixels at slot 255!
            all_mag = Image.new("RGB", (300, 300), color=(255, 0, 255))
            mag_pcx = Path(td) / "all_magenta.pcx"
            val_mag = export_kingpin_pcx(all_mag, CropTransform.centered(300, 300), mag_pcx, border_preset="classic")
            self.assertEqual(val_mag.severity, "ok")
            self.assertEqual(val_mag.index_255_pixels, 0)

    def test_thumbnail_studio_dialog_live_interaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src_png = Path(td) / "wide_shot.png"
            # Multi-color gradient so quantized dither ON vs OFF produces visible distinct preview
            img = Image.new("RGB", (640, 360))
            px = img.load()
            for y in range(360):
                for x in range(640):
                    px[x, y] = ((x * 255) // 640, (y * 255) // 360, ((x + y) * 180) // 1000)
            img.save(src_png)
            out_pcx = Path(td) / "test_map.pcx"

            dlg = ThumbnailMakerDialog(initial_image=src_png, default_output_pcx=out_pcx)
            try:
                self.assertTrue(dlg.save_btn.isEnabled())
                self.assertEqual(dlg.zoom_val_lbl.text(), "100%")

                # Verify 1:1 preview shows actual 8-bit indexed quantized PCX (<= 255 colors, slot 255 unused)
                self.assertIsNotNone(dlg._last_quantized_preview)
                self.assertEqual(dlg._last_quantized_preview.mode, "P")
                self.assertEqual(dlg._last_quantized_preview.histogram()[255], 0)
                bytes_dither_on = dlg._last_quantized_preview.tobytes()

                # Toggling dither OFF immediately updates the quantized 1:1 preview
                dlg.dither_chk.setChecked(False)
                bytes_dither_off = dlg._last_quantized_preview.tobytes()
                self.assertNotEqual(bytes_dither_on, bytes_dither_off)
                self.assertIn("dither OFF", dlg.pcx_preview_stats_lbl.text())
                dlg.dither_chk.setChecked(True)

                # Zoom in via slider
                dlg.zoom_slider.setValue(225)
                self.assertEqual(dlg.zoom_val_lbl.text(), "225%")
                self.assertAlmostEqual(dlg.canvas.current_transform().zoom, 2.25, places=2)

                # Pan via right-click drag (RMB) on the canvas
                cx_before = dlg.canvas.current_transform().center_x
                dlg.canvas.mousePressEvent(QMouseEvent(QMouseEvent.MouseButtonPress, QPointF(200, 150), QPointF(200, 150), Qt.RightButton, Qt.RightButton, Qt.NoModifier))
                dlg.canvas.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPointF(290, 110), QPointF(290, 110), Qt.NoButton, Qt.RightButton, Qt.NoModifier))
                dlg.canvas.mouseReleaseEvent(QMouseEvent(QMouseEvent.MouseButtonRelease, QPointF(290, 110), QPointF(290, 110), Qt.RightButton, Qt.NoButton, Qt.NoModifier))
                self.assertLess(dlg.canvas.current_transform().center_x, cx_before)

                # Reset back to 100%
                dlg.canvas.reset_transform()
                self.assertEqual(dlg.zoom_val_lbl.text(), "100%")

                # Export directly and verify saved PCX matches the previewed quantized pixels exactly!
                expected_preview_rgb = dlg._last_quantized_preview.convert("RGB").tobytes()
                dlg._save_and_apply()
                self.assertEqual(dlg.saved_pcx_path, out_pcx)
                self.assertTrue(out_pcx.is_file())
                with Image.open(out_pcx) as saved_im:
                    self.assertEqual(saved_im.convert("RGB").tobytes(), expected_preview_rgb)
                val = validate_kingpin_pcx(out_pcx)
                self.assertEqual(val.severity, "ok")
            finally:
                dlg.close()

    def test_wireframe_disables_and_restores_model_options(self) -> None:
        from src.retro_widgets import get_retro_qss

        qss = get_retro_qss()
        self.assertIn("QCheckBox:disabled", qss)
        self.assertIn("QCheckBox::indicator:checked:disabled", qss)
        self.assertIn("check_disabled.png", qss)
        self.assertTrue((Path(__file__).resolve().parent.parent / "assets" / "check_disabled.png").is_file())

        bsp_18 = Path(r"C:\Games\kingpin2\main\maps\3dmark_18.bsp")
        if not bsp_18.is_file():
            self.skipTest("Local test BSP 3dmark_18.bsp not present")

        win = KingpinMapPackerWindow(initial_bsps=[bsp_18])
        try:
            sess = win.current_session()
            self.assertIsNotNone(sess)
            models = [a for a in sess.scan_result.custom_assets if a.category == "Model"]
            self.assertGreaterEqual(len(models), 1)
            asset = models[0]
            sess._inspect_asset(asset)

            # Default: wireframe OFF -> Textured=True, Edges=False, both enabled
            self.assertFalse(sess.model_wireframe_chk.isChecked())
            self.assertTrue(sess.model_textured_chk.isEnabled())
            self.assertTrue(sess.model_edges_chk.isEnabled())
            self.assertTrue(sess.model_textured_chk.isChecked())
            self.assertFalse(sess.model_edges_chk.isChecked())

            # Enable Edges, then turn on Wireframe -> both disabled & checked states remembered
            sess.model_edges_chk.setChecked(True)
            sess.model_wireframe_chk.setChecked(True)
            self.assertFalse(sess.model_textured_chk.isEnabled())
            self.assertFalse(sess.model_edges_chk.isEnabled())
            self.assertTrue(sess.model_textured_chk.isChecked())
            self.assertTrue(sess.model_edges_chk.isChecked())

            # Re-selecting a model while wireframe is ON must keep them disabled
            sess._inspect_asset(models[-1])
            self.assertFalse(sess.model_textured_chk.isEnabled())
            self.assertFalse(sess.model_edges_chk.isEnabled())

            # Popped-out 3D model lightbox starts disabled when opened in wireframe mode
            dlg = AssetLightboxDialog(
                asset,
                sess.mod_dir,
                textured=sess._model_textured,
                show_edges=sess._model_show_edges,
                wireframe=sess._model_wireframe,
                parent=sess,
            )
            try:
                self.assertTrue(dlg.wireframe_chk.isChecked())
                self.assertFalse(dlg.textured_chk.isEnabled())
                self.assertFalse(dlg.edges_chk.isEnabled())
                self.assertTrue(dlg.textured_chk.isChecked())
                self.assertTrue(dlg.edges_chk.isChecked())

                # Turn wireframe OFF inside lightbox -> re-enables and restores both states
                dlg.wireframe_chk.setChecked(False)
                self.assertTrue(dlg.textured_chk.isEnabled())
                self.assertTrue(dlg.edges_chk.isEnabled())
                self.assertTrue(dlg.textured_chk.isChecked())
                self.assertTrue(dlg.edges_chk.isChecked())
                self.assertTrue(dlg.model_view.textured())
                self.assertTrue(dlg.model_view.show_edges())
                self.assertFalse(dlg.model_view.wireframe())

                # Turn wireframe ON again -> disabled again
                dlg.wireframe_chk.setChecked(True)
                self.assertFalse(dlg.textured_chk.isEnabled())
                self.assertFalse(dlg.edges_chk.isEnabled())
            finally:
                dlg.close()

            # Turn wireframe OFF in dock -> both re-enabled with exact saved states intact
            sess.model_wireframe_chk.setChecked(False)
            self.assertTrue(sess.model_textured_chk.isEnabled())
            self.assertTrue(sess.model_edges_chk.isEnabled())
            self.assertTrue(sess.model_textured_chk.isChecked())
            self.assertTrue(sess.model_edges_chk.isChecked())
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
