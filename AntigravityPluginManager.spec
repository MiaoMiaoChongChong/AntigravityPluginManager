# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    ("ui", "ui"),
]
datas += collect_data_files("webview")
datas += collect_data_files("clr_loader")
datas += collect_data_files("pythonnet")
datas += collect_data_files("certifi")

hiddenimports = [
    "socks",
    "urllib3.contrib.socks",
    "clr",
    "pythonnet",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
]
hiddenimports += collect_submodules("webview")
hiddenimports += collect_submodules("clr_loader")
hiddenimports += collect_submodules("pythonnet")

block_cipher = None

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "torch",
        "numpy",
        "scipy",
        "matplotlib",
        "tkinter",
        "numba",
        "llvmlite",
        "onnxruntime",
        "av",
        "faster_whisper",
        "whisper",
        "PySide6",
        "PyQt5",
        "PyQt6",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="AntigravityPluginManager",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
