"""Stock asset list loader (data/stock_files.txt + optional Pak0.pak)
and fast case-insensitive mod directory / mod PAK file resolution."""

from __future__ import annotations

import os
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

RETAIL_ASSET_DIRS = ("env", "textures", "sound", "models", "sprites", "pics", "players")


def normalize_rel_path(path_str: str) -> str:
    """Normalize a relative game path to clean forward-slash form with no leading slash."""
    s = path_str.replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    while "//" in s:
        s = s.replace("//", "/")
    return s


def read_pak_directory(pak_path: Path) -> Dict[str, Tuple[str, int, int]]:
    """Read a Quake II / Kingpin PACK archive directory.

    Returns mapping: lower_rel_path -> (original_rel_path, offset, length).
    """
    entries: Dict[str, Tuple[str, int, int]] = {}
    if not pak_path.is_file():
        return entries
    try:
        fsize = pak_path.stat().st_size
        if fsize < 12:
            return entries
        with pak_path.open("rb") as f:
            hdr = f.read(12)
            ident, dirofs, dirlen = struct.unpack("<4sii", hdr)
            if ident != b"PACK" or dirofs < 0 or dirlen < 0 or dirofs + dirlen > fsize:
                return entries
            f.seek(dirofs)
            raw_dir = f.read(dirlen)
        count = len(raw_dir) // 64
        for i in range(count):
            off = i * 64
            raw_name, pos, length = struct.unpack_from("<56sii", raw_dir, off)
            if pos < 0 or length < 0 or pos + length > fsize:
                continue
            name = raw_name.split(b"\x00", 1)[0].decode("latin1", errors="replace")
            norm = normalize_rel_path(name)
            if norm:
                entries[norm.lower()] = (norm, pos, length)
    except OSError:
        return {}
    return entries


def read_pak_entry_bytes(pak_path: Path, rel_path: str) -> Optional[bytes]:
    """Read a single entry's bytes from a PACK archive (case-insensitive)."""
    directory = read_pak_directory(pak_path)
    info = directory.get(normalize_rel_path(rel_path).lower())
    if not info:
        return None
    _, pos, length = info
    with pak_path.open("rb") as f:
        f.seek(pos)
        return f.read(length)


def find_pak0_in_dir(directory: Optional[Path]) -> Optional[Path]:
    """Locate pak0.pak (case-insensitive) inside a Kingpin game/mod directory."""
    if not directory or not directory.is_dir():
        return None
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.is_file() and entry.name.lower() == "pak0.pak":
                    return Path(entry.path)
    except OSError:
        return None
    return None


def find_nonstock_paks_in_dir(directory: Optional[Path]) -> List[Path]:
    """Locate additional pak*.pak archives (excluding pak0.pak) in a mod directory, sorted descending."""
    if not directory or not directory.is_dir():
        return []
    paks: List[Path] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                low = entry.name.lower()
                if low.endswith(".pak") and low != "pak0.pak":
                    paks.append(Path(entry.path))
    except OSError:
        return []
    paks.sort(key=lambda p: p.name.lower(), reverse=True)
    return paks


def get_stock_list_path() -> Optional[Path]:
    """Resolve the built-in plain-text stock file list (data/stock_files.txt)."""
    candidates: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "data" / "stock_files.txt")
    pkg_root = Path(__file__).resolve().parent.parent
    candidates.append(pkg_root / "data" / "stock_files.txt")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


@dataclass
class StockIndex:
    """Case-insensitive index of retail Kingpin 1.21 stock filenames/paths."""

    paths: Set[str] = field(default_factory=set)
    texture_stems: Set[str] = field(default_factory=set)
    sky_faces: Dict[Tuple[str, str], str] = field(default_factory=dict)
    sources: List[str] = field(default_factory=list)
    stock_list_path: Optional[Path] = None

    def _register(self, rel_lower: str) -> None:
        self.paths.add(rel_lower)
        if rel_lower.startswith("textures/"):
            rest = rel_lower[len("textures/"):]
            if rest.endswith(".tga") or rest.endswith(".wal"):
                self.texture_stems.add(rest[:-4])
        elif rel_lower.startswith("env/"):
            rest = rel_lower[len("env/"):]
            if rest.endswith(".tga") or rest.endswith(".pcx"):
                stem = rest[:-4]
                for face in ("winrefl", "bk", "dn", "ft", "lf", "rt", "up"):
                    if stem.endswith(face) and len(stem) > len(face):
                        sky = stem[:-len(face)]
                        key = (sky, face)
                        if key not in self.sky_faces or rel_lower.endswith(".tga"):
                            self.sky_faces[key] = rel_lower
                        break

    def is_stock(self, rel_path: str) -> bool:
        return normalize_rel_path(rel_path).lower() in self.paths

    def is_stock_texture_stem(self, tex_stem: str) -> Optional[str]:
        """Return canonical stock texture path if this texture stem belongs to retail Kingpin."""
        stem = normalize_rel_path(tex_stem).lower()
        if stem.startswith("textures/"):
            stem = stem[len("textures/"):]
        if stem.endswith(".tga") or stem.endswith(".wal"):
            stem = stem[:-4]
        if stem not in self.texture_stems:
            return None
        tga = f"textures/{stem}.tga"
        if tga in self.paths:
            return tga
        return f"textures/{stem}.wal"

    def get_stock_sky_face(self, sky: str, face: str) -> Optional[str]:
        return self.sky_faces.get((sky.lower(), face.lower()))

    @property
    def summary_text(self) -> str:
        if not self.sources:
            return f"{len(self.paths):,} stock entries"
        return f"{len(self.paths):,} stock paths ({' + '.join(self.sources)})"


_STOCK_CACHE: Dict[Tuple[str, str], StockIndex] = {}


def clear_stock_cache() -> None:
    _STOCK_CACHE.clear()


def build_stock_index(
    mod_dir: Optional[Path] = None,
    stock_list_file: Optional[Path] = None,
    force_reload: bool = False,
) -> StockIndex:
    """Build (or return cached) StockIndex from data/stock_files.txt (+ local Pak0.pak if present)."""
    list_path = (stock_list_file or get_stock_list_path())
    list_resolved = list_path.resolve() if list_path and list_path.is_file() else None
    mod_pak0 = find_pak0_in_dir(mod_dir)
    if mod_pak0:
        mod_pak0 = mod_pak0.resolve()

    cache_key = (
        str(list_resolved).lower() if list_resolved else "",
        str(mod_pak0).lower() if mod_pak0 else "",
    )
    if not force_reload and cache_key in _STOCK_CACHE:
        return _STOCK_CACHE[cache_key]

    idx = StockIndex(stock_list_path=list_resolved)

    # 1. Load plain-text stock file list (data/stock_files.txt)
    if list_resolved is not None:
        try:
            count = 0
            for raw_line in list_resolved.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                norm = normalize_rel_path(line).lower()
                if norm:
                    idx._register(norm)
                    count += 1
            idx.sources.append(f"{list_resolved.name} [{count:,}]")
        except OSError:
            pass

    # 2. Also include Pak0.pak inside the map's mod folder if present (fast header read)
    if mod_pak0 is not None:
        before = len(idx.paths)
        for rel_lower in read_pak_directory(mod_pak0):
            top = rel_lower.split("/", 1)[0]
            if top in RETAIL_ASSET_DIRS:
                idx._register(rel_lower)
        added = len(idx.paths) - before
        if added > 0:
            idx.sources.append(f"Pak0.pak [+{added}]")

    _STOCK_CACHE[cache_key] = idx
    return idx


@dataclass
class ResolvedFile:
    """Result of resolving a relative game path inside a mod directory or mod PAK."""

    rel_path: str  # Exact on-disk (or PAK) casing, forward slashes
    size_bytes: int
    disk_path: Optional[Path] = None
    pak_source: Optional[Tuple[Path, str]] = None

    def read_bytes(self) -> bytes:
        if self.disk_path is not None:
            return self.disk_path.read_bytes()
        if self.pak_source is not None:
            data = read_pak_entry_bytes(self.pak_source[0], self.pak_source[1])
            if data is not None:
                return data
        raise FileNotFoundError(f"Could not read resolved asset: {self.rel_path}")


class ModFileResolver:
    """Fast on-demand case-insensitive resolver for a Kingpin mod directory + non-stock PAKs."""

    def __init__(self, mod_dir: Path, include_mod_paks: bool = True) -> None:
        self.mod_dir = mod_dir
        self._dir_cache: Dict[Path, Dict[str, Tuple[str, bool, int]]] = {}
        self._pak_indices: List[Tuple[Path, Dict[str, Tuple[str, int, int]]]] = []
        if include_mod_paks and mod_dir.is_dir():
            for pak in find_nonstock_paks_in_dir(mod_dir):
                entries = read_pak_directory(pak)
                if entries:
                    self._pak_indices.append((pak, entries))

    def _scan_dir(self, directory: Path) -> Dict[str, Tuple[str, bool, int]]:
        cached = self._dir_cache.get(directory)
        if cached is not None:
            return cached
        mapping: Dict[str, Tuple[str, bool, int]] = {}
        if directory.is_dir():
            try:
                with os.scandir(directory) as it:
                    for entry in it:
                        try:
                            is_file = entry.is_file()
                            size = entry.stat().st_size if is_file else 0
                        except OSError:
                            continue
                        mapping[entry.name.lower()] = (entry.name, is_file, size)
            except OSError:
                pass
        self._dir_cache[directory] = mapping
        return mapping

    def resolve_loose(self, rel_path: str) -> Optional[ResolvedFile]:
        """Resolve a relative path against loose files in mod_dir (case-insensitive)."""
        norm = normalize_rel_path(rel_path)
        if not norm:
            return None
        parts = [p for p in norm.split("/") if p and p != "."]
        if any(p == ".." for p in parts):
            return None

        cur = self.mod_dir
        actual_parts: List[str] = []
        last_idx = len(parts) - 1
        for i, part in enumerate(parts):
            entries = self._scan_dir(cur)
            hit = entries.get(part.lower())
            if hit is None:
                return None
            actual_name, is_file, size = hit
            if i < last_idx:
                if is_file:
                    return None
                cur = cur / actual_name
                actual_parts.append(actual_name)
            else:
                if not is_file:
                    return None
                actual_parts.append(actual_name)
                return ResolvedFile(
                    rel_path="/".join(actual_parts),
                    size_bytes=size,
                    disk_path=cur / actual_name,
                )
        return None

    def resolve(self, rel_path: str) -> Optional[ResolvedFile]:
        """Resolve loose file first, then fall back to non-stock mod pak*.pak archives."""
        loose = self.resolve_loose(rel_path)
        if loose is not None:
            return loose
        key = normalize_rel_path(rel_path).lower()
        for pak_path, entries in self._pak_indices:
            hit = entries.get(key)
            if hit is not None:
                orig_name, _pos, length = hit
                return ResolvedFile(
                    rel_path=orig_name,
                    size_bytes=length,
                    pak_source=(pak_path, orig_name),
                )
        return None
