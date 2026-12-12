# -*- mode: python ; coding: utf-8 -*-
# Build:  pyinstaller --noconfirm --clean simple_image_tool.spec
# Output: dist/simple_image_tool (Linux) or dist/simple_image_tool.exe (Windows)
import os

binaries = []
# Windows: python-mpv looks for the DLL next to mpv.py, i.e. the bundle root.
# Put libmpv-2.dll next to this spec to get video playback in the .exe.
# Linux: PyInstaller picks up the system libmpv.so on its own; main.py makes
# python-mpv load that bundled copy instead of the one on the user's system.
if os.name == 'nt' and os.path.isfile('libmpv-2.dll'):
    binaries.append(('libmpv-2.dll', '.'))

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=[('assets/icon.png', 'assets')],  # window icon, loaded at runtime
    # PIL._tkinter_finder: needed by ImageTk, PyInstaller misses it.
    # psycopg_binary: psycopg loads its compiled part (with libpq) dynamically.
    hiddenimports=['PIL._tkinter_finder', 'psycopg_binary'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='simple_image_tool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/icon.ico',  # file icon of the .exe (ignored on Linux)
)
