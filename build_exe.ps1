# Build a standalone portable single-file Windows executable via PyInstaller
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name "KingpinMapPacker" `
    --icon "assets\app_icon.ico" `
    --hidden-import "PySide6.QtMultimedia" `
    --exclude-module "PySide6.QtWebEngineCore" `
    --exclude-module "PySide6.QtWebEngineWidgets" `
    --exclude-module "PySide6.QtQuick" `
    --exclude-module "PySide6.QtQml" `
    --exclude-module "PySide6.Qt3DCore" `
    --exclude-module "PySide6.Qt3DRender" `
    --exclude-module "PySide6.QtPdf" `
    --exclude-module "PySide6.QtDesigner" `
    --exclude-module "tkinter" `
    --add-data "data\stock_files.txt;data" `
    --add-data "data\kingpin_palette.bin;data" `
    --add-data "assets\app_icon.ico;assets" `
    --add-data "assets\app_icon.png;assets" `
    --add-data "assets\check_cyan.png;assets" `
    --add-data "assets\check_amber.png;assets" `
    --add-data "assets\check_disabled.png;assets" `
    "KingpinMapPacker.pyw"

Write-Host "Built standalone executable: $PSScriptRoot\dist\KingpinMapPacker.exe" -ForegroundColor Green
