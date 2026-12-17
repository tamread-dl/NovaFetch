# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for NovaFetch — one-folder, three executables.

Build (from repo root, venv with deps + pyinstaller installed):
    pyinstaller packaging/novafetch.spec --noconfirm
or use build-windows.bat / build-linux.sh, which also copy the
browser extension next to the executables.

Layout produced in dist/NovaFetch/:
    NovaFetch.exe       windowed GUI (no console flash)
    novafetch-cli.exe   console CLI (download/list/scheduler/...)
    novafetch-host.exe  console native-messaging host (browser stdio)
    _internal/          shared Python/Qt payload (one-folder)
    extension/          added by the build scripts (browser loads it
                        unpacked from this stable path); a copy is
                        also bundled in _internal/extension so the
                        raw bundle is self-contained

Why one-folder, not one-file: Qt apps start noticeably faster (no
self-extraction to %TEMP% on every launch), the native-messaging
host gets a stable on-disk path the browser can launch, and
one-file self-extracting binaries draw far more antivirus false
positives. The installer/portable zip hide the folder anyway.

Why three exes: the GUI must be windowed (no console), the native
host must be a stdio console process, and CLI users need a console
for progress output. They share one _internal payload via COLLECT.
The CLI/host analyses exclude PySide6 entirely (Qt is lazy-imported
by the gui subcommand only), so browser-launch startup stays fast.
"""

import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent
IS_WINDOWS = sys.platform == "win32"

# Single source of truth for the version.
_init = (ROOT / "novafetch" / "__init__.py").read_text(encoding="utf-8")
VERSION = re.search(r'__version__ = "([^"]+)"', _init).group(1)
_version_tuple = tuple(int(p) for p in VERSION.split(".")) + (0,)


def version_info(internal_name, original_filename, description):
    """Windows VERSIONINFO resource (None off Windows)."""
    if not IS_WINDOWS:
        return None
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )

    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=_version_tuple,
            prodvers=_version_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "NovaFetch"),
                            StringStruct(
                                "FileDescription", description
                            ),
                            StringStruct("FileVersion", VERSION),
                            StringStruct("InternalName", internal_name),
                            StringStruct(
                                "LegalCopyright",
                                "Copyright (c) NovaFetch contributors. "
                                "MIT License.",
                            ),
                            StringStruct(
                                "OriginalFilename", original_filename
                            ),
                            StringStruct("ProductName", "NovaFetch"),
                            StringStruct("ProductVersion", VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )


ICON = (
    str(ROOT / "packaging" / "icons" / "novafetch.ico")
    if IS_WINDOWS
    else None
)

# Qt modules NovaFetch never imports (only QtCore/Gui/Widgets are
# used). Excluding them keeps the bundle lean — the full PySide6
# wheel ships WebEngine/Pdf/3D/Multimedia we don't want.
QT_EXCLUDES = [
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineGui",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebChannel",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtDesigner",
    "PySide6.QtBluetooth",
    "PySide6.QtPositioning",
    "PySide6.QtSerialPort",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtXml",
]
COMMON_EXCLUDES = ["tkinter", "test", "unittest", "pytest", "PIL"]
HIDDEN_IMPORTS = [
    # keyring picks its backend dynamically per OS.
    *collect_submodules("keyring"),
    "socksio",  # httpx SOCKS5 transport, imported lazily
]

datas = [
    # Browser extension (also copied next to the exe by build
    # scripts/installer; see module docstring).
    (str(ROOT / "extension"), "extension"),
    # QSS themes, loaded via Path(__file__).parent / "themes".
    (
        str(ROOT / "novafetch" / "ui" / "themes"),
        "novafetch/ui/themes",
    ),
    (str(ROOT / "packaging" / "icons"), "packaging/icons"),
]

gui_analysis = Analysis(
    [str(ROOT / "packaging" / "entry_gui.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    runtime_hooks=[],
    excludes=COMMON_EXCLUDES + QT_EXCLUDES,
    noarchive=False,
)

# The PySide6 hook collects *every* Qt library/plugin/translation
# regardless of module excludes (~90 MB of Quick/Qml/Pdf we never
# load). Filter the collected binaries/datas down to what
# QtCore/Gui/Widgets actually need. Names differ per OS
# (libQt6Quick.so.6 vs Qt6Quick.dll) — match on the stem.
_UNUSED_QT_STEMS = (
    "qt6quick", "qt6qml", "qt6pdf", "qt6virtualkeyboard",
    "qt6eglfs", "qt63d", "qt6multimedia", "qt6webengine",
    "qt6webchannel", "qt6bluetooth", "qt6positioning",
    "qt6serialport", "qt6sql", "qt6test", "qt6designer",
    "qt6xml", "qt6charts", "qt6datavisualization", "qt6sensors",
    "qt6remoteobjects", "qt6scxml", "qt6statecharts",
    "qt6texttospeech", "qt6location", "qt6nfc", "qt6websockets",
    "qt6httpserver", "qt6grpc", "qt6protobuf",
)
_UNUSED_PLUGIN_DIRS = (
    "egldeviceintegrations", "wayland-decoration-client",
    "wayland-graphics-integration-client",
    "wayland-shell-integration", "xcbglintegrations",
    "networkinformation", "tls", "sqldrivers", "multimedia",
    "qmltooling", "designer", "position", "sensors",
)


def _keep_bundle_item(dest_name: str) -> bool:
    path = dest_name.replace("\\", "/").lower()
    base = path.rsplit("/", 1)[-1]
    stem = base[3:] if base.startswith("lib") else base
    if any(stem.startswith(s) for s in _UNUSED_QT_STEMS):
        return False
    if "/qt/translations/" in path:
        # UI strings are English source; Qt falls back cleanly.
        return False
    if "/qt/plugins/" in path:
        plugin_dir = path.split("/qt/plugins/", 1)[1].split("/", 1)[0]
        if plugin_dir in _UNUSED_PLUGIN_DIRS:
            return False
    return True


gui_analysis.binaries = [
    item for item in gui_analysis.binaries if _keep_bundle_item(item[0])
]
gui_analysis.datas = [
    item for item in gui_analysis.datas if _keep_bundle_item(item[0])
]
cli_analysis = Analysis(
    [str(ROOT / "packaging" / "entry_cli.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    runtime_hooks=[],
    excludes=COMMON_EXCLUDES + ["PySide6"],
    noarchive=False,
)
host_analysis = Analysis(
    [str(ROOT / "packaging" / "entry_host.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=COMMON_EXCLUDES + ["PySide6"],
    noarchive=False,
)

gui_exe = EXE(
    PYZ(gui_analysis.pure),
    gui_analysis.scripts,
    [],
    exclude_binaries=True,
    name="NovaFetch",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX + Qt DLLs = AV false positives; keep it off
    console=False,  # windowed GUI, no console flash
    icon=ICON,
    version=version_info(
        "NovaFetch", "NovaFetch.exe", "NovaFetch download manager"
    ),
)
cli_exe = EXE(
    PYZ(cli_analysis.pure),
    cli_analysis.scripts,
    [],
    exclude_binaries=True,
    name="novafetch-cli",
    debug=False,
    strip=False,
    upx=False,
    console=True,
    icon=ICON,
    version=version_info(
        "novafetch-cli",
        "novafetch-cli.exe",
        "NovaFetch command-line interface",
    ),
)
host_exe = EXE(
    PYZ(host_analysis.pure),
    host_analysis.scripts,
    [],
    exclude_binaries=True,
    name="novafetch-host",
    debug=False,
    strip=False,
    upx=False,
    console=True,  # stdio protocol with the browser
    icon=ICON,
    version=version_info(
        "novafetch-host",
        "novafetch-host.exe",
        "NovaFetch browser native-messaging host",
    ),
)

coll = COLLECT(
    gui_exe,
    gui_analysis.binaries,
    gui_analysis.datas,
    cli_exe,
    cli_analysis.binaries,
    cli_analysis.datas,
    host_exe,
    host_analysis.binaries,
    host_analysis.datas,
    strip=False,
    upx=False,
    name="NovaFetch",
)
