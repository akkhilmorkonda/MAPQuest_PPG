# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for the bench GUI (expo/host/bench_gui.py). See README.md here.
#
#   pyinstaller --noconfirm --clean expo/packaging/bench_gui.spec
#
# One-folder, windowed build: dist/MAPQuest-bench/ on Windows (MAPQuest-bench.exe
# beside _internal/), dist/MAPQuest-bench.app on macOS. Build on each OS for that
# OS; PyInstaller does not cross-compile. On macOS the target architecture is the
# one of the Python running PyInstaller (arm64 or x86_64).
#
# Environment:
#   MAPQUEST_BENCH_VERSION   version written into the macOS Info.plist (default 0.0.0)
#   MAPQUEST_BENCH_CONSOLE=1 build with a console window, for debugging import errors

import os
import sys
from pathlib import Path

REPO = Path(SPECPATH).resolve().parents[1]            # SPECPATH is this file's folder
HOST = REPO / "expo" / "host"
NAME = "MAPQuest-bench"
VERSION = os.environ.get("MAPQUEST_BENCH_VERSION", "0.0.0")
CONSOLE = os.environ.get("MAPQUEST_BENCH_CONSOLE") == "1"

# expotool, usb_bridge sit beside bench_gui.py; mapquest and irbtool are found at
# run time by expotool/__init__.py from the repo layout, so the analysis needs
# their folders on its path instead (the runtime hook explains the rest).
pathex = [str(HOST), str(REPO / "host"), str(REPO / "irb" / "host")]

# pyserial is imported inside functions (usb_bridge.py, irbtool/link.py), and
# serial.tools.list_ports picks its backend by OS at import time.
hiddenimports = ["serial", "serial.tools", "serial.tools.list_ports", "serial.tools.list_ports_common",
                 "expotool.hub", "irbtool.mock"]
if sys.platform == "win32":
    hiddenimports += ["serial.serialwin32", "serial.win32", "serial.tools.list_ports_windows"]
else:
    hiddenimports += ["serial.serialposix", "serial.tools.list_ports_posix"]
    if sys.platform == "darwin":
        hiddenimports += ["serial.tools.list_ports_osx"]

# Not used by the bench GUI. opencv is in host/requirements.txt for gauge videos;
# the rest is test or notebook tooling, or GUI toolkits matplotlib can use but we
# do not (the GUI draws with TkAgg only).
excludes = [
    "cv2", "pytest", "_pytest", "pluggy", "IPython", "jedi", "notebook", "jupyter", "jupyter_client",
    "ipykernel", "tornado", "PyQt5", "PyQt6", "PySide2", "PySide6", "qtpy", "wx", "gi", "gtk",
    "matplotlib.backends.backend_qt", "matplotlib.backends.backend_qtagg", "matplotlib.backends.backend_qtcairo",
    "matplotlib.backends.backend_qt5", "matplotlib.backends.backend_qt5agg", "matplotlib.backends.backend_wx",
    "matplotlib.backends.backend_wxagg", "matplotlib.backends.backend_gtk3", "matplotlib.backends.backend_gtk4",
    "matplotlib.backends.backend_webagg", "matplotlib.backends.backend_nbagg",
]

a = Analysis(
    [str(HOST / "bench_gui.py")],
    pathex=pathex,
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={"matplotlib": {"backends": ["TkAgg"]}},
    runtime_hooks=[str(Path(SPECPATH) / "rthook_expotool.py")],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=CONSOLE,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,        # PyInstaller ad-hoc signs on macOS; no Developer ID
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=NAME,
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=f"{NAME}.app",
        icon=None,
        bundle_identifier="local.mapquest.bench",
        version=VERSION,
        info_plist={
            "CFBundleDisplayName": "MAPQuest bench",
            "CFBundleShortVersionString": VERSION,
            "NSHighResolutionCapable": True,
            # App Nap would throttle the 50 ms poll and the serial reader when the
            # window is hidden, and the board's USB stream could then drop lines.
            "NSAppSleepDisabled": True,
        },
    )
