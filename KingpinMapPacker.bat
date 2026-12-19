@echo off
setlocal
set "APPDIR=%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%APPDIR%KingpinMapPacker.pyw" %*
) else (
    python "%APPDIR%KingpinMapPacker.pyw" %*
)
