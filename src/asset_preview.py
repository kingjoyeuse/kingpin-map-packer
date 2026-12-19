"""Asset thumbnail rendering (TGA, PCX, WAL, SP2, and UV-textured Z-buffered 3D MDX/MD2 models),
interactive drag-to-orbit 3D viewport, WAV waveform analysis, and playable audio controller."""

from __future__ import annotations

import io
import math
import os
import struct
import sys
import tempfile
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw
from PySide6.QtCore import QObject, QPointF, QRect, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPen, QPixmap, QWheelEvent
from PySide6.QtWidgets import QWidget

from .bsp_scanner import AssetEntry
from .stock_index import ModFileResolver, normalize_rel_path, read_pak_entry_bytes

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    HAS_QT_MULTIMEDIA = True
except Exception:
    HAS_QT_MULTIMEDIA = False

try:
    import winsound
    HAS_WINSOUND = True
except Exception:
    HAS_WINSOUND = False


_KINGPIN_PALETTE_CACHE: Optional[List[int]] = None
_MODEL_MESH_CACHE: Dict[str, "ModelMesh"] = {}


def clear_preview_caches() -> None:
    _MODEL_MESH_CACHE.clear()


def _get_kingpin_palette() -> List[int]:
    """Load the 768-byte Kingpin VGA palette (data/kingpin_palette.bin) for accurate .wal previews."""
    global _KINGPIN_PALETTE_CACHE
    if _KINGPIN_PALETTE_CACHE is not None:
        return _KINGPIN_PALETTE_CACHE
    candidates: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "data" / "kingpin_palette.bin")
    candidates.append(Path(__file__).resolve().parent.parent / "data" / "kingpin_palette.bin")
    for p in candidates:
        if p.is_file():
            raw = p.read_bytes()
            if len(raw) >= 768:
                _KINGPIN_PALETTE_CACHE = list(raw[:768])
                return _KINGPIN_PALETTE_CACHE
    _KINGPIN_PALETTE_CACHE = [v for i in range(256) for v in (i, i, i)]
    return _KINGPIN_PALETTE_CACHE


def _read_asset_bytes(asset: AssetEntry) -> Optional[bytes]:
    if asset.disk_path is not None and asset.disk_path.is_file():
        return asset.disk_path.read_bytes()
    if asset.pak_source is not None:
        return read_pak_entry_bytes(asset.pak_source[0], asset.pak_source[1])
    return None


def _make_checkerboard(width: int, height: int, cell: int = 6) -> Image.Image:
    bg = Image.new("RGBA", (width, height), (28, 34, 42, 255))
    d = ImageDraw.Draw(bg)
    alt = (42, 50, 62, 255)
    for y in range(0, height, cell):
        for x in range(0, width, cell):
            if ((x // cell) + (y // cell)) % 2 == 1:
                d.rectangle([x, y, min(width - 1, x + cell - 1), min(height - 1, y + cell - 1)], fill=alt)
    return bg


def _fit_on_dark_frame(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Scale img preserving aspect ratio onto a clean dark viewport frame."""
    canvas = Image.new("RGB", (target_w, target_h), (15, 20, 26))
    if img.width <= 0 or img.height <= 0:
        return canvas
    scale = min(target_w / float(img.width), target_h / float(img.height))
    nw = max(1, int(round(img.width * scale)))
    nh = max(1, int(round(img.height * scale)))
    resample = Image.Resampling.NEAREST if (nw > img.width * 2 or img.width <= 32) else Image.Resampling.LANCZOS
    resized = img.resize((nw, nh), resample=resample)
    ox = (target_w - nw) // 2
    oy = (target_h - nh) // 2
    canvas.paste(resized, (ox, oy))
    return canvas


def decode_wal_bytes(data: bytes) -> Tuple[Optional[Image.Image], str]:
    """Decode a Quake II / Kingpin .wal texture mip0 using Kingpin's 256-color palette."""
    if len(data) < 100:
        return None, "Invalid WAL (<100 B)"
    width, height, ofs0 = struct.unpack_from("<3I", data, 32)
    if width == 0 or height == 0 or width > 4096 or height > 4096:
        return None, f"Invalid WAL dimensions ({width}×{height})"
    need = ofs0 + width * height
    if ofs0 < 100 or need > len(data):
        return None, f"Truncated WAL ({width}×{height})"
    im = Image.frombytes("P", (width, height), data[ofs0:need])
    im.putpalette(_get_kingpin_palette())
    return im.convert("RGB"), f"{width}×{height} • WAL 8-bit"


@dataclass
class ModelMesh:
    """Parsed frame-0 geometry, UV triangles, and loaded skin texture for an MDX or MD2 model."""

    verts: np.ndarray  # (N, 3) float32 normalized centered coords
    tris_v: np.ndarray  # (M, 3) int32 vertex indices
    tris_uv: np.ndarray  # (M, 3, 2) float32 normalized UV in [0..1]
    meta: str
    skin_paths: List[str] = field(default_factory=list)
    skin_rgb: Optional[np.ndarray] = None  # (H, W, 3) float32 0..255
    skin_alpha: Optional[np.ndarray] = None  # (H, W) bool mask (True = opaque)
    loaded_skin_name: str = ""


def _resolve_model_skin_bytes(
    skin_paths: List[str],
    model_rel_path: str,
    mod_dir: Optional[Path],
    model_disk_path: Optional[Path] = None,
) -> Tuple[Optional[bytes], str]:
    """Locate and read the primary skin texture for a model (supports loose mod files, PAKs, and sibling files)."""
    if not skin_paths:
        return None, ""

    parent_rel = model_rel_path.rsplit("/", 1)[0] if "/" in model_rel_path else ""
    resolver = ModFileResolver(mod_dir, include_mod_paks=True) if (mod_dir and mod_dir.is_dir()) else None

    for raw_skin in skin_paths:
        norm = normalize_rel_path(raw_skin)
        low_norm = norm.lower()
        for anchor in ("/models/", "/textures/", "/sprites/", "/env/", "/pics/"):
            idx = low_norm.find(anchor)
            if idx != -1:
                norm = norm[idx + 1 :]
                break
        while norm.startswith("../"):
            norm = norm[3:]
        norm = norm.lstrip("/")
        if not norm:
            continue

        base = norm.rsplit("/", 1)[-1]
        has_ext = "." in base
        cands: List[str] = []
        exts = ("",) if has_ext else (".tga", ".pcx", ".wal")
        for ext in exts:
            cands.append(f"{norm}{ext}")
            if parent_rel:
                cands.append(f"{parent_rel}/{base}{ext}")
            if not norm.lower().startswith(("models/", "textures/", "sprites/")):
                cands.append(f"models/{norm}{ext}")
                cands.append(f"textures/{norm}{ext}")

        if resolver is not None:
            for cand in cands:
                hit = resolver.resolve(cand)
                if hit is not None:
                    try:
                        return hit.read_bytes(), hit.rel_path
                    except OSError:
                        pass

        # Direct sibling check next to model_disk_path (helpful when model sits in a temp/custom folder)
        if model_disk_path is not None and model_disk_path.parent.is_dir():
            for ext in exts:
                sib = model_disk_path.parent / f"{base}{ext}"
                if sib.is_file():
                    try:
                        return sib.read_bytes(), sib.name
                    except OSError:
                        pass
    return None, ""


def _decode_skin_arrays(skin_bytes: bytes, skin_name: str) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    try:
        if skin_name.lower().endswith(".wal"):
            im, _ = decode_wal_bytes(skin_bytes)
            if im is None:
                return None, None
            return np.asarray(im.convert("RGB"), dtype=np.float32), None
        with Image.open(io.BytesIO(skin_bytes)) as im:
            has_alpha = im.mode in ("RGBA", "LA")
            if has_alpha:
                rgba = np.asarray(im.convert("RGBA"), dtype=np.float32)
                rgb = rgba[:, :, :3].copy()
                alpha_mask = rgba[:, :, 3] > 32.0
                if bool(np.all(alpha_mask)):
                    alpha_mask = None
                return rgb, alpha_mask
            return np.asarray(im.convert("RGB"), dtype=np.float32), None
    except Exception:
        return None, None


def parse_model_mesh(
    data: bytes,
    model_rel_path: str = "",
    mod_dir: Optional[Path] = None,
    model_disk_path: Optional[Path] = None,
) -> Optional[ModelMesh]:
    """Parse frame 0 vertices, triangles, UV coordinates, and primary skin texture from an MD2 or MDX."""
    if len(data) < 68:
        return None
    ident = data[:4]
    ver = struct.unpack_from("<i", data, 4)[0]

    skin_paths: List[str] = []
    tris_v_list: List[Tuple[int, int, int]] = []
    tris_uv_list: List[Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]] = []

    if ident == b"IDP2" and ver == 8:
        hdr = struct.unpack_from("<17i", data, 0)
        sw, sh = max(1, hdr[2]), max(1, hdr[3])
        nskins, nverts, nst, ntris, nframes = hdr[5], hdr[6], hdr[7], hdr[8], hdr[10]
        oskins, ost, otris, oframes = hdr[11], hdr[12], hdr[13], hdr[14]
        meta = f"MD2 v8 • {nverts} verts • {ntris} tris • {nframes} frame(s) • {nskins} skin(s)"
        if nverts < 3 or ntris < 1 or oframes + 40 + nverts * 4 > len(data):
            return None
        for i in range(max(0, min(nskins, 64))):
            if oskins + (i + 1) * 64 <= len(data):
                s = data[oskins + i * 64 : oskins + (i + 1) * 64].split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
                if s:
                    skin_paths.append(s)

        st_coords: List[Tuple[float, float]] = []
        if ost + nst * 4 <= len(data):
            for i in range(nst):
                s_i, t_i = struct.unpack_from("<2h", data, ost + i * 4)
                st_coords.append((s_i / float(sw), t_i / float(sh)))

        if otris + ntris * 12 <= len(data):
            for i in range(ntris):
                v0, v1, v2, st0, st1, st2 = struct.unpack_from("<6H", data, otris + i * 12)
                if v0 < nverts and v1 < nverts and v2 < nverts:
                    uv0 = st_coords[st0] if st0 < len(st_coords) else (0.0, 0.0)
                    uv1 = st_coords[st1] if st1 < len(st_coords) else (0.0, 0.0)
                    uv2 = st_coords[st2] if st2 < len(st_coords) else (0.0, 0.0)
                    tris_v_list.append((v0, v1, v2))
                    tris_uv_list.append((uv0, uv1, uv2))

    elif ident == b"IDPX" and ver == 4:
        if len(data) < 92:
            return None
        hdr = struct.unpack_from("<23i", data, 0)
        nskins, nverts, ntris, nglcmds, nframes = hdr[5], hdr[6], hdr[7], hdr[8], hdr[9]
        oskins, otris, oframes, oglcmds = hdr[13], hdr[14], hdr[15], hdr[16]
        meta = f"MDX v4 • {nverts} verts • {ntris} tris • {nframes} frame(s) • {nskins} skin(s)"
        if nverts < 3 or oframes + 40 + nverts * 4 > len(data):
            return None
        for i in range(max(0, min(nskins, 64))):
            if oskins + (i + 1) * 64 <= len(data):
                s = data[oskins + i * 64 : oskins + (i + 1) * 64].split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
                if s:
                    skin_paths.append(s)

        # Decode Kingpin MDX glcmds to extract exact per-vertex UV strips and fans!
        if 0 < oglcmds < len(data):
            off = oglcmds
            end_limit = min(len(data), oglcmds + nglcmds * 4) if nglcmds > 0 else len(data)
            while off + 4 <= end_limit:
                cnt = struct.unpack_from("<i", data, off)[0]
                off += 4
                if cnt == 0:
                    break
                if off + 4 > end_limit:
                    break
                off += 4  # subobject id
                n = abs(cnt)
                if off + n * 12 > end_limit:
                    break
                strip: List[Tuple[float, float, int]] = []
                for _ in range(n):
                    u, v, vidx = struct.unpack_from("<ffi", data, off)
                    off += 12
                    strip.append((u, v, vidx))
                if cnt > 0:
                    # Triangle strip
                    for k in range(n - 2):
                        a, b, c = (strip[k], strip[k + 1], strip[k + 2]) if (k % 2 == 0) else (strip[k + 1], strip[k], strip[k + 2])
                        if 0 <= a[2] < nverts and 0 <= b[2] < nverts and 0 <= c[2] < nverts:
                            tris_v_list.append((a[2], b[2], c[2]))
                            tris_uv_list.append(((a[0], a[1]), (b[0], b[1]), (c[0], c[1])))
                else:
                    # Triangle fan
                    root_v = strip[0]
                    for k in range(1, n - 1):
                        b, c = strip[k], strip[k + 1]
                        if 0 <= root_v[2] < nverts and 0 <= b[2] < nverts and 0 <= c[2] < nverts:
                            tris_v_list.append((root_v[2], b[2], c[2]))
                            tris_uv_list.append(((root_v[0], root_v[1]), (b[0], b[1]), (c[0], c[1])))

        # Fallback to otris if glcmds yielded nothing
        if not tris_v_list and ntris > 0 and otris + ntris * 12 <= len(data):
            for i in range(ntris):
                v0, v1, v2 = struct.unpack_from("<3H", data, otris + i * 12)
                if v0 < nverts and v1 < nverts and v2 < nverts:
                    tris_v_list.append((v0, v1, v2))
                    tris_uv_list.append(((0.0, 0.0), (0.0, 0.0), (0.0, 0.0)))
    else:
        return None

    if not tris_v_list:
        return None

    # Decode frame 0 vertices via numpy
    sx, sy, sz, tx, ty, tz = struct.unpack_from("<6f", data, oframes)
    raw_v = np.frombuffer(data, dtype=np.uint8, count=nverts * 4, offset=oframes + 40).reshape(nverts, 4)
    verts = np.empty((nverts, 3), dtype=np.float32)
    verts[:, 0] = raw_v[:, 0] * sx + tx
    verts[:, 1] = raw_v[:, 1] * sy + ty
    verts[:, 2] = raw_v[:, 2] * sz + tz

    vmin = verts.min(axis=0)
    vmax = verts.max(axis=0)
    center = (vmin + vmax) * 0.5
    span = float(max(np.max(vmax - vmin), 1e-4))
    verts = (verts - center) / span  # Normalized inside [-0.5, 0.5] cube

    skin_bytes, loaded_skin_name = _resolve_model_skin_bytes(skin_paths, model_rel_path, mod_dir, model_disk_path)
    skin_rgb, skin_alpha = _decode_skin_arrays(skin_bytes, loaded_skin_name) if skin_bytes else (None, None)

    return ModelMesh(
        verts=verts,
        tris_v=np.asarray(tris_v_list, dtype=np.int32),
        tris_uv=np.asarray(tris_uv_list, dtype=np.float32),
        meta=meta,
        skin_paths=skin_paths,
        skin_rgb=skin_rgb,
        skin_alpha=skin_alpha,
        loaded_skin_name=loaded_skin_name,
    )


def get_cached_model_mesh(asset: AssetEntry, mod_dir: Optional[Path]) -> Optional[ModelMesh]:
    key = f"{asset.disk_path or asset.rel_path}|{mod_dir or ''}".lower()
    cached = _MODEL_MESH_CACHE.get(key)
    if cached is not None:
        return cached
    data = _read_asset_bytes(asset)
    if data is None:
        return None
    mesh = parse_model_mesh(data, model_rel_path=asset.rel_path, mod_dir=mod_dir, model_disk_path=asset.disk_path)
    if mesh is not None:
        _MODEL_MESH_CACHE[key] = mesh
    return mesh


def _make_grid_backdrop(out_w: int, out_h: int) -> np.ndarray:
    buf = np.full((out_h, out_w, 3), (14, 19, 25), dtype=np.uint8)
    step = max(8, out_w // 8)
    buf[:, step::step] = (22, 30, 39)
    buf[step::step, :] = (22, 30, 39)
    return buf


def render_model_mesh(
    mesh: ModelMesh,
    out_w: int = 128,
    out_h: int = 128,
    yaw_deg: float = 38.0,
    pitch_deg: float = 18.0,
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
    textured: bool = True,
    show_edges: bool = False,
    wireframe: bool = False,
) -> Image.Image:
    """Fast vectorized Z-buffered UV-textured, edge-highlighted, or wireframe 3D renderer for MDX/MD2 meshes."""
    ry = math.radians(yaw_deg)
    rp = math.radians(pitch_deg)
    cyw, syw = math.cos(ry), math.sin(ry)
    cp, sp = math.cos(rp), math.sin(rp)

    x = mesh.verts[:, 0]
    y = mesh.verts[:, 1]
    z = mesh.verts[:, 2]

    rx = x * cyw - y * syw
    ry1 = x * syw + y * cyw

    sx_cam = ry1
    sy_cam = z * cp - rx * sp
    sz_cam = rx * cp + z * sp

    scale_px = min(out_w, out_h) * 0.80 * max(0.4, min(3.0, zoom))
    px = out_w * (0.5 + pan_x) + sx_cam * scale_px
    py = out_h * (0.5 + pan_y) - sy_cam * scale_px
    pz = sz_cam

    tv = mesh.tris_v
    v0, v1, v2 = tv[:, 0], tv[:, 1], tv[:, 2]
    x0, y0, z0 = px[v0], py[v0], pz[v0]
    x1, y1, z1 = px[v1], py[v1], pz[v1]
    x2, y2, z2 = px[v2], py[v2], pz[v2]
    ntris = len(tv)

    color_buf = _make_grid_backdrop(out_w, out_h)

    # Pure Wireframe mode: classic depth-cued 1999 CRT cyan mesh with no solid fill
    if wireframe:
        img = Image.fromarray(color_buf, mode="RGB")
        d = ImageDraw.Draw(img)
        depths = (z0 + z1 + z2) / 3.0
        order = np.argsort(depths)
        dmin = float(depths.min()) if ntris else -0.5
        dspan = max(float(depths.max() - dmin), 1e-4) if ntris else 1.0
        step = 1 if ntris <= 3000 else max(1, ntris // 3000)
        for idx in order[::step]:
            i = int(idx)
            t = (float(depths[i]) - dmin) / dspan  # 0 = back, 1 = front
            r = int(20 + 56 * t)
            g = int(84 + 150 * t)
            b = int(98 + 148 * t)
            pts = [
                (float(x0[i]), float(y0[i])),
                (float(x1[i]), float(y1[i])),
                (float(x2[i]), float(y2[i])),
                (float(x0[i]), float(y0[i])),
            ]
            d.line(pts, fill=(r, g, b), width=1)
        return img

    ux, uy, uz = x1 - x0, y1 - y0, z1 - z0
    wx, wy, wz = x2 - x0, y2 - y0, z2 - z0
    nx = uy * wz - uz * wy
    ny = uz * wx - ux * wz
    nz = ux * wy - uy * wx
    nlen = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-8
    dot = np.abs((nx * 0.36 - ny * 0.52 + nz * 0.77) / nlen)

    z_buf = np.full((out_h, out_w), -1e9, dtype=np.float32)

    use_tex = bool(textured and mesh.skin_rgb is not None)
    if use_tex:
        tex_rgb = mesh.skin_rgb
        tex_alpha = mesh.skin_alpha
        th, tw = tex_rgb.shape[0], tex_rgb.shape[1]
        tw_f = float(tw - 1)
        th_f = float(th - 1)

    uvs = mesh.tris_uv
    denom_all = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)

    for i in range(ntris):
        denom = float(denom_all[i])
        if abs(denom) < 0.25:
            continue

        ax, ay, az = float(x0[i]), float(y0[i]), float(z0[i])
        bx, by, bz = float(x1[i]), float(y1[i]), float(z1[i])
        cx, cy, cz = float(x2[i]), float(y2[i]), float(z2[i])

        min_x = max(0, int(math.floor(min(ax, bx, cx))))
        max_x = min(out_w - 1, int(math.ceil(max(ax, bx, cx))))
        min_y = max(0, int(math.floor(min(ay, by, cy))))
        max_y = min(out_h - 1, int(math.ceil(max(ay, by, cy))))
        if min_x > max_x or min_y > max_y:
            continue

        xs = np.arange(min_x, max_x + 1, dtype=np.float32) + 0.5
        ys = np.arange(min_y, max_y + 1, dtype=np.float32) + 0.5
        inv_d = 1.0 / denom

        w0 = ((by - cy) * (xs[None, :] - cx) + (cx - bx) * (ys[:, None] - cy)) * inv_d
        w1 = ((cy - ay) * (xs[None, :] - cx) + (ax - cx) * (ys[:, None] - cy)) * inv_d
        w2 = 1.0 - w0 - w1

        inside = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4)
        if not np.any(inside):
            continue

        z_tri = w0 * az + w1 * bz + w2 * cz
        z_slice = z_buf[min_y : max_y + 1, min_x : max_x + 1]
        vis = inside & (z_tri > z_slice)
        if not np.any(vis):
            continue

        shade = float(dot[i])
        if use_tex:
            u0, vv0 = float(uvs[i, 0, 0]), float(uvs[i, 0, 1])
            u1, vv1 = float(uvs[i, 1, 0]), float(uvs[i, 1, 1])
            u2, vv2 = float(uvs[i, 2, 0]), float(uvs[i, 2, 1])

            u_px = np.mod(w0[vis] * u0 + w1[vis] * u1 + w2[vis] * u2, 1.0)
            v_px = np.mod(w0[vis] * vv0 + w1[vis] * vv1 + w2[vis] * vv2, 1.0)
            tx = np.clip((u_px * tw_f).astype(np.int32), 0, tw - 1)
            ty = np.clip((v_px * th_f).astype(np.int32), 0, th - 1)

            if tex_alpha is not None:
                op = tex_alpha[ty, tx]
                if not np.any(op):
                    continue
                if not np.all(op):
                    vis_coords = np.nonzero(vis)
                    vis = np.zeros_like(vis)
                    vis[vis_coords[0][op], vis_coords[1][op]] = True
                    tx = tx[op]
                    ty = ty[op]

            light = 0.68 + 0.68 * shade
            sampled = np.clip(tex_rgb[ty, tx] * light, 0.0, 255.0).astype(np.uint8)
            z_slice[vis] = z_tri[vis]
            color_buf[min_y : max_y + 1, min_x : max_x + 1][vis] = sampled
        else:
            lum = 0.28 + 0.72 * shade
            r = min(255, int(76 * lum + 148 * (shade ** 2.6)))
            g = min(255, int(156 * lum + 68 * (shade ** 2.2)))
            b = min(255, int(184 * lum + 28 * (shade ** 2.2)))
            z_slice[vis] = z_tri[vis]
            color_buf[min_y : max_y + 1, min_x : max_x + 1][vis] = (r, g, b)

    img = Image.fromarray(color_buf, mode="RGB")

    # Optional highlighted triangle edges overlay (OFF by default, toggled via 'Edges' checkbox)
    if show_edges:
        overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        edge_col = (88, 226, 240, 145) if use_tex else (16, 28, 38, 210)
        step = 1 if ntris <= 2500 else max(1, ntris // 2500)
        for i in range(0, ntris, step):
            mx = int((x0[i] + x1[i] + x2[i]) / 3.0)
            my = int((y0[i] + y1[i] + y2[i]) / 3.0)
            mz = float((z0[i] + z1[i] + z2[i]) / 3.0)
            if 0 <= mx < out_w and 0 <= my < out_h:
                if mz + 0.06 < float(z_buf[my, mx]):
                    continue
            pts = [(float(x0[i]), float(y0[i])), (float(x1[i]), float(y1[i])), (float(x2[i]), float(y2[i])), (float(x0[i]), float(y0[i]))]
            od.line(pts, fill=edge_col, width=1)
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    return img


def render_model_3d_preview(
    data: bytes,
    out_w: int = 128,
    out_h: int = 128,
    yaw_deg: float = 38.0,
    pitch_deg: float = 18.0,
    textured: bool = True,
    show_edges: bool = False,
    wireframe: bool = False,
    model_rel_path: str = "",
    mod_dir: Optional[Path] = None,
    model_disk_path: Optional[Path] = None,
) -> Tuple[Optional[Image.Image], str]:
    """Convenience one-shot 3D preview renderer for an MDX/MD2 binary."""
    mesh = parse_model_mesh(data, model_rel_path=model_rel_path, mod_dir=mod_dir, model_disk_path=model_disk_path)
    if mesh is None:
        return None, "Invalid or unsupported model"
    img = render_model_mesh(
        mesh,
        out_w=out_w,
        out_h=out_h,
        yaw_deg=yaw_deg,
        pitch_deg=pitch_deg,
        textured=textured,
        show_edges=show_edges,
        wireframe=wireframe,
    )
    return img, mesh.meta


DEFAULT_MODEL_YAW = 38.0
DEFAULT_MODEL_PITCH = 18.0
DEFAULT_MODEL_ZOOM = 1.0


class InteractiveModel3DWidget(QWidget):
    """Mouse-drag 3D orbit (left-drag), pan (right-drag), and wheel-zoom viewport for MDX/MD2 models."""

    viewChanged = Signal(float, float, float, float, float)  # yaw, pitch, zoom, pan_x, pan_y
    doubleClicked = Signal()

    def __init__(self, width: int = 288, height: int = 288, allow_zoom: bool = True, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._vw = width
        self._vh = height
        self._allow_zoom = allow_zoom
        self.setFixedSize(width + 4, height + 4)
        self.setCursor(Qt.OpenHandCursor)

        self._mesh: Optional[ModelMesh] = None
        self._yaw: float = DEFAULT_MODEL_YAW
        self._pitch: float = DEFAULT_MODEL_PITCH
        self._zoom: float = DEFAULT_MODEL_ZOOM
        self._pan_x: float = 0.0
        self._pan_y: float = 0.0
        self._textured: bool = True
        self._show_edges: bool = False
        self._wireframe: bool = False
        self._drag_mode: Optional[str] = None  # "orbit" or "pan"
        self._last_pos: Optional[QPointF] = None
        self._pixmap: Optional[QPixmap] = None

    def set_model(
        self,
        mesh: Optional[ModelMesh],
        yaw: float = DEFAULT_MODEL_YAW,
        pitch: float = DEFAULT_MODEL_PITCH,
        zoom: float = DEFAULT_MODEL_ZOOM,
        pan_x: float = 0.0,
        pan_y: float = 0.0,
        textured: bool = True,
        show_edges: bool = False,
        wireframe: bool = False,
    ) -> None:
        self._mesh = mesh
        self._yaw = yaw
        self._pitch = pitch
        self._zoom = zoom
        self._pan_x = pan_x
        self._pan_y = pan_y
        self._textured = textured
        self._show_edges = show_edges
        self._wireframe = wireframe
        self._rerender()

    def set_render_options(
        self,
        textured: Optional[bool] = None,
        show_edges: Optional[bool] = None,
        wireframe: Optional[bool] = None,
    ) -> None:
        changed = False
        if textured is not None and textured != self._textured:
            self._textured = textured
            changed = True
        if show_edges is not None and show_edges != self._show_edges:
            self._show_edges = show_edges
            changed = True
        if wireframe is not None and wireframe != self._wireframe:
            self._wireframe = wireframe
            changed = True
        if changed:
            self._rerender()

    def reset_view(self) -> None:
        self._yaw = DEFAULT_MODEL_YAW
        self._pitch = DEFAULT_MODEL_PITCH
        self._zoom = DEFAULT_MODEL_ZOOM
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._rerender(fast_drag=False)
        self.viewChanged.emit(self._yaw, self._pitch, self._zoom, self._pan_x, self._pan_y)

    def yaw(self) -> float:
        return self._yaw

    def pitch(self) -> float:
        return self._pitch

    def zoom(self) -> float:
        return self._zoom

    def pan(self) -> Tuple[float, float]:
        return (self._pan_x, self._pan_y)

    def textured(self) -> bool:
        return self._textured

    def show_edges(self) -> bool:
        return self._show_edges

    def wireframe(self) -> bool:
        return self._wireframe

    def _rerender(self, fast_drag: bool = False) -> None:
        if self._mesh is None:
            self._pixmap = None
            self.update()
            return
        if fast_drag and self._vw >= 200 and len(self._mesh.tris_v) > 600:
            rw, rh = self._vw // 2, self._vh // 2
            im = render_model_mesh(
                self._mesh,
                out_w=rw,
                out_h=rh,
                yaw_deg=self._yaw,
                pitch_deg=self._pitch,
                zoom=self._zoom,
                pan_x=self._pan_x,
                pan_y=self._pan_y,
                textured=self._textured,
                show_edges=self._show_edges,
                wireframe=self._wireframe,
            ).resize((self._vw, self._vh), Image.Resampling.BILINEAR)
        else:
            im = render_model_mesh(
                self._mesh,
                out_w=self._vw,
                out_h=self._vh,
                yaw_deg=self._yaw,
                pitch_deg=self._pitch,
                zoom=self._zoom,
                pan_x=self._pan_x,
                pan_y=self._pan_y,
                textured=self._textured,
                show_edges=self._show_edges,
                wireframe=self._wireframe,
            )
        self._pixmap = pil_to_qpixmap(im)
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._mesh is not None:
            if event.button() == Qt.LeftButton:
                self._drag_mode = "orbit"
                self._last_pos = event.position()
                self.setCursor(Qt.ClosedHandCursor)
                event.accept()
                return
            if event.button() == Qt.RightButton:
                self._drag_mode = "pan"
                self._last_pos = event.position()
                self.setCursor(Qt.SizeAllCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_mode and self._mesh is not None and self._last_pos is not None:
            cur = event.position()
            dx = cur.x() - self._last_pos.x()
            dy = cur.y() - self._last_pos.y()
            self._last_pos = cur
            if self._drag_mode == "orbit":
                sens = 1.4 if self._vw < 120 else 0.75
                self._yaw = (self._yaw + dx * sens) % 360.0
                self._pitch = max(-85.0, min(85.0, self._pitch + dy * sens))
            elif self._drag_mode == "pan":
                self._pan_x = max(-1.2, min(1.2, self._pan_x + dx / float(max(1, self._vw))))
                self._pan_y = max(-1.2, min(1.2, self._pan_y + dy / float(max(1, self._vh))))
            self._rerender(fast_drag=True)
            self.viewChanged.emit(self._yaw, self._pitch, self._zoom, self._pan_x, self._pan_y)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_mode and event.button() in (Qt.LeftButton, Qt.RightButton):
            self._drag_mode = None
            self._last_pos = None
            self.setCursor(Qt.OpenHandCursor)
            self._rerender(fast_drag=False)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.doubleClicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._allow_zoom and self._mesh is not None:
            delta = event.angleDelta().y()
            if delta != 0:
                factor = 1.12 ** (delta / 120.0)
                self._zoom = max(0.55, min(2.6, self._zoom * factor))
                self._rerender(fast_drag=False)
                self.viewChanged.emit(self._yaw, self._pitch, self._zoom, self._pan_x, self._pan_y)
                event.accept()
                return
        super().wheelEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor("#0D1116"))
        p.setPen(QColor("#07090C"))
        p.drawLine(0, 0, w - 1, 0)
        p.drawLine(0, 0, 0, h - 1)
        p.setPen(QColor("#4F5B6B"))
        p.drawLine(0, h - 1, w - 1, h - 1)
        p.drawLine(w - 1, 0, w - 1, h - 1)

        if self._pixmap is not None and not self._pixmap.isNull():
            p.drawPixmap(QRect(2, 2, self._vw, self._vh), self._pixmap)


@dataclass
class WavInfo:
    duration_sec: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    sample_bits: int = 0
    peaks: List[float] = None
    error: str = ""

    def __post_init__(self) -> None:
        if self.peaks is None:
            self.peaks = []

    @property
    def summary(self) -> str:
        if self.error:
            return self.error
        ch_lbl = "Mono" if self.channels == 1 else ("Stereo" if self.channels == 2 else f"{self.channels}ch")
        return f"{self.duration_sec:.2f}s • {self.sample_rate:,} Hz • {self.sample_bits}-bit {ch_lbl}"


def inspect_wav_bytes(data: bytes, num_bins: int = 160) -> WavInfo:
    """Parse WAV header and extract normalized peak waveform amplitudes cleanly in stdlib Python."""
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            dur = nframes / float(sr) if sr > 0 else 0.0
            raw = wf.readframes(min(nframes, sr * 60))
    except Exception as exc:
        return WavInfo(error=f"WAV preview unavailable ({exc})")

    if not raw or nframes == 0 or sw not in (1, 2, 3, 4):
        return WavInfo(duration_sec=dur, sample_rate=sr, channels=ch, sample_bits=sw * 8, peaks=[0.0] * num_bins)

    frame_bytes = ch * sw
    total_frames = len(raw) // frame_bytes
    if total_frames <= 0:
        return WavInfo(duration_sec=dur, sample_rate=sr, channels=ch, sample_bits=sw * 8, peaks=[0.0] * num_bins)

    peaks: List[float] = []
    max_val = float((1 << (sw * 8 - 1)) if sw > 1 else 128)

    for b in range(num_bins):
        start_f = (b * total_frames) // num_bins
        end_f = max(start_f + 1, ((b + 1) * total_frames) // num_bins)
        step_f = max(1, (end_f - start_f) // 32)
        hi = 0.0
        for fi in range(start_f, end_f, step_f):
            off = fi * frame_bytes
            if sw == 1:
                v = abs(raw[off] - 128)
            elif sw == 2:
                v = abs(struct.unpack_from("<h", raw, off)[0])
            elif sw == 3:
                b0, b1, b2 = raw[off], raw[off + 1], raw[off + 2]
                val = b0 | (b1 << 8) | (b2 << 16)
                if val & 0x800000:
                    val -= 0x1000000
                v = abs(val)
            else:
                v = abs(struct.unpack_from("<i", raw, off)[0])
            amp = v / max_val
            if amp > hi:
                hi = amp
        peaks.append(min(1.0, hi))

    return WavInfo(
        duration_sec=dur,
        sample_rate=sr,
        channels=ch,
        sample_bits=sw * 8,
        peaks=peaks,
    )


def render_wav_mini_icon(peaks: List[float], size: int = 32) -> Image.Image:
    """Render a crisp retro 32x32 cyan/green waveform icon for Sound table rows."""
    img = Image.new("RGB", (size, size), (12, 18, 24))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, size - 1, size - 1], outline=(42, 82, 92))
    mid = size // 2
    d.line([(2, mid), (size - 3, mid)], fill=(24, 48, 56))
    bars = 12
    for i in range(bars):
        amp = peaks[(i * len(peaks)) // bars] if peaks else 0.35
        h = max(2, int(amp * (size * 0.42)))
        x = 3 + i * 2
        col = (62, 218, 236) if amp < 0.72 else (234, 154, 46)
        d.line([(x, mid - h), (x, mid + h)], fill=col)
    return img


def render_badge_icon(label: str, bg_rgb: Tuple[int, int, int], fg_rgb: Tuple[int, int, int], size: int = 32) -> Image.Image:
    """Render a crisp 32x32 retro hardware tag icon for BSP, LightPaint, or Missing rows."""
    img = Image.new("RGB", (size, size), bg_rgb)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, size - 1, size - 1], outline=fg_rgb)
    d.rectangle([2, 2, size - 3, size - 3], outline=(16, 20, 26))
    if label == "!":
        d.rectangle([size // 2 - 2, 6, size // 2 + 2, 19], fill=fg_rgb)
        d.rectangle([size // 2 - 2, 22, size // 2 + 2, 26], fill=fg_rgb)
    elif label == "BSP":
        c = size // 2
        d.polygon([(c, 5), (size - 6, 11), (c, 17), (6, 11)], fill=fg_rgb)
        d.polygon([(6, 11), (c, 17), (c, 27), (6, 21)], fill=(36, 128, 146))
        d.polygon([(size - 6, 11), (c, 17), (c, 27), (size - 6, 21)], fill=(24, 92, 108))
    else:
        d.rectangle([7, 7, size - 8, size - 8], outline=fg_rgb, width=2)
    return img


def pil_to_qpixmap(img: Image.Image) -> QPixmap:
    rgb = img.convert("RGB") if img.mode != "RGB" else img
    raw = rgb.tobytes("raw", "RGB")
    qimg = QImage(raw, rgb.width, rgb.height, rgb.width * 3, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


def render_asset_preview(
    asset: AssetEntry,
    mod_dir: Optional[Path],
    size: Tuple[int, int] = (32, 32),
    yaw_deg: float = DEFAULT_MODEL_YAW,
    pitch_deg: float = DEFAULT_MODEL_PITCH,
    textured: bool = True,
    show_edges: bool = False,
    wireframe: bool = False,
) -> Tuple[QPixmap, str, Optional[WavInfo]]:
    """Build a crisp QPixmap thumbnail + metadata string (+ WavInfo for sounds) for any AssetEntry."""
    tw, th = size
    if asset.status == "missing":
        return pil_to_qpixmap(render_badge_icon("!", (58, 18, 22), (255, 86, 86), min(tw, th))), "Missing file on disk", None

    ext = Path(asset.rel_path).suffix.lower()

    if asset.category == "BSP" or ext == ".bsp":
        return (
            pil_to_qpixmap(render_badge_icon("BSP", (16, 28, 38), (62, 218, 236), min(tw, th))),
            "Compiled Kingpin BSP level",
            None,
        )

    if asset.category == "LightPaint" or ext == ".pnt":
        return (
            pil_to_qpixmap(render_badge_icon("PNT", (38, 28, 16), (234, 154, 46), min(tw, th))),
            "LightPaint companion lighting data",
            None,
        )

    if ext in (".mdx", ".md2"):
        mesh = get_cached_model_mesh(asset, mod_dir)
        if mesh is not None:
            im = render_model_mesh(
                mesh,
                out_w=tw,
                out_h=th,
                yaw_deg=yaw_deg,
                pitch_deg=pitch_deg,
                textured=textured,
                show_edges=show_edges,
                wireframe=wireframe,
            )
            return pil_to_qpixmap(im), mesh.meta, None
        return pil_to_qpixmap(render_badge_icon("3D", (22, 34, 44), (62, 218, 236), min(tw, th))), "3D Model", None

    data = _read_asset_bytes(asset)
    if data is None:
        return pil_to_qpixmap(render_badge_icon("!", (58, 18, 22), (255, 86, 86), min(tw, th))), "Unreadable asset", None

    if ext == ".wav" or asset.category == "Sound":
        winfo = inspect_wav_bytes(data, num_bins=160 if tw > 48 else 24)
        mini = render_wav_mini_icon(winfo.peaks, size=min(tw, th))
        return pil_to_qpixmap(mini), winfo.summary, winfo

    if ext in (".tga", ".pcx", ".png", ".jpg", ".jpeg", ".bmp"):
        try:
            with Image.open(io.BytesIO(data)) as im:
                orig_w, orig_h = im.size
                mode = im.mode
                if mode in ("RGBA", "LA") or (mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    chk = _make_checkerboard(orig_w, orig_h, cell=max(4, min(orig_w, orig_h) // 12))
                    comp = Image.alpha_composite(chk, rgba).convert("RGB")
                    bpp_lbl = "32-bit RGBA"
                else:
                    comp = im.convert("RGB")
                    bpp_lbl = "8-bit IDX" if mode == "P" else "24-bit RGB"
                framed = _fit_on_dark_frame(comp, tw, th)
                return pil_to_qpixmap(framed), f"{orig_w}×{orig_h} • {bpp_lbl}", None
        except Exception as exc:
            return pil_to_qpixmap(render_badge_icon("!", (44, 30, 18), (234, 154, 46), min(tw, th))), f"Decode error: {exc}", None

    if ext == ".wal":
        im, meta = decode_wal_bytes(data)
        if im is not None:
            return pil_to_qpixmap(_fit_on_dark_frame(im, tw, th)), meta, None
        return pil_to_qpixmap(render_badge_icon("WAL", (36, 30, 18), (234, 154, 46), min(tw, th))), meta, None

    if ext == ".sp2":
        if len(data) >= 92 and data[:4] == b"IDS2":
            nframes = struct.unpack_from("<i", data, 8)[0]
            frame0 = data[28:92].split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
            if frame0 and mod_dir and mod_dir.is_dir():
                res = ModFileResolver(mod_dir).resolve(frame0)
                if res is not None:
                    f_asset = AssetEntry(
                        rel_path=res.rel_path,
                        category="Sprite",
                        status="custom",
                        included=True,
                        size_bytes=res.size_bytes,
                        disk_path=res.disk_path,
                        pak_source=res.pak_source,
                    )
                    pm, sub_meta, _ = render_asset_preview(f_asset, mod_dir, size=size)
                    return pm, f"SP2 v2 • {nframes} frame(s) • {sub_meta}", None
            return pil_to_qpixmap(render_badge_icon("SP2", (20, 34, 42), (62, 218, 236), min(tw, th))), f"SP2 v2 • {nframes} frame(s)", None

    return pil_to_qpixmap(render_badge_icon("?", (32, 36, 44), (160, 174, 190), min(tw, th))), ext.upper() or "FILE", None


class WaveformWidget(QWidget):
    """Retro Winamp-style CRT audio waveform display with click-to-seek and live playhead."""

    seekRequested = Signal(float)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(170, 68)
        self.setFixedHeight(74)
        self.setCursor(Qt.PointingHandCursor)
        self._peaks: List[float] = []
        self._progress: float = 0.0
        self._playing: bool = False

    def set_waveform(self, peaks: List[float]) -> None:
        self._peaks = peaks
        self._progress = 0.0
        self.update()

    def set_playhead(self, fraction: float, playing: bool) -> None:
        self._progress = max(0.0, min(1.0, fraction))
        self._playing = playing
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self._peaks and self.width() > 6:
            frac = max(0.0, min(1.0, (event.position().x() - 3.0) / float(self.width() - 6)))
            self.seekRequested.emit(frac)
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        w, h = self.width(), self.height()

        p.fillRect(0, 0, w, h, QColor("#0B1016"))
        p.setPen(QColor("#06080B"))
        p.drawLine(0, 0, w - 1, 0)
        p.drawLine(0, 0, 0, h - 1)
        p.setPen(QColor("#4C5868"))
        p.drawLine(0, h - 1, w - 1, h - 1)
        p.drawLine(w - 1, 0, w - 1, h - 1)

        inner = QRect(3, 3, w - 6, h - 6)
        mid_y = inner.center().y()

        p.setPen(QColor("#16232D"))
        p.drawLine(inner.left(), mid_y, inner.right(), mid_y)
        for gx in range(inner.left() + 24, inner.right(), 24):
            p.drawLine(gx, inner.top(), gx, inner.bottom())

        if not self._peaks:
            return

        n = len(self._peaks)
        iw = max(1, inner.width())
        max_amp = inner.height() * 0.45
        play_x = inner.left() + int(self._progress * iw)

        for x_off in range(iw):
            idx = min(n - 1, int((x_off / float(iw)) * n))
            amp = self._peaks[idx]
            bar_h = max(1, int(amp * max_amp))
            x = inner.left() + x_off
            if self._playing and x <= play_x:
                col = QColor("#39E66D") if amp < 0.78 else QColor("#EA9A2E")
            else:
                col = QColor("#2EC5D4") if amp < 0.78 else QColor("#D48528")
            p.setPen(col)
            p.drawLine(x, mid_y - bar_h, x, mid_y + bar_h)

        if self._playing or self._progress > 0.0:
            p.setPen(QPen(QColor("#FFF0B8"), 2))
            p.drawLine(play_x, inner.top(), play_x, inner.bottom())


class AudioPreviewPlayer(QObject):
    """Reliable Windows WAV preview player (QtMultimedia with winsound fallback)."""

    stateChanged = Signal(bool)
    positionUpdated = Signal(int, int)
    playbackError = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._loop = False
        self._playing = False
        self._current_path: Optional[Path] = None
        self._temp_file: Optional[Path] = None
        self._player: Optional["QMediaPlayer"] = None
        self._audio_out: Optional["QAudioOutput"] = None

        if HAS_QT_MULTIMEDIA:
            try:
                self._audio_out = QAudioOutput(self)
                self._audio_out.setVolume(0.85)
                self._player = QMediaPlayer(self)
                self._player.setAudioOutput(self._audio_out)
                self._player.positionChanged.connect(self._on_pos)
                self._player.durationChanged.connect(self._on_dur)
                self._player.playbackStateChanged.connect(self._on_qt_state)
                self._player.mediaStatusChanged.connect(self._on_media_status)
                self._player.errorOccurred.connect(self._on_qt_error)
            except Exception:
                self._player = None
                self._audio_out = None

    def set_loop(self, enabled: bool) -> None:
        self._loop = enabled
        if self._player is not None:
            self._player.setLoops(QMediaPlayer.Infinite if enabled else 1)

    def is_playing(self) -> bool:
        return self._playing

    def play_asset(self, asset: AssetEntry) -> None:
        self.stop()
        play_path: Optional[Path] = None
        if asset.disk_path is not None and asset.disk_path.is_file():
            play_path = asset.disk_path
        elif asset.pak_source is not None:
            raw = read_pak_entry_bytes(asset.pak_source[0], asset.pak_source[1])
            if raw:
                fd, tmp_name = tempfile.mkstemp(prefix="kp_snd_", suffix=".wav")
                os.close(fd)
                tmp = Path(tmp_name)
                tmp.write_bytes(raw)
                self._temp_file = tmp
                play_path = tmp

        if play_path is None:
            self.playbackError.emit("Audio file not found.")
            return

        self._current_path = play_path

        if self._player is not None:
            self._player.setLoops(QMediaPlayer.Infinite if self._loop else 1)
            self._player.setSource(QUrl.fromLocalFile(str(play_path)))
            self._player.play()
            self._playing = True
            self.stateChanged.emit(True)
            return

        if HAS_WINSOUND:
            flags = winsound.SND_FILENAME | winsound.SND_ASYNC
            if self._loop:
                flags |= winsound.SND_LOOP
            try:
                winsound.PlaySound(str(play_path), flags)
                self._playing = True
                self.stateChanged.emit(True)
            except Exception as exc:
                self.playbackError.emit(f"Audio error: {exc}")
        else:
            self.playbackError.emit("No audio playback backend available.")

    def seek_fraction(self, fraction: float) -> None:
        if self._player is not None:
            dur = self._player.duration()
            if dur > 0:
                self._player.setPosition(int(max(0.0, min(1.0, fraction)) * dur))

    def stop(self) -> None:
        was_playing = self._playing
        self._playing = False
        if self._player is not None:
            self._player.stop()
            self._player.setSource(QUrl())
        elif HAS_WINSOUND and was_playing:
            try:
                winsound.PlaySound(None, 0)
            except Exception:
                pass
        self._cleanup_temp()
        if was_playing:
            self.stateChanged.emit(False)
            self.positionUpdated.emit(0, 0)

    def _cleanup_temp(self) -> None:
        if self._temp_file is not None:
            try:
                if self._temp_file.exists():
                    self._temp_file.unlink()
            except OSError:
                pass
            self._temp_file = None

    def _on_pos(self, pos_ms: int) -> None:
        dur = self._player.duration() if self._player else 0
        self.positionUpdated.emit(pos_ms, max(0, dur))

    def _on_dur(self, dur_ms: int) -> None:
        pos = self._player.position() if self._player else 0
        self.positionUpdated.emit(max(0, pos), max(0, dur_ms))

    def _on_qt_state(self, state) -> None:
        playing = state == QMediaPlayer.PlayingState
        if playing != self._playing:
            self._playing = playing
            self.stateChanged.emit(playing)

    def _on_media_status(self, status) -> None:
        if status == QMediaPlayer.EndOfMedia and not self._loop:
            self._playing = False
            self.stateChanged.emit(False)

    def _on_qt_error(self, _err, err_str: str) -> None:
        if HAS_WINSOUND and self._current_path and self._current_path.is_file():
            try:
                flags = winsound.SND_FILENAME | winsound.SND_ASYNC | (winsound.SND_LOOP if self._loop else 0)
                winsound.PlaySound(str(self._current_path), flags)
                self._playing = True
                self.stateChanged.emit(True)
                return
            except Exception:
                pass
        self._playing = False
        self.stateChanged.emit(False)
        self.playbackError.emit(err_str or "Playback error")
