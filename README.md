# Kingpin Map Packer by Joyeuse & Gravitas

A standalone Windows GUI utility for scanning compiled **Kingpin: Life of Crime** maps (`IBSP` v38 and KPX `QBSP` v38), filtering out retail stock assets, previewing textures/models/sounds, creating `192x128` voting thumbnails, and building clean `.zip` release archives that extract directly into a player's Kingpin root folder.

![Kingpin Map Packer main window](docs/screenshot.png)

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

## Interactive 3D model viewer

Click or double-click any `.mdx` (`IDPX` v4) or `.md2` (`IDP2` v8) model to inspect it with its UV-mapped skin texture before packing. Use **left-drag** to orbit, **right-drag** to pan, **mousewheel** to zoom, **Reset View** to snap back to the default angle, and toggle **Textured**, **Edges**, or **Wireframe** modes. All required model skin textures are detected and packed automatically.

| Textured (default, no edge highlights) | Wireframe mode |
| :---: | :---: |
| ![Textured 3D model viewer](docs/model-viewer-textured.png) | ![Wireframe 3D model viewer](docs/model-viewer-wireframe.png) |

## Voting Thumbnail Studio (`192x128` 8-bit PCX)

Drop any image (`.png`, `.jpg`, `.tga`, `.bmp`, `.webp`, `.pcx`, and more) onto the Voting Thumbnail card or main window to frame it in a `3:2` ratio with **left/right-drag** panning and **mousewheel** zoom. Apply the classic 2-pixel Kingpin voting border (`Kingpin Classic`, `Kingpin Soft`, or `No Border`), check the live quantized **1:1 final 8-bit PCX preview** (with live Floyd-Steinberg dither comparison), and save a Kingpin-valid `192x128` 8-bit indexed `.pcx` with palette slot `255` (`#FF00FF`) guaranteed unused.

![Voting Thumbnail Studio](docs/thumbnail-studio.png)

## Features

- **Drag-and-drop anywhere:** Drop a `.bsp` anywhere inside the window to scan it immediately. Mod directory and ZIP root prefix (`main/`, `crash/`, etc.) are inferred automatically from the `.bsp` path.
- **Direct Kingpin BSP scanner (`IBSP` v38 and KPX `QBSP` v38):**
  - Parses `LUMP_TEXINFO` for `.tga`, `.wal`, and `.tga + .wal` pairs (with a toggle for companion `.wal` files) while ignoring compiler `.wal` sidecars of stock retail textures.
  - Parses `worldspawn "sky"` for all 6 skybox faces (`env/<sky>{bk,dn,ft,lf,rt,up}.{tga,pcx}`) plus Kingpin's reflection map (`env/<sky>winrefl.{tga,pcx}`).
  - Parses entity sounds (`noise`, `sound`, defaulting omitted extensions to `.wav`), sprites (`.sp2`), and custom `.mdx` / `.md2` models along with every embedded skin texture they require.
- **Built-in retail stock filter:** Compares against a plain-text retail Kingpin 1.21 file list ([data/stock_files.txt](data/stock_files.txt), 5,764 entries, editable in Notepad) plus `Pak0.pak` when present. Every skipped stock item shows thumbnails in the **Skipped Stock** tab and can be promoted if overridden.
- **Inline thumbnails and playable audio:**
  - Live thumbnails for both custom and stock textures (`.tga` with alpha transparency checkerboard, `.wal` using Kingpin's palette, `.pcx`), skyboxes, sprites, skins, sounds, and textured 3D models.
  - Built-in WAV audio player with a retro waveform scope, **Play**, **Stop**, **Loop**, and click-to-seek.
- **Release files and pre-flight checks:**
  - Auto-detects voting thumbnail `.pcx` (`<mod>/pics/<map>.pcx`), readme `.txt` (`<mod>/txt/<map>.txt`), source `.map` (`<mod>/maps/tb_source/<map>.map`, editable target folder), LightPaint `.pnt`, and companion `.cfg` / `.nav` / `.loc` files in Extra Files.
  - Highlights missing assets in red, warns on uppercase texture names or broken Bagman `dm_cashspawn` entities, and offers a one-click **Strip `_tb_*` Keys** button to safely clean unstripped TrenchBroom editor keys from `LUMP_ENTITIES` (saving a `.bsp.bak` backup first).
- **Clean ZIP packing:** Clicking **MAKE ZIP...** opens a Save picker and writes a duplicate-free, forward-slash-normalized `.zip` ready to extract directly into a Kingpin root directory.

## Running tests

```powershell
python -B tests/test_scanner_and_packer.py
```
