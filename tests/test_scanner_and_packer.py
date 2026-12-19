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
from PySide6.QtWidgets import QApplication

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
from src.bsp_scanner import extract_model_asset_refs, parse_entity_lump, scan_bsp, strip_tb_keys_from_bsp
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
            self.assertEqual(win.scan_result.map_name, "team_stackedwater")
            self.assertTrue(win.pcx_chk.isChecked())
            self.assertTrue(win.txt_chk.isChecked())
            self.assertTrue(win.map_chk.isChecked())
            self.assertEqual(win.pcx_led.state(), "green")

            cfg = Path(r"C:\Games\kingpin2\main\maps\team_stackedwater.cfg")
            expected_extras = 1 if cfg.is_file() else 0
            self.assertEqual(len(win.extra_files), expected_extras)
            if cfg.is_file():
                self.assertEqual(win.extra_files[0].rel_path_in_mod, "maps/team_stackedwater.cfg")

            # Verify inline thumbnails populated and switching inspector to a Sound shows waveform + audio controls
            sound_row = next(
                (i for i, a in enumerate(win.scan_result.custom_assets) if a.category == "Sound"),
                None,
            )
            self.assertIsNotNone(sound_row)
            win.custom_table.selectRow(sound_row)
            win._inspect_asset(win.scan_result.custom_assets[sound_row])
            self.assertEqual(win.media_stack.currentIndex(), 1)
            self.assertIsNotNone(win._inspected_wav)
            self.assertGreater(win._inspected_wav.duration_sec, 0.5)
            self.assertTrue(any(p > 0.05 for p in win._inspected_wav.peaks))

            # Verify stock table also renders inline thumbnails (textures, skybox from Pak0, sounds)
            while win._thumb_queue:
                win._process_thumb_batch()
            self.assertEqual(win.stock_table.columnCount(), 5)
            self.assertGreater(win.stock_table.rowCount(), 50)
            for check_row in (0, 1, win.stock_table.rowCount() - 1):
                it = win.stock_table.item(check_row, 0)
                self.assertIsNotNone(it)
                self.assertFalse(it.icon().isNull(), f"Stock row {check_row} missing thumbnail icon")

            # Verify dropping a .bsp onto ANY child widget (search input, extras table, banner) loads the map!
            mime_b = QMimeData()
            mime_b.setUrls([QUrl.fromLocalFile(str(bsp_b))])
            for target_widget in (win.custom_search, win.extras_table, win.banner):
                # Switch back to map A first, then drop map B onto target_widget
                if win.scan_result.map_name != "team_stackedwater":
                    win.load_bsp(bsp_a, prompt_if_outside_maps=False)
                de = QDragEnterEvent(QPoint(10, 10), Qt.CopyAction, mime_b, Qt.LeftButton, Qt.NoModifier)
                self.app.sendEvent(target_widget, de)
                self.assertTrue(de.isAccepted(), f"DragEnter rejected on {target_widget}")
                dp = QDropEvent(QPointF(10, 10), Qt.CopyAction, mime_b, Qt.LeftButton, Qt.NoModifier)
                self.app.sendEvent(target_widget, dp)
                self.assertTrue(dp.isAccepted(), f"Drop rejected on {target_widget}")
                self.assertEqual(win.scan_result.map_name, "3dmark_05")

            # 2. Transition A -> B: ensure Map A extras & PCX don't leak into Map B
            win.load_bsp(bsp_b, prompt_if_outside_maps=False)
            self.assertEqual(win.scan_result.map_name, "3dmark_05")
            self.assertEqual(len(win.extra_files), 0)
            self.assertIsNone(win.pcx_path)
            self.assertEqual(win.bsp_led.state(), "red")  # 3dmark_05 has missing skybox
            # Toggle companion .wal off & verify item count drops
            before_items, _ = win.collect_pack_items()
            win.companion_wal_chk.setChecked(False)
            after_items, _ = win.collect_pack_items()
            self.assertLess(len(after_items), len(before_items))

            # Inspect 3D MDX model on 3dmark_05 -> Textured ON / Edges OFF / Wireframe OFF defaults + Reset View!
            mdx_asset = next((a for a in win.scan_result.custom_assets if a.rel_path.lower().endswith(".mdx")), None)
            self.assertIsNotNone(mdx_asset)
            win._inspect_asset(mdx_asset)
            self.assertEqual(win.media_stack.currentIndex(), 2)
            self.assertTrue(win.model_textured_chk.isChecked())
            self.assertFalse(win.model_edges_chk.isChecked())
            self.assertFalse(win.model_wireframe_chk.isChecked())
            self.assertFalse(win.model_textured_chk.isHidden())
            self.assertFalse(win.model_edges_chk.isHidden())
            self.assertFalse(win.model_wireframe_chk.isHidden())
            self.assertFalse(win.model_reset_btn.isHidden())
            self.assertFalse(win.strip_tb_btn.isHidden())  # 3dmark_05 has _tb_* keys!

            # Verify model skin textures are automatically included in pack items for 3dmark_05
            pack_3d, _ = win.collect_pack_items()
            pack_paths = {it.rel_path_in_mod.lower() for it in pack_3d}
            self.assertIn("models/objects/joycommon/joy_x.mdx", pack_paths)
            self.assertIn("models/objects/joycommon/joy_x.tga", pack_paths)

            # 3. Transition B -> A and pack into temp ZIP
            win.load_bsp(bsp_a, prompt_if_outside_maps=False)
            self.assertEqual(win.scan_result.map_name, "team_stackedwater")
            self.assertEqual(win.bsp_led.state(), "green")

            win.map_subdir_edit.setText("maps/tb_source")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
