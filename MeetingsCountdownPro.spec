# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Meetings Countdown Pro."""

import os
import sys
import sysconfig
from pathlib import Path

# Import version from the package so there's a single source of truth
sys.path.insert(0, SPECPATH)
from meetings_countdown_pro import __version__

# Oldest macOS the bundle supports. Qt 6.11 requires macOS 13.
MIN_MACOS = "13.0"

# The bundled interpreter must not target a newer macOS than MIN_MACOS.
# Homebrew Python is built for the host OS (e.g. macOS 27), which produces
# an app that won't launch on older releases. Use the python.org installer.
_py_target = sysconfig.get_config_var("MACOSX_DEPLOYMENT_TARGET") or "0"
if tuple(map(int, _py_target.split("."))) > tuple(map(int, MIN_MACOS.split("."))):
    raise SystemExit(
        f"Python at {sys.executable} targets macOS {_py_target}, newer than "
        f"the app's minimum of macOS {MIN_MACOS}. Build with the python.org "
        f"framework installer instead (see CONTRIBUTING.md)."
    )


def _version_tuple(text):
    return tuple(int(part) for part in text.split("."))


# Qt must not target a newer macOS either. Qt minor releases raise their
# minimum (6.12 needs macOS 14.4), and pip will happily install one.
import subprocess  # noqa: E402
import PyQt6  # noqa: E402

_qtcore = Path(PyQt6.__file__).parent / "Qt6/lib/QtCore.framework/Versions/A/QtCore"
_build = subprocess.run(["vtool", "-show-build", str(_qtcore)], capture_output=True, text=True)
_qt_minos = next(
    (line.split()[1] for line in _build.stdout.splitlines() if line.strip().startswith("minos")),
    None,
)
if _qt_minos is None:
    raise SystemExit(f"Could not read the minimum macOS of {_qtcore} with vtool: {_build.stderr.strip()}")
if _version_tuple(_qt_minos) > _version_tuple(MIN_MACOS):
    raise SystemExit(
        f"The installed Qt requires macOS {_qt_minos}, newer than the app's minimum "
        f"of macOS {MIN_MACOS}. Install a Qt version that supports it (see the cap "
        f"in requirements.txt), or raise MIN_MACOS deliberately."
    )

block_cipher = None

ROOT = Path(SPECPATH)

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        # In-package SVG assets (menu bar icon, clapperboard, etc.)
        (str(ROOT / "meetings_countdown_pro" / "assets"), "meetings_countdown_pro/assets"),
    ],
    hiddenimports=[
        # pyobjc frameworks used at runtime
        "objc",
        "EventKit",
        "Foundation",
        # PyQt6 plugins that PyInstaller sometimes misses
        "PyQt6.QtSvg",
        "PyQt6.QtMultimedia",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Trim unused Qt modules to reduce bundle size
        "PyQt6.QtWebEngine",
        "PyQt6.QtWebEngineCore",
        "PyQt6.QtWebEngineWidgets",
        "PyQt6.QtDesigner",
        "PyQt6.QtQml",
        "PyQt6.QtQuick",
        "PyQt6.Qt3DCore",
        "PyQt6.Qt3DRender",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MeetingsCountdownPro",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # GUI app, no terminal window
    target_arch=None,       # Build for current architecture
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="MeetingsCountdownPro",
)

app = BUNDLE(
    coll,
    name="Meetings Countdown Pro.app",
    icon=str(ROOT / "assets" / "AppIcon.icns"),
    bundle_identifier="com.axeltech.meetings-countdown-pro",
    version=__version__,
    info_plist={
        "CFBundleName": "Meetings Countdown Pro",
        "CFBundleDisplayName": "Meetings Countdown Pro",
        "CFBundleShortVersionString": __version__,
        "CFBundleVersion": __version__,
        "LSMinimumSystemVersion": MIN_MACOS,
        "LSUIElement": True,            # Menu-bar app — no Dock icon
        "NSCalendarsUsageDescription":
            "Meetings Countdown Pro needs calendar access to show "
            "upcoming meetings and start countdowns before they begin.",
        "NSCalendarsFullAccessUsageDescription":
            "Meetings Countdown Pro needs calendar access to show "
            "upcoming meetings and start countdowns before they begin.",
        "NSMicrophoneUsageDescription":
            "This app does not use the microphone.",
        "NSHighResolutionCapable": True,
    },
)
