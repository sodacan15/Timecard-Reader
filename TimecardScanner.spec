# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build for the local Timecard Scanner desktop app.

Build from the project folder:
    C:\\Users\\admin\\AppData\\Local\\Python\\bin\\python.exe -m PyInstaller ^
        --noconfirm --clean TimecardScanner.spec

The result is a windowed, onedir app at:
    dist\\TimecardScanner\\TimecardScanner.exe

Tesseract-OCR and Ollama/Qwen are installed separately on the computer; they
are not bundled into the exe.
"""

from pathlib import Path

block_cipher = None
project_dir = Path(SPECPATH)

a = Analysis(
    [str(project_dir / "app.py")],
    pathex=[str(project_dir)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pandas", "scipy"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TimecardScanner",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="TimecardScanner",
)
