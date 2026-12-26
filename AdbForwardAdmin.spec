# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['team_admin.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['PyQt6.QtPdf', 'PyQt6.QtPdfWidgets'],
    noarchive=False,
    optimize=0,
)

# Keep the independent admin build equally small without removing Qt's
# software OpenGL fallback or any required platform/image plugin.
a.binaries = [entry for entry in a.binaries
              if not entry[0].replace('\\', '/').lower().endswith(('qt6pdf.dll', '/qpdf.dll'))]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='AdbForwardAdmin',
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
    icon=['admin.ico'],
)
