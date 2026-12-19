"""Kingpin voting thumbnail (.pcx) validation and safe Pillow preview rendering."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image


@dataclass
class PcxValidationResult:
    path: Path
    exists: bool = False
    is_valid_pcx: bool = False
    width: int = 0
    height: int = 0
    bpp: int = 0
    planes: int = 0
    version: int = 0
    has_vga_palette: bool = False
    palette_255_rgb: Optional[Tuple[int, int, int]] = None
    index_255_pixels: int = 0
    min_index: int = 0
    max_index: int = 0
    severity: str = "error"  # "ok", "warn", "error"
    badge_text: str = ""
    details: List[str] = field(default_factory=list)

    @property
    def is_kingpin_ready(self) -> bool:
        return self.severity == "ok"


def validate_kingpin_pcx(path: Path) -> PcxValidationResult:
    """Validate a Kingpin voting thumbnail .pcx against all standard requirements:
    - Valid PCX header (manufacturer 0x0A, 8-bit indexed, 1 plane, 256-color VGA palette)
    - Exact 192x128 dimensions
    - Palette slot 255 (transparent index in Kingpin UI) unused by image pixels
    """
    res = PcxValidationResult(path=path)
    if not path.is_file():
        res.badge_text = "MISSING FILE"
        res.details.append(f"File not found: {path}")
        return res

    res.exists = True
    try:
        raw = path.read_bytes()
    except OSError as exc:
        res.badge_text = "UNREADABLE"
        res.details.append(f"Could not read file: {exc}")
        return res

    if len(raw) < 128:
        res.badge_text = "ERR: Invalid PCX (<128 B)"
        res.details.append("File is smaller than a 128-byte PCX header.")
        return res

    manuf, version, encoding, bpp, xmin, ymin, xmax, ymax = struct.unpack_from("<BBBBHHHH", raw, 0)
    planes = raw[65]
    width = xmax - xmin + 1
    height = ymax - ymin + 1

    res.version = version
    res.bpp = bpp
    res.planes = planes
    res.width = width
    res.height = height

    if manuf != 0x0A or width <= 0 or height <= 0:
        res.badge_text = "ERR: Not a valid PCX"
        res.details.append(f"Bad PCX signature (0x{manuf:02X}) or invalid dimensions ({width}x{height}).")
        return res

    res.is_valid_pcx = True
    has_vga_pal = len(raw) >= 128 + 769 and raw[-769] == 0x0C
    res.has_vga_palette = has_vga_pal
    if has_vga_pal:
        res.palette_255_rgb = (raw[-3], raw[-2], raw[-1])

    errors: List[str] = []
    warnings: List[str] = []

    is_8bit_indexed = (bpp == 8 and planes == 1 and has_vga_pal)
    if is_8bit_indexed:
        res.details.append("Format: 8-bit indexed PCX with 256-color VGA palette [OK]")
    else:
        errors.append(f"Format is {bpp}-bit / {planes} plane(s), VGA palette={'yes' if has_vga_pal else 'no'} (need 8-bit indexed)")
        res.details.append(errors[-1])

    if width == 192 and height == 128:
        res.details.append("Dimensions: 192x128 [OK]")
    else:
        warnings.append(f"{width}x{height} (expected 192x128)")
        res.details.append(f"Dimensions: {width}x{height} — Kingpin voting UI expects 192x128.")

    if encoding != 1:
        warnings.append(f"uncompressed encoding={encoding}")
        res.details.append(f"PCX encoding byte is {encoding} (standard RLE is 1).")

    # Inspect decoded pixel indices via Pillow
    if is_8bit_indexed:
        try:
            with Image.open(path) as im:
                if im.mode == "P":
                    hist = im.histogram()
                    idx255 = hist[255] if len(hist) > 255 else 0
                    res.index_255_pixels = idx255
                    nonzero = [i for i, c in enumerate(hist[:256]) if c > 0]
                    if nonzero:
                        res.min_index = nonzero[0]
                        res.max_index = nonzero[-1]
                    pal_hex = (
                        f"#{res.palette_255_rgb[0]:02X}{res.palette_255_rgb[1]:02X}{res.palette_255_rgb[2]:02X}"
                        if res.palette_255_rgb
                        else "N/A"
                    )
                    if idx255 == 0:
                        res.details.append(f"Palette slot 255 ({pal_hex}): 0 pixels used (transparent slot clean) [OK]")
                    else:
                        warnings.append(f"{idx255} px use slot 255")
                        res.details.append(
                            f"Palette slot 255 ({pal_hex}): used by {idx255} pixel(s) — renders transparent/holes in Kingpin!"
                        )
                else:
                    warnings.append(f"decoded as {im.mode}, not indexed P")
                    res.details.append(f"Pillow decoded mode '{im.mode}' instead of indexed 'P'.")
        except Exception as exc:
            errors.append(f"decode error: {exc}")
            res.details.append(f"Failed to decode PCX pixels: {exc}")

    if errors:
        res.severity = "error"
        res.badge_text = "ERR: " + " | ".join(errors)
    elif warnings:
        res.severity = "warn"
        res.badge_text = f"WARN: {width}x{height} • " + " | ".join(warnings)
    else:
        res.severity = "ok"
        res.badge_text = "OK: 192x128 • 8-bit IDX • slot 255 unused"

    return res


def load_pcx_rgba(path: Path) -> Optional[Tuple[int, int, bytes]]:
    """Decode a PCX image via Pillow into raw RGBA bytes (width, height, bytes) for Qt preview."""
    try:
        with Image.open(path) as im:
            rgba = im.convert("RGBA")
            return (rgba.width, rgba.height, rgba.tobytes("raw", "RGBA"))
    except Exception:
        return None
