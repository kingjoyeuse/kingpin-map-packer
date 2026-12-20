"""Kingpin IBSP/QBSP v38 dependency scanner.

Parses:
- BSP header (IBSP v38 & KPX QBSP v38)
- LUMP_TEXINFO (world/brush textures: .tga / .wal / .tga+.wal variants)
- LUMP_ENTITIES (worldspawn sky -> env/<sky>{bk,dn,ft,lf,rt,up,winrefl}.{tga,pcx};
  noise/sound -> sound/... with default .wav; model/model2/skin -> models/... & sprites/...)
- Recursive binary skin/frame extraction from custom .mdx (IDPX v4), .md2 (IDP2 v8),
  and .sp2 (IDS2 v2) files
- Companion LightPaint .pnt, auto-detected release files (.pcx, .txt, .map),
  auto-detected companion extras (.cfg, .nav, .loc), and pre-flight release hygiene warnings.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .stock_index import (
    ModFileResolver,
    ResolvedFile,
    StockIndex,
    build_stock_index,
    find_pak0_in_dir,
    normalize_rel_path,
    read_pak_directory,
)

HEADER_LUMPS = 19
LUMP_ENTITIES = 0
LUMP_TEXINFO = 5
LUMP_FACES = 6

SURF_SKY = 0x00000004
SURF_NODRAW = 0x00000080
SURF_HINT = 0x00000100
SURF_SKIP = 0x00000200
SURF_WNDW33 = 0x00004000
SURF_WNDW66 = 0x00008000

SKY_MAIN_FACES = ("bk", "dn", "ft", "lf", "rt", "up")
SOUND_ENTITY_KEYS = ("noise", "sound", "sound1", "sound2")
MODEL_ENTITY_KEYS = ("model", "model2")
SKIN_EXTENSIONS = (".tga", ".pcx", ".wal")

COMPILER_TEX_NAMES = {
    "clip",
    "nodraw",
    "skip",
    "hint",
    "hintskip",
    "origin",
    "trigger",
    "common/clip",
    "common/nodraw",
    "common/skip",
    "common/hint",
    "common/hintskip",
    "common/origin",
    "common/trigger",
    "common/0_clip",
    "common/0_clip_mon",
    "common/0_hint",
    "common/0_origin",
    "common/0_skip",
    "common/0_trigger",
    "common/0_sky1",
    "e1u1/clip",
    "e1u1/trigger",
    "e1u1/skip",
    "e1u1/hint",
}


@dataclass
class AssetEntry:
    """One resolved, missing, or skipped-stock dependency of a Kingpin BSP."""

    rel_path: str
    category: str  # BSP, Texture, Skybox, Sound, Model, Model Skin, Sprite, LightPaint
    status: str  # "custom", "missing", "stock", "compiler"
    included: bool
    size_bytes: int = 0
    disk_path: Optional[Path] = None
    pak_source: Optional[Tuple[Path, str]] = None
    reasons: List[str] = field(default_factory=list)
    is_companion_wal: bool = False
    is_locked: bool = False
    warnings: List[str] = field(default_factory=list)
    bsp_tex_ref: str = ""  # Original uppercase/spaced LUMP_TEXINFO spelling when flagged

    @property
    def source_label(self) -> str:
        if self.status == "missing":
            return "NOT FOUND"
        if self.status == "stock":
            return "STOCK RETAIL"
        if self.status == "compiler":
            return "COMPILER ONLY"
        if self.pak_source is not None:
            return f"PAK: {self.pak_source[0].name}"
        if self.disk_path is not None:
            return "LOOSE FILE"
        return ""


@dataclass
class AutoReleaseFiles:
    pcx_path: Optional[Path] = None
    txt_path: Optional[Path] = None
    map_path: Optional[Path] = None
    extra_companions: List[Tuple[Path, str]] = field(default_factory=list)  # (disk_path, rel_path_in_mod)


@dataclass
class ScanResult:
    bsp_path: Path
    map_name: str
    bsp_magic: str
    bsp_version: int
    bsp_size: int
    worldspawn_message: str
    sky_name: str
    entity_count: int
    texinfo_count: int
    unique_texture_count: int
    face_count: int
    uses_wndw: bool
    mod_dir: Path
    mod_name: str
    in_maps_folder: bool
    stock_index: StockIndex
    custom_assets: List[AssetEntry] = field(default_factory=list)
    stock_assets: List[AssetEntry] = field(default_factory=list)
    compiler_assets: List[AssetEntry] = field(default_factory=list)
    auto_release: AutoReleaseFiles = field(default_factory=AutoReleaseFiles)
    map_warnings: List[str] = field(default_factory=list)
    tb_key_entities: int = 0
    uppercase_tex_names: List[str] = field(default_factory=list)
    log_lines: List[str] = field(default_factory=list)
    elapsed_ms: float = 0.0

    @property
    def missing_count(self) -> int:
        return sum(1 for a in self.custom_assets if a.status == "missing")

    @property
    def found_custom_count(self) -> int:
        return sum(1 for a in self.custom_assets if a.status == "custom")


def detect_mod_dir_and_name(bsp_path: Path) -> Tuple[Path, str, bool]:
    """Infer the Kingpin mod directory, folder name, and whether the BSP lives inside a maps/ folder.

    Example: C:\\Games\\kingpin2\\main\\maps\\team_stackedwater.bsp -> (C:\\Games\\kingpin2\\main, 'main', True)
    """
    parent = bsp_path.parent
    if parent.name.lower() == "maps" and parent.parent != parent:
        mod_dir = parent.parent
        mod_name = mod_dir.name or "main"
        return mod_dir, mod_name, True
    return parent, "main", False


def parse_entity_lump(ent_text: str) -> List[Dict[str, str]]:
    """Robust Quake II / Kingpin entity lump tokenizer."""
    entities: List[Dict[str, str]] = []
    n = len(ent_text)
    i = 0

    def skip_ws_and_comments(pos: int) -> int:
        while pos < n:
            ch = ent_text[pos]
            if ch in " \t\r\n\x00":
                pos += 1
            elif ch == "/" and pos + 1 < n and ent_text[pos + 1] == "/":
                pos += 2
                while pos < n and ent_text[pos] not in "\r\n":
                    pos += 1
            else:
                break
        return pos

    def read_token(pos: int) -> Tuple[Optional[str], int]:
        pos = skip_ws_and_comments(pos)
        if pos >= n:
            return None, pos
        ch = ent_text[pos]
        if ch in "{}":
            return ch, pos + 1
        if ch == '"':
            pos += 1
            start = pos
            while pos < n and ent_text[pos] != '"':
                pos += 1
            tok = ent_text[start:pos]
            if pos < n and ent_text[pos] == '"':
                pos += 1
            return tok, pos
        start = pos
        while pos < n and ent_text[pos] not in ' \t\r\n{}"':
            pos += 1
        return ent_text[start:pos], pos

    cur: Optional[Dict[str, str]] = None
    while True:
        tok, i = read_token(i)
        if tok is None:
            break
        if tok == "{":
            cur = {}
        elif tok == "}":
            if cur is not None:
                entities.append(cur)
                cur = None
        elif cur is not None:
            val, i = read_token(i)
            if val is None or val == "}":
                if cur is not None:
                    entities.append(cur)
                    cur = None
                if val is None:
                    break
            else:
                cur[tok] = val
    return entities


def extract_model_asset_refs(data: bytes, model_rel_path: str) -> Tuple[str, List[str]]:
    """Extract embedded skin/frame texture paths from a Kingpin .mdx, .md2, or .sp2 binary."""
    if len(data) < 12:
        return ("unknown", [])
    ident = data[:4]
    version = struct.unpack_from("<i", data, 4)[0]
    refs: List[str] = []

    if ident == b"IDPX" and version == 4:
        if len(data) < 92:
            return ("MDX v4 (truncated)", [])
        ints = struct.unpack_from("<23i", data, 0)
        num_skins = ints[5]
        ofs_skins = ints[13]
        if 0 < num_skins <= 512 and 0 <= ofs_skins and ofs_skins + num_skins * 64 <= len(data):
            for idx in range(num_skins):
                chunk = data[ofs_skins + idx * 64 : ofs_skins + (idx + 1) * 64]
                s = chunk.split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
                if s:
                    refs.append(s)
        return ("MDX v4", refs)

    if ident == b"IDP2" and version == 8:
        if len(data) < 68:
            return ("MD2 v8 (truncated)", [])
        ints = struct.unpack_from("<17i", data, 0)
        num_skins = ints[5]
        ofs_skins = ints[11]
        if 0 < num_skins <= 512 and 0 <= ofs_skins and ofs_skins + num_skins * 64 <= len(data):
            for idx in range(num_skins):
                chunk = data[ofs_skins + idx * 64 : ofs_skins + (idx + 1) * 64]
                s = chunk.split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
                if s:
                    refs.append(s)
        return ("MD2 v8", refs)

    if ident == b"IDS2" and version == 2:
        num_frames = struct.unpack_from("<i", data, 8)[0]
        if 0 < num_frames <= 1024 and 12 + num_frames * 80 <= len(data):
            for idx in range(num_frames):
                off = 12 + idx * 80
                chunk = data[off + 16 : off + 80]
                s = chunk.split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
                if s:
                    refs.append(s)
        return ("SP2 v2", refs)

    return (f"{ident!r} v{version}", [])


def _is_pure_number(val: str) -> bool:
    s = val.strip()
    if not s:
        return False
    if s[0] in "+-":
        s = s[1:]
    return s.replace(".", "", 1).isdigit()


def _looks_like_skin_path(val: str) -> bool:
    s = val.strip()
    if not s or _is_pure_number(s):
        return False
    low = s.lower()
    if "/" in s or "\\" in s:
        return True
    return low.endswith(SKIN_EXTENSIONS)


def _auto_detect_release_files(resolver: ModFileResolver, map_name: str, bsp_path: Path) -> AutoReleaseFiles:
    out = AutoReleaseFiles()

    # 1. Voting thumbnail: pics/<mapname>.pcx
    pcx = resolver.resolve_loose(f"pics/{map_name}.pcx")
    if pcx and pcx.disk_path:
        out.pcx_path = pcx.disk_path

    # 2. Readme: txt/<mapname>.txt (fallback: maps/<mapname>.txt)
    txt = resolver.resolve_loose(f"txt/{map_name}.txt") or resolver.resolve_loose(f"maps/{map_name}.txt")
    if txt and txt.disk_path:
        out.txt_path = txt.disk_path

    # 3. Source .map: next to .bsp first, then maps/<mapname>.map, then maps/tb_source/<mapname>.map
    sibling_map = bsp_path.with_suffix(".map")
    if sibling_map.is_file():
        out.map_path = sibling_map
    else:
        m = resolver.resolve_loose(f"maps/{map_name}.map") or resolver.resolve_loose(f"maps/tb_source/{map_name}.map")
        if m and m.disk_path:
            out.map_path = m.disk_path

    # 4. Optional companion distribution extras: .cfg, .nav, .loc
    seen_extra: Set[str] = set()
    for rel_cand in (
        f"maps/{map_name}.cfg",
        f"navdata/{map_name}.nav",
        f"nav/{map_name}.nav",
        f"maps/{map_name}.loc",
        f"locs/{map_name}.loc",
    ):
        hit = resolver.resolve_loose(rel_cand)
        if hit and hit.disk_path and hit.rel_path.lower() not in seen_extra:
            seen_extra.add(hit.rel_path.lower())
            out.extra_companions.append((hit.disk_path, hit.rel_path))

    return out


def scan_bsp(
    bsp_path: Path,
    mod_dir: Optional[Path] = None,
    mod_name: Optional[str] = None,
    stock_list_file: Optional[Path] = None,
) -> ScanResult:
    """Scan a Kingpin IBSP/QBSP v38 file and classify every dependency against data/stock_files.txt."""
    t0 = time.perf_counter()
    bsp_path = Path(bsp_path)
    if not bsp_path.is_file():
        raise FileNotFoundError(f"BSP file not found: {bsp_path}")

    detected_dir, detected_name, in_maps = detect_mod_dir_and_name(bsp_path)
    effective_mod_dir = Path(mod_dir) if mod_dir else detected_dir
    effective_mod_name = (mod_name.strip() if mod_name else "") or (
        effective_mod_dir.name if mod_dir and effective_mod_dir.name else detected_name
    )

    stock_idx = build_stock_index(mod_dir=effective_mod_dir, stock_list_file=stock_list_file)
    resolver = ModFileResolver(effective_mod_dir, include_mod_paks=True)
    mod_pak0_path = find_pak0_in_dir(effective_mod_dir)
    mod_pak0_dir = read_pak_directory(mod_pak0_path) if mod_pak0_path else {}

    fsize = bsp_path.stat().st_size
    if fsize < 8 + HEADER_LUMPS * 8:
        raise ValueError(f"BSP file is too small ({fsize} bytes) to contain a valid header.")

    with bsp_path.open("rb") as f:
        hdr = f.read(8 + HEADER_LUMPS * 8)
        magic_bytes = hdr[:4]
        version = struct.unpack_from("<i", hdr, 4)[0]
        if magic_bytes not in (b"IBSP", b"QBSP") or version != 38:
            raise ValueError(
                f"Unsupported BSP format: {magic_bytes!r} v{version} (expected Kingpin IBSP or QBSP v38)."
            )
        lumps = [struct.unpack_from("<ii", hdr, 8 + i * 8) for i in range(HEADER_LUMPS)]
        for i, (off, length) in enumerate(lumps):
            if off < 0 or length < 0 or off + length > fsize:
                raise ValueError(f"Corrupt BSP lump #{i}: offset={off}, length={length}, file_size={fsize}.")

        ent_off, ent_len = lumps[LUMP_ENTITIES]
        f.seek(ent_off)
        ent_text = f.read(ent_len).split(b"\x00", 1)[0].decode("latin1", errors="replace")

        tex_off, tex_len = lumps[LUMP_TEXINFO]
        f.seek(tex_off)
        tex_raw = f.read(tex_len)

        face_off, face_len = lumps[LUMP_FACES]
        face_elem = 28 if magic_bytes == b"QBSP" else 20
        face_count = face_len // face_elem if face_elem else 0

    entities = parse_entity_lump(ent_text)
    worldspawn: Dict[str, str] = {}
    for ent in entities:
        if ent.get("classname", "").lower() == "worldspawn":
            worldspawn = ent
            break

    sky_name = worldspawn.get("sky", "").strip() or "sr"
    ws_message = worldspawn.get("message", "").replace("\\n", " — ").strip()
    map_name = bsp_path.stem

    log: List[str] = [
        f"Loaded {bsp_path.name} ({magic_bytes.decode()} v{version}, {fsize:,} bytes)",
        f"Auto-detected mod folder: {effective_mod_dir}  ->  ZIP root: {effective_mod_name}/",
        f"Stock filter: {stock_idx.summary_text}",
    ]

    custom_map: Dict[str, AssetEntry] = {}
    stock_map: Dict[str, AssetEntry] = {}
    compiler_map: Dict[str, AssetEntry] = {}
    map_warnings: List[str] = []

    def add_custom(
        rel_path: str,
        category: str,
        resolved: Optional[ResolvedFile],
        reason: str,
        is_companion_wal: bool = False,
        is_locked: bool = False,
        bsp_tex_ref: str = "",
    ) -> AssetEntry:
        norm = normalize_rel_path(rel_path)
        key = norm.lower()
        existing = custom_map.get(key)
        if existing is not None:
            if reason and reason not in existing.reasons:
                existing.reasons.append(reason)
            if bsp_tex_ref and not existing.bsp_tex_ref:
                existing.bsp_tex_ref = bsp_tex_ref
            return existing
        warnings: List[str] = []
        if category == "Texture" and (
            any(c.isupper() for c in norm)
            or " " in norm
            or any(c.isupper() for c in bsp_tex_ref)
            or " " in bsp_tex_ref
        ):
            warnings.append(
                f"Uppercase/spaces in BSP texture name '{bsp_tex_ref or norm}' (risk of MAX_GLTEXTURES kick on stock 1.21)"
            )
        if resolved is not None:
            entry = AssetEntry(
                rel_path=resolved.rel_path,
                category=category,
                status="custom",
                included=True,
                size_bytes=resolved.size_bytes,
                disk_path=resolved.disk_path,
                pak_source=resolved.pak_source,
                reasons=[reason] if reason else [],
                is_companion_wal=is_companion_wal,
                is_locked=is_locked,
                warnings=warnings,
                bsp_tex_ref=bsp_tex_ref,
            )
        else:
            entry = AssetEntry(
                rel_path=norm,
                category=category,
                status="missing",
                included=False,
                size_bytes=0,
                reasons=[reason] if reason else [],
                is_companion_wal=is_companion_wal,
                is_locked=is_locked,
                warnings=warnings,
                bsp_tex_ref=bsp_tex_ref,
            )
        custom_map[key] = entry
        return entry

    def add_stock(
        rel_path: str,
        category: str,
        reason: str,
        bsp_tex_ref: str = "",
    ) -> AssetEntry:
        norm = normalize_rel_path(rel_path)
        key = norm.lower()
        existing = stock_map.get(key)
        if existing is not None:
            if reason and reason not in existing.reasons:
                existing.reasons.append(reason)
            if bsp_tex_ref and not existing.bsp_tex_ref:
                existing.bsp_tex_ref = bsp_tex_ref
                if not existing.warnings:
                    existing.warnings.append(
                        f"Uppercase/spaces in BSP texture name '{bsp_tex_ref}' (risk of MAX_GLTEXTURES kick on stock 1.21)"
                    )
            return existing
        resolved = resolver.resolve(norm)
        if resolved is None and mod_pak0_path is not None:
            hit = mod_pak0_dir.get(key)
            if hit is not None:
                orig_name, _pos, length = hit
                resolved = ResolvedFile(
                    rel_path=orig_name,
                    size_bytes=length,
                    pak_source=(mod_pak0_path, orig_name),
                )
        warnings: List[str] = []
        if bsp_tex_ref and (any(c.isupper() for c in bsp_tex_ref) or " " in bsp_tex_ref):
            warnings.append(
                f"Uppercase/spaces in BSP texture name '{bsp_tex_ref}' (risk of MAX_GLTEXTURES kick on stock 1.21)"
            )
        entry = AssetEntry(
            rel_path=resolved.rel_path if resolved else norm,
            category=category,
            status="stock",
            included=False,
            size_bytes=resolved.size_bytes if resolved else 0,
            disk_path=resolved.disk_path if resolved else None,
            pak_source=resolved.pak_source if resolved else None,
            reasons=[reason] if reason else [],
            warnings=warnings,
            bsp_tex_ref=bsp_tex_ref,
        )
        stock_map[key] = entry
        return entry

    def add_compiler(rel_path: str, reason: str) -> None:
        norm = normalize_rel_path(rel_path)
        key = norm.lower()
        existing = compiler_map.get(key)
        if existing is not None:
            if reason and reason not in existing.reasons:
                existing.reasons.append(reason)
            return
        compiler_map[key] = AssetEntry(
            rel_path=norm,
            category="Texture",
            status="compiler",
            included=False,
            reasons=[reason] if reason else [],
        )

    # 1. Always include the BSP itself (locked)
    bsp_resolved = ResolvedFile(rel_path=f"maps/{bsp_path.name}", size_bytes=fsize, disk_path=bsp_path)
    add_custom(f"maps/{bsp_path.name}", "BSP", bsp_resolved, "Target compiled map", is_locked=True)

    # Companion LightPaint .pnt file if present
    pnt_file = bsp_path.with_suffix(".pnt")
    if pnt_file.is_file():
        pnt_res = ResolvedFile(
            rel_path=f"maps/{pnt_file.name}",
            size_bytes=pnt_file.stat().st_size,
            disk_path=pnt_file,
        )
        add_custom(f"maps/{pnt_file.name}", "LightPaint", pnt_res, "Companion LightPaint file next to BSP")

    # 2. Parse LUMP_TEXINFO
    tex_flags_by_lower: Dict[str, Tuple[str, Set[int]]] = {}
    bad_tex_names_set: Set[str] = set()
    texinfo_count = len(tex_raw) // 76
    uses_wndw = False
    for off in range(0, texinfo_count * 76, 76):
        flags = struct.unpack_from("<I", tex_raw, off + 32)[0]
        raw_name = tex_raw[off + 40 : off + 72].split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
        if not raw_name:
            continue
        if flags & (SURF_WNDW33 | SURF_WNDW66):
            uses_wndw = True
        norm_name = normalize_rel_path(raw_name)
        if any(c.isupper() for c in norm_name) or " " in norm_name:
            bad_tex_names_set.add(norm_name)
        low = norm_name.lower()
        if low not in tex_flags_by_lower:
            tex_flags_by_lower[low] = (norm_name, {flags})
        else:
            prev_name, prev_flags = tex_flags_by_lower[low]
            prev_flags.add(flags)
            # Prefer preserving an offending uppercase/spaced spelling if one occurs later in texinfo
            if (any(c.isupper() for c in norm_name) or " " in norm_name) and not (
                any(c.isupper() for c in prev_name) or " " in prev_name
            ):
                tex_flags_by_lower[low] = (norm_name, prev_flags)

    uppercase_tex_names = sorted(bad_tex_names_set, key=lambda s: s.lower())
    uppercase_tex_count = len(uppercase_tex_names)

    for low_name, (orig_name, flag_set) in sorted(tex_flags_by_lower.items()):
        stem = orig_name
        if stem.lower().startswith("textures/"):
            stem = stem[len("textures/"):]
        if stem.lower().endswith(".tga") or stem.lower().endswith(".wal"):
            stem = stem[:-4]
        stem_lower = stem.lower()

        bad_ref = orig_name if (any(c.isupper() for c in orig_name) or " " in orig_name) else ""
        stock_hit = stock_idx.is_stock_texture_stem(stem_lower)
        if stock_hit is not None:
            add_stock(stock_hit, "Texture", "texinfo", bsp_tex_ref=bad_ref)
            continue

        tga_rel = f"textures/{stem}.tga"
        wal_rel = f"textures/{stem}.wal"
        res_tga = resolver.resolve(tga_rel)
        res_wal = resolver.resolve(wal_rel)

        all_invisible = all((fl & (SURF_NODRAW | SURF_SKIP | SURF_HINT)) != 0 for fl in flag_set)
        is_compiler_name = stem_lower in COMPILER_TEX_NAMES or stem_lower.rsplit("/", 1)[-1] in {
            "clip", "nodraw", "skip", "hint", "hintskip", "origin", "trigger"
        }

        if res_tga is not None and res_wal is not None:
            add_custom(tga_rel, "Texture", res_tga, "texinfo (.tga + .wal pair)", bsp_tex_ref=bad_ref)
            add_custom(wal_rel, "Texture", res_wal, "texinfo (companion .wal)", is_companion_wal=True, bsp_tex_ref=bad_ref)
        elif res_tga is not None:
            add_custom(tga_rel, "Texture", res_tga, "texinfo (.tga)", bsp_tex_ref=bad_ref)
        elif res_wal is not None:
            add_custom(wal_rel, "Texture", res_wal, "texinfo (.wal only)", bsp_tex_ref=bad_ref)
        else:
            if all_invisible or is_compiler_name:
                add_compiler(tga_rel, "compiler/nodraw surface (not needed at runtime)")
            else:
                add_custom(tga_rel, "Texture", None, "texinfo (missing .tga/.wal)", bsp_tex_ref=bad_ref)

    # 3. Resolve Skybox from worldspawn "sky"
    sky_is_custom = False
    for face in SKY_MAIN_FACES:
        stock_sky = stock_idx.get_stock_sky_face(sky_name, face)
        if stock_sky is not None:
            add_stock(stock_sky, "Skybox", f"worldspawn sky '{sky_name}'")
            other_ext = ".pcx" if stock_sky.endswith(".tga") else ".tga"
            twin = f"env/{sky_name.lower()}{face}{other_ext}"
            if stock_idx.is_stock(twin):
                add_stock(twin, "Skybox", f"worldspawn sky '{sky_name}'")
            continue

        sky_is_custom = True
        tga_rel = f"env/{sky_name}{face}.tga"
        pcx_rel = f"env/{sky_name}{face}.pcx"
        res_tga = resolver.resolve(tga_rel)
        res_pcx = resolver.resolve(pcx_rel)
        if res_tga is not None:
            add_custom(tga_rel, "Skybox", res_tga, f"worldspawn sky '{sky_name}'")
        if res_pcx is not None:
            add_custom(pcx_rel, "Skybox", res_pcx, f"worldspawn sky '{sky_name}' (.pcx)")
        if res_tga is None and res_pcx is None:
            add_custom(tga_rel, "Skybox", None, f"worldspawn sky '{sky_name}' (missing .tga/.pcx)")

    stock_refl = stock_idx.get_stock_sky_face(sky_name, "winrefl")
    if stock_refl is not None:
        add_stock(stock_refl, "Skybox", f"worldspawn sky '{sky_name}' reflection")
    else:
        refl_tga_rel = f"env/{sky_name}winrefl.tga"
        refl_pcx_rel = f"env/{sky_name}winrefl.pcx"
        res_rtga = resolver.resolve(refl_tga_rel)
        res_rpcx = resolver.resolve(refl_pcx_rel)
        if res_rtga is not None:
            add_custom(refl_tga_rel, "Skybox", res_rtga, f"worldspawn sky '{sky_name}' window reflection")
        if res_rpcx is not None:
            add_custom(refl_pcx_rel, "Skybox", res_rpcx, f"worldspawn sky '{sky_name}' window reflection (.pcx)")
        if res_rtga is None and res_rpcx is None and sky_is_custom and uses_wndw:
            add_custom(
                refl_tga_rel,
                "Skybox",
                None,
                f"worldspawn sky '{sky_name}' (needed for wndw33/wndw66 reflections)",
            )

    def resolve_skin_or_sprite_tex(raw_tex: str, category: str, reason: str, fallback_dir: Optional[str] = None) -> None:
        norm = normalize_rel_path(raw_tex)
        if not norm:
            return
        # Handle legacy authoring drive-letter / absolute paths (e.g. C:/kingpin/main/models/foo/bar.tga)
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
            return

        basename = norm.rsplit("/", 1)[-1]
        has_ext = "." in basename
        candidates: List[str] = []

        def _add_cand(c: str) -> None:
            c_norm = normalize_rel_path(c)
            if c_norm and c_norm.lower() not in {x.lower() for x in candidates}:
                candidates.append(c_norm)

        if has_ext:
            _add_cand(norm)
            if fallback_dir:
                _add_cand(f"{fallback_dir}/{basename}")
            if not norm.lower().startswith(("models/", "textures/", "sprites/", "env/", "pics/")):
                _add_cand(f"models/{norm}")
                _add_cand(f"textures/{norm}")
        else:
            for ext in SKIN_EXTENSIONS:
                _add_cand(f"{norm}{ext}")
            if fallback_dir:
                for ext in SKIN_EXTENSIONS:
                    _add_cand(f"{fallback_dir}/{basename}{ext}")
            if not norm.lower().startswith(("models/", "textures/", "sprites/", "env/", "pics/")):
                for ext in SKIN_EXTENSIONS:
                    _add_cand(f"models/{norm}{ext}")
                    _add_cand(f"textures/{norm}{ext}")

        for cand in candidates:
            if stock_idx.is_stock(cand):
                add_stock(cand, category, reason)
                return

        for cand in candidates:
            res = resolver.resolve(cand)
            if res is not None:
                add_custom(cand, category, res, reason)
                return

        add_custom(candidates[0], category, None, f"{reason} (missing)")

    parsed_models_seen: Set[str] = set()

    def scan_model_or_sprite(raw_val: str, entity_cls: str, key_name: str) -> None:
        norm = normalize_rel_path(raw_val)
        if not norm or norm.startswith("*") or _is_pure_number(norm):
            return
        low = norm.lower()
        is_sprite = low.endswith(".sp2") or low.startswith("sprites/") or entity_cls.lower().endswith("sprite")

        candidates: List[str] = []
        if low.startswith(("models/", "sprites/")):
            candidates.append(norm)
        elif is_sprite:
            candidates.extend([f"sprites/{norm}", f"models/{norm}", norm])
        else:
            candidates.extend([f"models/{norm}", norm])

        reason = f"{entity_cls or 'entity'} {key_name}"
        category = "Sprite" if low.endswith(".sp2") or low.startswith("sprites/") else "Model"

        for cand in candidates:
            if stock_idx.is_stock(cand):
                add_stock(cand, category, reason)
                return

        resolved: Optional[ResolvedFile] = None
        chosen_cand = candidates[0]
        for cand in candidates:
            hit = resolver.resolve(cand)
            if hit is not None:
                resolved = hit
                chosen_cand = cand
                break

        if resolved is None:
            add_custom(chosen_cand, category, None, f"{reason} (missing)")
            return

        add_custom(chosen_cand, category, resolved, reason)

        model_key = resolved.rel_path.lower()
        if model_key in parsed_models_seen:
            return
        parsed_models_seen.add(model_key)

        ext = Path(resolved.rel_path).suffix.lower()
        if ext in (".mdx", ".md2", ".sp2"):
            try:
                raw_bytes = resolved.read_bytes()
                fmt_tag, embedded_refs = extract_model_asset_refs(raw_bytes, resolved.rel_path)
                log.append(f"Parsed {fmt_tag} {resolved.rel_path}: {len(embedded_refs)} embedded skin/frame ref(s)")
                parent_dir = resolved.rel_path.rsplit("/", 1)[0] if "/" in resolved.rel_path else None
                sub_cat = "Sprite" if ext == ".sp2" else "Model Skin"
                for ref in embedded_refs:
                    resolve_skin_or_sprite_tex(
                        ref,
                        category=sub_cat,
                        reason=f"skin of {resolved.rel_path}",
                        fallback_dir=parent_dir,
                    )
            except OSError as exc:
                log.append(f"Warning: could not parse {resolved.rel_path}: {exc}")

    # 4. Scan LUMP_ENTITIES for sounds, models, sprites, skins, and hygiene warnings
    tb_key_ents = 0
    bad_cashspawns = 0
    for ent in entities:
        cls = ent.get("classname", "")
        if any(k.startswith("_tb_") for k in ent):
            tb_key_ents += 1
        if cls == "dm_cashspawn" and ent.get("type", "").strip() not in ("cashroll", "cashbag"):
            bad_cashspawns += 1

        for k, v in ent.items():
            kl = k.lower()
            val = v.strip()
            if not val or kl.startswith("_tb_"):
                continue

            if kl in SOUND_ENTITY_KEYS:
                if val.startswith("*") or _is_pure_number(val) or val.lower() in ("none", "null"):
                    continue
                norm_s = normalize_rel_path(val)
                if not norm_s.lower().startswith("sound/"):
                    norm_s = f"sound/{norm_s}"
                if "." not in norm_s.rsplit("/", 1)[-1]:
                    norm_s = f"{norm_s}.wav"
                reason = f"{cls or 'entity'} {k}: {val}"
                if stock_idx.is_stock(norm_s):
                    add_stock(norm_s, "Sound", reason)
                else:
                    res_snd = resolver.resolve(norm_s)
                    add_custom(norm_s, "Sound", res_snd, reason)

            elif kl in MODEL_ENTITY_KEYS:
                scan_model_or_sprite(val, cls, k)

            elif kl == "skin":
                if _looks_like_skin_path(val):
                    resolve_skin_or_sprite_tex(val, "Model Skin", f"{cls or 'entity'} skin")

    # Pre-flight map release hygiene notes
    if any(c.isupper() for c in map_name) or " " in map_name:
        map_warnings.append("Map filename has uppercase/spaces (lowercase recommended for vanilla 1.21).")
    if uppercase_tex_count > 0:
        map_warnings.append(f"{uppercase_tex_count} texture name(s) have uppercase/spaces (MAX_GLTEXTURES risk on stock 1.21).")
    if tb_key_ents > 0:
        map_warnings.append(f"{tb_key_ents} entity/entities contain unstripped TrenchBroom '_tb_*' keys.")
    if bad_cashspawns > 0:
        map_warnings.append(f"{bad_cashspawns} dm_cashspawn missing 'type' ('cashroll'/'cashbag') — crashes stock SDK!")

    cat_order = {
        "BSP": 0,
        "LightPaint": 1,
        "Texture": 2,
        "Skybox": 3,
        "Sound": 4,
        "Model": 5,
        "Model Skin": 6,
        "Sprite": 7,
    }
    custom_list = sorted(
        custom_map.values(),
        key=lambda a: (0 if a.status == "missing" else 1, cat_order.get(a.category, 99), a.rel_path.lower()),
    )
    stock_list = sorted(
        stock_map.values(),
        key=lambda a: (cat_order.get(a.category, 99), a.rel_path.lower()),
    )
    compiler_list = sorted(compiler_map.values(), key=lambda a: a.rel_path.lower())

    auto_rel = _auto_detect_release_files(resolver, map_name, bsp_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    missing_cnt = sum(1 for a in custom_list if a.status == "missing")
    found_cnt = sum(1 for a in custom_list if a.status == "custom")
    log.append(
        f"Scan complete in {elapsed_ms:.1f} ms — {len(entities)} entities, {len(tex_flags_by_lower)} unique textures, "
        f"sky='{sky_name}' | Custom: {found_cnt} found, {missing_cnt} missing | Stock skipped: {len(stock_list)}"
    )
    for w in map_warnings:
        log.append(f"[WARN] {w}")
    if auto_rel.pcx_path:
        log.append(f"Auto-detected voting thumbnail: {auto_rel.pcx_path}")
    if auto_rel.txt_path:
        log.append(f"Auto-detected readme: {auto_rel.txt_path}")
    if auto_rel.map_path:
        log.append(f"Auto-detected source .map: {auto_rel.map_path}")
    for cp_path, cp_rel in auto_rel.extra_companions:
        log.append(f"Auto-detected companion extra: {cp_rel} ({cp_path.name})")

    return ScanResult(
        bsp_path=bsp_path,
        map_name=map_name,
        bsp_magic=magic_bytes.decode(),
        bsp_version=version,
        bsp_size=fsize,
        worldspawn_message=ws_message,
        sky_name=sky_name,
        entity_count=len(entities),
        texinfo_count=texinfo_count,
        unique_texture_count=len(tex_flags_by_lower),
        face_count=face_count,
        uses_wndw=uses_wndw,
        mod_dir=effective_mod_dir,
        mod_name=effective_mod_name,
        in_maps_folder=in_maps,
        stock_index=stock_idx,
        custom_assets=custom_list,
        stock_assets=stock_list,
        compiler_assets=compiler_list,
        auto_release=auto_rel,
        map_warnings=map_warnings,
        tb_key_entities=tb_key_ents,
        uppercase_tex_names=uppercase_tex_names,
        log_lines=log,
        elapsed_ms=elapsed_ms,
    )


@dataclass
class StripTbResult:
    bsp_path: Path
    backup_path: Optional[Path]
    keys_removed: int
    empty_groups_removed: int
    bytes_freed: int


def _serialize_entities(entities: List[Dict[str, str]]) -> bytes:
    """Serialize entity dictionaries back to canonical Quake II / Kingpin LUMP_ENTITIES format."""
    lines: List[str] = []
    for ent in entities:
        lines.append("{")
        for k, v in ent.items():
            lines.append(f'"{k}" "{v}"')
        lines.append("}")
    text = "\n".join(lines) + "\n"
    return text.encode("latin1", errors="replace") + b"\x00"


def strip_tb_keys_from_bsp(bsp_path: Path, create_backup: bool = True) -> StripTbResult:
    """Safely strip TrenchBroom '_tb_*' editor keys (and empty TrenchBroom func_group layers)
    from LUMP_ENTITIES in-place without touching geometry, VIS, lighting, textures, or BSPX lumps.
    """
    bsp_path = Path(bsp_path)
    if not bsp_path.is_file():
        raise FileNotFoundError(f"BSP file not found: {bsp_path}")

    raw = bytearray(bsp_path.read_bytes())
    fsize = len(raw)
    if fsize < 8 + HEADER_LUMPS * 8:
        raise ValueError("BSP file is too small to contain a valid header.")

    magic = bytes(raw[:4])
    version = struct.unpack_from("<i", raw, 4)[0]
    if magic not in (b"IBSP", b"QBSP") or version != 38:
        raise ValueError(f"Unsupported BSP format: {magic!r} v{version}")

    ent_off, ent_len = struct.unpack_from("<ii", raw, 8 + LUMP_ENTITIES * 8)
    if ent_off < 0 or ent_len < 0 or ent_off + ent_len > fsize:
        raise ValueError("Corrupt LUMP_ENTITIES bounds in BSP header.")

    ent_text = bytes(raw[ent_off : ent_off + ent_len]).split(b"\x00", 1)[0].decode("latin1", errors="replace")
    entities = parse_entity_lump(ent_text)

    keys_removed = 0
    empty_groups_removed = 0
    cleaned_entities: List[Dict[str, str]] = []

    for ent in entities:
        had_tb = False
        new_ent: Dict[str, str] = {}
        for k, v in ent.items():
            if k.lower().startswith("_tb_"):
                keys_removed += 1
                had_tb = True
            else:
                new_ent[k] = v

        # Drop empty TrenchBroom layer/group placeholders (classname=='func_group' with no other keys)
        if had_tb and new_ent.get("classname", "").lower() == "func_group" and len(new_ent) == 1:
            empty_groups_removed += 1
            continue
        cleaned_entities.append(new_ent)

    if keys_removed == 0 and empty_groups_removed == 0:
        return StripTbResult(bsp_path=bsp_path, backup_path=None, keys_removed=0, empty_groups_removed=0, bytes_freed=0)

    new_ent_bytes = _serialize_entities(cleaned_entities)
    if len(new_ent_bytes) > ent_len:
        raise RuntimeError(
            f"Cleaned entity string ({len(new_ent_bytes)} B) unexpectedly exceeded original lump ({ent_len} B)."
        )

    backup_path: Optional[Path] = None
    if create_backup:
        cand_bak = bsp_path.with_name(bsp_path.name + ".bak")
        if not cand_bak.exists():
            shutil.copy2(bsp_path, cand_bak)
            backup_path = cand_bak

    # Patch LUMP_ENTITIES strictly in-place: zero-pad freed tail bytes, update ONLY lump 0 length.
    # All other 18 lumps and any trailing BSPX chunks remain bit-for-bit identical at their original offsets.
    raw[ent_off : ent_off + len(new_ent_bytes)] = new_ent_bytes
    if len(new_ent_bytes) < ent_len:
        raw[ent_off + len(new_ent_bytes) : ent_off + ent_len] = b"\x00" * (ent_len - len(new_ent_bytes))
    struct.pack_into("<i", raw, 8 + LUMP_ENTITIES * 8 + 4, len(new_ent_bytes))

    tmp_path = bsp_path.with_name(bsp_path.name + ".tbstrip.tmp")
    try:
        tmp_path.write_bytes(raw)
        os.replace(tmp_path, bsp_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    return StripTbResult(
        bsp_path=bsp_path,
        backup_path=backup_path,
        keys_removed=keys_removed,
        empty_groups_removed=empty_groups_removed,
        bytes_freed=ent_len - len(new_ent_bytes),
    )


_MAP_BRUSH_FACE_RE = re.compile(
    r'^([ \t]*\([^)]+\)[ \t]*\([^)]+\)[ \t]*\([^)]+\)[ \t]+)'
    r'(?:"([^"]+)"|(\S+))'
    r'([ \t]+(?:\[|[-+]?(?:\d|\.\d)).*)$'
)
_MAP_THREE_PLANES_RE = re.compile(
    r'^([ \t]*\([^)]+\)[ \t]*\([^)]+\)[ \t]*\([^)]+\)[ \t]+)(.+)$'
)
_MAP_ENTITY_KV_RE = re.compile(r'^([ \t]*"([^"]+)"[ \t]+)"([^"]+)"([ \t]*)$')
_TEX_ENTITY_KEYS = {
    "_suntexture",
    "_project_texture",
    "_surflight_texture",
    "texture",
    "tex",
}


def normalize_texture_name(raw_name: str) -> str:
    """Normalize a Kingpin BSP/MAP texture name to lowercase with '_' replacing spaces."""
    norm = normalize_rel_path(raw_name)
    parts = [re.sub(r"\s+", "_", seg.strip()).lower() for seg in norm.split("/") if seg.strip()]
    return "/".join(parts)


def _extract_texture_stem(tex_name: str) -> str:
    stem = normalize_rel_path(tex_name)
    if stem.lower().startswith("textures/"):
        stem = stem[len("textures/"):]
    if stem.lower().endswith(".tga") or stem.lower().endswith(".wal"):
        stem = stem[:-4]
    return stem


def _find_exact_disk_path(root: Path, rel_parts: Sequence[str]) -> Optional[Tuple[Path, List[str]]]:
    """Resolve rel_parts case-insensitively under root, returning (Path, true_on_disk_parts)."""
    if not root.is_dir():
        return None
    cur = root
    actual_parts: List[str] = []
    for part in rel_parts:
        target_low = part.lower()
        found_name: Optional[str] = None
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.name.lower() == target_low:
                        found_name = entry.name
                        break
        except OSError:
            return None
        if found_name is None:
            return None
        actual_parts.append(found_name)
        cur = cur / found_name
    return cur, actual_parts


def _safe_rename_path(src: Path, dst: Path) -> None:
    """Rename a file or directory safely on Windows NTFS, using a two-step rename for case-only changes."""
    # NOTE: On Windows, Path.__eq__ is case-insensitive, so ALWAYS compare exact strings!
    if str(src) == str(dst):
        return
    if dst.exists():
        try:
            same = os.path.samefile(src, dst)
        except OSError:
            same = False
        if not same:
            raise FileExistsError(f"Target path already exists: {dst}")
        # Case-only rename on case-insensitive NTFS -> mandatory two-step rename
        n = 0
        while True:
            tmp = src.with_name(f"{src.name}.__kpcase_{os.getpid()}_{n}__")
            if not tmp.exists():
                break
            n += 1
        os.rename(src, tmp)
        try:
            os.rename(tmp, dst)
        except Exception:
            try:
                os.rename(tmp, src)
            except OSError:
                pass
            raise
    else:
        os.rename(src, dst)


def _rewrite_map_line(
    line_body: str,
    stem_map_lower: Dict[str, str],
    spaced_old_keys: Sequence[str],
) -> Tuple[str, bool]:
    """Rewrite texture token on a single Quake2 / Valve220 .map brush face line if it matches stem_map_lower."""
    m = _MAP_BRUSH_FACE_RE.match(line_body)
    if m is not None:
        prefix, quoted_tex, unquoted_tex, suffix = m.group(1), m.group(2), m.group(3), m.group(4)
        raw_tok = quoted_tex if quoted_tex is not None else unquoted_tex
        assert raw_tok is not None
        norm_tok = normalize_rel_path(raw_tok)
        low_tok = norm_tok.lower()
        new_tex = stem_map_lower.get(low_tok)
        if new_tex is not None and (raw_tok != new_tex or quoted_tex is not None):
            return f"{prefix}{new_tex}{suffix}", True
        return line_body, False

    # Fallback for unquoted spaced texture names in legacy .map files
    if spaced_old_keys and line_body.lstrip().startswith("("):
        m3 = _MAP_THREE_PLANES_RE.match(line_body)
        if m3 is not None:
            prefix, rest = m3.group(1), m3.group(2)
            rest_norm = rest.replace("\\", "/")
            rest_low = rest_norm.lower()
            for old_key in spaced_old_keys:
                if rest_low.startswith(old_key) and len(rest) > len(old_key) and rest[len(old_key)] in " \t":
                    new_tex = stem_map_lower[old_key]
                    tail = rest[len(old_key):]
                    if re.match(r'^[ \t]+(?:\[|[-+]?(?:\d|\.\d))', tail):
                        return f"{prefix}{new_tex}{tail}", True
    # Also update compiler/entity texture-referencing keys (e.g. ericw-tools "_suntexture" "3dmark/3dmark_skyB")
    mkv = _MAP_ENTITY_KV_RE.match(line_body)
    if mkv is not None:
        prefix, key, val, suffix = mkv.group(1), mkv.group(2), mkv.group(3), mkv.group(4)
        kl = key.lower()
        if kl in _TEX_ENTITY_KEYS or kl.endswith("texture"):
            low_val = normalize_rel_path(val).lower()
            new_tex = stem_map_lower.get(low_val)
            if new_tex is not None and val != new_tex:
                return f'{prefix}"{new_tex}"{suffix}', True

    return line_body, False


def _patch_wal_header(wal_path: Path, old_stem: str, new_stem: str, stem_map_lower: Dict[str, str]) -> bool:
    """Update internal name[32] and animname[32] inside a Quake2/Kingpin .wal file when renamed."""
    try:
        raw = bytearray(wal_path.read_bytes())
    except OSError:
        return False
    if len(raw) < 100:
        return False

    changed = False
    cur_name = bytes(raw[0:32]).split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
    cur_name_low = normalize_rel_path(cur_name).lower()
    if cur_name_low == old_stem.lower() or cur_name_low in stem_map_lower:
        target_name = stem_map_lower.get(cur_name_low, new_stem)
        if cur_name != target_name:
            raw[0:32] = target_name.encode("latin1", errors="replace")[:31].ljust(32, b"\x00")
            changed = True

    cur_anim = bytes(raw[56:88]).split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
    if cur_anim:
        cur_anim_low = normalize_rel_path(cur_anim).lower()
        if cur_anim_low in stem_map_lower:
            target_anim = stem_map_lower[cur_anim_low]
            if cur_anim != target_anim:
                raw[56:88] = target_anim.encode("latin1", errors="replace")[:31].ljust(32, b"\x00")
                changed = True

    if not changed:
        return False

    tmp = wal_path.with_name(wal_path.name + ".kpwal.tmp")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, wal_path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    return True


@dataclass
class TextureFileRenameOp:
    old_rel: str  # Relative to mod_dir, e.g. 'textures/3dmark/ComputerScreen01.tga'
    new_rel: str  # Relative to mod_dir, e.g. 'textures/3dmark/computerscreen01.tga'
    old_parts: List[str]  # Relative to mod_dir/textures/ (true on-disk casing)
    new_parts: List[str]  # Relative to mod_dir/textures/ (target lowercase/underscored)
    old_stem: str
    new_stem: str
    is_wal: bool = False


@dataclass
class TextureRenamePlan:
    bsp_path: Path
    mod_dir: Path
    map_path: Optional[Path]
    tex_renames: List[Tuple[str, str]] = field(default_factory=list)  # (old_texinfo_name, new_texinfo_name)
    file_ops: List[TextureFileRenameOp] = field(default_factory=list)
    bsp_texinfo_hits: int = 0
    map_face_hits: int = 0
    conflicts: List[str] = field(default_factory=list)

    @property
    def actual_file_renames(self) -> List[TextureFileRenameOp]:
        return [op for op in self.file_ops if op.old_parts != op.new_parts]


@dataclass
class TextureFixResult:
    bsp_path: Path
    map_path: Optional[Path]
    bsp_backup: Optional[Path] = None
    map_backup: Optional[Path] = None
    textures_renamed: int = 0
    dirs_renamed: int = 0
    files_renamed: int = 0
    wal_headers_updated: int = 0
    bsp_texinfos_updated: int = 0
    map_faces_updated: int = 0
    conflicts_skipped: List[str] = field(default_factory=list)


def plan_texture_name_fixes(
    bsp_path: Path,
    mod_dir: Path,
    map_path: Optional[Path] = None,
) -> TextureRenamePlan:
    """Inspect a BSP, its loose texture files under mod_dir/textures/, and optional .map file
    to compute a collision-checked rename plan for all uppercase/spaced texture names.
    """
    bsp_path = Path(bsp_path)
    mod_dir = Path(mod_dir)
    if map_path is not None:
        map_path = Path(map_path) if Path(map_path).is_file() else None

    if not bsp_path.is_file():
        raise FileNotFoundError(f"BSP file not found: {bsp_path}")

    raw = bsp_path.read_bytes()
    fsize = len(raw)
    if fsize < 8 + HEADER_LUMPS * 8:
        raise ValueError("BSP file is too small to contain a valid header.")
    magic = raw[:4]
    version = struct.unpack_from("<i", raw, 4)[0]
    if magic not in (b"IBSP", b"QBSP") or version != 38:
        raise ValueError(f"Unsupported BSP format: {magic!r} v{version}")
    tex_off, tex_len = struct.unpack_from("<ii", raw, 8 + LUMP_TEXINFO * 8)
    if tex_off < 0 or tex_len < 0 or tex_off + tex_len > fsize:
        raise ValueError("Corrupt LUMP_TEXINFO bounds in BSP header.")

    tex_raw = raw[tex_off : tex_off + tex_len]
    texinfo_count = len(tex_raw) // 76

    # Collect all distinct texture names in LUMP_TEXINFO and group by normalized target
    all_raw_norms: Set[str] = set()
    offending_to_new: Dict[str, str] = {}
    occ_by_raw: Dict[str, int] = {}

    for off in range(0, texinfo_count * 76, 76):
        raw_name = tex_raw[off + 40 : off + 72].split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
        if not raw_name:
            continue
        norm_name = normalize_rel_path(raw_name)
        all_raw_norms.add(norm_name)
        occ_by_raw[norm_name] = occ_by_raw.get(norm_name, 0) + 1
        if any(c.isupper() for c in norm_name) or " " in norm_name:
            new_name = normalize_texture_name(norm_name)
            if new_name and new_name != norm_name:
                offending_to_new[norm_name] = new_name

    # Detect target collisions between genuinely distinct texture names (e.g. 'foo bar' vs 'foo_bar')
    # Case-only variants ('Bricks/Wall' and 'bricks/wall') share the same lower() so they are NOT a conflict.
    lower_stems_by_target: Dict[str, Set[str]] = {}
    for rn in all_raw_norms:
        target_stem = _extract_texture_stem(normalize_texture_name(rn))
        lower_stems_by_target.setdefault(target_stem, set()).add(_extract_texture_stem(rn).lower())

    conflicts: List[str] = []
    valid_renames: Dict[str, str] = {}
    for old_name, new_name in sorted(offending_to_new.items(), key=lambda kv: kv[0].lower()):
        target_stem = _extract_texture_stem(new_name)
        if len(lower_stems_by_target.get(target_stem, set())) > 1:
            conflicts.append(
                f"Skipped '{old_name}' → '{new_name}': collides with another texture in this BSP."
            )
            continue
        valid_renames[old_name] = new_name

    # Plan loose disk renames under mod_dir/textures/ and check for unrelated disk file collisions
    textures_root = mod_dir / "textures"
    file_ops: List[TextureFileRenameOp] = []
    blocked_old_names: Set[str] = set()
    seen_disk_keys: Set[Tuple[str, str]] = set()

    for old_name, new_name in list(valid_renames.items()):
        old_stem = _extract_texture_stem(old_name)
        new_stem = _extract_texture_stem(new_name)
        old_parts_stem = [p for p in old_stem.split("/") if p]
        new_parts_stem = [p for p in new_stem.split("/") if p]
        if not old_parts_stem or not new_parts_stem:
            continue

        cand_ops: List[TextureFileRenameOp] = []
        disk_conflict = False
        for ext in (".tga", ".wal"):
            src_parts_req = [*old_parts_stem[:-1], old_parts_stem[-1] + ext]
            hit = _find_exact_disk_path(textures_root, src_parts_req)
            if hit is None:
                continue
            actual_src, actual_parts = hit
            target_parts = [*new_parts_stem[:-1], new_parts_stem[-1] + ext]
            target_dst = textures_root.joinpath(*target_parts)

            # Check if an unrelated file already occupies target_dst
            if target_dst.exists():
                try:
                    same = os.path.samefile(actual_src, target_dst)
                except OSError:
                    same = False
                if not same:
                    conflicts.append(
                        f"Skipped '{old_name}' → '{new_name}': textures/{'/'.join(target_parts)} already exists on disk."
                    )
                    disk_conflict = True
                    break

            old_rel = "textures/" + "/".join(actual_parts)
            new_rel = "textures/" + "/".join(target_parts)
            pair_key = (old_rel, new_rel)
            if pair_key not in seen_disk_keys and (actual_parts != target_parts or ext == ".wal"):
                cand_ops.append(
                    TextureFileRenameOp(
                        old_rel=old_rel,
                        new_rel=new_rel,
                        old_parts=actual_parts,
                        new_parts=target_parts,
                        old_stem=old_stem,
                        new_stem=new_stem,
                        is_wal=(ext == ".wal"),
                    )
                )

        if disk_conflict:
            blocked_old_names.add(old_name)
        else:
            for op in cand_ops:
                seen_disk_keys.add((op.old_rel, op.new_rel))
                file_ops.append(op)

    for b in blocked_old_names:
        valid_renames.pop(b, None)

    bsp_hits = sum(occ_by_raw.get(old_name, 0) for old_name in valid_renames)

    # Dry-run count matching faces in .map file if present
    map_face_hits = 0
    if map_path is not None and valid_renames:
        stem_map_lower: Dict[str, str] = {}
        for old_name, new_name in valid_renames.items():
            old_stem = _extract_texture_stem(old_name)
            new_stem = _extract_texture_stem(new_name)
            stem_map_lower[old_stem.lower()] = new_stem
            stem_map_lower[old_name.lower()] = new_name
        spaced_keys = sorted((k for k in stem_map_lower if " " in k), key=len, reverse=True)
        try:
            with map_path.open("r", encoding="latin1", errors="replace", newline="") as mf:
                for line in mf:
                    body = line.rstrip("\r\n")
                    _, changed = _rewrite_map_line(body, stem_map_lower, spaced_keys)
                    if changed:
                        map_face_hits += 1
        except OSError:
            map_face_hits = 0

    return TextureRenamePlan(
        bsp_path=bsp_path,
        mod_dir=mod_dir,
        map_path=map_path,
        tex_renames=sorted(valid_renames.items(), key=lambda kv: kv[0].lower()),
        file_ops=file_ops,
        bsp_texinfo_hits=bsp_hits,
        map_face_hits=map_face_hits,
        conflicts=conflicts,
    )


def apply_texture_name_fixes(
    plan: TextureRenamePlan,
    create_backups: bool = True,
) -> TextureFixResult:
    """Execute a TextureRenamePlan: rename loose .tga/.wal files (and folders), patch .wal headers,
    patch LUMP_TEXINFO in-place in the .bsp, and rewrite brush face texture names in the .map.
    Saves .bsp.bak and .map.bak backups first when create_backups=True.
    """
    res = TextureFixResult(
        bsp_path=plan.bsp_path,
        map_path=plan.map_path,
        conflicts_skipped=list(plan.conflicts),
    )
    if not plan.tex_renames:
        return res

    stem_map_lower: Dict[str, str] = {}
    bsp_map_exact: Dict[str, str] = {}
    for old_name, new_name in plan.tex_renames:
        old_stem = _extract_texture_stem(old_name)
        new_stem = _extract_texture_stem(new_name)
        stem_map_lower[old_stem.lower()] = new_stem
        stem_map_lower[old_name.lower()] = new_name
        bsp_map_exact[old_name] = new_name

    # 1. Rename loose texture folders & files on disk under mod_dir/textures/
    textures_root = plan.mod_dir / "textures"
    if textures_root.is_dir() and plan.file_ops:
        # 1a. Case-only directory renames first (shallowest first so child paths stay valid)
        case_dir_renames: Dict[Tuple[str, ...], Tuple[str, ...]] = {}
        for op in plan.file_ops:
            max_depth = min(len(op.old_parts) - 1, len(op.new_parts) - 1)
            for d in range(max_depth):
                if op.old_parts[d].lower() == op.new_parts[d].lower() and op.old_parts[d] != op.new_parts[d]:
                    old_prefix = tuple(op.old_parts[: d + 1])
                    new_prefix = tuple(op.new_parts[: d + 1])
                    case_dir_renames[old_prefix] = new_prefix

        for old_prefix in sorted(case_dir_renames, key=len):
            new_prefix = case_dir_renames[old_prefix]
            hit = _find_exact_disk_path(textures_root, old_prefix)
            if hit is not None:
                cur_dir, cur_parts = hit
                dst_dir = textures_root.joinpath(*cur_parts[:-1], new_prefix[-1])
                if cur_dir.name != dst_dir.name:
                    _safe_rename_path(cur_dir, dst_dir)
                    res.dirs_renamed += 1

        # 1b. File renames (and moves out of space-containing directories)
        potentially_empty_dirs: List[Path] = []
        for op in plan.file_ops:
            hit = _find_exact_disk_path(textures_root, op.old_parts)
            if hit is None:
                hit = _find_exact_disk_path(textures_root, op.new_parts)
            if hit is None:
                continue
            cur_src, cur_parts = hit
            dst_path = textures_root.joinpath(*op.new_parts)
            if cur_parts != op.new_parts:
                old_parent = cur_src.parent
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                _safe_rename_path(cur_src, dst_path)
                res.files_renamed += 1
                if str(old_parent).lower() != str(dst_path.parent).lower():
                    potentially_empty_dirs.append(old_parent)

            if op.is_wal and dst_path.is_file():
                if _patch_wal_header(dst_path, op.old_stem, op.new_stem, stem_map_lower):
                    res.wal_headers_updated += 1

        # 1c. Prune old space-named directories ONLY if completely empty afterward
        for old_dir in sorted(set(potentially_empty_dirs), key=lambda p: len(p.parts), reverse=True):
            cur = old_dir
            while cur != textures_root and cur.is_dir():
                try:
                    if not any(cur.iterdir()):
                        cur.rmdir()
                        cur = cur.parent
                    else:
                        break
                except OSError:
                    break

    # 2. Patch LUMP_TEXINFO in-place in .bsp (saves .bsp.bak first; all other 18 lumps stay bit-for-bit identical)
    raw = bytearray(plan.bsp_path.read_bytes())
    tex_off, tex_len = struct.unpack_from("<ii", raw, 8 + LUMP_TEXINFO * 8)
    texinfo_count = tex_len // 76
    bsp_updated = 0
    for i in range(texinfo_count):
        off = tex_off + i * 76
        raw_name = bytes(raw[off + 40 : off + 72]).split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
        if not raw_name:
            continue
        norm_name = normalize_rel_path(raw_name)
        new_name = bsp_map_exact.get(norm_name)
        if new_name is not None and raw_name != new_name:
            raw[off + 40 : off + 72] = new_name.encode("latin1", errors="replace")[:31].ljust(32, b"\x00")
            bsp_updated += 1

    if bsp_updated > 0:
        if create_backups:
            cand_bak = plan.bsp_path.with_name(plan.bsp_path.name + ".bak")
            if not cand_bak.exists():
                shutil.copy2(plan.bsp_path, cand_bak)
                res.bsp_backup = cand_bak
        tmp_bsp = plan.bsp_path.with_name(plan.bsp_path.name + ".texfix.tmp")
        try:
            tmp_bsp.write_bytes(raw)
            os.replace(tmp_bsp, plan.bsp_path)
        except Exception:
            if tmp_bsp.exists():
                try:
                    tmp_bsp.unlink()
                except OSError:
                    pass
            raise
        res.bsp_texinfos_updated = bsp_updated

    # 3. Patch brush face texture names in .map (saves .map.bak first; preserves exact line endings)
    if plan.map_path is not None and plan.map_path.is_file():
        spaced_keys = sorted((k for k in stem_map_lower if " " in k), key=len, reverse=True)
        out_lines: List[str] = []
        map_updated = 0
        with plan.map_path.open("r", encoding="latin1", errors="replace", newline="") as mf:
            for line in mf:
                eol = ""
                if line.endswith("\r\n"):
                    eol = "\r\n"
                    body = line[:-2]
                elif line.endswith("\n"):
                    eol = "\n"
                    body = line[:-1]
                elif line.endswith("\r"):
                    eol = "\r"
                    body = line[:-1]
                else:
                    body = line
                new_body, changed = _rewrite_map_line(body, stem_map_lower, spaced_keys)
                if changed:
                    map_updated += 1
                out_lines.append(new_body + eol)

        if map_updated > 0:
            if create_backups:
                cand_mbak = plan.map_path.with_name(plan.map_path.name + ".bak")
                if not cand_mbak.exists():
                    shutil.copy2(plan.map_path, cand_mbak)
                    res.map_backup = cand_mbak
            tmp_map = plan.map_path.with_name(plan.map_path.name + ".texfix.tmp")
            try:
                with tmp_map.open("w", encoding="latin1", errors="replace", newline="") as outf:
                    outf.writelines(out_lines)
                os.replace(tmp_map, plan.map_path)
            except Exception:
                if tmp_map.exists():
                    try:
                        tmp_map.unlink()
                    except OSError:
                        pass
                raise
            res.map_faces_updated = map_updated

    res.textures_renamed = len(plan.tex_renames)
    return res
