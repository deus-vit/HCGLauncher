import sys
import os
import json
import threading
import concurrent.futures
import subprocess
import re
import shutil
import time
import hashlib
import traceback
import requests
import minecraft_launcher_lib as mclib

from PySide6.QtCore import (Qt, QTimer, Signal, QObject, QPoint,
                              QPropertyAnimation, QEasingCurve)
from PySide6.QtGui import (QPixmap, QPainter, QColor, QPen, QPainterPath,
                            QLinearGradient, QIcon, QPolygon, QFontDatabase,
                            QFont)
from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QLineEdit, QPushButton,
    QVBoxLayout, QHBoxLayout, QProgressBar,
    QGraphicsDropShadowEffect, QGraphicsOpacityEffect,
    QFrame, QFileDialog, QScrollArea, QTextBrowser
)

# ─── RUTAS ────────────────────────────────────────────────────────────────────
if getattr(sys, 'frozen', False):
    LAUNCHER_DIR = os.path.dirname(sys.executable)
    _BUNDLE_DIR  = sys._MEIPASS
else:
    LAUNCHER_DIR = os.path.dirname(os.path.abspath(__file__))
    _BUNDLE_DIR  = LAUNCHER_DIR

MANIFEST_URL      = "https://storage.googleapis.com/hardcoregods-mods/manifest.json"
MC_VERSION        = "1.21.1"
FABRIC_VERSION    = "0.19.3"
SHARED_MC_DIR     = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), ".minecraft")
CONFIG_FILE  = os.path.join(LAUNCHER_DIR, "config.json")
LOGO_FILE    = os.path.join(_BUNDLE_DIR, "logo.png")
ICON_FILE    = os.path.join(_BUNDLE_DIR, "icon.png")
BG_FILE      = os.path.join(_BUNDLE_DIR, "bg.jpg")
FONTS_DIR    = os.path.join(_BUNDLE_DIR, "fonts")

WIN_W, WIN_H = 560, 760

# ─── LOG / CONSOLA ────────────────────────────────────────────────────────────
# Todo lo que pasa en el launcher queda registrado en launcher.log (junto al
# exe) y se refleja en la consola integrada. Como el exe va empaquetado SIN
# ventana de consola (sys.stdout puede no existir), print() no es confiable:
# este log es la única fuente de verdad para diagnosticar crashes.
LOG_FILE  = os.path.join(LAUNCHER_DIR, "launcher.log")
_log_lock = threading.Lock()
_log_hook = [None]   # lo conecta el Launcher para reflejar el log en la UI

def registrar_log(msg):
    linea = time.strftime("[%H:%M:%S] ") + str(msg)
    with _log_lock:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(linea + "\n")
        except Exception:
            pass
    hook = _log_hook[0]
    if hook is not None:
        try:
            hook(linea)
        except Exception:
            pass

def _excepthook(tipo, valor, tb):
    registrar_log("ERROR NO CONTROLADO:\n" +
                  "".join(traceback.format_exception(tipo, valor, tb)))

# Cualquier excepción no capturada (en el hilo principal o en hilos de fondo)
# queda en el log en vez de tumbar el proceso en silencio.
sys.excepthook = _excepthook
threading.excepthook = lambda args: _excepthook(
    args.exc_type, args.exc_value, args.exc_traceback)


# ─── HELPERS ──────────────────────────────────────────────────────────────────
def cargar_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"usuario": "", "ram": "2", "version_instalada": "0.0.0", "install_path": ""}


def guardar_config(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as e:
        registrar_log(f"No se pudo guardar config: {e}")


def obtener_manifest():
    try:
        url = f"{MANIFEST_URL}?t={int(time.time())}"
        r = requests.get(url, timeout=10, headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
        r.raise_for_status()
        m = r.json()
        # Validación mínima: un manifest sin estos campos rompería todo el
        # flujo más adelante con errores crípticos — mejor tratarlo como
        # "sin conexión" y loguear el motivo.
        for clave in ("version", "files"):
            if clave not in m:
                raise ValueError(f"manifest sin campo '{clave}'")
        return m
    except Exception as e:
        registrar_log(f"No se pudo obtener el manifest: {e}")
        return None



def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        # Bloques de 1MB: con 8KB, verificar un pack de 500MB tardaba varias
        # veces más por puro overhead del bucle en Python.
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def formatear_bytes(b):
    if b < 1024:
        return f"{b} B"
    if b < 1024 * 1024:
        return f"{b / 1024:.1f} KB"
    if b < 1024 * 1024 * 1024:
        return f"{b / 1024 / 1024:.1f} MB"
    return f"{b / 1024 / 1024 / 1024:.2f} GB"


def formatear_tiempo(segundos):
    segundos = int(segundos)
    if segundos < 60:
        return f"{segundos}s"
    minutos, segundos = divmod(segundos, 60)
    if minutos < 60:
        return f"{minutos}m {segundos}s"
    horas, minutos = divmod(minutos, 60)
    return f"{horas}h {minutos}m"


# Tamaño aproximado de "Minecraft vanilla + Fabric" para repartir el peso del
# instalador entre los pasos 1/2 (instalación) y 3 (descarga del pack) en la
# barra de progreso unificada.
ESTIMATED_MC_BYTES = 600 * 1024 * 1024


class DescargaIncompleta(Exception):
    """Algunos archivos no se pudieron descargar (404 permanente, timeout
    persistente, etc.) pero el resto del pack quedó bien. Se distingue de un
    error fatal para poder ofrecer "Continuar descarga" en vez de obligar a
    reinstalar todo desde cero."""
    def __init__(self, fallidos):
        self.fallidos = fallidos
        super().__init__("No se pudieron descargar: " + ", ".join(fallidos[:3]) +
                          (f" y {len(fallidos) - 3} más" if len(fallidos) > 3 else ""))


def _encontrar_java_mc(mc_dir, mc_ver):
    """Devuelve la ruta completa al java.exe que Minecraft instaló, o None."""
    import glob as _glob
    try:
        version_json = os.path.join(mc_dir, "versions", mc_ver, f"{mc_ver}.json")
        if os.path.exists(version_json):
            with open(version_json, encoding="utf-8") as f:
                vdata = json.load(f)
            componente = vdata.get("javaVersion", {}).get("component", "java-runtime-gamma")
        else:
            componente = "java-runtime-gamma"

        # La estructura real de MC anida el componente: runtime/<comp>/<os>/<comp>/bin/java.exe
        # Usamos glob recursivo para cubrir cualquier variante de anidado.
        candidatos = [componente, "java-runtime-delta", "java-runtime-gamma", "java-runtime-alpha"]
        runtime_base = os.path.join(mc_dir, "runtime")
        for comp in dict.fromkeys(candidatos):
            comp_dir = os.path.join(runtime_base, comp)
            if not os.path.isdir(comp_dir):
                continue
            # glob recursivo: encuentra java.exe en cualquier /bin/ bajo comp_dir
            hits = _glob.glob(os.path.join(comp_dir, "**", "bin", "java.exe"), recursive=True)
            if hits:
                return hits[0]
    except Exception as e:
        registrar_log(f"_encontrar_java_mc: {e}")
    return None


def get_disk_free(path):
    try:
        if os.name == "nt":
            import ctypes
            free = ctypes.c_ulonglong(0)
            ctypes.windll.kernel32.GetDiskFreeSpaceExW(
                ctypes.c_wchar_p(path), None, None, ctypes.pointer(free))
            return free.value
        else:
            st = os.statvfs(path)
            return st.f_bavail * st.f_frsize
    except Exception:
        return 0


# ─── ANIMACIONES ──────────────────────────────────────────────────────────────
def animar_apertura(widget):
    effect = QGraphicsOpacityEffect(widget)
    widget.setGraphicsEffect(effect)
    fade = QPropertyAnimation(effect, b"opacity", widget)
    fade.setDuration(180)
    fade.setStartValue(0.0)
    fade.setEndValue(1.0)
    fade.setEasingCurve(QEasingCurve.OutCubic)
    fade.start(QPropertyAnimation.DeleteWhenStopped)


def animar_cierre(widget, callback=None):
    effect = widget.graphicsEffect()
    if not isinstance(effect, QGraphicsOpacityEffect):
        effect = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(effect)
    fade = QPropertyAnimation(effect, b"opacity", widget)
    fade.setDuration(140)
    fade.setStartValue(1.0)
    fade.setEndValue(0.0)
    fade.setEasingCurve(QEasingCurve.InCubic)
    if callback:
        fade.finished.connect(callback)
    fade.start(QPropertyAnimation.DeleteWhenStopped)


# ─── BRIDGE ───────────────────────────────────────────────────────────────────
class Bridge(QObject):
    set_estado      = Signal(str, str)
    set_boton       = Signal(str, str, bool)
    set_progreso    = Signal(float, str, str, str)
    bloquear_ui     = Signal(bool)
    cerrar          = Signal()
    pildora         = Signal(str, str, str)
    log_linea       = Signal(str)
    enable_verificar = Signal(bool)


# Ancho del panel de consola acoplado a la izquierda de la ventana.
CONSOLE_W = 430


# ─── FONDO ────────────────────────────────────────────────────────────────────
class BackgroundWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.bg_pixmap = QPixmap(BG_FILE) if os.path.exists(BG_FILE) else None

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        if self.bg_pixmap:
            scaled = self.bg_pixmap.scaled(
                self.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            x = (self.width() - scaled.width()) // 2
            y = (self.height() - scaled.height()) // 2
            p.drawPixmap(x, y, scaled)
        else:
            p.fillRect(self.rect(), QColor("#0d1117"))
        g = QLinearGradient(0, 0, 0, self.height())
        g.setColorAt(0.0, QColor(8, 12, 20, 140))
        g.setColorAt(0.6, QColor(8, 12, 20, 215))
        g.setColorAt(1.0, QColor(4, 8, 16, 250))
        p.fillRect(self.rect(), g)


# ─── CARD ─────────────────────────────────────────────────────────────────────
class Card(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("border: none; background: transparent;")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(0, 0, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(rect, 18, 18)
        g = QLinearGradient(0, 0, 0, self.height())
        g.setColorAt(0.0, QColor(12, 16, 26, 245))
        g.setColorAt(1.0, QColor(6, 10, 20, 245))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawPath(path)
        pen = QPen(QColor(180, 150, 0, 100))
        pen.setWidth(1)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)


# ─── PÍLDORA ──────────────────────────────────────────────────────────────────
class StatusPill(QFrame):
    COLORS = {
        "ok":   ("#22c55e", "#0e2a1c", "#1f5238"),
        "warn": ("#f59e0b", "#2a1e08", "#5a3d10"),
        "err":  ("#ef4444", "#2a0e0e", "#4a3c00"),
        "info": ("#fcd34d", "#1a1600", "#4a3c00"),
    }

    def __init__(self):
        super().__init__()
        self._tipo = "info"
        self.setFixedHeight(40)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addStretch()
        self.inner = QFrame()
        self.inner.setFixedHeight(34)
        inner_lay = QHBoxLayout(self.inner)
        inner_lay.setContentsMargins(14, 0, 14, 0)
        inner_lay.setSpacing(10)
        self.dot = QLabel()
        self.dot.setFixedSize(8, 8)
        inner_lay.addWidget(self.dot)
        self.lbl = QLabel("Verificando...")
        self.lbl.setStyleSheet("color: #e8eef5; background: transparent; border: none;")
        f = self.lbl.font()
        f.setFamily("Inter 18pt")
        f.setPixelSize(12)
        f.setWeight(QFont.Medium)
        self.lbl.setFont(f)
        inner_lay.addWidget(self.lbl)
        layout.addWidget(self.inner)
        layout.addStretch()
        self._aplicar()

    def setEstado(self, texto, tipo="info"):
        self._tipo = tipo if tipo in self.COLORS else "info"
        self.lbl.setText(texto)
        self.inner.adjustSize()
        self._aplicar()

    def _aplicar(self):
        dot_c, bg, border = self.COLORS[self._tipo]
        self.dot.setStyleSheet(f"background: {dot_c}; border-radius: 4px; border: none;")
        self.inner.setStyleSheet(f"""
            QFrame {{ background: {bg}; border: 1px solid {border}; border-radius: 17px; }}
            QLabel {{ border: none; background: transparent; }}
        """)


# ─── SELECTOR RAM ─────────────────────────────────────────────────────────────
class CustomSelect(QFrame):
    valueChanged = Signal(str)

    def __init__(self, options, initial=None, parent=None):
        super().__init__(parent)
        self.options = options
        self.current = initial if initial in options else options[0]
        self._popup = None
        self._ultimo_cierre = 0
        self.setFixedHeight(42)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event):
        if time.time() - self._ultimo_cierre < 0.2:
            return
        if self._popup and self._popup.isVisible():
            self._popup.close()
            self._popup = None
            self._ultimo_cierre = time.time()
        else:
            self._abrir_popup()

    def _abrir_popup(self):
        self._popup = QFrame(self.window(),
            Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self._popup.setAttribute(Qt.WA_TranslucentBackground)
        inner = QFrame(self._popup)
        inner.setObjectName("popupInner")
        inner.setStyleSheet("""
            QFrame#popupInner { background: #0d1117; border: 1px solid #4a3c00; border-radius: 10px; }
        """)
        v = QVBoxLayout(inner)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(2)
        for opt in self.options:
            btn = QPushButton(opt)
            btn.setFixedHeight(34)
            btn.setCursor(Qt.PointingHandCursor)
            es_actual = (opt == self.current)
            btn.setStyleSheet(f"""
                QPushButton {{
                    text-align: left; padding-left: 14px;
                    background: {'#6a5000' if es_actual else 'transparent'};
                    color: white; border: none; border-radius: 7px;
                    font-family: 'Inter 18pt'; font-size: 14px;
                }}
                QPushButton:hover {{ background: #4a3800; }}
            """)
            btn.clicked.connect(lambda _, v=opt: self._seleccionar(v))
            v.addWidget(btn)
        outer = QVBoxLayout(self._popup)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(inner)
        self._popup.setFixedSize(self.width(), 34 * len(self.options) + 16)
        gp = self.mapToGlobal(self.rect().bottomLeft())
        self._popup.move(gp.x(), gp.y() + 4)
        oc = self._popup.closeEvent
        def on_close(e):
            self._ultimo_cierre = time.time()
            self._popup = None
            oc(e)
        self._popup.closeEvent = on_close
        self._popup.show()
        animar_apertura(self._popup)

    def _seleccionar(self, v):
        self.current = v
        self.valueChanged.emit(v)
        if self._popup:
            self._popup.close()
            self._popup = None
        self._ultimo_cierre = time.time()
        self.update()

    def value(self): return self.current

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(0, 0, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(10, 14, 24, 220))
        p.drawPath(path)
        pen = QPen(QColor("#4a3c00"))
        pen.setWidth(1)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.setPen(QColor("white"))
        f = p.font()
        f.setFamily("Inter 18pt")
        f.setPixelSize(14)
        p.setFont(f)
        text_rect = self.rect().adjusted(14, 0, -32, 0)
        p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, self.current)
        cx = self.width() - 20
        cy = self.height() // 2
        p.setBrush(QColor("#d4a017"))
        p.setPen(Qt.NoPen)
        poly = QPolygon([QPoint(cx-5, cy-2), QPoint(cx+5, cy-2), QPoint(cx, cy+4)])
        p.drawPolygon(poly)


# ─── INSTALL MODAL ────────────────────────────────────────────────────────────
class InstallModal(QFrame):
    confirmed = Signal(str)
    cancelled = Signal()
    ESTIMATED_MC = 600 * 1024 * 1024

    def __init__(self, pack_size_bytes, parent=None):
        super().__init__(parent)
        self.pack_size  = pack_size_bytes
        self.total_size = pack_size_bytes + self.ESTIMATED_MC
        self.setStyleSheet("background: rgba(0,0,0,180);")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignCenter)
        card = QFrame()
        card.setObjectName("installCard")
        card.setFixedSize(460, 460)
        card.setStyleSheet("""
            QFrame#installCard {
                background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #0d1117, stop:1 #070b10);
                border: 1px solid #4a3c00; border-radius: 16px;
            }
            QLabel { border: none; background: transparent; }
            QPushButton { border: none; }
        """)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(32, 28, 32, 28)
        cl.setSpacing(0)

        titulo = QLabel("Primera instalación")
        f = titulo.font(); f.setFamily("Inter 18pt"); f.setPixelSize(20); f.setWeight(QFont.Bold)
        titulo.setFont(f)
        titulo.setStyleSheet("color: white; background: transparent;")
        cl.addWidget(titulo)
        cl.addSpacing(8)

        info = QLabel("Como es la primera vez, necesitamos descargar Minecraft, Fabric y el modpack. Esto solo ocurre una vez.")
        info.setStyleSheet("color: #c0b870; background: transparent;")
        info.setWordWrap(True)
        f = info.font(); f.setFamily("Inter 18pt"); f.setPixelSize(12)
        info.setFont(f)
        cl.addWidget(info)
        cl.addSpacing(20)

        cl.addWidget(self._cap("RUTA DE INSTALACIÓN"))
        cl.addSpacing(8)
        ruta_row = QHBoxLayout()
        ruta_row.setSpacing(8)
        self.input_ruta = QLineEdit(os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "hardcoregods"))
        self.input_ruta.setFixedHeight(38)
        self.input_ruta.setStyleSheet("""
            QLineEdit { background: rgba(8,12,28,0.9); border: 1px solid #4a3c00; border-radius: 8px;
                color: white; font-family: 'Inter 18pt'; font-size: 12px; padding: 0 12px; }
            QLineEdit:focus { border-color: #d4a017; }
        """)
        self.input_ruta.textChanged.connect(self._actualizar_espacio)
        ruta_row.addWidget(self.input_ruta)
        btn_browse = QPushButton("...")
        btn_browse.setFixedSize(38, 38)
        btn_browse.setCursor(Qt.PointingHandCursor)
        btn_browse.setStyleSheet("""
            QPushButton { background: #4a3c00; color: white; border: none;
                border-radius: 8px; font-family: 'Inter 18pt'; font-size: 14px; font-weight: 700; }
            QPushButton:hover { background: #6a5200; }
        """)
        btn_browse.clicked.connect(self._explorar)
        ruta_row.addWidget(btn_browse)
        cl.addLayout(ruta_row)
        cl.addSpacing(18)

        cl.addWidget(self._cap("ALMACENAMIENTO"))
        cl.addSpacing(8)
        self.lbl_free = QLabel()
        self.lbl_free.setStyleSheet("color: white; background: transparent;")
        f = self.lbl_free.font(); f.setFamily("Inter 18pt"); f.setPixelSize(13)
        self.lbl_free.setFont(f)
        cl.addWidget(self.lbl_free)
        cl.addSpacing(4)
        self.lbl_req = QLabel()
        self.lbl_req.setStyleSheet("color: #c8c080; background: transparent;")
        f = self.lbl_req.font(); f.setFamily("Inter 18pt"); f.setPixelSize(12)
        self.lbl_req.setFont(f)
        cl.addWidget(self.lbl_req)
        cl.addSpacing(4)
        self.lbl_status = QLabel()
        self.lbl_status.setStyleSheet("background: transparent;")
        f = self.lbl_status.font(); f.setFamily("Inter 18pt"); f.setPixelSize(12); f.setWeight(QFont.Bold)
        self.lbl_status.setFont(f)
        cl.addWidget(self.lbl_status)

        cl.addStretch()

        btns_row = QHBoxLayout()
        btns_row.setSpacing(10)
        btns_row.addStretch()
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.setFixedHeight(40)
        btn_cancel.setCursor(Qt.PointingHandCursor)
        btn_cancel.setStyleSheet("""
            QPushButton { background: rgba(255,255,255,0.05); color: #c8c080;
                border: 1px solid rgba(255,255,255,0.1); border-radius: 10px;
                font-family: 'Inter 18pt'; font-size: 13px; font-weight: 600; padding: 0 20px; }
            QPushButton:hover { background: rgba(255,255,255,0.08); }
        """)
        btn_cancel.clicked.connect(lambda: self.cancelled.emit())
        btns_row.addWidget(btn_cancel)
        self.btn_ok = QPushButton("Instalar aquí")
        self.btn_ok.setFixedHeight(40)
        self.btn_ok.setCursor(Qt.PointingHandCursor)
        self.btn_ok.setStyleSheet("""
            QPushButton { background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #c8920a, stop:1 #8b6200);
                color: white; border: none; border-radius: 10px;
                font-family: 'Inter 18pt'; font-size: 13px; font-weight: 700;
                letter-spacing: 1px; padding: 0 24px; }
            QPushButton:hover { background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #8b6200, stop:1 #6b5000); }
            QPushButton:disabled { background: #1a1608; color: #5a4a10; }
        """)
        self.btn_ok.clicked.connect(lambda: self.confirmed.emit(self.input_ruta.text()))
        btns_row.addWidget(self.btn_ok)
        cl.addLayout(btns_row)
        layout.addWidget(card)
        self._actualizar_espacio()

    def _cap(self, t):
        lbl = QLabel(t)
        lbl.setStyleSheet("color: #f5c542; background: transparent;")
        f = lbl.font(); f.setFamily("Inter 18pt"); f.setPixelSize(10); f.setWeight(QFont.Bold)
        lbl.setFont(f)
        return lbl

    def _explorar(self):
        path = QFileDialog.getExistingDirectory(self, "Selecciona dónde instalar", self.input_ruta.text())
        if path:
            self.input_ruta.setText(os.path.join(path, "hardcoregods"))

    def _actualizar_espacio(self):
        path = self.input_ruta.text()
        check_path = path
        while check_path and not os.path.exists(check_path):
            check_path = os.path.dirname(check_path)
        if not check_path:
            check_path = os.environ.get("SystemDrive", "C:") + "\\"
        free = get_disk_free(check_path)
        self.lbl_free.setText(f"Espacio libre: {formatear_bytes(free)}")
        self.lbl_req.setText(f"Requerido: ~{formatear_bytes(self.total_size)}")
        if free < self.total_size:
            self.lbl_status.setText("⚠  No hay suficiente espacio")
            self.lbl_status.setStyleSheet("color: #ef4444; background: transparent;")
            self.btn_ok.setEnabled(False)
        elif free < self.total_size * 1.5:
            self.lbl_status.setText("⚠  Espacio justo")
            self.lbl_status.setStyleSheet("color: #f59e0b; background: transparent;")
            self.btn_ok.setEnabled(True)
        else:
            self.lbl_status.setText("✓  Espacio suficiente")
            self.lbl_status.setStyleSheet("color: #22c55e; background: transparent;")
            self.btn_ok.setEnabled(True)


# ─── CHANGELOG MODAL ──────────────────────────────────────────────────────────
class ChangelogModal(QFrame):
    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: rgba(0,0,0,180);")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignCenter)
        card = QFrame()
        card.setObjectName("changelogCard")
        card.setFixedSize(480, 580)
        card.setStyleSheet("""
            QFrame#changelogCard {
                background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #0c1018, stop:1 #070b10);
                border: 1px solid #2a2800; border-radius: 16px;
            }
            QLabel { border: none; background: transparent; }
            QPushButton { border: none; }
        """)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)

        hdr = QFrame()
        hdr.setObjectName("changelogHeader")
        hdr.setFixedHeight(52)
        hdr.setStyleSheet("""
            QFrame#changelogHeader { background: rgba(255,255,255,0.03); border: none; border-bottom: 1px solid #2a2800; }
            QLabel { border: none; background: transparent; }
        """)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(24, 0, 20, 0)
        titulo = QLabel("Historial de versiones")
        f = titulo.font(); f.setFamily("Inter 18pt"); f.setPixelSize(17); f.setWeight(QFont.Bold)
        titulo.setFont(f)
        titulo.setStyleSheet("color: white;")
        hl.addWidget(titulo)
        hl.addStretch()
        btn_x = QPushButton("✕")
        btn_x.setFixedSize(30, 30)
        btn_x.setCursor(Qt.PointingHandCursor)
        btn_x.setStyleSheet("""
            QPushButton { background: rgba(255,255,255,0.05); color: #7a6820;
                border: none; border-radius: 15px; font-size: 14px; }
            QPushButton:hover { background: rgba(200,160,0,0.2); color: #f5c542; }
        """)
        btn_x.clicked.connect(lambda: self.closed.emit())
        hl.addWidget(btn_x)
        cl.addWidget(hdr)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("""
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: rgba(255,255,255,0.03); width: 5px; border-radius: 2px; }
            QScrollBar::handle:vertical { background: #4a3c00; border-radius: 2px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        """)
        self.contenedor = QWidget()
        self.contenedor.setStyleSheet("background: transparent;")
        self.contenedor_layout = QVBoxLayout(self.contenedor)
        self.contenedor_layout.setContentsMargins(20, 16, 20, 16)
        self.contenedor_layout.setSpacing(10)
        self.scroll.setWidget(self.contenedor)
        cl.addWidget(self.scroll)
        layout.addWidget(card)

    def cargar_releases(self, releases):
        try:
            import markdown as md
        except ImportError:
            md = None

        for i in reversed(range(self.contenedor_layout.count())):
            w = self.contenedor_layout.itemAt(i).widget()
            if w:
                w.deleteLater()

        if not releases:
            lbl = QLabel("No hay versiones publicadas todavía.")
            lbl.setStyleSheet("color: #7a6820; font-size: 13px; background: transparent;")
            self.contenedor_layout.addWidget(lbl)
            self.contenedor_layout.addStretch()
            return

        for rel in releases[:15]:
            entry = QFrame()
            entry.setObjectName("releaseEntry")
            entry.setStyleSheet("""
                QFrame#releaseEntry { background: rgba(255,255,255,0.03);
                    border: 1px solid #1a1600; border-radius: 10px; }
                QLabel { border: none; background: transparent; }
                QTextBrowser { border: none; background: transparent; }
            """)
            el = QVBoxLayout(entry)
            el.setContentsMargins(16, 14, 16, 14)
            el.setSpacing(8)
            ver_row = QHBoxLayout()
            ver_row.setSpacing(0)
            ver = QLabel(rel.get("name", rel.get("tag_name", "v?")))
            f = ver.font(); f.setFamily("Inter 18pt"); f.setPixelSize(20); f.setWeight(QFont.Bold)
            ver.setFont(f)
            ver.setStyleSheet("color: #f5c542;")
            ver_row.addWidget(ver)
            ver_row.addStretch()
            fecha = rel.get("published_at", "")[:10]
            if fecha:
                lbl_fecha = QLabel(fecha)
                f2 = lbl_fecha.font(); f2.setFamily("Inter 18pt"); f2.setPixelSize(11)
                lbl_fecha.setFont(f2)
                lbl_fecha.setStyleSheet("color: #4a3c10;")
                ver_row.addWidget(lbl_fecha)
            el.addLayout(ver_row)

            cuerpo = rel.get("body", "").strip()
            if cuerpo:
                if md:
                    html = md.markdown(cuerpo, extensions=["nl2br"])
                else:
                    html = cuerpo.replace("\n", "<br>")
                txt = QTextBrowser()
                txt.setOpenExternalLinks(True)
                txt.setReadOnly(True)
                txt.setHtml(f"""
                    <style>
                        body {{ color: #c8c090; font-family: 'Inter 18pt'; font-size: 12px;
                                background: transparent; margin: 0; padding: 0; line-height: 1.6; }}
                        strong, b {{ color: #fcd34d; font-weight: 700; }}
                        em, i {{ color: #e0d0a0; }}
                        ul {{ margin: 4px 0; padding-left: 18px; }}
                        li {{ margin: 2px 0; }}
                        code {{ background: rgba(255,255,255,0.08); border-radius: 4px;
                                padding: 1px 6px; font-family: 'Consolas', monospace;
                                font-size: 11px; color: #fde68a; }}
                        a {{ color: #fcd34d; }}
                        p {{ margin: 2px 0; }}
                    </style>
                    {html}
                """)
                txt.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
                txt.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
                txt.document().setTextWidth(408)
                alto = int(txt.document().size().height()) + 4
                txt.setFixedHeight(min(alto, 300))
                el.addWidget(txt)
            self.contenedor_layout.addWidget(entry)
        self.contenedor_layout.addStretch()


# ─── SETTINGS MODAL ───────────────────────────────────────────────────────────
class SettingsModal(QFrame):
    closed = Signal()
    uninstall_requested = Signal()
    verify_requested = Signal()

    def __init__(self, install_path, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: rgba(0,0,0,180);")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignCenter)
        card = QFrame()
        card.setObjectName("settingsCard")
        card.setFixedSize(440, 430)
        card.setStyleSheet("""
            QFrame#settingsCard {
                background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #0d1117, stop:1 #070b10);
                border: 1px solid #4a3c00; border-radius: 16px;
            }
            QLabel { border: none; background: transparent; }
            QPushButton { border: none; }
        """)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(28, 24, 28, 24)
        cl.setSpacing(0)
        hdr = QHBoxLayout()
        titulo = QLabel("Ajustes avanzados")
        f = titulo.font(); f.setFamily("Inter 18pt"); f.setPixelSize(18); f.setWeight(QFont.Bold)
        titulo.setFont(f)
        titulo.setStyleSheet("color: white;")
        hdr.addWidget(titulo)
        hdr.addStretch()
        btn_x = QPushButton("✕")
        btn_x.setFixedSize(28, 28)
        btn_x.setCursor(Qt.PointingHandCursor)
        btn_x.setStyleSheet("""
            QPushButton { background: transparent; color: #7a6820; border: none; font-size: 16px; }
            QPushButton:hover { color: #f5c542; }
        """)
        btn_x.clicked.connect(lambda: self.closed.emit())
        hdr.addWidget(btn_x)
        cl.addLayout(hdr)
        cl.addSpacing(18)

        lbl_h = QLabel("INSTANCIA")
        lbl_h.setStyleSheet("color: #f5c542;")
        f = lbl_h.font(); f.setFamily("Inter 18pt"); f.setPixelSize(10); f.setWeight(QFont.Bold)
        lbl_h.setFont(f)
        cl.addWidget(lbl_h)
        cl.addSpacing(4)
        path_lbl = QLabel(install_path or "Sin instalación")
        path_lbl.setStyleSheet("color: #e0d880;")
        path_lbl.setWordWrap(True)
        f = path_lbl.font(); f.setFamily("Inter 18pt"); f.setPixelSize(11)
        path_lbl.setFont(f)
        cl.addWidget(path_lbl)
        cl.addSpacing(20)

        verify = QFrame()
        verify.setObjectName("verifyZone")
        verify.setStyleSheet("""
            QFrame#verifyZone { background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.08); border-radius: 10px; }
            QLabel { border: none; background: transparent; }
        """)
        vl = QVBoxLayout(verify)
        vl.setContentsMargins(16, 14, 16, 14)
        vl.setSpacing(4)
        vh = QLabel("Verificar instalación")
        vh.setStyleSheet("color: #e0d880;")
        f = vh.font(); f.setFamily("Inter 18pt"); f.setPixelSize(12); f.setWeight(QFont.Bold)
        vh.setFont(f)
        vl.addWidget(vh)
        vd = QLabel("Revisa los mods/recursos del pack y vuelve a descargar los que falten o estén corruptos.")
        vd.setStyleSheet("color: #a09040;")
        vd.setWordWrap(True)
        f = vd.font(); f.setFamily("Inter 18pt"); f.setPixelSize(11)
        vd.setFont(f)
        vl.addWidget(vd)
        vl.addSpacing(10)
        btn_verify = QPushButton("Verificar archivos del pack")
        btn_verify.setFixedHeight(38)
        btn_verify.setCursor(Qt.PointingHandCursor)
        btn_verify.setStyleSheet("""
            QPushButton { background: rgba(255,255,255,0.06); color: #e0d880;
                border: 1px solid rgba(255,255,255,0.12); border-radius: 8px;
                font-family: 'Inter 18pt'; font-size: 12px; font-weight: 600; }
            QPushButton:hover { background: rgba(255,255,255,0.12); color: white; }
        """)
        btn_verify.clicked.connect(lambda: self.verify_requested.emit())
        vl.addWidget(btn_verify)
        cl.addWidget(verify)
        cl.addSpacing(12)

        danger = QFrame()
        danger.setObjectName("dangerZone")
        danger.setStyleSheet("""
            QFrame#dangerZone { background: rgba(180,30,30,0.08); border: 1px solid rgba(220,38,38,0.4); border-radius: 10px; }
            QLabel { border: none; background: transparent; }
        """)
        dl = QVBoxLayout(danger)
        dl.setContentsMargins(16, 14, 16, 14)
        dl.setSpacing(4)
        h = QLabel("Zona de peligro")
        h.setStyleSheet("color: #ef4444;")
        f = h.font(); f.setFamily("Inter 18pt"); f.setPixelSize(12); f.setWeight(QFont.Bold)
        h.setFont(f)
        dl.addWidget(h)
        d = QLabel("Esto eliminará Minecraft, Fabric y el modpack completo. Los mundos se perderán.")
        d.setStyleSheet("color: #c8c080;")
        d.setWordWrap(True)
        f = d.font(); f.setFamily("Inter 18pt"); f.setPixelSize(11)
        d.setFont(f)
        dl.addWidget(d)
        dl.addSpacing(10)
        btn_un = QPushButton("Eliminar instalación completa")
        btn_un.setFixedHeight(38)
        btn_un.setCursor(Qt.PointingHandCursor)
        btn_un.setStyleSheet("""
            QPushButton { background: rgba(220,38,38,0.15); color: #ef4444;
                border: 1px solid rgba(220,38,38,0.5); border-radius: 8px;
                font-family: 'Inter 18pt'; font-size: 12px; font-weight: 600; }
            QPushButton:hover { background: rgba(220,38,38,0.3); }
        """)
        btn_un.clicked.connect(lambda: self.uninstall_requested.emit())
        dl.addWidget(btn_un)
        cl.addWidget(danger)
        cl.addStretch()
        layout.addWidget(card)


# ─── LAUNCHER ─────────────────────────────────────────────────────────────────
class Launcher(QWidget):
    def __init__(self):
        super().__init__()
        self._cargar_fuentes()
        self.setWindowTitle("Hardcore GODS")
        self.setFixedSize(WIN_W, WIN_H)
        icon_path = ICON_FILE if os.path.exists(ICON_FILE) else LOGO_FILE
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        self.cfg          = cargar_config()
        self.manifest     = None
        self.releases     = []
        self._boton_modo  = "disabled"
        self._max_fabric  = 1
        self._peso_pendiente = 0

        self.bridge = Bridge()
        self.bridge.set_estado.connect(self._on_estado)
        self.bridge.set_boton.connect(self._on_boton)
        self.bridge.set_progreso.connect(self._on_progreso)
        self.bridge.bloquear_ui.connect(self._on_bloquear)
        self.bridge.cerrar.connect(self.close)
        self.bridge.pildora.connect(self._on_pildora)
        self.bridge.log_linea.connect(self._on_log_linea)
        self.bridge.enable_verificar.connect(
            lambda enabled: self.btn_verificar_update.setEnabled(enabled))

        self._construir_ui()

        # Conecta el log global a la UI (después de construirla: el hook
        # escribe en la consola). Los hilos de fondo usan registrar_log() y
        # la línea llega por señal (thread-safe).
        _log_hook[0] = self.bridge.log_linea.emit
        registrar_log(f"Launcher iniciado — instalación: {self.cfg.get('install_path') or '(ninguna)'}")

        # La consola arranca siempre abierta para ver logs desde el inicio.
        QTimer.singleShot(0, self._toggle_console)
        QTimer.singleShot(50, self._iniciar_verificacion)

    def _cargar_fuentes(self):
        if os.path.isdir(FONTS_DIR):
            for f in os.listdir(FONTS_DIR):
                if f.lower().endswith((".ttf", ".otf")):
                    QFontDatabase.addApplicationFont(os.path.join(FONTS_DIR, f))

    def _construir_ui(self):
        self.bg = BackgroundWidget(self)
        self.bg.setGeometry(0, 0, WIN_W, WIN_H)

        # Panel de consola acoplado a la izquierda (oculto por defecto):
        # al abrirlo la ventana se ensancha y el launcher queda a la derecha.
        # Muestra en vivo launcher.log + la salida de Minecraft.
        self.console_panel = QFrame(self)
        self.console_panel.setGeometry(0, 0, CONSOLE_W, WIN_H)
        self.console_panel.setStyleSheet(
            "QFrame { background: #06090e; border: none; border-right: 1px solid #2a2800; }")
        cp = QVBoxLayout(self.console_panel)
        cp.setContentsMargins(0, 0, 0, 0)
        cp.setSpacing(0)
        chdr = QFrame()
        chdr.setFixedHeight(50)
        chdr.setStyleSheet("""
            QFrame { background: rgba(255,255,255,0.03); border: none; border-bottom: 1px solid #2a2800; }
            QLabel { border: none; background: transparent; }
            QPushButton { border: none; }
        """)
        chl = QHBoxLayout(chdr)
        chl.setContentsMargins(18, 0, 14, 0)
        ctitulo = QLabel("Consola")
        f = ctitulo.font(); f.setFamily("Inter 18pt"); f.setPixelSize(15); f.setWeight(QFont.Bold)
        ctitulo.setFont(f)
        ctitulo.setStyleSheet("color: white;")
        chl.addWidget(ctitulo)
        chl.addStretch()
        btn_copy = QPushButton("Copiar")
        btn_copy.setFixedHeight(26)
        btn_copy.setCursor(Qt.PointingHandCursor)
        btn_copy.setStyleSheet("""
            QPushButton { background: rgba(255,255,255,0.06); color: #c8c080;
                border: 1px solid rgba(255,255,255,0.1); border-radius: 8px;
                font-family: 'Inter 18pt'; font-size: 11px; padding: 0 12px; }
            QPushButton:hover { background: rgba(255,255,255,0.12); color: white; }
        """)
        btn_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self.console_text.toPlainText()))
        chl.addWidget(btn_copy)
        cp.addWidget(chdr)
        self.console_text = QTextBrowser()
        # Recorte automático: con Minecraft volcando miles de líneas, el
        # documento se queda solo con las últimas 3000 sin trabajo manual.
        self.console_text.document().setMaximumBlockCount(3000)
        self.console_text.setStyleSheet("""
            QTextBrowser { background: transparent; border: none; color: #c8c090;
                font-family: 'Consolas', monospace; font-size: 11px; padding: 10px 14px; }
            QScrollBar:vertical { background: rgba(255,255,255,0.03); width: 6px; border-radius: 3px; }
            QScrollBar::handle:vertical { background: #4a3c00; border-radius: 3px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        """)
        cp.addWidget(self.console_text)
        self.console_panel.hide()

        self.btn_settings = QPushButton("⚙", self)
        self.btn_settings.setFixedSize(36, 36)
        self.btn_settings.move(WIN_W - 50, 14)
        self.btn_settings.setCursor(Qt.PointingHandCursor)
        self.btn_settings.setStyleSheet("""
            QPushButton { background: rgba(255,255,255,0.05); color: #c8c080;
                border: 1px solid rgba(255,255,255,0.08); border-radius: 18px; font-size: 16px; }
            QPushButton:hover { background: rgba(255,255,255,0.12); color: white; }
        """)
        self.btn_settings.clicked.connect(self._abrir_settings)
        self.btn_settings.raise_()

        self.btn_console = QPushButton("≡", self)
        self.btn_console.setFixedSize(36, 36)
        self.btn_console.move(WIN_W - 94, 14)
        self.btn_console.setCursor(Qt.PointingHandCursor)
        self.btn_console.setToolTip("Consola (log del launcher)")
        self.btn_console.setStyleSheet("""
            QPushButton { background: rgba(255,255,255,0.05); color: #c8c080;
                border: 1px solid rgba(255,255,255,0.08); border-radius: 18px; font-size: 16px; }
            QPushButton:hover { background: rgba(255,255,255,0.12); color: white; }
        """)
        self.btn_console.clicked.connect(self._toggle_console)
        self.btn_console.raise_()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(40, 30, 40, 30)
        layout.setSpacing(0)
        layout.addStretch(1)

        if os.path.exists(LOGO_FILE):
            logo_lbl = QLabel()
            pix = QPixmap(LOGO_FILE).scaled(340, 150, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            logo_lbl.setPixmap(pix)
            logo_lbl.setAlignment(Qt.AlignCenter)
            glow = QGraphicsDropShadowEffect()
            glow.setBlurRadius(40)
            glow.setColor(QColor(245, 195, 60, 200))
            glow.setOffset(0, 0)
            logo_lbl.setGraphicsEffect(glow)
            layout.addWidget(logo_lbl)
        else:
            logo_lbl = QLabel("HARDCORE GODS")
            logo_lbl.setAlignment(Qt.AlignCenter)
            logo_lbl.setStyleSheet("color: white; font-family: 'Inter 18pt'; font-size: 32px; font-weight: 800; letter-spacing: 4px;")
            layout.addWidget(logo_lbl)

        layout.addSpacing(18)

        subtitulo = QLabel("HARDCORE  •  MINECRAFT 1.21.1  •  FABRIC")
        subtitulo.setAlignment(Qt.AlignCenter)
        subtitulo.setStyleSheet("""
            color: #f5c542; font-family: 'Inter 18pt';
            font-size: 10px; font-weight: 700; letter-spacing: 4px; background: transparent;
        """)
        layout.addWidget(subtitulo)
        layout.addSpacing(28)

        card = Card()
        card.setFixedHeight(380)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(28, 28, 28, 28)
        cl.setSpacing(0)

        cl.addWidget(self._cap("USUARIO"))
        cl.addSpacing(8)
        self.input_usuario = QLineEdit(self.cfg.get("usuario", ""))
        self.input_usuario.setPlaceholderText("Tu nombre en el juego")
        self.input_usuario.setMaxLength(16)
        self.input_usuario.setFixedHeight(42)
        self.input_usuario.setStyleSheet("""
            QLineEdit { background: rgba(8,12,28,0.85); border: 1px solid #4a3c00;
                border-radius: 10px; color: white; font-family: 'Inter 18pt';
                font-size: 14px; padding: 0 14px; selection-background-color: #a87b08; }
            QLineEdit:focus { border: 1px solid #d4a017; background: rgba(8,12,28,1.0); }
        """)
        cl.addWidget(self.input_usuario)
        cl.addSpacing(16)

        cl.addWidget(self._cap("RAM ASIGNADA"))
        cl.addSpacing(8)
        self.combo_ram = CustomSelect(
            ["2 GB", "3 GB", "4 GB", "6 GB", "8 GB"],
            initial=self.cfg.get("ram", "2") + " GB")
        cl.addWidget(self.combo_ram)
        cl.addSpacing(20)

        pildora_row = QHBoxLayout()
        pildora_row.addStretch()
        self.estado = StatusPill()
        pildora_row.addWidget(self.estado)
        pildora_row.addStretch()
        cl.addLayout(pildora_row)
        cl.addSpacing(6)

        links_row = QHBoxLayout()
        links_row.addStretch()

        _link_style = """
            QPushButton { background: transparent; color: #7a6820;
                border: none; font-family: 'Inter 18pt'; font-size: 11px;
                font-weight: 500; text-decoration: underline; padding: 0; }
            QPushButton:hover { color: #f5c542; }
            QPushButton:disabled { color: #3a3010; text-decoration: none; }
        """

        self.btn_changelog = QPushButton("Ver changelog")
        self.btn_changelog.setFixedHeight(24)
        self.btn_changelog.setCursor(Qt.PointingHandCursor)
        self.btn_changelog.setStyleSheet(_link_style)
        self.btn_changelog.clicked.connect(self._abrir_changelog)
        links_row.addWidget(self.btn_changelog)

        sep = QLabel("·")
        sep.setStyleSheet("color: #3a3010; background: transparent; font-size: 11px;")
        sep.setContentsMargins(8, 0, 8, 0)
        links_row.addWidget(sep)

        self.btn_verificar_update = QPushButton("Verificar actualización")
        self.btn_verificar_update.setFixedHeight(24)
        self.btn_verificar_update.setCursor(Qt.PointingHandCursor)
        self.btn_verificar_update.setStyleSheet(_link_style)
        self.btn_verificar_update.clicked.connect(self._on_click_verificar)
        links_row.addWidget(self.btn_verificar_update)

        links_row.addStretch()
        cl.addLayout(links_row)

        cl.addSpacing(6)
        self.lbl_detalle = QLabel("")
        self.lbl_detalle.setAlignment(Qt.AlignCenter)
        self.lbl_detalle.setStyleSheet("""
            color: #c0b870; font-family: 'Inter 18pt'; font-size: 10px; background: transparent;
        """)
        self.lbl_detalle.setVisible(False)
        cl.addWidget(self.lbl_detalle)
        cl.addSpacing(4)

        self.barra = QProgressBar()
        self.barra.setRange(0, 1000)
        self.barra.setValue(0)
        self.barra.setTextVisible(False)
        self.barra.setFixedHeight(8)
        self.barra.setStyleSheet("""
            QProgressBar { background: rgba(255,255,255,0.06); border-radius: 4px; border: none; }
            QProgressBar::chunk { background: qlineargradient(x1:0 y1:0 x2:1 y2:0,
                stop:0 #c8920a, stop:0.5 #f5c542, stop:1 #fbbf24); border-radius: 4px; }
        """)
        self.barra.setVisible(False)
        cl.addWidget(self.barra)

        cl.addStretch()
        self.btn = QPushButton("CARGANDO...")
        self.btn.setFixedHeight(52)
        self.btn.setCursor(Qt.PointingHandCursor)
        self.btn.setEnabled(False)
        self._aplicar_estilo_boton("disabled")
        self.btn.clicked.connect(self._on_click_boton)
        cl.addWidget(self.btn)
        layout.addWidget(card)
        layout.addStretch(1)

        footer = QLabel("v1.0  •  HARDCORE GODS")
        footer.setAlignment(Qt.AlignCenter)
        footer.setStyleSheet("color: #5a4c14; font-family: 'Inter 18pt'; font-size: 10px; letter-spacing: 1px; background: transparent;")
        layout.addWidget(footer)

    def _cap(self, t):
        lbl = QLabel(t)
        lbl.setStyleSheet("color: #f5c542; font-family: 'Inter 18pt'; font-size: 10px; font-weight: 700; letter-spacing: 2px; background: transparent;")
        return lbl

    def _aplicar_estilo_boton(self, modo):
        base = """border: none; border-radius: 12px; font-family: 'Inter 18pt'; font-weight: 700; letter-spacing: 1.5px;"""
        estilos = {
            "jugar": f"""
                QPushButton {{ {base}
                    background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #c8920a, stop:1 #8b6200);
                    color: white; font-size: 16px; }}
                QPushButton:hover {{ background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #a87b08, stop:1 #6b5000); }}
            """,
            "update": f"""
                QPushButton {{ {base}
                    background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #d97706, stop:1 #b45309);
                    color: white; font-size: 15px; }}
                QPushButton:hover {{ background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #b45309, stop:1 #92400e); }}
            """,
            "install": f"""
                QPushButton {{ {base}
                    background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #4f46e5, stop:1 #3730a3);
                    color: white; font-size: 15px; }}
                QPushButton:hover {{ background: qlineargradient(x1:0 y1:0 x2:0 y2:1, stop:0 #4338ca, stop:1 #312e81); }}
            """,
            "disabled": f"""QPushButton {{ {base} background: rgba(20,24,40,0.6); color: #6b5a10; font-size: 15px; }}""",
            "loading":  f"""QPushButton {{ {base} background: rgba(20,24,40,0.6); color: #a09040; font-size: 14px; letter-spacing: 2px; }}"""
        }
        estilos["reverify"] = estilos["update"]
        self.btn.setStyleSheet(estilos.get(modo, estilos["disabled"]))

    def _on_log_linea(self, linea):
        # El QTextBrowser recorta solo (setMaximumBlockCount): se puede
        # apendear siempre, esté visible o no, sin acumular memoria.
        self.console_text.append(linea)
        sb = self.console_text.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _toggle_console(self):
        abrir  = not self.console_panel.isVisible()
        offset = CONSOLE_W if abrir else 0
        self.setFixedSize(WIN_W + offset, WIN_H)
        self.bg.setGeometry(offset, 0, WIN_W, WIN_H)
        self.layout().setContentsMargins(40 + offset, 30, 40, 30)
        self.btn_settings.move(offset + WIN_W - 50, 14)
        self.btn_console.move(offset + WIN_W - 94, 14)
        self.console_panel.setVisible(abrir)

    def _on_estado(self, texto, tipo):
        self.estado.setEstado(texto, tipo)
        registrar_log(f"[{tipo}] {texto}")

    def _on_pildora(self, v_actual, v_nueva, tipo):
        if tipo == "ok":
            texto = f"Última versión — v{v_actual}"
        elif tipo == "warn":
            texto = f"v{v_actual}  →  v{v_nueva}"
        elif tipo == "install":
            texto = "Instalación necesaria"
        else:
            texto = v_actual
        self.estado.setEstado(texto, tipo)

    def _on_boton(self, texto, modo, activo):
        self.btn.setText(texto)
        self._aplicar_estilo_boton(modo)
        self.btn.setEnabled(activo)
        self._boton_modo = modo

    def _on_progreso(self, valor, archivo, velocidad, eta):
        if valor <= 0:
            self.barra.setVisible(False)
            self.lbl_detalle.setVisible(False)
        else:
            self.barra.setVisible(True)
            self.barra.setValue(int(valor * 1000))
            pct = int(valor * 100)
            partes = [f"{pct}%"]
            if archivo:
                partes.append(archivo)
            if velocidad:
                partes.append(velocidad)
            if eta:
                partes.append("ETA " + eta)
            self.lbl_detalle.setText("  ·  ".join(partes))
            self.lbl_detalle.setVisible(True)

    def _on_bloquear(self, bloqueado):
        self.input_usuario.setEnabled(not bloqueado)
        self.combo_ram.setEnabled(not bloqueado)
        self.btn_settings.setEnabled(not bloqueado)
        self.btn_verificar_update.setEnabled(not bloqueado)

    def _on_click_verificar(self):
        if self._boton_modo in ("loading",):
            return
        self.btn_verificar_update.setEnabled(False)
        self._iniciar_verificacion()

    def _on_click_boton(self):
        if self._boton_modo == "reverify":
            self.btn.setEnabled(False)
            self._iniciar_verificacion()
        elif self._boton_modo == "install":
            self._mostrar_install_modal()
        elif self._boton_modo == "update":
            self.btn.setEnabled(False)
            self._descargar()
        elif self._boton_modo == "jugar":
            # Los widgets Qt solo pueden leerse desde el hilo de la GUI:
            # se capturan aquí los valores y se pasan al hilo de fondo.
            usuario = self.input_usuario.text().strip()
            ram_val = self.combo_ram.value().split()[0]
            threading.Thread(target=self._lanzar,
                             args=(usuario, ram_val), daemon=True).start()

    def _mostrar_install_modal(self):
        self.btn.setEnabled(False)
        self._install_modal = InstallModal(self._peso_pendiente, self)
        self._install_modal.setGeometry(0, 0, self.width(), self.height())
        self._install_modal.confirmed.connect(self._on_install_confirmed)
        self._install_modal.cancelled.connect(
            lambda: (self._install_modal.hide(),
                     self.btn.setEnabled(True),
                     self._aplicar_estilo_boton("install")))
        self._install_modal.show()
        animar_apertura(self._install_modal)

    def _on_install_confirmed(self, path):
        self.cfg["install_path"] = path
        guardar_config(self.cfg)
        self._install_modal.hide()
        self._descargar()

    def _abrir_changelog(self):
        self._changelog_modal = ChangelogModal(self)
        self._changelog_modal.setGeometry(0, 0, self.width(), self.height())
        self._changelog_modal.closed.connect(
            lambda: animar_cierre(self._changelog_modal,
                                   lambda: self._changelog_modal.hide()))
        self._changelog_modal.cargar_releases(self.releases)
        self._changelog_modal.show()
        animar_apertura(self._changelog_modal)
        threading.Thread(target=self._refrescar_releases, daemon=True).start()

    def _refrescar_releases(self):
        if self.manifest:
            history = self.manifest.get("version_history", [])
            if history:
                self.releases = [{
                    "name": f"v{entry['version']}",
                    "tag_name": entry.get("version", ""),
                    "published_at": entry.get("date", ""),
                    "body": entry.get("notes", ""),
                } for entry in reversed(history)]
            else:
                # Fallback: si no hay historial, usar campo notes suelto
                self.releases = [{
                    "name": f"v{self.manifest.get('version', '?')}",
                    "tag_name": self.manifest.get("version", ""),
                    "published_at": "",
                    "body": self.manifest.get("notes", ""),
                }]

    def _abrir_settings(self):
        self._settings_modal = SettingsModal(self.cfg.get("install_path", ""), self)
        self._settings_modal.setGeometry(0, 0, self.width(), self.height())
        self._settings_modal.closed.connect(
            lambda: animar_cierre(self._settings_modal,
                                   lambda: self._settings_modal.hide()))
        self._settings_modal.uninstall_requested.connect(self._desinstalar)
        self._settings_modal.verify_requested.connect(self._verificar_instalacion)
        self._settings_modal.show()
        animar_apertura(self._settings_modal)

    def _desinstalar(self):
        path = self.cfg.get("install_path", "")
        if path and os.path.exists(path):
            try:
                shutil.rmtree(path)
            except Exception as e:
                self.bridge.set_estado.emit(f"Error: {str(e)[:50]}", "err")
                return
        self.cfg["install_path"] = ""
        self.cfg["version_instalada"] = "0.0.0"
        guardar_config(self.cfg)
        self._settings_modal.hide()
        self.bridge.set_estado.emit("Instalación eliminada", "ok")
        QTimer.singleShot(500, self._iniciar_verificacion)

    # ── Verificar instalación (anti-archivos corruptos) ─────────────────────
    def _verificar_instalacion(self):
        if not self.manifest:
            self.bridge.set_estado.emit("Sin conexión, intenta de nuevo", "err")
            return
        install_path = self.cfg.get("install_path", "")
        if not install_path or not os.path.exists(install_path):
            self.bridge.set_estado.emit("No hay instalación para verificar", "err")
            return

        self._settings_modal.hide()
        self.bridge.bloquear_ui.emit(True)
        self.bridge.set_boton.emit("VERIFICANDO...", "loading", False)
        threading.Thread(target=self._tarea_verificar_instalacion, daemon=True).start()

    def _tarea_verificar_instalacion(self):
        try:
            mc_dir = self.cfg.get("install_path")
            self.bridge.set_estado.emit("Comprobando archivos del pack...", "info")

            files = self.manifest.get("files", [])
            total_files = max(len(files), 1)
            pendientes = []
            for idx, file_info in enumerate(files):
                path       = file_info["path"]
                sha_remoto = file_info.get("sha256", "")
                filename   = path.split("/")[-1]
                ruta_local = os.path.join(mc_dir, path.replace("/", os.sep))
                os.makedirs(os.path.dirname(ruta_local), exist_ok=True)

                # La comprobación (hash de cientos de archivos) puede tardar
                # varios segundos: se muestra una barra de "comprobando" para
                # que no parezca congelado.
                self.bridge.set_progreso.emit(
                    min(max((idx + 1) / total_files, 0.001), 1.0),
                    f"Comprobando {idx + 1}/{total_files}", "", "")

                # "config/" guarda preferencias personales: si existe, no se
                # toca aunque no coincida con el manifest (igual que en la
                # actualización normal).
                if path.startswith("config/") and os.path.exists(ruta_local):
                    continue

                if os.path.exists(ruta_local) and sha_remoto and sha256_file(ruta_local) == sha_remoto:
                    continue
                pendientes.append((file_info, ruta_local, filename))

            if not pendientes:
                self.bridge.set_progreso.emit(0, "", "", "")
                self.bridge.set_estado.emit("Todos los archivos están OK", "ok")
            else:
                total_estimado = max(sum(fi.get("bytes", 0) for fi, _, _ in pendientes), 1)
                progreso_lock  = threading.Lock()
                self.bridge.set_estado.emit(f"Reparando {len(pendientes)} archivo(s)...", "info")
                fallidos = self._descargar_pendientes(pendientes, total_estimado, 0, progreso_lock)
                self.bridge.set_progreso.emit(1.0, "Completado", "", "")
                time.sleep(0.4)
                self.bridge.set_progreso.emit(0, "", "", "")

                if fallidos:
                    self.bridge.set_estado.emit(
                        "No se pudieron reparar: " + ", ".join(fallidos[:3]), "err")
                else:
                    self.bridge.set_estado.emit(f"Reparados {len(pendientes)} archivo(s)", "ok")

            self.bridge.bloquear_ui.emit(False)
            self._verificar()

        except Exception as e:
            registrar_log(traceback.format_exc())
            self.bridge.set_progreso.emit(0, "", "", "")
            self.bridge.set_estado.emit(f"Error: {str(e)[:50]}", "err")
            self.bridge.bloquear_ui.emit(False)
            self._verificar()

    # ── Verificación ──────────────────────────────────────────────────────────
    def _iniciar_verificacion(self):
        threading.Thread(target=self._verificar, daemon=True).start()

    def _peso_actualizacion_pendiente(self, mc_dir):
        """Suma los bytes de los archivos del manifest que realmente faltan o
        cambiaron respecto al pack local — a diferencia de pack_bytes (que es
        el peso del pack COMPLETO), esto refleja lo que de verdad se va a
        descargar en una actualización incremental."""
        total = 0
        for file_info in self.manifest.get("files", []):
            path       = file_info["path"]
            sha_remoto = file_info.get("sha256", "")
            tam        = file_info.get("bytes", 0)
            ruta_local = os.path.join(mc_dir, path.replace("/", os.sep))
            if os.path.exists(ruta_local) and sha_remoto and sha256_file(ruta_local) == sha_remoto:
                continue
            total += tam
        return total

    def _verificar(self):
        try:
            self._verificar_impl()
        except Exception:
            registrar_log(traceback.format_exc())
            self.bridge.set_estado.emit("Error al verificar — abre la consola", "err")
            self.bridge.set_boton.emit("REINTENTAR", "reverify", True)
            self.bridge.enable_verificar.emit(True)

    def _verificar_impl(self):
        self.bridge.enable_verificar.emit(False)
        self.bridge.set_estado.emit("Verificando actualizaciones...", "info")
        self.manifest = obtener_manifest()
        if self.manifest is None:
            self.bridge.set_estado.emit("Sin conexión", "err")
            self.bridge.set_boton.emit("JUGAR", "disabled", False)
            self.bridge.enable_verificar.emit(True)
            return

        install_path = self.cfg.get("install_path", "")
        primera_vez  = not install_path or not os.path.exists(install_path)
        v_local      = self.cfg.get("version_instalada", "0.0.0")
        v_remota     = self.manifest["version"]
        pack_bytes   = self.manifest.get("pack_bytes", 0)

        if primera_vez:
            self._peso_pendiente = pack_bytes
            total_install = pack_bytes + ESTIMATED_MC_BYTES
            self.bridge.pildora.emit("—", v_remota, "install")
            txt = f"INSTALAR  ({formatear_bytes(total_install)})" if total_install > 0 else "INSTALAR"
            self.bridge.set_boton.emit(txt, "install", True)
        elif v_local != v_remota:
            self._peso_pendiente = self._peso_actualizacion_pendiente(install_path)
            self.bridge.pildora.emit(v_local, v_remota, "warn")
            self.bridge.set_boton.emit("ACTUALIZAR", "update", True)
        else:
            self._peso_pendiente = 0
            self.bridge.pildora.emit(v_local, v_local, "ok")
            self.bridge.set_boton.emit("JUGAR", "jugar", True)

        self.bridge.enable_verificar.emit(True)
        self._refrescar_releases()

    # ── Descarga de archivos del pack (compartida entre instalar/actualizar
    #    y "Verificar instalación") ──────────────────────────────────────────
    def _descargar_pendientes(self, pendientes, total_estimado, bytes_base, progreso_lock):
        """Descarga en paralelo la lista de archivos pendientes, emitiendo
        progreso/velocidad/ETA globales (bytes_base = lo ya completado antes
        de este lote, sobre total_estimado). Devuelve la lista de archivos
        que no se pudieron descargar tras varios reintentos."""
        if not pendientes:
            return []

        # Sesión con pool de conexiones HTTP keep-alive: descargar archivo
        # por archivo con requests.get() abre/cierra una conexión TLS por
        # cada uno, lo que castiga muchísimo la velocidad cuando el pack
        # tiene cientos de mods pequeños. Reutilizar la sesión + bajar
        # varios en paralelo aprovecha mucho mejor el ancho de banda real.
        MAX_WORKERS = 12
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS, max_retries=2)
        session.mount("https://", adapter)
        session.mount("http://", adapter)

        t0           = time.time()
        bytes_desc   = 0          # bytes de archivos COMPLETADOS (confirmados)
        ultimo_emit  = [0.0]      # timestamp del último emit (throttle)
        fallidos     = []

        def emitir_progreso(archivo):
            # Emite progreso/velocidad/ETA con los bytes confirmados hasta
            # ahora. Se llama tanto durante la descarga (throttled cada 0.2s)
            # como al terminar cada archivo.
            with progreso_lock:
                desc = bytes_desc
            dt       = max(time.time() - t0, 0.001)
            vel_bps  = desc / dt
            vel      = formatear_bytes(int(vel_bps)) + "/s" if desc > 0 else ""
            restante = total_estimado - (bytes_base + desc)
            eta      = formatear_tiempo(restante / vel_bps) if vel_bps > 0 and restante > 0 else ""
            frac     = (bytes_base + desc) / total_estimado
            self.bridge.set_progreso.emit(min(max(frac, 0.001), 1.0), archivo, vel, eta)

        def descargar_uno(item):
            nonlocal bytes_desc
            file_info, ruta_local, filename = item
            sha_remoto = file_info.get("sha256", "")

            # Archivos vacíos: GitHub no acepta assets de 0 bytes, así que el
            # manifest los trae sin URL y se crean localmente tal cual. Mods
            # como FancyMenu los necesitan (y a sus carpetas) para no crashear.
            if not file_info.get("url") or file_info.get("bytes", 0) == 0:
                open(ruta_local, "wb").close()
                return

            # 3 reintentos con backoff corto (0.5s, 1s) solo para errores
            # TRANSITORIOS (cortes de red, throttling, 5xx). Un 404/410 es
            # permanente —el asset no existe— así que no tiene sentido
            # reintentarlo: se marca como fallido de inmediato para no
            # congelar la barra durante segundos por archivo.
            # El timeout de lectura debe escalar con el tamaño del archivo:
            # con 12 descargas en paralelo cada una se queda con una
            # fracción del ancho de banda, así que un mod de 50-80MB puede
            # tardar varios minutos sin que haya ningún problema real de
            # conexión. Asume un mínimo de ~150KB/s (igual que el Manager al
            # subir assets).
            tam = file_info.get("bytes", 0)
            read_timeout = max(60, tam / (150 * 1024))

            for intento in range(3):
                escritos = 0
                try:
                    r = session.get(file_info["url"], timeout=(15, read_timeout), stream=True)
                    if r.status_code in (404, 410):
                        r.close()
                        registrar_log(f"ERROR {r.status_code} (no existe): {filename}")
                        fallidos.append(filename)
                        break
                    r.raise_for_status()
                    with open(ruta_local, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1 << 20):
                            f.write(chunk)
                            escritos += len(chunk)
                    # Verifica integridad: si el sha256 no coincide (descarga
                    # corrupta/incompleta), reintenta antes de darla por buena.
                    if sha_remoto and sha256_file(ruta_local) != sha_remoto:
                        raise ValueError("sha256 no coincide tras la descarga")

                    # Solo se contabiliza el archivo cuando se completó y
                    # verificó entero: así la barra refleja progreso REAL y
                    # nunca retrocede por un reintento.
                    with progreso_lock:
                        bytes_desc += escritos
                    break
                except Exception as e:
                    if intento == 2:
                        registrar_log(f"ERROR descargando {filename}: {e}")
                        fallidos.append(filename)
                    else:
                        time.sleep(0.5 * (intento + 1))

            # Throttle: como hay 12 hilos terminando archivos a la vez, emitir
            # en cada uno saturaría la cola de señales de Qt. Se emite a lo
            # sumo cada 0.2s (y el caller emite el 100% al final).
            ahora = time.time()
            with progreso_lock:
                emitir = ahora - ultimo_emit[0] >= 0.2
                if emitir:
                    ultimo_emit[0] = ahora
            if emitir:
                emitir_progreso(filename)

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                list(pool.map(descargar_uno, pendientes))
        finally:
            session.close()
        return fallidos

    # ── DESCARGA COMPLETA: Minecraft + Fabric + Mods ──────────────────────────
    def _descargar(self):
        self.bridge.bloquear_ui.emit(True)
        self.bridge.set_boton.emit("INSTALANDO...", "loading", False)
        threading.Thread(target=self._tarea_descargar, daemon=True).start()

    def _tarea_descargar(self):
        try:
            mc_dir = self.cfg.get("install_path")
            if not mc_dir:
                appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
                mc_dir = os.path.join(appdata, "hardcoregods")
            os.makedirs(mc_dir, exist_ok=True)
            self.cfg["install_path"] = mc_dir
            guardar_config(self.cfg)

            mc_ver    = self.manifest.get("minecraft_version", MC_VERSION)
            fab_ver   = self.manifest.get("loader_version", FABRIC_VERSION)
            fabric_id = f"fabric-loader-{fab_ver}-{mc_ver}"

            # Libraries/assets/versions se instalan en .minecraft compartido
            # (igual que CurseForge/Modrinth) para reutilizar lo que el jugador
            # ya tenga. El gameDirectory sigue apuntando a la carpeta aislada
            # del pack, así que mods/configs/saves no se mezclan con nada.
            shared_dir = SHARED_MC_DIR
            os.makedirs(shared_dir, exist_ok=True)

            versiones       = [v["id"] for v in mclib.utils.get_installed_versions(shared_dir)]
            necesita_mc     = mc_ver not in versiones
            necesita_fabric = fabric_id not in versiones

            files_remotos = self.manifest.get("files", [])
            total = len(files_remotos)
            pendientes = []
            for file_info in files_remotos:
                path       = file_info["path"]
                sha_remoto = file_info.get("sha256", "")
                filename   = path.split("/")[-1]
                ruta_local = os.path.join(mc_dir, path.replace("/", os.sep))
                os.makedirs(os.path.dirname(ruta_local), exist_ok=True)

                # "config/" se usa como base inicial: si el jugador ya la
                # tiene (la generó el juego o la ajustó a su gusto), no se
                # vuelve a descargar/sobrescribir en las actualizaciones.
                # Así todos arrancan con la misma configuración base, pero
                # las preferencias personales (Sodium, keybinds, etc.) no
                # se pisan en cada update.
                es_config_semilla = path.startswith("config/") and os.path.exists(ruta_local)

                if es_config_semilla or (os.path.exists(ruta_local) and sha_remoto and sha256_file(ruta_local) == sha_remoto):
                    continue
                pendientes.append((file_info, ruta_local, filename))

            bytes_pack_pendiente = sum(fi.get("bytes", 0) for fi, _, _ in pendientes)

            # Reparte el peso estimado de instalar Minecraft/Fabric entre los
            # pasos que de verdad se van a ejecutar (si ya están instalados,
            # no aportan nada al total) para que la barra avance sin saltos.
            mc_portion     = ESTIMATED_MC_BYTES * 0.8 if necesita_mc else 0
            fabric_portion = ESTIMATED_MC_BYTES * 0.2 if necesita_fabric else 0
            total_estimado = max(mc_portion + fabric_portion + bytes_pack_pendiente, 1)

            progreso_lock  = threading.Lock()
            bytes_globales = 0

            def emitir_global(extra_bytes, archivo="", velocidad="", eta=""):
                frac = (bytes_globales + extra_bytes) / total_estimado
                self.bridge.set_progreso.emit(min(max(frac, 0.001), 1.0), archivo, velocidad, eta)

            # Muestra la barra de inmediato, antes de empezar a instalar o
            # descargar (si no, con pocos archivos pendientes todo termina en
            # menos de un segundo y la barra nunca llega a pintarse).
            emitir_global(0, "Preparando...", "", "")

            # PASO 1: Minecraft vanilla
            if necesita_mc:
                self.bridge.set_estado.emit("Instalando Minecraft...", "info")
                self._max_fabric = 1
                mclib.install.install_minecraft_version(
                    mc_ver, shared_dir,
                    callback={
                        "setStatus":   lambda t: self.bridge.set_estado.emit(t, "info"),
                        "setProgress": lambda v: emitir_global(
                            (v / max(self._max_fabric, 1)) * mc_portion, "Minecraft " + mc_ver),
                        "setMax":      lambda v: setattr(self, "_max_fabric", max(v, 1)),
                    })
                bytes_globales += mc_portion

            # PASO 2: Fabric
            if necesita_fabric:
                self.bridge.set_estado.emit("Instalando Fabric...", "info")
                self._max_fabric = 1

                # Instalar el JVM runtime de MC explícitamente ANTES de
                # buscar java.exe. Si el usuario ya tiene MC de otro launcher,
                # el runtime puede no estar instalado aún y _encontrar_java_mc
                # devolvería None, forzando el uso del java del sistema (que
                # en muchas PCs está roto por instalaciones viejas de Java 1.7/1.8).
                try:
                    version_json_p = os.path.join(shared_dir, "versions", mc_ver, f"{mc_ver}.json")
                    if os.path.exists(version_json_p):
                        with open(version_json_p, encoding="utf-8") as vf:
                            jvm_comp = json.load(vf).get("javaVersion", {}).get(
                                "component", "java-runtime-delta")
                    else:
                        jvm_comp = "java-runtime-delta"
                    registrar_log(f"Pre-instalando JVM: {jvm_comp}")
                    mclib.runtime.install_jvm_runtime(jvm_comp, shared_dir, callback={
                        "setStatus":   lambda t: self.bridge.set_estado.emit(t, "info"),
                        "setProgress": lambda v: None,
                        "setMax":      lambda v: None,
                    })
                except Exception as e:
                    registrar_log(f"Pre-install JVM (no crítico): {e}")

                java_exe = _encontrar_java_mc(shared_dir, mc_ver)
                if java_exe:
                    registrar_log(f"Java de MC: {java_exe}")
                else:
                    registrar_log("Java de MC no encontrado, usando PATH del sistema")

                fabric_kwargs = dict(
                    callback={
                        "setStatus":   lambda t: self.bridge.set_estado.emit(t, "info"),
                        "setProgress": lambda v: emitir_global(
                            (v / max(self._max_fabric, 1)) * fabric_portion, "Fabric " + fab_ver),
                        "setMax":      lambda v: setattr(self, "_max_fabric", max(v, 1)),
                    }
                )
                if java_exe:
                    fabric_kwargs["java"] = java_exe

                mclib.fabric.install_fabric(mc_ver, shared_dir,
                                            loader_version=fab_ver, **fabric_kwargs)
                bytes_globales += fabric_portion

            # PASO 3: Mods del pack
            self.bridge.set_estado.emit("Descargando pack...", "info")
            fallidos = self._descargar_pendientes(pendientes, total_estimado, bytes_globales, progreso_lock)

            if fallidos:
                raise DescargaIncompleta(fallidos)

            # PASO 4: Limpiar obsoletos
            # "config" queda fuera a propósito: ahí se guardan los ajustes
            # propios de cada jugador (Sodium, Iris, keybinds, etc.) y mods
            # client-side que generan su config al primer uso. Si se incluyera
            # aquí, cada actualización del pack borraría esos ajustes porque
            # no existen en el manifest. El anti-cheat del servidor tampoco
            # revisa "config" por la misma razón.
            paths_remotos = {f["path"] for f in files_remotos}
            carpetas_pack = ("mods", "shaderpacks", "resourcepacks", "defaultconfigs")
            for root, dirs, files in os.walk(mc_dir):
                rel_root = os.path.relpath(root, mc_dir).replace(os.sep, "/")
                primer_dir = rel_root.split("/")[0]
                if primer_dir not in carpetas_pack:
                    continue
                for filename in files:
                    rel = os.path.relpath(
                        os.path.join(root, filename), mc_dir).replace(os.sep, "/")
                    if rel not in paths_remotos:
                        try:
                            os.remove(os.path.join(root, filename))
                        except Exception:
                            pass

            self.cfg["version_instalada"] = self.manifest["version"]
            guardar_config(self.cfg)
            self.bridge.set_progreso.emit(1.0, "Completado", "", "")
            time.sleep(0.4)
            self.bridge.set_progreso.emit(0, "", "", "")
            self.bridge.bloquear_ui.emit(False)
            self.bridge.pildora.emit(self.manifest["version"], self.manifest["version"], "ok")
            self.bridge.set_boton.emit("JUGAR", "jugar", True)

        except DescargaIncompleta as e:
            # No es un error fatal: ya se descargó y verificó todo lo demás.
            # Al pulsar "CONTINUAR DESCARGA" se vuelve a escanear el pack y
            # solo se reintentan los archivos de "fallidos" (los demás ya
            # tienen su sha256 correcto y se saltan).
            registrar_log("Archivos pendientes tras la descarga: " + ", ".join(e.fallidos))
            self.bridge.set_progreso.emit(0, "", "", "")
            n = len(e.fallidos)
            self.bridge.set_estado.emit(
                f"Faltan {n} archivo(s): " + ", ".join(e.fallidos[:3]) +
                (f" y {n - 3} más" if n > 3 else ""), "warn")
            self.bridge.set_boton.emit("CONTINUAR DESCARGA", "update", True)
            self.bridge.bloquear_ui.emit(False)

        except Exception as e:
            registrar_log(traceback.format_exc())
            self.bridge.set_progreso.emit(0, "", "", "")
            self.bridge.set_estado.emit(f"Error: {str(e)[:50]}", "err")
            self.bridge.set_boton.emit("ACTUALIZAR", "update", True)
            self.bridge.bloquear_ui.emit(False)

    # ── LANZAR ────────────────────────────────────────────────────────────────
    def _lanzar(self, usuario, ram_val):
        if not usuario:
            self.bridge.set_estado.emit("Escribe tu nombre de usuario", "warn")
            return
        if not re.match(r"^[a-zA-Z0-9_]{3,16}$", usuario):
            self.bridge.set_estado.emit("Nombre inválido", "warn")
            return

        self.bridge.bloquear_ui.emit(True)
        self.cfg["usuario"] = usuario
        self.cfg["ram"]     = ram_val
        guardar_config(self.cfg)
        self.bridge.set_boton.emit("INICIANDO...", "loading", False)
        self.bridge.set_estado.emit("Preparando Minecraft...", "info")

        try:
            mc_dir    = self.cfg["install_path"]
            mc_ver    = self.manifest.get("minecraft_version", MC_VERSION)
            fab_ver   = self.manifest.get("loader_version", FABRIC_VERSION)
            ram_mb    = int(ram_val) * 1024
            fabric_id = f"fabric-loader-{fab_ver}-{mc_ver}"

            versiones = [v["id"] for v in mclib.utils.get_installed_versions(SHARED_MC_DIR)]
            if fabric_id not in versiones:
                self.bridge.set_estado.emit("Fabric no encontrado — reinstala", "err")
                self.bridge.bloquear_ui.emit(False)
                self.bridge.set_boton.emit("ACTUALIZAR", "update", True)
                return

            opciones = mclib.utils.generate_test_options()
            opciones["username"]      = usuario
            # Xms = Xmx: evita que la JVM tenga que crecer el heap en caliente
            # (causa de los micro-freezes típicos al cargar chunks nuevos).
            # El resto son las flags de G1GC recomendadas por Aikar, ajustadas
            # para reducir las pausas del GC y la frecuencia de stuttering.
            opciones["jvmArguments"] = [
                f"-Xmx{ram_mb}M", "-Xms512M",
                "-XX:+UseG1GC",
                "-XX:+ParallelRefProcEnabled",
                "-XX:MaxGCPauseMillis=200",
                "-XX:+UnlockExperimentalVMOptions",
                "-XX:+DisableExplicitGC",
                "-XX:G1NewSizePercent=30",
                "-XX:G1MaxNewSizePercent=40",
                "-XX:G1HeapRegionSize=8M",
                "-XX:G1ReservePercent=20",
                "-XX:G1HeapWastePercent=5",
                "-XX:G1MixedGCCountTarget=4",
                "-XX:InitiatingHeapOccupancyPercent=15",
                "-XX:G1MixedGCLiveThresholdPercent=90",
                "-XX:G1RSetUpdatingPauseTimePercent=5",
                "-XX:SurvivorRatio=32",
                "-XX:+PerfDisableSharedMem",
                "-XX:MaxTenuringThreshold=1",
            ]
            opciones["gameDirectory"] = mc_dir

            cmd = mclib.command.get_minecraft_command(fabric_id, SHARED_MC_DIR, opciones)
            self.bridge.set_estado.emit("Abriendo Minecraft...", "ok")

            # La salida del juego va a un archivo (no a un pipe: si el
            # launcher se cerrara con un pipe sin lector, Minecraft se
            # bloquearía al llenarse el buffer). El launcher "tailea" ese
            # archivo y lo muestra en la consola integrada en vivo.
            mc_log = os.path.join(mc_dir, "minecraft_output.log")
            log_f  = open(mc_log, "wb")

            DETACHED_PROCESS         = 0x00000008
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            # cwd=mc_dir es CRÍTICO: mods como FancyMenu acceden a sus
            # archivos con rutas relativas al directorio de trabajo del
            # proceso (no al gameDirectory). Sin esto, buscan config/... en
            # la carpeta del launcher y crashean al iniciar.
            proc = subprocess.Popen(cmd, cwd=mc_dir,
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                close_fds=True, stdin=subprocess.DEVNULL,
                stdout=log_f, stderr=subprocess.STDOUT)
            log_f.close()

            registrar_log(f"Minecraft lanzado (PID {proc.pid}) — log: {mc_log}")
            self.bridge.set_estado.emit("Cargando Minecraft...", "info")
            self.bridge.set_boton.emit("ABRIENDO...", "loading", False)
            self._monitorear_mc(proc, mc_log)

        except Exception as e:
            registrar_log(traceback.format_exc())
            self.bridge.bloquear_ui.emit(False)
            self.bridge.set_estado.emit(f"Error: {str(e)[:50]}", "err")
            self.bridge.set_boton.emit("JUGAR", "jugar", True)

    def _monitorear_mc(self, proc, ruta_log):
        ventana_abierta = False
        TIMEOUT_VENTANA  = 300   # segundos máximos esperando que MC abra la ventana
        t_inicio         = time.time()

        with open(ruta_log, "r", encoding="utf-8", errors="replace") as f:
            while True:
                linea = f.readline()
                if linea:
                    registrar_log("[MC] " + linea.rstrip())
                    if not ventana_abierta and "Render thread" in linea:
                        ventana_abierta = True
                        registrar_log("Ventana de Minecraft detectada — cerrando launcher")
                        self.bridge.cerrar.emit()
                elif proc.poll() is not None:
                    break
                else:
                    if not ventana_abierta and (time.time() - t_inicio) > TIMEOUT_VENTANA:
                        registrar_log("Timeout esperando ventana de MC — cerrando launcher")
                        self.bridge.cerrar.emit()
                        ventana_abierta = True  # evitar doble emit
                    time.sleep(0.2)

        code = proc.returncode
        registrar_log(f"Minecraft cerrado (código {code})")
        if not ventana_abierta:
            self.bridge.bloquear_ui.emit(False)
            self.bridge.set_boton.emit("JUGAR", "jugar", True)
            self.bridge.set_estado.emit(
                f"Minecraft crasheó al iniciar (código {code}) — revisa la consola", "err")


if __name__ == "__main__":
    # Rotación simple: si el log pasa de 1MB se reinicia, para que nunca
    # crezca sin límite en el equipo del jugador.
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1024 * 1024:
            os.remove(LOG_FILE)
    except Exception:
        pass
    registrar_log("─" * 60)

    try:
        app = QApplication(sys.argv)
        app.setStyle("Fusion")
        app.setStyleSheet("""
            QWidget { font-family: 'Inter 18pt'; }
            QFrame { border: none; }
            QLabel { border: none; background: transparent; }
            QLineEdit { border: 1px solid #4a3c00; }
            QPushButton { border: none; }
        """)
        window = Launcher()
        window.show()
        sys.exit(app.exec())
    except SystemExit:
        raise
    except Exception:
        registrar_log("CRASH EN EL ARRANQUE:\n" + traceback.format_exc())
        raise