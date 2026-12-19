# Kingpin Map Packer by Joyeuse & Gravitas

A standalone Windows GUI utility for scanning compiled **Kingpin: Life of Crime** maps (`IBSP` v38 and KPX `QBSP` v38), filtering out retail stock assets, previewing textures/models/sounds, creating `192x128` voting thumbnails, and building clean `.zip` release archives that extract directly into a player's Kingpin root folder.

![Kingpin Map Packer screenshot](docs/screenshot.png)

## Download and run

- **Windows executable (easiest):** Download `KingpinMapPacker.exe` from the [Releases](https://github.com/kingjoyeuse/kingpin-map-packer/releases) page and double-click it (or drag a `.bsp` file directly onto the app window or executable).
- **Run from Python source:**
  ```powershell
  pip install -r requirements.txt
  python KingpinMapPacker.pyw
  ```
- **Build your own single-file `.exe`:**
  ```powershell
  pip install pyinstaller
  .\build_exe.ps1
  ```

## Features

- **Drag-and-drop anywhere:** Drop a `.bsp` anywhere inside the window to scan it immediately. Mod directory and ZIP root prefix (`main/`, `crash/`, etc.) are inferred automatically from the `.bsp` path.
- **Direct Kingpin BSP scanner (`IBSP` v38 and KPX `QBSP` v38):**
  - Parses `LUMP_TEXINFO` for `.tga`, `.wal`, and `.tga + .wal` pairs (with a toggle for companion `.wal` files) while ignoring compiler `.wal` sidecars of stock retail textures.
  - Parses `worldspawn "sky"` for all 6 skybox faces (`env/<sky>{bk,dn,ft,lf,rt,up}.{tga,pcx}`) plus Kingpin's reflection map (`env/<sky>winrefl.{tga,pcx}`).
  - Parses entity sounds (`noise`, `sound`, defaulting omitted extensions to `.wav`), sprites (`.sp2`), and custom `.mdx` (`IDPX` v4) / `.md2` (`IDP2` v8) models — automatically extracting and packing every skin texture required by custom models.
- **Built-in retail stock filter:** Compares against a plain-text retail Kingpin 1.21 file list ([data/stock_files.txt](data/stock_files.txt), 5,764 entries, editable in Notepad) plus `Pak0.pak` when present. Every skipped stock item can be previewed in the **Skipped Stock** tab and optionally promoted if overridden.
- **Inline thumbnails, 3D model viewer, and playable audio:**
  - Shows live thumbnails for both custom and stock textures (`.tga` with alpha transparency checkerboard, `.wal` using Kingpin's palette, `.pcx`), skyboxes, sprites, skins, sounds, and textured 3D `.mdx`/`.md2` models.
  - Interactive 3D model inspector with **left-drag orbit**, **right-drag pan**, **mousewheel zoom**, **Reset View**, and **Textured** / **Edges** / **Wireframe** checkboxes.
  - Built-in WAV audio player with a retro waveform scope, **Play**, **Stop**, **Loop**, and click-to-seek.
- **Voting Thumbnail Studio (`192x128` 8-bit PCX):**
  - Drop any image (`.png`, `.jpg`, `.tga`, `.bmp`, `.webp`, `.pcx`, etc.) onto the Voting Thumbnail card or window to frame it with left/right-drag panning and mousewheel zoom, apply the classic 2-pixel Kingpin voting border, see a live quantized 1:1 8-bit preview, and export a Kingpin-valid `192x128` 8-bit indexed `.pcx` with palette slot `255` (`#FF00FF`) guaranteed unused.
- **Release files and pre-flight checks:**
  - Auto-detects voting thumbnail `.pcx` (`<mod>/pics/<map>.pcx`), readme `.txt` (`<mod>/txt/<map>.txt`), source `.map` (`<mod>/maps/tb_source/<map>.map`, editable target folder), LightPaint `.pnt`, and companion `.cfg` / `.nav` / `.loc` files in Extra Files.
  - Highlights missing assets in red, warns on uppercase texture names or broken Bagman `dm_cashspawn` entities, and offers a one-click **Strip `_tb_*` Keys** button to safely clean unstripped TrenchBroom editor keys from `LUMP_ENTITIES` (saving a `.bsp.bak` backup first).
- **Clean ZIP packing:** Clicking **MAKE ZIP...** opens a Save picker and writes a duplicate-free, forward-slash-normalized `.zip` ready to extract directly into a Kingpin root directory.

## Running tests

```powershell
python -B tests/test_scanner_and_packer.py
```
