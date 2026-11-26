# -*- mode: python ; coding: utf-8 -*-

import os
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

# Default to --onedir for instant startup (no 2-7s temp extraction / AV scan)
# and clean PySide6 LGPLv3 relinkability. Set TIMEFORGE_ONEFILE=1 for single-EXE.
ONEFILE = os.environ.get("TIMEFORGE_ONEFILE", "0").strip() == "1"

pikepdf_binaries = collect_dynamic_libs("pikepdf")
pikepdf_hiddenimports = [
    m for m in collect_submodules("pikepdf")
    if not m.startswith("pikepdf.pdfa")
]

block_cipher = None

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=pikepdf_binaries,
    datas=[
        ("assets/timeforge.ico", "assets"),
        ("LICENSE", "."),
        ("THIRD_PARTY_LICENSES.txt", "."),
    ],
    hiddenimports=[
        *pikepdf_hiddenimports,
        "src.core.presets",
        "src.core.handlers.base",
        "src.core.handlers.xmp_utils",
        "src.core.handlers.ooxml_handler",
        "src.core.handlers.ole2_handler",
        "src.core.handlers.pdf_handler",
        "src.core.handlers.image_handler",
        "src.core.handlers.media_handler",
        "src.core.handlers.zip_handler",
        "lxml.etree",
        "lxml._elementpath",
        "piexif",
        "olefile",
        "mutagen",
        "mutagen.mp4",
        "mutagen.id3",
        "mutagen.flac",
        "mutagen.oggvorbis",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "_pytest",
        "pluggy",
        "tkinter",
        "PIL.AvifImagePlugin",
        "PIL.ImageCms",
        "PIL.ImageTk",
        "lxml.objectify",
        "lxml.html",
        "lxml.sax",
        "lxml.builder",
        "lxml.isoschematron",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineQuick",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuickWidgets",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtBluetooth",
        "PySide6.QtNfc",
        "PySide6.QtPositioning",
        "PySide6.QtLocation",
        "PySide6.QtSensors",
        "PySide6.QtSerialPort",
        "PySide6.QtSql",
        "PySide6.QtWebSockets",
        "PySide6.QtOpenGL",
        "PySide6.QtOpenGLWidgets",
        "PySide6.QtDesigner",
        "PySide6.QtHelp",
        "PySide6.QtTest",
        "PySide6.QtNetwork",
        "PySide6.QtSvg",
        "PySide6.QtSvgWidgets",
        "PySide6.QtVirtualKeyboard",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# ---- Post-Analysis Binary & Data Pruning ----
_UNUSED_QT_DLL_PREFIXES = (
    "opengl32sw.dll",
    "d3dcompiler_47.dll",
    "qt6quick",
    "qt6qml",
    "qt6pdf",
    "qt6opengl",
    "qt6network",
    "qt6virtualkeyboard",
    "qt6svg",
    "qt6sql",
    "qt6multimedia",
    "qt6webengine",
)

_KEEP_QT_PLUGINS = {
    "pyside6/plugins/platforms/qwindows.dll",
    "pyside6/plugins/platforms/qoffscreen.dll",
    "pyside6/plugins/styles/qmodernwindowsstyle.dll",
    "pyside6/plugins/imageformats/qico.dll",
}

_DEDUP_MSVC_DLLS = {
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
}


def _should_drop_entry(dest: str) -> bool:
    dl = dest.replace("\\", "/").lower()
    base = os.path.basename(dl)

    # Strip typing stubs and unused pikepdf PDF/A rules
    if dl.endswith(".pyi") or "pikepdf/pdfa/" in dl:
        return True

    # Strip all Qt translation packs (.qm)
    if dl.startswith("pyside6/translations/"):
        return True

    # Strip unused Qt6 DLLs pulled transitively via excluded plugins
    if any(base.startswith(prefix) for prefix in _UNUSED_QT_DLL_PREFIXES):
        return True

    # Keep only required Qt plugins (qwindows, qoffscreen, modernwindowsstyle, qico)
    if dl.startswith("pyside6/plugins/") and dl not in _KEEP_QT_PLUGINS:
        return True

    # Strip unused Pillow C extensions (AVIF is 7.5 MB alone)
    if dl.startswith("pil/") and any(k in base for k in ("_avif", "_imagingcms", "_imagingtk")):
        return True

    # Strip unused lxml subpackages/resources
    if dl.startswith("lxml/"):
        if base.startswith(("objectify", "sax", "builder")):
            return True
        if dl.startswith(("lxml/html/", "lxml/isoschematron/")):
            return True

    # Strip OpenSSL TLS library (offline app; keep libcrypto-3.dll for stdlib _hashlib)
    if base.startswith("libssl-3"):
        return True

    return False


def _filter_binaries(toc):
    kept = []
    seen_msvc = {}
    for dest, src, tc in toc:
        if _should_drop_entry(dest):
            continue
        base = os.path.basename(dest.replace("\\", "/")).lower()
        # Keep exactly one canonical root copy of unhashed MSVC runtime DLLs;
        # leave delvewheel-mangled pikepdf.libs/msvcp140-<hash>.dll untouched.
        if base in _DEDUP_MSVC_DLLS:
            if base not in seen_msvc:
                seen_msvc[base] = (os.path.basename(dest), src, tc)
            elif "/" not in dest.replace("\\", "/"):
                # Prefer existing root copy if present
                seen_msvc[base] = (dest, src, tc)
            continue
        kept.append((dest, src, tc))
    kept.extend(seen_msvc.values())
    return kept


def _filter_datas(toc):
    return [(dest, src, tc) for dest, src, tc in toc if not _should_drop_entry(dest)]


a.binaries = _filter_binaries(a.binaries)
a.datas = _filter_datas(a.datas)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="TimeForge",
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
        icon="assets/timeforge.ico",
        version="assets/version_info.txt",
        manifest="assets/timeforge.manifest",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="TimeForge",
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
        icon="assets/timeforge.ico",
        version="assets/version_info.txt",
        manifest="assets/timeforge.manifest",
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="TimeForge",
    )
