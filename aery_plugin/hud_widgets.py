"""Rich result cards, sources popover, and map/chat history UI widgets for AeryQGIS.

Matches Aerynel's warm-stone light glass palette (#faf8f5, #19868f teal accent,
#101520 ink, #d5cfc4 borders) while delivering TerraLab-grade output actions:
  - FileOutputRow: colored format badge + elided filename + Add/Folder/Open buttons
  - LayoutViewRow: quick Map view / Print layout buttons
  - LayerChipStrip: clickable layer chips that zoom & focus the map canvas
  - SourcesFooterBar + SourcesPopover: overlapping circular favicons + Undo button
  - ResultArtifactsTray: compact container embedded inside AeryTurn_assistant
  - MapHistoryPopup: Map history checkpoints & saved chat sessions popover
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Optional

from PyQt6.QtCore import QPoint, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from aery_plugin.logger import logger

# ── Warm-stone light glass palette (synced with hud_capsule.py) ────────────
BG_CARD = "#ffffff"
BG_SURFACE = "#eeeae2"
BG_INPUT = "#faf8f5"
BG_HOVER = "#e5e0d5"
BORDER = "#d5cfc4"
BORDER_STRONG = "rgba(25, 134, 143, 120)"
ACCENT = "#19868f"
ACCENT_HOVER = "#14727a"
ACCENT_SOFT = "rgba(25, 134, 143, 24)"
TEXT_MAIN = "#101520"
TEXT_DIM = "#4b5363"
TEXT_MUTED = "#6b7280"
SUCCESS = "#137250"
DANGER = "#dc2626"

FONT_SANS = "'Inter', 'Public Sans', 'Segoe UI', sans-serif"
FONT_MONO = "'JetBrains Mono', 'Fira Code', monospace"

_LOADABLE_EXTS = frozenset({
    "gpkg", "shp", "geojson", "json", "kml", "kmz", "gml", "gpx", "dxf",
    "fgb", "tab", "mif", "tif", "tiff", "img", "jp2", "asc", "vrt", "nc",
    "hgt", "dem", "csv", "tsv", "parquet",
})
_FILTERABLE_GIS_EXTS = frozenset({
    "gpkg", "geojson", "shp", "kml", "kmz", "gml", "gpx", "fgb", "parquet",
    "tif", "tiff", "img", "vrt", "nc", "csv", "tsv", "json",
})
_NO_EXTERNAL_OPEN_EXTS = frozenset({
    "gpkg", "shp", "fgb", "parquet", "vrt", "tif", "tiff", "img", "nc",
})
_ICONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "icons")


def _load_widget_icon(filename: str) -> QIcon:
    path = os.path.join(_ICONS_DIR, filename)
    if os.path.isfile(path):
        return QIcon(path)
    return QIcon()


def _norm_gis_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _file_is_loaded_in_project(path: str) -> bool:
    """Return True if ``path`` is a GIS data file already loaded (or an exported GPKG copy of loaded layers)."""
    clean = str(path or "").strip()
    if not clean:
        return False
    ext = os.path.splitext(clean.rstrip("/\\"))[1].lstrip(".").lower()
    if ext not in _FILTERABLE_GIS_EXTS:
        return False
    try:
        from qgis.core import QgsProject
        layers = list(QgsProject.instance().mapLayers().values())
        target_abs = os.path.abspath(os.path.expanduser(clean)).casefold()
        target_name = os.path.basename(clean).casefold()
        loaded_norms: set[str] = set()
        for layer in layers:
            loaded_norms.add(_norm_gis_name(layer.name()))
            raw_src = str(layer.source() or "").strip()
            if not raw_src:
                continue
            base_src = raw_src.split("|", 1)[0].strip()
            if base_src:
                try:
                    src_abs = os.path.abspath(os.path.expanduser(base_src)).casefold()
                    if src_abs == target_abs:
                        return True
                except Exception:
                    pass
            if target_name and target_name in raw_src.casefold():
                return True

        # Check whether an exported GeoPackage merely mirrors layers already open in QGIS
        if ext == "gpkg" and os.path.isfile(clean) and loaded_norms:
            try:
                con = sqlite3.connect(f"file:{clean}?mode=ro", uri=True)
                try:
                    rows = con.execute("SELECT table_name FROM gpkg_contents").fetchall()
                finally:
                    con.close()
                table_norms = [_norm_gis_name(r[0]) for r in rows if r and r[0]]
                if table_norms:
                    matched = sum(
                        1 for tn in table_norms
                        if tn in loaded_norms or any(tn and (tn in ln or ln in tn) for ln in loaded_norms if ln)
                    )
                    if matched * 2 >= len(table_norms):
                        return True
            except Exception:
                pass
    except Exception:
        return False
    return False

# (bg, fg) pairs for crisp high-contrast format pills
_EXT_BADGE_COLORS: dict[str, tuple[str, str]] = {
    "PDF": ("#fee2e2", "#b91c1c"),
    "GPKG": ("#dcfce7", "#166534"),
    "SHP": ("#dcfce7", "#166534"),
    "GEOJSON": ("#dcfce7", "#166534"),
    "JSON": ("#e0f2fe", "#075985"),
    "TIF": ("#e0e7ff", "#3730a3"),
    "TIFF": ("#e0e7ff", "#3730a3"),
    "VRT": ("#e0e7ff", "#3730a3"),
    "HTML": ("#fef3c7", "#92400e"),
    "DOCX": ("#dbeafe", "#1d4ed8"),
    "PNG": ("#f3e8ff", "#6b21a8"),
    "JPG": ("#f3e8ff", "#6b21a8"),
    "JPEG": ("#f3e8ff", "#6b21a8"),
    "CSV": ("#cffafe", "#155e75"),
    "XLSX": ("#cffafe", "#155e75"),
    "MODEL3": ("#ffedd5", "#9a3412"),
    "ZIP": ("#f1f5f9", "#334155"),
}

_SOURCE_HUES = (6, 26, 46, 102, 152, 174, 198, 220, 248, 280, 312, 338)


# ── Desktop / QGIS Action Helpers ──────────────────────────────────────────

def open_external_url(url: str) -> bool:
    """Open an http(s) URL in the user's browser."""
    clean = str(url or "").strip()
    if not clean:
        return False
    try:
        if QDesktopServices.openUrl(QUrl(clean)):
            return True
    except Exception:
        pass
    if sys.platform.startswith("linux"):
        try:
            subprocess.Popen(["xdg-open", clean], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
    return False


def _linux_desktop_handler_works(mime_type: str) -> bool:
    """Return True if xdg-mime's default .desktop handler exists and its binary is installed."""
    try:
        res = subprocess.run(
            ["xdg-mime", "query", "default", mime_type],
            capture_output=True,
            text=True,
            timeout=2,
        )
        desktop_name = (res.stdout or "").strip()
        if not desktop_name:
            return False
        search_dirs = (
            os.path.expanduser("~/.local/share/applications"),
            "/usr/local/share/applications",
            "/usr/share/applications",
        )
        desktop_path = next(
            (os.path.join(d, desktop_name) for d in search_dirs if os.path.isfile(os.path.join(d, desktop_name))),
            "",
        )
        if not desktop_path:
            return False
        with open(desktop_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.startswith("Exec="):
                    cmd = line.split("=", 1)[1].strip().split()[0].strip('"')
                    return bool(shutil.which(cmd) or (os.path.isabs(cmd) and os.access(cmd, os.X_OK)))
    except Exception:
        return False
    return False


def open_file_externally(path: str) -> bool:
    """Open a local file (PDF, HTML, DOCX, PNG, etc.) in a working desktop app."""
    clean = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not clean or not os.path.exists(clean):
        logger.warning("hud_widgets: open_file_externally target missing: %s", clean)
        return False
    if sys.platform.startswith("linux"):
        lower = clean.lower()
        if lower.endswith(".pdf") and not _linux_desktop_handler_works("application/pdf"):
            for candidate in (
                "evince", "okular", "zathura", "qpdfview", "mupdf", "atril",
                "xreader", "chromium", "google-chrome", "brave", "firefox", "libreoffice",
            ):
                exe = shutil.which(candidate)
                if exe:
                    try:
                        args = [exe, "--draw", clean] if candidate == "libreoffice" else [exe, clean]
                        subprocess.Popen(
                            args,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        return True
                    except Exception:
                        continue
        if shutil.which("xdg-open"):
            try:
                subprocess.Popen(
                    ["xdg-open", clean],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except Exception:
                pass
        try:
            return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(clean)))
        except Exception:
            return False
    try:
        if QDesktopServices.openUrl(QUrl.fromLocalFile(clean)):
            return True
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            subprocess.Popen(["open", clean], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        except Exception:
            pass
    elif sys.platform == "win32":
        try:
            os.startfile(clean)  # type: ignore[attr-defined]
            return True
        except Exception:
            pass
    return False


def reveal_in_folder(path: str) -> bool:
    """Open the file manager on the current workspace and highlight ``path``."""
    clean = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not clean or not os.path.exists(clean):
        logger.warning("hud_widgets: reveal_in_folder target missing: %s", clean)
        return False
    parent = clean if os.path.isdir(clean) else os.path.dirname(clean)

    if sys.platform == "win32":
        try:
            if os.path.isfile(clean):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(clean)])
            else:
                subprocess.Popen(["explorer", os.path.normpath(parent)])
            return True
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            args = ["open", "-R", clean] if os.path.isfile(clean) else ["open", parent]
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        # Prefer opening a NEW Nautilus window on the active workspace (ShowItems over D-Bus
        # silently selects the file inside an existing window that may sit on another workspace).
        nautilus = shutil.which("nautilus")
        if nautilus:
            try:
                args = (
                    [nautilus, "--new-window", "--select", clean]
                    if os.path.isfile(clean)
                    else [nautilus, "--new-window", parent]
                )
                subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except Exception:
                pass
        if os.path.isfile(clean):
            try:
                uri = QUrl.fromLocalFile(clean).toString()
                res = subprocess.run(
                    [
                        "dbus-send", "--session", "--print-reply",
                        "--dest=org.freedesktop.FileManager1",
                        "/org/freedesktop/FileManager1",
                        "org.freedesktop.FileManager1.ShowItems",
                        f"array:string:{uri}", "string:",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                if res.returncode == 0:
                    return True
            except Exception:
                pass
        if parent:
            return open_file_externally(parent)
    return open_file_externally(parent) if parent else False


def add_file_to_qgis_map(path: str, iface=None) -> bool:
    """Load a local GIS file into the active QGIS project and refresh canvas."""
    clean = os.path.expanduser(str(path or "").strip())
    if not clean or not os.path.exists(clean):
        return False
    try:
        from aery_plugin.data_hardening import load_any_layer
        res = load_any_layer(clean, add_to_project=True)
        if not res.get("success", False):
            return False
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()
        return True
    except Exception as exc:
        logger.debug("hud_widgets: add_file_to_qgis_map failed: %s", exc)
        return False


def open_print_layout(layout_name: str, iface=None) -> bool:
    """Open an existing QGIS print layout in the Layout Designer."""
    name = str(layout_name or "").strip()
    if not name:
        return False
    try:
        from qgis.core import QgsProject
        mgr = QgsProject.instance().layoutManager()
        layout = mgr.layoutByName(name) if mgr is not None else None
        if layout is None:
            return False
        if iface is not None and hasattr(iface, "openLayoutDesigner"):
            iface.openLayoutDesigner(layout)
            return True
        return False
    except Exception as exc:
        logger.debug("hud_widgets: open_print_layout failed: %s", exc)
        return False


def open_model_designer(path: str, iface=None) -> bool:
    """Open a ``.model3`` file directly inside QGIS's native Model Designer."""
    clean = os.path.expanduser(str(path or "").strip())
    if not clean or not os.path.exists(clean):
        return False
    try:
        from aery_plugin.tool_pro_gis import _open_model_in_designer
        return bool(_open_model_in_designer(clean, iface=iface))
    except Exception as exc:
        logger.debug("hud_widgets: open_model_designer failed: %s", exc)
        return False


def focus_map_view(layer_name: str = "", iface=None) -> bool:
    """Bring the QGIS map view forward, optionally activating and zooming to a layer."""
    try:
        from qgis.core import QgsProject
        if iface is not None:
            try:
                mw = iface.mainWindow()
                if mw is not None:
                    mw.raise_()
                    mw.activateWindow()
            except Exception:
                pass
        name = str(layer_name or "").strip()
        if name:
            proj = QgsProject.instance()
            layer = proj.mapLayer(name)
            if layer is None:
                found = proj.mapLayersByName(name)
                layer = found[0] if found else None
            if layer is None:
                low = name.lower()
                layer = next((l for l in proj.mapLayers().values() if l.name().lower() == low), None)
            if layer is not None:
                root = proj.layerTreeRoot()
                node = root.findLayer(layer.id()) if root is not None else None
                if node is not None:
                    node.setItemVisibilityChecked(True)
                if iface is not None and hasattr(iface, "setActiveLayer"):
                    try:
                        iface.setActiveLayer(layer)
                    except Exception:
                        pass
                if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
                    from aery_plugin.geospatial_tools import zoom_canvas_to_layer
                    zoom_canvas_to_layer(layer, iface, padding=1.15, ensure_visible=True)
                    iface.mapCanvas().refresh()
                return True
            return False
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            canvas = iface.mapCanvas()
            if isinstance(canvas, QWidget):
                canvas.raise_()
            canvas.refresh()
        return True
    except Exception as exc:
        logger.debug("hud_widgets: focus_map_view failed: %s", exc)
        return False


def make_source_mark_pixmap(host: str, size: int = 16) -> QPixmap:
    """Render a crisp circular colored badge with the host's initial letter."""
    s = max(12, int(size))
    pix = QPixmap(s, s)
    pix.fill(Qt.GlobalColor.transparent)
    clean = str(host or "src").strip()
    if clean.lower().startswith("www."):
        clean = clean[4:]
    initial = (clean[0].upper() if clean else "S")
    digest = hashlib.sha1(clean.lower().encode("utf-8"), usedforsecurity=False).digest()
    hue = _SOURCE_HUES[digest[0] % len(_SOURCE_HUES)]
    bg = QColor()
    bg.setHsl(hue, 155, 110)

    p = QPainter(pix)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QColor("#ffffff"))
        p.setBrush(bg)
        p.drawEllipse(1, 1, s - 2, s - 2)
        font = QFont()
        font.setPixelSize(max(7, int(s * 0.56)))
        font.setBold(True)
        p.setFont(font)
        p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, initial)
    finally:
        p.end()
    return pix


def _relative_time(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    delta = max(0, int(time.time() - ts))
    if delta < 60:
        return "Just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    days = delta // 86400
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{days}d ago"
    return time.strftime("%b %d", time.localtime(ts))


# ── Output File Row ────────────────────────────────────────────────────────

class FileOutputRow(QFrame):
    """Compact output file card with colored badge, middle-elided filename, and hover-only icon actions."""

    def __init__(self, artifact: dict[str, Any], iface=None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.artifact = dict(artifact or {})
        self.path = str(self.artifact.get("path") or "")
        self.iface = iface
        self.setObjectName("AeryFileOutputRow")
        self.setMinimumWidth(0)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        filename = os.path.basename(self.path.rstrip("/\\")) or str(self.artifact.get("label") or self.path)
        ext = os.path.splitext(filename)[1].lstrip(".").upper() or "FILE"
        bg_pill, fg_pill = _EXT_BADGE_COLORS.get(ext, ("#f1f5f9", "#334155"))

        self.setStyleSheet(
            f"#AeryFileOutputRow {{ background:{BG_CARD}; border:1px solid {BORDER}; border-radius:7px; }}"
            f"#AeryFileOutputRow:hover {{ background:{BG_INPUT}; border-color:{BORDER_STRONG}; }}"
        )
        self.setFixedHeight(30)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 2, 6, 2)
        lay.setSpacing(6)

        badge_text = ext if len(ext) <= 7 else ext[:6]
        badge = QLabel(badge_text)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedHeight(17)
        badge.setMinimumWidth(28)
        badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        badge.setStyleSheet(
            f"background:{bg_pill}; color:{fg_pill}; border:none; border-radius:4px; "
            f"padding:0 4px; font-family:{FONT_MONO}; font-size:8px; font-weight:800;"
        )
        lay.addWidget(badge, 0)

        self._name_full = filename
        self._name_lbl = QLabel(filename)
        self._name_lbl.setToolTip(self.path)
        self._name_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._name_lbl.setStyleSheet(
            f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:10px; font-weight:600; "
            f"background:transparent; border:none;"
        )
        self._name_lbl.setMinimumWidth(40)
        self._name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self._name_lbl, 1)

        # Hover-only icon action overlay on the right edge (matches TerraLab FileOutputCard)
        self._actions = QFrame(self)
        self._actions.setObjectName("AeryFileActions")
        self._actions.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._actions.setStyleSheet(
            f"QFrame#AeryFileActions {{ background:{BG_SURFACE}; border:1px solid {BORDER}; border-radius:6px; }}"
        )
        act_lay = QHBoxLayout(self._actions)
        act_lay.setContentsMargins(2, 1, 2, 1)
        act_lay.setSpacing(2)

        icon_btn_qss = (
            f"QPushButton {{ background:transparent; border:none; border-radius:4px; padding:0; }}"
            f"QPushButton:hover {{ background:{BG_HOVER}; }}"
        )

        def _make_icon_btn(obj_name: str, icon_file: str, tooltip: str, cb) -> QPushButton:
            btn = QPushButton("")
            btn.setObjectName(obj_name)
            btn.setToolTip(tooltip)
            btn.setFixedSize(22, 22)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(icon_btn_qss)
            ic = _load_widget_icon(icon_file)
            if not ic.isNull():
                btn.setIcon(ic)
                btn.setIconSize(QSize(13, 13))
            btn.clicked.connect(lambda _c=False: cb())
            act_lay.addWidget(btn, 0)
            return btn

        if ext.lower() == ".model3":
            _make_icon_btn(
                "AeryFileModelDesignerBtn",
                "icon_external_link.svg",
                "Open in QGIS Model Designer",
                lambda: open_model_designer(self.path, self.iface),
            )
        if ext.lower() in _LOADABLE_EXTS:
            _make_icon_btn(
                "AeryFileAddBtn",
                "icon_layers.svg",
                "Add to QGIS map",
                lambda: add_file_to_qgis_map(self.path, self.iface),
            )
        _make_icon_btn(
            "AeryFileRevealBtn",
            "icon_folder_open.svg",
            f"Show in folder: {self.path}",
            lambda: reveal_in_folder(self.path),
        )
        if ext.lower() not in _NO_EXTERNAL_OPEN_EXTS:
            _make_icon_btn(
                "AeryFileOpenBtn",
                "icon_external_link.svg",
                f"Open file: {self.path}",
                lambda: open_file_externally(self.path),
            )
        self._actions.adjustSize()
        self._actions.setVisible(False)
        self._update_elided_name()
        self._place_actions()

    def _update_elided_name(self) -> None:
        avail = max(40, self._name_lbl.width())
        elided = self._name_lbl.fontMetrics().elidedText(
            self._name_full, Qt.TextElideMode.ElideMiddle, avail
        )
        self._name_lbl.setText(elided)

    def _place_actions(self) -> None:
        sz = self._actions.sizeHint()
        self._actions.setFixedSize(sz)
        x = max(2, self.width() - sz.width() - 4)
        y = max(1, (self.height() - sz.height()) // 2)
        self._actions.move(x, y)
        self._actions.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided_name()
        self._place_actions()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._update_elided_name()
        self._place_actions()

    def enterEvent(self, event) -> None:
        self._place_actions()
        self._actions.setVisible(True)
        self._actions.raise_()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._actions.setVisible(False)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            if not (self._actions.isVisible() and self._actions.geometry().contains(event.pos())):
                if os.path.splitext(self.path)[1].lower() == ".model3":
                    open_model_designer(self.path, self.iface)
                else:
                    open_file_externally(self.path)
                event.accept()
                return
        super().mouseReleaseEvent(event)


# ── Print Layout / Map View Quick Row ──────────────────────────────────────

class LayoutViewRow(QFrame):
    """Action row for opening a generated QGIS Print Layout in the Layout Designer."""

    def __init__(self, layout_name: str, iface=None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.layout_name = str(layout_name or "").strip()
        self.iface = iface
        self.setObjectName("AeryLayoutViewRow")
        self.setMinimumWidth(0)
        self.setFixedHeight(30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"#AeryLayoutViewRow {{ background:{BG_CARD}; border:1px solid {BORDER}; border-radius:7px; }}"
            f"#AeryLayoutViewRow:hover {{ border-color:{BORDER_STRONG}; }}"
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 2, 4, 2)
        lay.setSpacing(5)

        icon_lbl = QLabel("▤")
        icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        icon_lbl.setStyleSheet(
            f"color:{ACCENT}; font-size:11px; background:transparent; border:none;"
        )
        lay.addWidget(icon_lbl, 0)

        lbl = QLabel(self.layout_name)
        lbl.setToolTip(f"Open print layout: {self.layout_name}")
        lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lbl.setMinimumWidth(36)
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lbl.setStyleSheet(
            f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:10px; font-weight:600; "
            f"background:transparent; border:none;"
        )
        lay.addWidget(lbl, 1)

        layout_btn = QPushButton("Print layout")
        layout_btn.setObjectName("AeryPrintLayoutBtn")
        layout_btn.setFixedHeight(20)
        layout_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        layout_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT_SOFT}; color:{ACCENT}; border:1px solid {BORDER_STRONG}; "
            f"border-radius:4px; padding:1px 7px; font-family:{FONT_SANS}; font-size:8.5px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT}; color:#ffffff; border-color:{ACCENT}; }}"
        )
        layout_btn.clicked.connect(lambda _c=False: open_print_layout(self.layout_name, self.iface))
        lay.addWidget(layout_btn, 0)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            open_print_layout(self.layout_name, self.iface)
            event.accept()
            return
        super().mouseReleaseEvent(event)


# ── Layer Chips Strip ──────────────────────────────────────────────────────

class LayerChipStrip(QWidget):
    """Collapsible grid of clickable layer chips (max 3 initially, with '+N more' / 'Show less')."""

    MAX_COLLAPSED = 3

    def __init__(self, layers: list[dict[str, Any]], iface=None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.iface = iface
        self._expanded = False
        self.setObjectName("AeryLayerChipStrip")
        self.setMinimumWidth(0)
        self.setStyleSheet("background:transparent; border:none;")

        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(4)
        self._grid.setVerticalSpacing(4)

        self._chips: list[QPushButton] = []
        chip_qss = (
            f"QPushButton {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:0 6px; font-family:{FONT_SANS}; font-size:9px; font-weight:600; "
            f"text-align:left; }}"
            f"QPushButton:hover {{ background:#ffffff; color:{ACCENT}; border-color:{BORDER_STRONG}; }}"
        )
        for art in layers:
            raw_name = str(art.get("name") or art.get("label") or "").strip()
            short = raw_name if len(raw_name) <= 18 else (raw_name[:17] + "…")
            chip = QPushButton(f"◫ {short}".replace("&", "&&"), self)
            chip.setObjectName("AeryLayerChip")
            chip.setToolTip(f"Zoom to layer '{raw_name}'")
            chip.setFixedHeight(22)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setStyleSheet(chip_qss)
            chip.clicked.connect(lambda _c=False, ln=raw_name: focus_map_view(ln, self.iface))
            self._chips.append(chip)

        self._more_btn: Optional[QPushButton] = None
        if len(self._chips) > self.MAX_COLLAPSED:
            self._more_btn = QPushButton("", self)
            self._more_btn.setObjectName("AeryLayerMoreBtn")
            self._more_btn.setFixedHeight(22)
            self._more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._more_btn.setStyleSheet(
                f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MUTED}; border:1px solid {BORDER}; "
                f"border-radius:6px; padding:0 8px; font-family:{FONT_SANS}; font-size:8.5px; font-weight:600; "
                f"text-align:center; }}"
                f"QPushButton:hover {{ background:#ffffff; color:{TEXT_MAIN}; border-color:{BORDER_STRONG}; }}"
            )
            self._more_btn.clicked.connect(self._toggle_expand)

        self._apply_fold()

    def _toggle_expand(self) -> None:
        self._expanded = not self._expanded
        self._apply_fold()

    def _apply_fold(self) -> None:
        while self._grid.count() > 0:
            self._grid.takeAt(0)

        shown_count = len(self._chips) if self._expanded else min(len(self._chips), self.MAX_COLLAPSED)
        for idx, chip in enumerate(self._chips):
            visible = idx < shown_count
            chip.setVisible(visible)
            if visible:
                self._grid.addWidget(chip, idx // 2, idx % 2)

        if self._more_btn is not None:
            remaining = max(0, len(self._chips) - self.MAX_COLLAPSED)
            self._more_btn.setText("Show less" if self._expanded else f"+{remaining} more")
            self._more_btn.setVisible(True)
            pos = shown_count
            self._grid.addWidget(self._more_btn, pos // 2, pos % 2)

        self.updateGeometry()


# ── Sources Popover & Footer Bar ───────────────────────────────────────────

class SourcesPopover(QFrame):
    """Floating popover listing attributed data sources for a turn."""

    def __init__(self, sources: list[dict[str, Any]], parent: Optional[QWidget] = None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("AerySourcesPopover")
        self.setStyleSheet(
            f"#AerySourcesPopover {{ background:{BG_CARD}; border:1px solid {BORDER}; border-radius:10px; }}"
        )
        self.setMinimumWidth(240)
        self.setMaximumWidth(320)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(4)

        hdr = QLabel(f"SOURCES ({len(sources)})")
        hdr.setStyleSheet(
            f"color:{TEXT_MUTED}; font-family:{FONT_MONO}; font-size:8.5px; font-weight:700; "
            f"letter-spacing:0.6px; padding:0 2px 3px 2px; background:transparent; border:none;"
        )
        root.addWidget(hdr)

        for src in sources:
            label = str(src.get("label") or src.get("host") or "Source")
            host = str(src.get("host") or label)
            url = str(src.get("url") or "")
            category = str(src.get("category") or "")
            path = str(src.get("path") or "")

            row_btn = QFrame()
            row_btn.setObjectName("AerySourceRow")
            row_btn.setStyleSheet(
                f"#AerySourceRow {{ background:{BG_INPUT}; border:1px solid {BORDER}; border-radius:7px; }}"
                f"#AerySourceRow:hover {{ border-color:{BORDER_STRONG}; background:#ffffff; }}"
            )
            rl = QHBoxLayout(row_btn)
            rl.setContentsMargins(6, 5, 6, 5)
            rl.setSpacing(6)

            mark = QLabel()
            mark.setFixedSize(18, 18)
            mark.setPixmap(make_source_mark_pixmap(host, 18))
            mark.setStyleSheet("background:transparent; border:none;")
            rl.addWidget(mark, 0)

            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(1)
            t = QLabel(label)
            t.setStyleSheet(
                f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:9.5px; font-weight:700; "
                f"background:transparent; border:none;"
            )
            col.addWidget(t)
            sub_txt = host + (f" · {category}" if category else "")
            sub = QLabel(sub_txt)
            sub.setStyleSheet(
                f"color:{TEXT_MUTED}; font-family:{FONT_SANS}; font-size:8.5px; "
                f"background:transparent; border:none;"
            )
            col.addWidget(sub)
            rl.addLayout(col, 1)

            if url or path:
                act = QPushButton("↗")
                act.setFixedSize(20, 20)
                act.setCursor(Qt.CursorShape.PointingHandCursor)
                act.setToolTip(url or path)
                act.setStyleSheet(
                    f"QPushButton {{ background:transparent; color:{ACCENT}; border:none; "
                    f"font-size:11px; font-weight:700; padding:0; }}"
                    f"QPushButton:hover {{ background:{BG_SURFACE}; border-radius:4px; }}"
                )
                if url:
                    act.clicked.connect(lambda _c=False, u=url: (open_external_url(u), self.hide()))
                else:
                    act.clicked.connect(lambda _c=False, p=path: (reveal_in_folder(p), self.hide()))
                rl.addWidget(act, 0)
            root.addWidget(row_btn)


class SourcesFooterBar(QWidget):
    """Footer strip with overlapping circular source badges and optional Undo button."""

    def __init__(
        self,
        sources: list[dict[str, Any]],
        show_undo: bool = False,
        on_undo: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.sources = list(sources or [])
        self._popover: Optional[SourcesPopover] = None
        self.setObjectName("AerySourcesFooterBar")
        self.setMinimumWidth(0)
        self.setStyleSheet("background:transparent; border:none;")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(6)

        if self.sources:
            self._sources_btn = QPushButton()
            self._sources_btn.setObjectName("AerySourcesBtn")
            self._sources_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._sources_btn.setFixedHeight(22)
            self._sources_btn.setStyleSheet(
                f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_DIM}; border:1px solid {BORDER}; "
                f"border-radius:11px; padding:0 8px 0 4px; font-family:{FONT_SANS}; font-size:9px; font-weight:600; }}"
                f"QPushButton:hover {{ background:#ffffff; color:{TEXT_MAIN}; border-color:{BORDER_STRONG}; }}"
            )
            bl = QHBoxLayout(self._sources_btn)
            bl.setContentsMargins(4, 0, 8, 0)
            bl.setSpacing(4)

            # Stacked overlapping circular marks
            shown_marks = self.sources[:3]
            stack_w = 16 + max(0, len(shown_marks) - 1) * 10
            stack = QWidget()
            stack.setFixedSize(stack_w, 16)
            stack.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            stack.setStyleSheet("background:transparent; border:none;")
            for idx, s in enumerate(shown_marks):
                m = QLabel(stack)
                m.setPixmap(make_source_mark_pixmap(str(s.get("host") or s.get("label") or "s"), 16))
                m.setGeometry(idx * 10, 0, 16, 16)
            bl.addWidget(stack, 0)

            n = len(self.sources)
            txt = f"{n} source" if n == 1 else f"{n} sources"
            lbl = QLabel(txt)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            lbl.setStyleSheet(
                f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:9px; font-weight:600; "
                f"background:transparent; border:none;"
            )
            bl.addWidget(lbl, 0)
            self._sources_btn.setMinimumWidth(stack_w + len(txt) * 6 + 18)
            self._sources_btn.clicked.connect(self.toggle_popover)
            lay.addWidget(self._sources_btn, 0)
        else:
            self._sources_btn = None

        lay.addStretch(1)

        if show_undo and on_undo is not None:
            self._undo_btn = QPushButton("↩ Undo")
            self._undo_btn.setObjectName("AeryUndoBtn")
            self._undo_btn.setToolTip("Restore pre-run map checkpoint")
            self._undo_btn.setFixedHeight(21)
            self._undo_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._undo_btn.setStyleSheet(
                f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:1px solid transparent; "
                f"border-radius:6px; padding:0 6px; font-family:{FONT_SANS}; font-size:9px; font-weight:600; }}"
                f"QPushButton:hover {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; border-color:{BORDER}; }}"
            )
            self._undo_btn.clicked.connect(lambda _c=False: on_undo())
            lay.addWidget(self._undo_btn, 0)
        else:
            self._undo_btn = None

    def toggle_popover(self) -> None:
        if not self.sources or self._sources_btn is None:
            return
        if self._popover is None:
            self._popover = SourcesPopover(self.sources, parent=self)
        if self._popover.isVisible():
            self._popover.hide()
            return
        self._popover.adjustSize()
        pos = self._sources_btn.mapToGlobal(QPoint(0, -self._popover.sizeHint().height() - 4))
        if pos.y() < 10:
            pos = self._sources_btn.mapToGlobal(QPoint(0, self._sources_btn.height() + 4))
        self._popover.move(pos)
        self._popover.show()


# ── Unified Result Artifacts Tray ──────────────────────────────────────────

class ResultArtifactsTray(QFrame):
    """Structured footer embedded inside AeryTurn_assistant below the response text."""

    def __init__(
        self,
        artifacts: list[dict[str, Any]],
        show_undo: bool = False,
        iface=None,
        on_undo: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setObjectName("AeryResultTray")
        self.setMinimumWidth(0)
        self.setStyleSheet(
            f"#AeryResultTray {{ background:transparent; border:none; border-top:1px solid {BORDER}; "
            f"margin-top:4px; padding-top:5px; }}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 5, 0, 0)
        root.setSpacing(4)

        files: list[dict[str, Any]] = []
        layouts: list[dict[str, Any]] = []
        layers: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        seen_layouts: set[str] = set()
        seen_layers: set[str] = set()
        seen_sources: set[str] = set()

        for art in artifacts or []:
            if not isinstance(art, dict):
                continue
            atype = str(art.get("type") or "")
            if atype in ("file", "report"):
                p = str(art.get("path") or "").strip()
                if p and p not in seen_paths:
                    seen_paths.add(p)
                    files.append(art)
            elif atype == "layout":
                ln = str(art.get("layout_name") or art.get("label") or "").strip()
                if ln and ln not in seen_layouts:
                    seen_layouts.add(ln)
                    layouts.append(art)
            elif atype == "layer":
                ln = str(art.get("name") or art.get("label") or "").strip()
                if ln and ln not in seen_layers:
                    seen_layers.add(ln)
                    layers.append(art)
            elif atype == "source":
                key = str(art.get("host") or art.get("url") or art.get("label") or "").lower()
                if key and key not in seen_sources:
                    seen_sources.add(key)
                    sources.append(art)

        # Filter out GIS files that are already loaded in the active QGIS project,
        # and sort reports/PDFs first so they stand out cleanly.
        files = [f for f in files if not _file_is_loaded_in_project(str(f.get("path") or ""))]
        files.sort(key=lambda a: (0 if str(a.get("path") or "").lower().endswith(".pdf") else (1 if a.get("type") == "report" else 2)))

        self.file_rows: list[FileOutputRow] = []
        for f_art in files[:6]:
            row = FileOutputRow(f_art, iface=iface, parent=self)
            root.addWidget(row)
            self.file_rows.append(row)

        self.layout_rows: list[LayoutViewRow] = []
        for l_art in layouts[:3]:
            row = LayoutViewRow(str(l_art.get("layout_name") or l_art.get("label") or ""), iface=iface, parent=self)
            root.addWidget(row)
            self.layout_rows.append(row)

        if layers:
            root.addWidget(LayerChipStrip(layers, iface=iface, parent=self))

        if sources or (show_undo and on_undo is not None):
            self.sources_bar = SourcesFooterBar(sources, show_undo=show_undo, on_undo=on_undo, parent=self)
            root.addWidget(self.sources_bar)
        else:
            self.sources_bar = None


# ── Map History & Chat Sessions Popover ────────────────────────────────────

class _CheckpointRow(QFrame):
    """Selectable checkpoint row: single-click selects (for Del), double-click restores."""

    selected = pyqtSignal(str)
    restore_requested = pyqtSignal(str, str, int)
    delete_requested = pyqtSignal(str, str)

    def __init__(
        self,
        checkpoint_id: str,
        label: str,
        when: str,
        layer_count: int,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.checkpoint_id = checkpoint_id
        self.label = label
        self.layer_count = layer_count
        self._is_selected = False
        self.setObjectName("AeryCheckpointRow")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        rl = QHBoxLayout(self)
        rl.setContentsMargins(7, 5, 5, 5)
        rl.setSpacing(6)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(1)
        t = QLabel(label[:34])
        t.setToolTip(f"{label}\nDouble-click to restore · Del to delete")
        t.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        t.setStyleSheet(f"color:{TEXT_MAIN}; font-size:9.5px; font-weight:600; border:none; background:transparent;")
        sub = QLabel(f"{when} · {layer_count} layers")
        sub.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        sub.setStyleSheet(f"color:{TEXT_MUTED}; font-size:8.5px; border:none; background:transparent;")
        col.addWidget(t)
        col.addWidget(sub)
        rl.addLayout(col, 1)

        del_btn = QPushButton("×")
        del_btn.setObjectName("AeryCheckpointDeleteBtn")
        del_btn.setFixedSize(20, 20)
        del_btn.setToolTip("Delete checkpoint (Del)")
        del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        del_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:none; font-size:12px; padding:0; }}"
            f"QPushButton:hover {{ color:{DANGER}; }}"
        )
        del_btn.clicked.connect(lambda _c=False: self.delete_requested.emit(self.checkpoint_id, self.label))
        rl.addWidget(del_btn, 0)
        self.set_selected(False)

    def set_selected(self, on: bool) -> None:
        self._is_selected = bool(on)
        bg = BG_SURFACE if self._is_selected else BG_INPUT
        bdr = BORDER_STRONG if self._is_selected else BORDER
        self.setStyleSheet(
            f"#AeryCheckpointRow {{ background:{bg}; border:1px solid {bdr}; border-radius:7px; }}"
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self.selected.emit(self.checkpoint_id)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.restore_requested.emit(self.checkpoint_id, self.label, self.layer_count)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _ChatSessionRow(QFrame):
    """Clickable chat history row supporting double-click to open and × to delete."""

    open_requested = pyqtSignal(str)
    delete_requested = pyqtSignal(str)

    def __init__(
        self,
        session_id: str,
        prompt: str,
        when: str,
        msgs: int,
        is_cur: bool,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.session_id = session_id
        self._is_cur = is_cur
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("AeryChatSessionRow")
        self.setStyleSheet(
            f"#AeryChatSessionRow {{ background:{BG_SURFACE if is_cur else BG_INPUT}; "
            f"border:1px solid {BORDER_STRONG if is_cur else BORDER}; border-radius:7px; }}"
            f"#AeryChatSessionRow:hover {{ background:{BG_SURFACE}; border-color:{BORDER_STRONG}; }}"
        )
        rl = QHBoxLayout(self)
        rl.setContentsMargins(7, 5, 6, 5)
        rl.setSpacing(4)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(1)
        t = QLabel(prompt[:38])
        t.setToolTip(prompt)
        t.setStyleSheet(
            f"color:{ACCENT if is_cur else TEXT_MAIN}; font-size:9.5px; "
            f"font-weight:{700 if is_cur else 600}; border:none; background:transparent;"
        )
        sub = QLabel(f"{when} · {msgs} msgs")
        sub.setStyleSheet(f"color:{TEXT_MUTED}; font-size:8.5px; border:none; background:transparent;")
        col.addWidget(t)
        col.addWidget(sub)
        rl.addLayout(col, 1)

        dbtn = QPushButton("×")
        dbtn.setFixedSize(20, 20)
        dbtn.setToolTip("Delete chat")
        dbtn.setCursor(Qt.CursorShape.PointingHandCursor)
        dbtn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:none; font-size:11px; }}"
            f"QPushButton:hover {{ color:{DANGER}; }}"
        )
        dbtn.clicked.connect(lambda _c=False, _sid=session_id: self.delete_requested.emit(_sid))
        rl.addWidget(dbtn, 0)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.open_requested.emit(self.session_id)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class MapHistoryPopup(QFrame):
    """Floating popover listing saved chat history sessions for the project."""

    restore_requested = pyqtSignal(str)
    checkpoint_deleted = pyqtSignal(str)
    session_selected = pyqtSignal(str)
    session_deleted = pyqtSignal(str)
    save_checkpoint_requested = pyqtSignal()

    def __init__(
        self,
        project_dir: str = "",
        active_session_id: str = "",
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("AeryMapHistoryPopup")
        self._project_dir = project_dir
        self._active_session_id = active_session_id
        self._tab = "chats"
        self._chat_rows: list[_ChatSessionRow] = []
        self.setFixedSize(276, 336)
        self.setStyleSheet(
            f"#AeryMapHistoryPopup {{ background:{BG_CARD}; border:1px solid {BORDER}; border-radius:11px; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 7)
        root.setSpacing(6)

        hdr = QLabel("CHAT HISTORY")
        hdr.setStyleSheet(
            f"color:{TEXT_MUTED}; font-family:{FONT_MONO}; font-size:8.5px; font-weight:700; "
            f"letter-spacing:0.6px; padding:0 2px; background:transparent; border:none;"
        )
        root.addWidget(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background:transparent; border:none; }")
        self._list_host = QWidget()
        self._list_host.setStyleSheet("background:transparent;")
        self._list_lay = QVBoxLayout(self._list_host)
        self._list_lay.setContentsMargins(0, 0, 0, 0)
        self._list_lay.setSpacing(4)
        scroll.setWidget(self._list_host)
        root.addWidget(scroll, 1)

        self._hint_lbl = QLabel("Double-click to open · × to delete")
        self._hint_lbl.setObjectName("AeryHistoryHint")
        self._hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint_lbl.setStyleSheet(
            f"color:{TEXT_MUTED}; font-family:{FONT_SANS}; font-size:8.5px; "
            f"padding-top:2px; background:transparent; border:none;"
        )
        root.addWidget(self._hint_lbl)

        self.refresh()

    def set_context(self, project_dir: str = "", active_session_id: str = "") -> None:
        self._project_dir = project_dir
        self._active_session_id = active_session_id
        self.refresh()

    def set_tab(self, tab: str) -> None:
        self._tab = "chats"
        self.refresh()

    def refresh(self) -> None:
        self._chat_rows = []
        while self._list_lay.count():
            item = self._list_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._populate_chats()
        self._list_lay.addStretch(1)

    def _populate_chats(self) -> None:
        if not self._project_dir:
            empty = QLabel("Save or open a QGIS project to view chat history.")
            empty.setWordWrap(True)
            empty.setStyleSheet(f"color:{TEXT_MUTED}; font-size:9.5px; padding:14px 6px; background:transparent;")
            self._list_lay.addWidget(empty)
            return
        try:
            from aery_plugin.session import list_sessions
            sessions = list_sessions(self._project_dir)
        except Exception:
            sessions = []

        sessions = [
            s for s in sessions
            if int(s.get("message_count") or 0) > 0 or str(s.get("first_prompt") or "").strip()
        ]

        if not sessions:
            empty = QLabel("No saved chats for this project yet.")
            empty.setWordWrap(True)
            empty.setStyleSheet(f"color:{TEXT_MUTED}; font-size:9.5px; padding:14px 6px; background:transparent;")
            self._list_lay.addWidget(empty)
            return

        for s in sessions[:30]:
            sid = str(s.get("session_id") or "")
            is_cur = (sid == self._active_session_id)
            prompt = str(s.get("first_prompt") or "").strip() or "(empty chat)"
            when = _relative_time(float(s.get("timestamp") or 0))
            msgs = int(s.get("message_count") or 0)

            row = _ChatSessionRow(sid, prompt, when, msgs, is_cur, parent=self._list_host)
            row.open_requested.connect(lambda _sid: (self.session_selected.emit(_sid), self.hide()))
            row.delete_requested.connect(self._confirm_delete)
            self._chat_rows.append(row)
            self._list_lay.addWidget(row)

    def _confirm_delete(self, sid: str) -> None:
        ans = QMessageBox.question(
            self,
            "Delete chat?",
            "Delete this saved conversation from the project?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.session_deleted.emit(sid)
            self.refresh()


# ── Provider & Model Switcher Dropdown Popover ─────────────────────────────

class ModelSwitcherPopup(QFrame):
    """Compact warm-stone dropdown for switching connected AI providers and models."""

    model_selected = pyqtSignal(str, str)
    open_settings_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("AeryModelSwitcherPopup")
        self._viewing_provider = ""
        self._provider_tabs: dict[str, QPushButton] = {}
        self.setFixedSize(262, 300)
        self.setStyleSheet(
            f"#AeryModelSwitcherPopup {{ background:{BG_CARD}; border:1px solid {BORDER}; border-radius:11px; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(2, 0, 2, 0)
        hdr = QLabel("PROVIDER & MODEL")
        hdr.setStyleSheet(
            f"color:{TEXT_MUTED}; font-family:{FONT_MONO}; font-size:8.5px; font-weight:700; "
            f"letter-spacing:0.6px; background:transparent; border:none;"
        )
        hdr_row.addWidget(hdr, 1)
        self._sync_btn = QPushButton("Sync")
        self._sync_btn.setObjectName("AeryModelSyncBtn")
        self._sync_btn.setFixedHeight(18)
        self._sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{ACCENT}; border:none; "
            f"font-family:{FONT_MONO}; font-size:8.5px; font-weight:700; padding:0 4px; }}"
            f"QPushButton:hover {{ color:{ACCENT_HOVER}; }}"
        )
        self._sync_btn.setToolTip("Verify and sync live active models for this provider")
        self._sync_btn.clicked.connect(
            lambda _c=False: self._refresh_models_async(self._viewing_provider, force=True)
        )
        hdr_row.addWidget(self._sync_btn)
        root.addLayout(hdr_row)

        # Provider switcher strip
        self._prov_bar = QFrame()
        self._prov_bar.setStyleSheet(
            f"QFrame {{ background:{BG_SURFACE}; border:1px solid {BORDER}; border-radius:7px; }}"
        )
        self._prov_lay = QHBoxLayout(self._prov_bar)
        self._prov_lay.setContentsMargins(2, 2, 2, 2)
        self._prov_lay.setSpacing(2)
        root.addWidget(self._prov_bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background:transparent; border:none; }")
        self._models_host = QWidget()
        self._models_host.setStyleSheet("background:transparent;")
        self._models_lay = QVBoxLayout(self._models_host)
        self._models_lay.setContentsMargins(0, 0, 0, 0)
        self._models_lay.setSpacing(3)
        scroll.setWidget(self._models_host)
        root.addWidget(scroll, 1)

        manage_btn = QPushButton("Manage providers in Settings…")
        manage_btn.setObjectName("AeryModelManageBtn")
        manage_btn.setFixedHeight(24)
        manage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        manage_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:none; "
            f"border-top:1px solid {BORDER}; font-family:{FONT_SANS}; font-size:9px; font-weight:600; "
            f"text-align:center; padding-top:4px; }}"
            f"QPushButton:hover {{ color:{ACCENT}; }}"
        )
        manage_btn.clicked.connect(lambda _c=False: (self.hide(), self.open_settings_requested.emit()))
        root.addWidget(manage_btn)

    @staticmethod
    def _provider_connected(pid: str) -> bool:
        try:
            from aery_plugin import oauth_helper
            entry = (oauth_helper._load_auth() or {}).get(pid, {})
            return bool(
                entry.get("access")
                or entry.get("accessToken")
                or entry.get("access_token")
                or entry.get("refresh")
                or entry.get("refreshToken")
                or entry.get("key")
            )
        except Exception:
            return False

    def select_provider_tab(self, pid: str) -> None:
        self._viewing_provider = str(pid or "")
        self._render_contents()
        self._refresh_models_async(self._viewing_provider)

    def refresh(self) -> None:
        from aery_plugin import oauth_helper
        active = oauth_helper.get_active_provider() or {}
        active_pid = str(active.get("id") or active.get("provider") or active.get("provider_id") or "")
        cfgs = dict(oauth_helper.OAUTH_CONFIGS or {})
        if active_pid in cfgs:
            self._viewing_provider = active_pid
        else:
            connected_pid = next((pid for pid in cfgs if self._provider_connected(pid)), "")
            if connected_pid:
                self._viewing_provider = connected_pid
            elif cfgs:
                self._viewing_provider = next(iter(cfgs.keys()))
        self._render_contents()
        self._refresh_models_async(self._viewing_provider)

    def _refresh_models_async(self, pid: str, force: bool = False) -> None:
        """Non-blocking TTL-guarded background refresh of live model catalog."""
        if pid not in ("google-antigravity", "kilo") or not self._provider_connected(pid):
            return
        import threading
        from aery_plugin import oauth_helper

        before = list(oauth_helper._oauth_models(pid) or [])

        def _work() -> None:
            try:
                if pid == "google-antigravity" and hasattr(oauth_helper, "refresh_antigravity_models"):
                    after = oauth_helper.refresh_antigravity_models(force=force)
                elif pid == "kilo" and hasattr(oauth_helper, "refresh_kilo_models"):
                    after = oauth_helper.refresh_kilo_models(force=force)
                else:
                    return
            except Exception:
                return
            if not force and after and list(after) == before:
                return

            def _apply() -> None:
                try:
                    if self.isVisible() and self._viewing_provider == pid:
                        self._render_contents()
                except RuntimeError:
                    pass

            try:
                QTimer.singleShot(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _render_contents(self) -> None:
        from aery_plugin import oauth_helper

        # Clear provider tabs
        self._provider_tabs = {}
        while self._prov_lay.count():
            item = self._prov_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

        # Clear model rows
        while self._models_lay.count():
            item = self._models_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

        active = oauth_helper.get_active_provider() or {}
        active_pid = str(active.get("id") or active.get("provider") or active.get("provider_id") or "")
        active_model = str(active.get("model") or "")
        cfgs = dict(oauth_helper.OAUTH_CONFIGS or {})

        for pid, meta in cfgs.items():
            conn = self._provider_connected(pid)
            raw_name = str((meta or {}).get("name") or pid)
            short_name = raw_name.replace("Gateway", "").replace("Google ", "").strip() or pid
            dot = "●" if conn else "○"
            btn = QPushButton(f"{dot} {short_name}")
            btn.setObjectName(f"AeryProvTab_{pid}")
            btn.setFixedHeight(24)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            is_sel = (pid == self._viewing_provider)
            if is_sel:
                dot_color = SUCCESS if conn else TEXT_MUTED
                btn.setStyleSheet(
                    f"QPushButton {{ background:{BG_CARD}; color:{TEXT_MAIN}; border:none; "
                    f"border-radius:5px; font-family:{FONT_SANS}; font-size:9.5px; font-weight:700; }}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:none; "
                    f"border-radius:5px; font-family:{FONT_SANS}; font-size:9.5px; font-weight:600; }}"
                    f"QPushButton:hover {{ color:{TEXT_MAIN}; }}"
                )
            btn.setToolTip(f"{raw_name} ({'Connected' if conn else 'Not connected'})")
            btn.clicked.connect(lambda _c=False, _pid=pid: self.select_provider_tab(_pid))
            self._prov_lay.addWidget(btn, 1)
            self._provider_tabs[pid] = btn

        cur_pid = self._viewing_provider
        if not cur_pid:
            empty = QLabel("No providers configured.")
            empty.setStyleSheet(f"color:{TEXT_MUTED}; font-size:9.5px; padding:12px;")
            self._models_lay.addWidget(empty)
            self._models_lay.addStretch(1)
            return

        if not self._provider_connected(cur_pid):
            pname = str((cfgs.get(cur_pid) or {}).get("name") or cur_pid)
            msg = QLabel(f"{pname} is not connected yet.")
            msg.setWordWrap(True)
            msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
            msg.setStyleSheet(f"color:{TEXT_MUTED}; font-size:10px; padding:22px 10px 8px 10px;")
            self._models_lay.addWidget(msg)

            connect_btn = QPushButton("Connect in Settings")
            connect_btn.setFixedHeight(27)
            connect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            connect_btn.setStyleSheet(
                f"QPushButton {{ background:{ACCENT}; color:#ffffff; border:none; "
                f"border-radius:6px; font-family:{FONT_SANS}; font-size:10px; font-weight:700; padding:0 12px; }}"
                f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
            )
            connect_btn.clicked.connect(lambda _c=False: (self.hide(), self.open_settings_requested.emit()))
            self._models_lay.addWidget(connect_btn, 0, Qt.AlignmentFlag.AlignHCenter)
            self._models_lay.addStretch(1)
            return

        models = list(oauth_helper._oauth_models(cur_pid) or [])
        if not models:
            if cur_pid == "google-antigravity":
                summary = (
                    oauth_helper.get_last_antigravity_sync_summary()
                    if hasattr(oauth_helper, "get_last_antigravity_sync_summary")
                    else None
                )
                msg_text = summary or "No working HTTP 200 models found for this token. Click Sync or switch accounts."
            else:
                msg_text = "No models available for this provider."
            empty = QLabel(msg_text)
            empty.setWordWrap(True)
            empty.setStyleSheet(f"color:{TEXT_MUTED}; font-size:9.5px; padding:12px;")
            self._models_lay.addWidget(empty)
            self._models_lay.addStretch(1)
            return

        for mid, mname in models:
            is_active = (cur_pid == active_pid and mid == active_model)
            label = f"✓  {mname}" if is_active else mname
            row = QPushButton(label)
            row.setObjectName("AeryModelOptionBtn")
            row.setProperty("model_id", mid)
            row.setProperty("provider_id", cur_pid)
            row.setToolTip(f"{mname}\n{mid}")
            row.setFixedHeight(28)
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            if is_active:
                row.setStyleSheet(
                    f"QPushButton {{ background:{ACCENT_SOFT}; color:{ACCENT}; border:1px solid {BORDER_STRONG}; "
                    f"border-radius:6px; padding:0 8px; text-align:left; "
                    f"font-family:{FONT_SANS}; font-size:10px; font-weight:700; }}"
                )
            else:
                row.setStyleSheet(
                    f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid transparent; "
                    f"border-radius:6px; padding:0 8px; text-align:left; "
                    f"font-family:{FONT_SANS}; font-size:10px; font-weight:500; }}"
                    f"QPushButton:hover {{ background:{BG_SURFACE}; border-color:{BORDER}; }}"
                )
            row.clicked.connect(
                lambda _c=False, _p=cur_pid, _m=mid: (self.hide(), self.model_selected.emit(_p, _m))
            )
            self._models_lay.addWidget(row)

        self._models_lay.addStretch(1)


# ── Aino-inspired HITL Action, Plan Approval & Outcome Grading Cards ───────

class ActionQuestionCard(QFrame):
    """Inline structured clarifying-question card (single/multi-select + free text)."""

    def __init__(
        self,
        quest_id: str,
        question: str,
        options: Optional[list[Any]] = None,
        multi_select: bool = False,
        allow_free_text: bool = True,
        on_submit: Optional[Callable[[str, Any], None]] = None,
        on_cancel: Optional[Callable[[str], None]] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.quest_id = str(quest_id or "")
        self._multi_select = bool(multi_select)
        self._on_submit = on_submit
        self._on_cancel = on_cancel
        self._resolved = False
        self._option_widgets: list[tuple[Any, str]] = []

        self.setObjectName("AeryActionQuestionCard")
        self.setStyleSheet(
            f"#AeryActionQuestionCard {{ background:{BG_CARD}; border:1px solid {BORDER_STRONG}; "
            f"border-radius:10px; }}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 9)
        lay.setSpacing(6)

        hdr = QLabel("? CLARIFICATION NEEDED")
        hdr.setStyleSheet(
            f"color:{ACCENT}; font-family:{FONT_MONO}; font-size:9px; font-weight:700; "
            f"letter-spacing:0.6px; border:none; background:transparent;"
        )
        lay.addWidget(hdr)

        q_lbl = QLabel(str(question or "Please clarify how to proceed:"))
        q_lbl.setWordWrap(True)
        q_lbl.setStyleSheet(
            f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:11.5px; font-weight:600; "
            f"border:none; background:transparent;"
        )
        lay.addWidget(q_lbl)

        self._btn_group: Optional[QButtonGroup] = None
        if not self._multi_select:
            self._btn_group = QButtonGroup(self)
            self._btn_group.setExclusive(True)

        opts = list(options or [])
        for idx, opt in enumerate(opts):
            if isinstance(opt, dict):
                label_txt = str(opt.get("label") or opt.get("value") or "").strip()
                desc_txt = str(opt.get("description") or "").strip()
            else:
                label_txt = str(opt or "").strip()
                desc_txt = ""
            if not label_txt:
                continue
            display = f"{label_txt} — {desc_txt}" if desc_txt else label_txt
            if self._multi_select:
                w = QCheckBox(display, self)
            else:
                w = QRadioButton(display, self)
                if self._btn_group is not None:
                    self._btn_group.addButton(w, idx)
            w.setStyleSheet(
                f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:11px; "
                f"background:transparent; border:none; padding:2px 0;"
            )
            lay.addWidget(w)
            self._option_widgets.append((w, label_txt))

        self._free_text: Optional[QLineEdit] = None
        if allow_free_text or not self._option_widgets:
            self._free_text = QLineEdit(self)
            self._free_text.setPlaceholderText("Type a custom answer (optional)…" if self._option_widgets else "Type your answer…")
            self._free_text.setStyleSheet(
                f"QLineEdit {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
                f"border-radius:6px; padding:4px 7px; font-family:{FONT_SANS}; font-size:11px; }}"
                f"QLineEdit:focus {{ border-color:{ACCENT}; background:#ffffff; }}"
            )
            lay.addWidget(self._free_text)

        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setVisible(False)
        self._status_lbl.setStyleSheet(
            f"color:{SUCCESS}; font-family:{FONT_SANS}; font-size:10px; font-weight:600; "
            f"border:none; background:transparent;"
        )
        lay.addWidget(self._status_lbl)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(6)
        btn_row.addStretch()

        self._cancel_btn = QPushButton("Cancel", self)
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:3px 10px; font-family:{FONT_SANS}; font-size:10px; font-weight:600; }}"
            f"QPushButton:hover {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; }}"
        )
        self._cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(self._cancel_btn)

        self._submit_btn = QPushButton("Submit", self)
        self._submit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._submit_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:#ffffff; border:none; "
            f"border-radius:6px; padding:3px 12px; font-family:{FONT_SANS}; font-size:10px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._submit_btn.clicked.connect(self._submit)
        btn_row.addWidget(self._submit_btn)
        lay.addLayout(btn_row)

    def _disable_controls(self) -> None:
        for w, _lbl in self._option_widgets:
            w.setEnabled(False)
        if self._free_text is not None:
            self._free_text.setEnabled(False)
        self._submit_btn.setEnabled(False)
        self._cancel_btn.setEnabled(False)

    def _submit(self) -> None:
        if self._resolved:
            return
        selected = [lbl for w, lbl in self._option_widgets if w.isChecked()]
        custom = self._free_text.text().strip() if self._free_text is not None else ""
        if self._multi_select:
            answer: Any = list(selected)
            if custom:
                answer.append(custom)
            if not answer:
                return
            summary = ", ".join(answer)
        else:
            if custom:
                answer = custom
            elif selected:
                answer = selected[0]
            else:
                return
            summary = str(answer)
        self._resolved = True
        self._disable_controls()
        self._status_lbl.setText(f"✓ Answered: {summary}")
        self._status_lbl.setVisible(True)
        if self._on_submit is not None:
            self._on_submit(self.quest_id, answer)

    def _cancel(self) -> None:
        if self._resolved:
            return
        self._resolved = True
        self._disable_controls()
        self._status_lbl.setStyleSheet(
            f"color:{TEXT_MUTED}; font-family:{FONT_SANS}; font-size:10px; font-weight:600; "
            f"border:none; background:transparent;"
        )
        self._status_lbl.setText("Cancelled")
        self._status_lbl.setVisible(True)
        if self._on_cancel is not None:
            self._on_cancel(self.quest_id)


class PlanApprovalCard(QFrame):
    """Inline Approve & Run / Request Changes card shown after a proposed plan."""

    def __init__(
        self,
        on_approve: Callable[[], None],
        on_revise: Callable[[str], None],
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self._on_approve = on_approve
        self._on_revise = on_revise
        self._acted = False

        self.setObjectName("AeryPlanApprovalCard")
        self.setStyleSheet(
            f"#AeryPlanApprovalCard {{ background:{BG_CARD}; border:1px solid {BORDER_STRONG}; "
            f"border-radius:10px; }}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 8)
        lay.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self._approve_btn = QPushButton("Approve & Run", self)
        self._approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._approve_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:#ffffff; border:none; "
            f"border-radius:6px; padding:4px 12px; font-family:{FONT_SANS}; font-size:10.5px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._approve_btn.clicked.connect(self._approve)
        row.addWidget(self._approve_btn)

        self._changes_btn = QPushButton("Request Changes", self)
        self._changes_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._changes_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:4px 10px; font-family:{FONT_SANS}; font-size:10.5px; font-weight:600; }}"
            f"QPushButton:hover {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; }}"
        )
        self._changes_btn.clicked.connect(self._toggle_revise_box)
        row.addWidget(self._changes_btn)
        row.addStretch()
        lay.addLayout(row)

        self._revise_box = QWidget(self)
        rev_lay = QHBoxLayout(self._revise_box)
        rev_lay.setContentsMargins(0, 2, 0, 0)
        rev_lay.setSpacing(5)
        self._revise_input = QLineEdit(self._revise_box)
        self._revise_input.setPlaceholderText("Describe changes to the plan…")
        self._revise_input.setStyleSheet(
            f"QLineEdit {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:4px 7px; font-family:{FONT_SANS}; font-size:10.5px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; background:#ffffff; }}"
        )
        self._send_rev_btn = QPushButton("Send Changes", self._revise_box)
        self._send_rev_btn.setEnabled(False)
        self._send_rev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_rev_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:#ffffff; border:none; "
            f"border-radius:6px; padding:4px 10px; font-family:{FONT_SANS}; font-size:10px; font-weight:700; }}"
            f"QPushButton:disabled {{ background:{BORDER}; color:{TEXT_MUTED}; }}"
        )
        self._revise_input.textChanged.connect(
            lambda txt: self._send_rev_btn.setEnabled(bool(txt.strip()) and not self._acted)
        )
        self._revise_input.returnPressed.connect(self._send_revision)
        self._send_rev_btn.clicked.connect(self._send_revision)
        rev_lay.addWidget(self._revise_input, 1)
        rev_lay.addWidget(self._send_rev_btn)
        self._revise_box.setVisible(False)
        lay.addWidget(self._revise_box)

        self._status_lbl = QLabel("")
        self._status_lbl.setVisible(False)
        self._status_lbl.setStyleSheet(
            f"color:{SUCCESS}; font-family:{FONT_SANS}; font-size:10px; font-weight:600; "
            f"border:none; background:transparent;"
        )
        lay.addWidget(self._status_lbl)

    def _toggle_revise_box(self) -> None:
        if self._acted:
            return
        show = not self._revise_box.isVisible()
        self._revise_box.setVisible(show)
        if show:
            self._revise_input.setFocus()

    def _lock(self, status_text: str, color: str = SUCCESS) -> None:
        self._acted = True
        self._approve_btn.setEnabled(False)
        self._changes_btn.setEnabled(False)
        self._revise_input.setEnabled(False)
        self._send_rev_btn.setEnabled(False)
        self._status_lbl.setStyleSheet(
            f"color:{color}; font-family:{FONT_SANS}; font-size:10px; font-weight:600; "
            f"border:none; background:transparent;"
        )
        self._status_lbl.setText(status_text)
        self._status_lbl.setVisible(True)

    def _approve(self) -> None:
        if self._acted:
            return
        self._lock("✓ Plan approved", SUCCESS)
        self._on_approve()

    def _send_revision(self) -> None:
        if self._acted:
            return
        fb = self._revise_input.text().strip()
        if not fb:
            return
        self._lock("✎ Revision requested", ACCENT)
        self._on_revise(fb)


class OutcomeGradeBanner(QFrame):
    """Honest outcome grade banner: always shows issues, collapses routine details."""

    _PALETTE = {
        "complete": ("✓", SUCCESS, "rgba(19, 114, 80, 20)", "rgba(19, 114, 80, 90)"),
        "partial": ("⚠", "#b45309", "rgba(254, 243, 199, 210)", "rgba(217, 119, 6, 130)"),
        "attention": ("✕", DANGER, "rgba(254, 226, 226, 210)", "rgba(220, 38, 38, 120)"),
    }

    def __init__(self, outcome: dict[str, Any], parent: Optional[QWidget] = None):
        super().__init__(parent)
        data = outcome if isinstance(outcome, dict) else {}
        grade = str(data.get("grade") or "complete").lower()
        if grade not in self._PALETTE:
            grade = "complete"
        mark, fg, bg, bdr = self._PALETTE[grade]
        label_txt = str(data.get("label") or ("Verified complete" if grade == "complete" else grade))
        issues = [str(x) for x in (data.get("issues") or []) if str(x).strip()]
        details = [str(x) for x in (data.get("details") or []) if str(x).strip()]

        self.setObjectName("AeryOutcomeGradeBanner")
        self.setStyleSheet(
            f"#AeryOutcomeGradeBanner {{ background:{bg}; border:1px solid {bdr}; border-radius:7px; }}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(7, 5, 7, 5)
        lay.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        self._pill_lbl = QLabel(f"{mark} {label_txt}")
        self._pill_lbl.setStyleSheet(
            f"color:{fg}; font-family:{FONT_SANS}; font-size:10px; font-weight:700; "
            f"border:none; background:transparent;"
        )
        top.addWidget(self._pill_lbl)
        top.addStretch()

        self._details_btn = QPushButton("Details ▸", self)
        self._details_btn.setCheckable(True)
        self._details_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._details_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:none; "
            f"font-family:{FONT_SANS}; font-size:9.5px; font-weight:600; padding:0 2px; }}"
            f"QPushButton:hover {{ color:{TEXT_MAIN}; }}"
        )
        self._details_btn.setVisible(bool(details))
        top.addWidget(self._details_btn)
        lay.addLayout(top)

        self._issues_labels: list[QLabel] = []
        for iss in issues:
            lbl = QLabel(f"• {iss}")
            lbl.setWordWrap(True)
            lbl.setStyleSheet(
                f"color:{fg}; font-family:{FONT_SANS}; font-size:9.5px; "
                f"border:none; background:transparent;"
            )
            lay.addWidget(lbl)
            self._issues_labels.append(lbl)

        self._details_box = QWidget(self)
        det_lay = QVBoxLayout(self._details_box)
        det_lay.setContentsMargins(0, 2, 0, 0)
        det_lay.setSpacing(1)
        for det in details:
            dlbl = QLabel(det)
            dlbl.setWordWrap(True)
            dlbl.setStyleSheet(
                f"color:{TEXT_DIM}; font-family:{FONT_MONO}; font-size:9px; "
                f"border:none; background:transparent;"
            )
            det_lay.addWidget(dlbl)
        self._details_box.setVisible(False)
        lay.addWidget(self._details_box)

        self._details_btn.toggled.connect(self._toggle_details)

    def _toggle_details(self, checked: bool) -> None:
        self._details_box.setVisible(bool(checked))
        self._details_btn.setText("Details ▾" if checked else "Details ▸")
