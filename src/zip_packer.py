"""Clean, duplicate-free, forward-slash-normalized ZIP builder for single and multi-map Kingpin releases."""

from __future__ import annotations

import os
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Set, Tuple

from .stock_index import normalize_rel_path, read_pak_entry_bytes


@dataclass
class PackItem:
    """One file to pack into a release archive."""

    rel_path_in_mod: str  # Relative path inside <mod>/, e.g. 'textures/stackedwater/water_flow.tga'
    disk_path: Optional[Path] = None
    pak_source: Optional[Tuple[Path, str]] = None
    category: str = ""
    mod_prefix: Optional[str] = None  # Overrides default mod_prefix when combining multi-mod packs
    size_bytes: Optional[int] = None


@dataclass
class PackResult:
    output_zip: Path
    file_count: int
    uncompressed_bytes: int
    compressed_bytes: int
    entries: List[str] = field(default_factory=list)
    duplicates_skipped: List[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


def sanitize_mod_prefix(mod_name: str) -> str:
    """Normalize the top-level mod folder prefix inside the ZIP (default 'main')."""
    cleaned = normalize_rel_path(mod_name).strip("/")
    if not cleaned or any(part == ".." for part in cleaned.split("/")):
        return "main"
    return cleaned


def build_zip_arcname(mod_prefix: str, rel_path_in_mod: str) -> str:
    """Build a normalized, safe forward-slash archive path '<mod>/<rel_path>'."""
    prefix = sanitize_mod_prefix(mod_prefix)
    rel = normalize_rel_path(rel_path_in_mod)
    if not rel:
        raise ValueError("Empty archive relative path.")
    parts = [p for p in rel.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe archive relative path: {rel_path_in_mod!r}")
    return f"{prefix}/{'/'.join(parts)}"


def _item_size_bytes(item: PackItem) -> int:
    if item.size_bytes is not None:
        return item.size_bytes
    if item.disk_path is not None and item.disk_path.is_file():
        return item.disk_path.stat().st_size
    return 0


def dedupe_pack_items(
    items: Sequence[PackItem],
    default_mod_prefix: str = "main",
) -> Tuple[List[Tuple[str, PackItem]], List[str], int]:
    """Deduplicate PackItems strictly case-insensitively by normalized archive path.

    Returns (unique_plan, duplicates_skipped, total_uncompressed_bytes).
    Shared by both live UI counters and create_map_zip() so counts always match 100%.
    """
    seen_lower: Set[str] = set()
    plan: List[Tuple[str, PackItem]] = []
    duplicates: List[str] = []
    total_bytes = 0

    for item in items:
        prefix = item.mod_prefix or default_mod_prefix
        arcname = build_zip_arcname(prefix, item.rel_path_in_mod)
        key = arcname.lower()
        if key in seen_lower:
            duplicates.append(arcname)
            continue
        seen_lower.add(key)
        plan.append((arcname, item))
        total_bytes += _item_size_bytes(item)

    return plan, duplicates, total_bytes


def create_map_zip(
    output_zip: Path,
    mod_prefix: str,
    items: Sequence[PackItem],
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> PackResult:
    """Write a Kingpin-ready ZIP archive atomically with zero duplicate paths and '/' separators."""
    t0 = time.perf_counter()
    output_zip = Path(output_zip)
    output_zip.parent.mkdir(parents=True, exist_ok=True)

    plan, duplicates, _est_bytes = dedupe_pack_items(items, default_mod_prefix=mod_prefix)
    for arcname, item in plan:
        if item.disk_path is not None:
            if not item.disk_path.is_file():
                raise FileNotFoundError(f"Cannot pack missing file: {item.disk_path}")
        elif item.pak_source is None:
            raise ValueError(f"PackItem has neither disk_path nor pak_source: {arcname}")

    if not plan:
        raise ValueError("No files selected to pack into the ZIP archive.")

    tmp_zip = output_zip.with_name(output_zip.name + ".tmp")
    written_entries: List[str] = []
    uncompressed_total = 0
    total = len(plan)

    try:
        with zipfile.ZipFile(tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for idx, (arcname, item) in enumerate(plan, 1):
                if item.disk_path is not None:
                    uncompressed_total += item.disk_path.stat().st_size
                    zf.write(item.disk_path, arcname=arcname)
                else:
                    assert item.pak_source is not None
                    raw = read_pak_entry_bytes(item.pak_source[0], item.pak_source[1])
                    if raw is None:
                        raise FileNotFoundError(
                            f"Missing entry {item.pak_source[1]!r} inside {item.pak_source[0]}"
                        )
                    uncompressed_total += len(raw)
                    zf.writestr(arcname, raw)
                written_entries.append(arcname)
                if progress_cb is not None:
                    progress_cb(idx, total, arcname)

        os.replace(tmp_zip, output_zip)
    except Exception:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass
        raise

    compressed_total = output_zip.stat().st_size
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return PackResult(
        output_zip=output_zip,
        file_count=len(written_entries),
        uncompressed_bytes=uncompressed_total,
        compressed_bytes=compressed_total,
        entries=written_entries,
        duplicates_skipped=duplicates,
        elapsed_ms=elapsed_ms,
    )
