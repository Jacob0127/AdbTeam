# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['team_client.py'],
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

# PyInstaller's PyQt6 hook collects optional QtGui image-format helpers even
# when no Pdf binding is imported.  Our UI uses PNG/icons only; remove QtPdf
# and its JPEG-free PDF image plugin while keeping every platform/OpenGL
# backend and QtGui's other image formats.
a.binaries = [entry for entry in a.binaries
              if not entry[0].replace('\\', '/').lower().endswith(('qt6pdf.dll', '/qpdf.dll'))]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='AdbForwardTeam',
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
    icon=['team.ico'],
)
