# -*- mode: python ; coding: utf-8 -*-
"""CamSimGBS 打包配置（PyInstaller onedir）。

产物：dist/CamSimGBS/CamSimGBS.exe
外置依赖由 scripts/build.ps1 复制到 bin/ 下，不打进包内。
"""
import os

HERE = os.path.abspath(SPECPATH)

a = Analysis(
    [os.path.join(HERE, "sim_shell.py")],
    pathex=[HERE],
    binaries=[],
    datas=[
        (os.path.join(HERE, "assets"), "assets"),
        (os.path.join(HERE, "config", "mediamtx.yml"), "config"),
        (os.path.join(HERE, "config", "onvif.json"), "config"),
        (os.path.join(HERE, "config", "gb28181.json"), "config"),
        (os.path.join(HERE, "config", "recording.json"), "config"),
        (os.path.join(HERE, "config", "network.json"), "config"),
        (os.path.join(HERE, "config", "alarm.json"), "config"),
    ],
    hiddenimports=[
        "onvif.onvif_server",
        "gb28181.device",
        "gb28181.ptz",
        "gb28181.alarm",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest", "numpy", "PIL", "matplotlib", "scipy", "pandas",
        "setuptools", "pip", "wheel",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CamSimGBS",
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
    icon=os.path.join(HERE, "assets", "icon.ico"),
    version=(os.path.join(HERE, "build_version_info.txt")
             if os.path.exists(os.path.join(HERE, "build_version_info.txt"))
             else os.path.join(HERE, "scripts", "version_info.txt")),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CamSimGBS",
)
