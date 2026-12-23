# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-file build for the Cereal Box station."""

import sys
from pathlib import Path

ROOT = Path(SPECPATH)
RUNTIME_FILES = [
    "apikey_store.py",
    "cereal_box_gui.py",
    "cereal_events.py",
    "deepseek_models.py",
    "init.py",
    "manager_thread.py",
    "pipeline.py",
    "station_state.py",
    "theme.py",
    "usage_metrics.py",
    "cereal-box",
]

datas = [("assets", "assets")]
datas += [(name, name) for name in RUNTIME_FILES]

a = Analysis(
    ["cereal_box_launcher.py"],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "requests",
        "websocket",
        "zstandard",
        "yaml",
        "tkinter",
        "tkinter.ttk",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DeepSeek Cereal Box",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=(sys.platform != "darwin"),
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

if sys.platform == "darwin":
    app = BUNDLE(
        exe,
        name="DeepSeek Cereal Box.app",
        icon=None,
        bundle_identifier="com.wmrkl115.cereal-box",
        info_plist={
            "NSHighResolutionCapable": True,
        },
    )
