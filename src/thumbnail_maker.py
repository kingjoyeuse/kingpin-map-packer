"""Kingpin 192x128 voting thumbnail cropper, border renderer, and 8-bit indexed PCX exporter."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

from PIL import Image, ImageDraw

from .pcx_validator import PcxValidationResult, validate_kingpin_pcx

TARGET_W = 192
TARGET_H = 128
MIN_ZOOM = 1.0
MAX_ZOOM = 6.0

SUPPORTED_IMAGE_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".tga",
    ".bmp",
    ".webp",
    ".gif",
    ".pcx",
    ".tif",
    ".tiff",
}

# Non-PCX screenshot extensions that unambiguously route to the Thumbnail Maker on window drop
SCREENSHOT_DROP_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff"}

# Verified against 100 real Kingpin 192x128 voting thumbnails in main/pics/
# Ring 0 = outer 1px border (0,0)-(191,127), Ring 1 = inner 1px border (1,1)-(190,126)
BORDER_PRESETS: Dict[str, Tuple[str, Optional[Tuple[Tuple[int, int, int], Tuple[int, int, int]]]]] = {
    "classic": ("Kingpin Classic (White/Gray 2px)", ((255, 255, 255), (167, 170, 167))),
    "soft": ("Kingpin Soft (Silver/Gray 2px)", ((221, 221, 221), (167, 170, 167))),
    "none": ("No Border (Full 192x128)", None),
}

TRANSPARENT_SLOT_RGB = (255, 0, 255)


@dataclass
class CropTransform:
    """Zoom and center-point transform in source-image pixel coordinates."""

    zoom: float = 1.0  # 1.0 = exact cover/fill of 192x128 frame
    center_x: float = 0.0
    center_y: float = 0.0

    @classmethod
    def centered(cls, src_w: int, src_h: int, zoom: float = 1.0) -> "CropTransform":
        t = cls(zoom=zoom, center_x=src_w / 2.0, center_y=src_h / 2.0)
        return clamp_transform(t, src_w, src_h)


def compute_base_scale(src_w: int, src_h: int) -> float:
    """Scale factor where source image exactly covers TARGET_W x TARGET_H with zero empty bars."""
    if src_w <= 0 or src_h <= 0:
        return 1.0
    return max(TARGET_W / float(src_w), TARGET_H / float(src_h))


def effective_scale(src_w: int, src_h: int, zoom: float) -> float:
    z = max(MIN_ZOOM, min(MAX_ZOOM, float(zoom)))
    return compute_base_scale(src_w, src_h) * z


def clamp_transform(transform: CropTransform, src_w: int, src_h: int) -> CropTransform:
    """Clamp zoom to [MIN_ZOOM, MAX_ZOOM] and center_x/y so the crop box stays strictly inside the source."""
    z = max(MIN_ZOOM, min(MAX_ZOOM, float(transform.zoom)))
    scale = compute_base_scale(src_w, src_h) * z
    vis_w = TARGET_W / scale
    vis_h = TARGET_H / scale

    half_w = vis_w / 2.0
    half_h = vis_h / 2.0

    if vis_w >= src_w:
        cx = src_w / 2.0
    else:
        cx = max(half_w, min(src_w - half_w, float(transform.center_x)))

    if vis_h >= src_h:
        cy = src_h / 2.0
    else:
        cy = max(half_h, min(src_h - half_h, float(transform.center_y)))

    return CropTransform(zoom=z, center_x=cx, center_y=cy)


def crop_box_in_source(transform: CropTransform, src_w: int, src_h: int) -> Tuple[float, float, float, float]:
    """Return floating-point (left, top, right, bottom) crop rectangle in source pixel coordinates."""
    t = clamp_transform(transform, src_w, src_h)
    scale = compute_base_scale(src_w, src_h) * t.zoom
    vis_w = TARGET_W / scale
    vis_h = TARGET_H / scale
    left = t.center_x - vis_w / 2.0
    top = t.center_y - vis_h / 2.0
    return (left, top, left + vis_w, top + vis_h)


def pan_by_output_pixels(
    transform: CropTransform,
    src_w: int,
    src_h: int,
    dx_out: float,
    dy_out: float,
) -> CropTransform:
    """Pan the image by (dx_out, dy_out) in 192x128 output pixels (positive drags image right/down)."""
    t = clamp_transform(transform, src_w, src_h)
    scale = compute_base_scale(src_w, src_h) * t.zoom
    moved = CropTransform(
        zoom=t.zoom,
        center_x=t.center_x - dx_out / scale,
        center_y=t.center_y - dy_out / scale,
    )
    return clamp_transform(moved, src_w, src_h)


def zoom_around_output_point(
    transform: CropTransform,
    src_w: int,
    src_h: int,
    new_zoom: float,
    out_x: float,
    out_y: float,
) -> CropTransform:
    """Zoom while keeping the source pixel under output coordinate (out_x, out_y) stationary."""
    t = clamp_transform(transform, src_w, src_h)
    old_scale = compute_base_scale(src_w, src_h) * t.zoom
    clamped_z = max(MIN_ZOOM, min(MAX_ZOOM, float(new_zoom)))
    new_scale = compute_base_scale(src_w, src_h) * clamped_z

    # Offset from center in output pixels
    ox = out_x - TARGET_W / 2.0
    oy = out_y - TARGET_H / 2.0

    # Source point currently under cursor
    anchor_src_x = t.center_x + ox / old_scale
    anchor_src_y = t.center_y + oy / old_scale

    # New center keeping anchor_src under the same output pixel
    new_cx = anchor_src_x - ox / new_scale
    new_cy = anchor_src_y - oy / new_scale
    return clamp_transform(CropTransform(zoom=clamped_z, center_x=new_cx, center_y=new_cy), src_w, src_h)


def load_source_image(path: Path) -> Image.Image:
    """Load any Pillow-supported image file into a clean RGB copy (compositing alpha over dark slate)."""
    with Image.open(path) as raw:
        if raw.mode in ("RGBA", "LA") or (raw.mode == "P" and "transparency" in raw.info):
            rgba = raw.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (16, 20, 26, 255))
            comp = Image.alpha_composite(bg, rgba)
            return comp.convert("RGB")
        return raw.convert("RGB")


def draw_kingpin_border_rgb(img: Image.Image, border_preset: str = "classic") -> Image.Image:
    """Draw the exact 2px Kingpin voting thumbnail border onto a 192x128 RGB image (returns new copy)."""
    out = img.copy()
    colors = BORDER_PRESETS.get(border_preset, BORDER_PRESETS["classic"])[1]
    if colors is None:
        return out
    ring0, ring1 = colors
    w, h = out.size
    draw = ImageDraw.Draw(out)
    draw.rectangle([0, 0, w - 1, h - 1], outline=ring0)
    draw.rectangle([1, 1, w - 2, h - 2], outline=ring1)
    return out


def render_thumbnail_rgb(
    source_rgb: Image.Image,
    transform: CropTransform,
    border_preset: str = "classic",
    out_size: Tuple[int, int] = (TARGET_W, TARGET_H),
    high_quality: bool = True,
) -> Image.Image:
    """Render the cropped image (and border if out_size == 192x128) at the requested resolution."""
    src_w, src_h = source_rgb.size
    box = crop_box_in_source(transform, src_w, src_h)
    resample = Image.Resampling.LANCZOS if high_quality else Image.Resampling.BILINEAR
    cropped = source_rgb.resize(out_size, resample=resample, box=box)
    if out_size == (TARGET_W, TARGET_H):
        return draw_kingpin_border_rgb(cropped, border_preset)
    return cropped


def quantize_kingpin_pcx(
    rgb_192x128: Image.Image,
    border_preset: str = "classic",
    dither: bool = True,
) -> Image.Image:
    """Quantize a 192x128 RGB thumbnail into a Kingpin-compliant 8-bit indexed image:
    - Exact 192x128 dimensions, mode 'P' (256-color VGA palette)
    - If a 2px border is enabled, exact border colors are locked at indices 0 and 1
    - Inner screenshot is adaptively quantized into indices 2..254 (or 0..254 if no border)
    - Palette slot 255 is strictly unused by any pixel and set to (255, 0, 255)
    """
    if rgb_192x128.size != (TARGET_W, TARGET_H):
        rgb_192x128 = rgb_192x128.resize((TARGET_W, TARGET_H), Image.Resampling.LANCZOS)
    if rgb_192x128.mode != "RGB":
        rgb_192x128 = rgb_192x128.convert("RGB")

    border_colors = BORDER_PRESETS.get(border_preset, BORDER_PRESETS["classic"])[1]
    dither_mode = Image.Dither.FLOYDSTEINBERG if dither else Image.Dither.NONE

    if border_colors is None:
        # Quantize whole 192x128 to at most 255 colors (indices 0..254), leaving slot 255 unused
        pal_src = rgb_192x128.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        q = rgb_192x128.quantize(palette=pal_src, dither=dither_mode)
        pal = list(q.getpalette() or [0] * 768)
        if len(pal) < 768:
            pal.extend([0] * (768 - len(pal)))
        pal[255 * 3 : 255 * 3 + 3] = list(TRANSPARENT_SLOT_RGB)
        q.putpalette(pal[:768])
        # Defensive clamp: ensure no pixel accidentally equals 255
        raw_px = bytearray(q.tobytes())
        for i, val in enumerate(raw_px):
            if val >= 255:
                raw_px[i] = 254
        out = Image.frombytes("P", (TARGET_W, TARGET_H), bytes(raw_px))
        out.putpalette(pal[:768])
        return out

    ring0_rgb, ring1_rgb = border_colors
    # Quantize inner 188x124 content to 253 adaptive colors so border indices 0 & 1 are exact
    inner_rgb = rgb_192x128.crop((2, 2, TARGET_W - 2, TARGET_H - 2))
    pal_src = inner_rgb.quantize(colors=253, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    inner_q = inner_rgb.quantize(palette=pal_src, dither=dither_mode)

    inner_pal = list(inner_q.getpalette() or [0] * 768)
    if len(inner_pal) < 253 * 3:
        inner_pal.extend([0] * (253 * 3 - len(inner_pal)))

    # Build final 256-entry palette:
    # [0] = ring0_rgb, [1] = ring1_rgb, [2..254] = 253 adaptive inner colors, [255] = (255, 0, 255)
    final_pal: list[int] = list(ring0_rgb) + list(ring1_rgb) + inner_pal[: 253 * 3] + list(TRANSPARENT_SLOT_RGB)
    assert len(final_pal) == 768

    # Shift inner pixel indices by +2 (clamped safely to 2..254)
    inner_bytes = bytes(min(254, b + 2) for b in inner_q.tobytes())
    inner_shifted = Image.frombytes("P", (TARGET_W - 4, TARGET_H - 4), inner_bytes)

    out = Image.new("P", (TARGET_W, TARGET_H), color=0)
    out.putpalette(final_pal)
    out.paste(inner_shifted, (2, 2))

    # Stamp exact 2px border rings using locked indices 0 and 1
    draw = ImageDraw.Draw(out)
    draw.rectangle([0, 0, TARGET_W - 1, TARGET_H - 1], outline=0)
    draw.rectangle([1, 1, TARGET_W - 2, TARGET_H - 2], outline=1)
    return out


def export_kingpin_pcx(
    source_rgb: Image.Image,
    transform: CropTransform,
    output_path: Path,
    border_preset: str = "classic",
    dither: bool = True,
) -> PcxValidationResult:
    """Render, quantize, atomically write a Kingpin-ready 192x128 8-bit PCX, and return its validation."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    rgb_192 = render_thumbnail_rgb(source_rgb, transform, border_preset=border_preset, high_quality=True)
    indexed = quantize_kingpin_pcx(rgb_192, border_preset=border_preset, dither=dither)

    tmp_path = output_path.with_name(output_path.name + ".tmp")
    try:
        indexed.save(tmp_path, format="PCX")
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    return validate_kingpin_pcx(output_path)
