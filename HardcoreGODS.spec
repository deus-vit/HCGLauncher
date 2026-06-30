# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['launcher.py'],
    pathex=[],
    binaries=[],
    datas=[('logo.png', '.'), ('icon.png', '.'), ('bg.jpg', '.'), ('fonts', 'fonts')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Módulos PySide6 que no usamos (evita que PyInstaller los detecte
        # como imports y arrastre sus DLLs de Qt asociadas).
        'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuick3D', 'PySide6.QtQuickWidgets',
        'PySide6.QtQuickControls2', 'PySide6.QtPdf', 'PySide6.QtPdfWidgets',
        'PySide6.QtVirtualKeyboard', 'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets',
        'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets',
        'PySide6.Qt3DCore', 'PySide6.Qt3DRender', 'PySide6.Qt3DAnimation', 'PySide6.Qt3DExtras',
        'PySide6.Qt3DInput', 'PySide6.Qt3DLogic',
        'PySide6.QtCharts', 'PySide6.QtDataVisualization', 'PySide6.QtBluetooth',
        'PySide6.QtSerialPort', 'PySide6.QtSensors', 'PySide6.QtPositioning',
        'PySide6.QtRemoteObjects', 'PySide6.QtTest', 'PySide6.QtDesigner',
        'PySide6.QtHelp', 'PySide6.QtSql', 'PySide6.QtXml', 'PySide6.QtNfc',
        'PySide6.QtStateMachine', 'PySide6.QtWebChannel', 'PySide6.QtWebSockets',
        'PySide6.QtSvg', 'PySide6.QtSvgWidgets', 'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets',
        # stdlib: solo excluir lo que definitivamente no tiene dependencias
        'tkinter', 'unittest',
    ],
    noarchive=False,
    optimize=2,
)

# ── Filtro de binarios ────────────────────────────────────────────────────────
# PyInstaller a veces arrastra DLLs de Qt aunque el módulo Python esté en
# 'excludes', porque los detecta como dependencia transitiva de otro binario.
# Se eliminan explícitamente aquí, después del análisis.
BINARIOS_EXCLUIR = [
    # Qt DLLs que no necesitamos
    'opengl32sw',       # renderer software de OpenGL (solo para QML/WebEngine)
    'Qt6Pdf',
    'Qt6VirtualKeyboard',
    'Qt6Svg',
    'Qt6Qml',
    'Qt6Quick',
    'Qt6QmlMeta',
    'Qt6QmlModels',
    'Qt6QmlWorkerScript',
    # Imageformat plugins innecesarios
    # (PNG está integrado en Qt6Gui; solo necesitamos JPEG para bg.jpg)
    'qpdf',
    'qwbmp',
    'qicns',
    'qtga',
    'qtiff',
    'qsvg',
    'qwebp',
    'qgif',
    # Icon engine para SVG (no usamos íconos SVG)
    'qsvgicon',
    # Platform plugins extras (solo qwindows es necesario en Windows)
    'qdirect2d',
    'qoffscreen',
    'qminimal',
    # Input / touch / network plugins innecesarios
    'qtvirtualkeyboardplugin',
    'qtuiotouchplugin',
    'qnetworklistmanager',
]

def _excluir_binario(nombre):
    n = nombre.lower().replace('\\', '/').split('/')[-1]
    return any(ex.lower() in n for ex in BINARIOS_EXCLUIR)

a.binaries = [b for b in a.binaries if not _excluir_binario(b[0])]

# ── Filtro de datos ───────────────────────────────────────────────────────────
# Los archivos .qm son traducciones de Qt para ~40 idiomas. Esta app está
# en español fijo y no usa QTranslator, así que son peso muerto puro.
a.datas = [d for d in a.datas if not d[0].lower().endswith('.qm')]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='HardcoreGODS',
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
    icon=['icon.ico'],
)
