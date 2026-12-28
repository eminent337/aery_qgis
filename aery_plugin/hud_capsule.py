"""Aerynel-style floating AeryQGIS assistant capsule & expandable HUD.

Matches Aerynel Desktop's ``GeoAIAssistantCapsule.tsx`` + ``AssistantPanel.tsx``
and ``packages/ui/src/globals.css`` ("signal" warm-stone light glass theme):
  - Collapsed top-right frosted glass pill (292 × 36 px) featuring the bespoke
    AeryQGIS orbital-chevron logo, ``Ask AeryQGIS...`` input, circular send
    arrow, and expand/collapse toggle.
  - Auto-expands flush underneath into a frosted light-glass card (292 × up to
    480 px) with warm-stone header/footer, ``AERYQGIS`` brand mark, model pill,
    copyable transcript cards, inline save/load project guard when unsaved, and
    truly contextual chips that appear only when relevant.
  - Parented directly to ``iface.mapCanvas()`` with a Resize event filter so it
    stays pinned top-right without being tiled or stealing map focus.
"""

from __future__ import annotations

import base64
import html
import os
import re
import time
from typing import Any, Callable, Optional

from PyQt6.QtCore import QBuffer, QByteArray, QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QIcon, QImage, QKeyEvent, QPixmap, QTextOption
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QInputDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRubberBand,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from aery_plugin.logger import logger
from aery_plugin.project_profile import clear_profile, load_profile, save_profile

# ── Aerynel "signal" warm-stone light glass design tokens ──────────────────
BG_BACKGROUND = "#faf8f5"
BG_PILL = "rgba(252, 250, 246, 238)"
BG_PILL_HOVER = "rgba(255, 255, 255, 248)"
BG_CARD = "rgba(252, 250, 246, 246)"
BG_SURFACE = "rgba(238, 234, 226, 238)"  # warm stone muted header / footer
BG_INPUT = "rgba(250, 248, 245, 252)"
BG_INPUT_WHITE = "rgba(255, 255, 255, 252)"
BG_BUBBLE_USER = "rgba(229, 242, 243, 246)"
BG_BUBBLE_AI = "rgba(255, 255, 255, 250)"
BG_BUBBLE_SYSTEM = "rgba(238, 234, 226, 235)"
BG_CHIP = "rgba(250, 248, 245, 224)"
BG_CHIP_HOVER = "rgba(238, 234, 226, 242)"
BORDER = "rgba(213, 207, 196, 218)"
BORDER_INPUT = "rgba(213, 207, 196, 238)"
BORDER_STRONG = "rgba(25, 134, 143, 120)"
BORDER_USER = "rgba(25, 134, 143, 62)"
ACCENT = "#19868f"
ACCENT_HOVER = "#14727a"
ACCENT_SOFT = "rgba(25, 134, 143, 26)"
ACCENT_SOFT_BORDER = "rgba(25, 134, 143, 68)"
ACCENT_FG = "#f8fafc"
TEXT_MAIN = "#101520"
TEXT_DIM = "#4b5363"
TEXT_MUTED = "#6b7280"
SUCCESS = "#137250"
WARNING = "#a25007"
WARNING_BG = "rgba(254, 243, 199, 238)"
WARNING_BORDER = "#d97706"
ERROR = "#dc2626"
ERROR_BG = "rgba(254, 226, 226, 235)"

FONT_SANS = "'Inter', 'Public Sans', 'Segoe UI', sans-serif"
FONT_MONO = "'JetBrains Mono', 'Fira Code', monospace"

CAPSULE_WIDTH = 292
COLLAPSED_WIDTH = CAPSULE_WIDTH
EXPANDED_WIDTH = CAPSULE_WIDTH
GEE_IDE_WIDTH = 520
CAPSULE_HEIGHT = 36
CARD_GAP = 8
MAX_CARD_HEIGHT = 480
MIN_CARD_HEIGHT = 280
ANCHOR_RIGHT_MARGIN = 12
ANCHOR_TOP_MARGIN = 10

QUICK_ACTIONS = (
    ("🌍", "Add OpenStreetMap basemap", "Add an OpenStreetMap basemap layer and refresh the canvas"),
    ("🗺️", "Inspect active layers & CRS", "Inspect the current QGIS project CRS, extent, and loaded layers"),
    ("🔧", "Check & fix vector geometries", "Check active vector layers for invalid geometries and fix or summarize any issues"),
)


def _short_layer_name(name: str, limit: int = 9) -> str:
    clean = (name or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


def compute_contextual_chips(
    project_saved: bool,
    layers: list[dict[str, Any]],
    active_layer: Optional[dict[str, Any]],
    last_tool: Optional[str],
) -> list[tuple[str, str]]:
    """Return contextual follow-up chips based on live QGIS state (never static noise)."""
    if not project_saved:
        return []
    if not layers and not last_tool:
        return []

    if last_tool:
        if last_tool in ("load_basemap", "zoom_to_place"):
            return [
                ("Sentinel-2 here", "Find recent Sentinel-2 scenes under 35% cloud cover for my current map view"),
                ("Sentinel-1 live", "Fetch live Sentinel-1 RTC radar imagery for my current map view"),
                ("Inspect view", "Capture the current map canvas and summarize what is visible"),
            ]
        if last_tool == "search_sentinel1_live_scenes":
            return [
                ("Inspect view", "Capture the current map canvas and summarize what is visible"),
                ("Compare 2022", "Fetch Sentinel-1 RTC imagery for 2022 over my current map view"),
                ("Sentinel-2 here", "Find recent Sentinel-2 scenes under 35% cloud cover for my current map view"),
            ]
        if last_tool == "search_sentinel2_recent_scenes":
            return [
                ("Inspect view", "Capture the current map canvas and summarize what is visible"),
                ("Load visual COG", "Load the newest Sentinel-2 visual COG onto the map"),
                ("Sentinel-1 live", "Fetch live Sentinel-1 RTC radar imagery for my current map view"),
            ]
        if last_tool in ("set_layer_style", "run_processing_algorithm", "load_layer"):
            return [
                ("Inspect view", "Capture the current map canvas and summarize what is visible"),
                ("Print layout", "Create a clean print map layout for the current canvas view"),
            ]

    if active_layer:
        full_name = str(active_layer.get("name") or "").strip()
        short = _short_layer_name(full_name)
        kind = str(active_layer.get("kind") or "").lower()
        if full_name and kind == "vector":
            return [
                (f"Schema: {short}", f"Inspect the schema, fields, and feature count of layer '{full_name}'"),
                (f"Style {short}", f"Style layer '{full_name}' cleanly"),
                ("Check geometry", f"Check layer '{full_name}' for invalid geometries"),
            ]
        if full_name and kind == "raster":
            return [
                ("Inspect view", "Capture the current map canvas and summarize what is visible"),
                (f"Zoom to {short}", f"Zoom the canvas to layer '{full_name}'"),
            ]

    if layers:
        return [
            ("Zoom to place", "Zoom the map to a location I specify"),
            ("Inspect view", "Capture the current map canvas and summarize what is visible"),
        ]

    return []


def _icon_path(name: str) -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(here, "resources", "icons", name)
    return p if os.path.exists(p) else ""


def _load_svg_icon(name: str) -> QIcon:
    p = _icon_path(name)
    return QIcon(p) if p else QIcon()


def _badge_icon_path() -> str:
    for name in ("aery_badge.svg", "aery.svg"):
        p = _icon_path(name)
        if p:
            return p
    return ""


def _render_logo_pixmap(size: int) -> QPixmap:
    svg_path = _badge_icon_path()
    if svg_path:
        pix = QIcon(svg_path).pixmap(QSize(size, size))
        if not pix.isNull():
            return pix
    return QPixmap()


def _is_project_saved() -> bool:
    try:
        from qgis.core import QgsProject
        return bool(QgsProject.instance().fileName())
    except Exception:
        return False


def _read_qgis_layer_state(iface: Any) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """Read lightweight layer metadata from QGIS without raising outside QGIS."""
    layers_out: list[dict[str, Any]] = []
    active_out: Optional[dict[str, Any]] = None
    try:
        from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

        def _describe(lyr: Any) -> dict[str, Any]:
            if isinstance(lyr, QgsVectorLayer):
                kind = "vector"
            elif isinstance(lyr, QgsRasterLayer):
                kind = "raster"
            else:
                kind = "other"
            return {"id": lyr.id(), "name": lyr.name(), "kind": kind}

        for lyr in QgsProject.instance().mapLayers().values():
            layers_out.append(_describe(lyr))
        if iface is not None and hasattr(iface, "activeLayer"):
            active = iface.activeLayer()
            if active is not None:
                active_out = _describe(active)
    except Exception:
        return [], None
    return layers_out, active_out


def _apply_shadow(widget: QWidget, blur: int = 22, alpha: int = 42, y_offset: int = 6) -> None:
    try:
        effect = QGraphicsDropShadowEffect(widget)
        effect.setBlurRadius(blur)
        effect.setColor(QColor(16, 21, 32, alpha))
        effect.setOffset(0, y_offset)
        widget.setGraphicsEffect(effect)
    except Exception:
        pass


_OUT_FILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_/.-])([A-Za-z0-9_.-]+\.(?:pdf|gpkg|tif|tiff|html|docx|csv|png|model3))\b",
    re.IGNORECASE,
)


def _format_inline_md(text: str) -> str:
    """Format inline Markdown tokens on already-HTML-escaped text."""
    # Inline code placeholders so links/emphasis don't rewrite code contents
    code_tokens: list[str] = []

    def _stash_code(m: re.Match) -> str:
        idx = len(code_tokens)
        code_tokens.append(
            f"<code style='background:#eeeae2;color:{ACCENT};border:1px solid #d5cfc4;"
            f"padding:1px 4px;border-radius:4px;font-family:{FONT_MONO};font-size:10.5px;'>"
            f"{m.group(1)}</code>"
        )
        return f"\x00C{idx}\x00"

    out = re.sub(r"`([^`\n]+)`", _stash_code, text)
    # Inertify Markdown images so replies cannot trigger external HTTP fetches or local file reads.
    out = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", out)
    out = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: f"<a href='{m.group(2)}' style='color:{ACCENT};text-decoration:underline;'>{m.group(1)}</a>",
        out,
    )
    out = re.sub(r"\*\*([^*]+)\*\*", r"<b style='color:#101520;'>\1</b>", out)
    out = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", out)
    out = _OUT_FILE_TOKEN_RE.sub(
        lambda m: f"<span style='color:{ACCENT};font-weight:600;'>{m.group(1)}</span>",
        out,
    )
    for idx, snippet in enumerate(code_tokens):
        out = out.replace(f"\x00C{idx}\x00", snippet)
    return out


def _is_table_sep(line: str) -> bool:
    stripped = line.strip().strip("|").strip()
    if not stripped or "-" not in stripped:
        return False
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return all(bool(re.match(r"^:?-{2,}:?$", c)) for c in cells if c) and len(cells) >= 1


def _render_md_table(header_line: str, sep_line: str, body_lines: list[str]) -> str:
    def _split_row(ln: str) -> list[str]:
        s = ln.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip() for c in s.split("|")]

    headers = _split_row(header_line)
    seps = _split_row(sep_line)
    rows = [_split_row(r) for r in body_lines]
    col_count = max(len(headers), max((len(r) for r in rows), default=0))

    # Determine column alignment (explicit markdown colon OR auto right-align numeric)
    aligns: list[str] = []
    for ci in range(col_count):
        sep = seps[ci] if ci < len(seps) else ""
        if sep.startswith(":") and sep.endswith(":"):
            aligns.append("center")
        elif sep.endswith(":"):
            aligns.append("right")
        else:
            vals = [r[ci].replace(",", "").strip() for r in rows if ci < len(r) and r[ci].strip()]
            is_num = bool(vals) and all(re.match(r"^-?\d+(?:\.\d+)?%?$", v) for v in vals)
            aligns.append("right" if is_num else "left")

    ths = "".join(
        f"<th align='{aligns[i]}' style='padding:3px 4px;border-bottom:1.5px solid #d5cfc4;"
        f"color:{TEXT_DIM};font-size:9.5px;font-weight:700;background:#f5f2ec;'>"
        f"{_format_inline_md(headers[i] if i < len(headers) else '')}</th>"
        for i in range(col_count)
    )
    trs = []
    for r in rows:
        tds = "".join(
            f"<td align='{aligns[i]}' style='padding:2px 4px;border-bottom:1px solid #e7e2d8;"
            f"color:{TEXT_MAIN};font-size:9.5px;'>"
            f"{_format_inline_md(r[i] if i < len(r) else '')}</td>"
            for i in range(col_count)
        )
        trs.append(f"<tr>{tds}</tr>")
    return (
        "<table cellspacing='0' cellpadding='0' style='width:100%;table-layout:fixed;border-collapse:collapse;"
        "margin:5px 0;border:1px solid #e5e0d5;background:#ffffff;'>"
        f"<thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table>"
    )


def _md_to_html(text: str) -> str:
    """Safe rich Markdown -> HTML renderer (code blocks, GFM tables, lists, links, emphasis)."""
    escaped = html.escape(text or "")
    code_blocks: list[str] = []

    def _stash_block(m: re.Match) -> str:
        idx = len(code_blocks)
        code_blocks.append(
            f"<pre style='background:#f5f2ec;border:1px solid #d5cfc4;"
            f"border-radius:6px;padding:6px;font-family:{FONT_MONO};font-size:10.5px;"
            f"color:#101520;white-space:pre-wrap;margin:4px 0;'>{m.group(1)}</pre>"
        )
        return f"\n\x00B{idx}\x00\n"

    escaped = re.sub(r"```[a-zA-Z0-9_-]*\n(.*?)```", _stash_block, escaped, flags=re.DOTALL)

    lines = escaped.split("\n")
    out_parts: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        bmatch = re.match(r"^\x00B(\d+)\x00$", ln.strip())
        if bmatch:
            out_parts.append(code_blocks[int(bmatch.group(1))])
            i += 1
            continue
        if (
            "|" in ln
            and i + 1 < len(lines)
            and "|" in lines[i + 1]
            and _is_table_sep(lines[i + 1])
        ):
            hdr_line = ln
            sep_line = lines[i + 1]
            i += 2
            body_lines: list[str] = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                body_lines.append(lines[i])
                i += 1
            out_parts.append(_render_md_table(hdr_line, sep_line, body_lines))
            continue
        hm = re.match(r"^#{1,3}\s+(.+)$", ln)
        if hm:
            out_parts.append(
                f"<div style='color:{ACCENT};font-weight:700;margin:5px 0 2px 0;'>"
                f"{_format_inline_md(hm.group(1))}</div>"
            )
            i += 1
            continue
        bm = re.match(r"^[-*]\s+(.+)$", ln)
        if bm:
            out_parts.append(f"<div style='margin:1px 0 1px 6px;'>• {_format_inline_md(bm.group(1))}</div>")
            i += 1
            continue
        nm = re.match(r"^(\d+)\.\s+(.+)$", ln)
        if nm:
            out_parts.append(
                f"<div style='margin:1px 0 1px 4px;'><b>{nm.group(1)}.</b> {_format_inline_md(nm.group(2))}</div>"
            )
            i += 1
            continue
        if not ln.strip():
            out_parts.append("<div style='height:5px;'></div>")
        else:
            out_parts.append(f"<div>{_format_inline_md(ln)}</div>")
        i += 1

    return (
        f"<div style='color:{TEXT_MAIN};font-family:{FONT_SANS};font-size:12px;'>"
        f"{''.join(out_parts)}"
        f"</div>"
    )


class _AutoFitBubble(QTextBrowser):
    """Read-only rich-text bubble that auto-fits its height on any resize or update."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setOpenExternalLinks(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._sync_height)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_height()

    def _sync_height(self, _size=None) -> None:
        vp_w = self.viewport().width()
        target_w = min(vp_w, CAPSULE_WIDTH - 44) if vp_w > 120 else (CAPSULE_WIDTH - 44)
        self.document().setTextWidth(max(180, target_w))
        h = max(22, int(self.document().documentLayout().documentSize().height()) + 8)
        if self.minimumHeight() != h or self.maximumHeight() != h:
            self.setFixedHeight(h)
            self.updateGeometry()
            parent = self.parentWidget()
            if parent is not None:
                parent.updateGeometry()


class CanvasRegionCapture(QObject):
    """Drag-rectangle event filter on a QGIS map canvas to capture a PNG region."""

    finished = pyqtSignal(object)
    cancelled = pyqtSignal()

    def __init__(self, widget: QWidget, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.widget = widget
        self.origin = QPoint()
        self.rubber_band: Optional[QRubberBand] = None
        self.active = False
        self._prior_mouse_tracking: Optional[bool] = None

    def start(self) -> None:
        self.widget.installEventFilter(self)
        try:
            self._prior_mouse_tracking = bool(self.widget.hasMouseTracking())
        except Exception:
            self._prior_mouse_tracking = None
        self.widget.setMouseTracking(True)
        self.widget.setCursor(Qt.CursorShape.CrossCursor)
        self.widget.setFocus()

    def stop(self) -> None:
        try:
            self.widget.removeEventFilter(self)
        except Exception:
            pass
        try:
            self.widget.unsetCursor()
            if self._prior_mouse_tracking is not None:
                self.widget.setMouseTracking(self._prior_mouse_tracking)
                self._prior_mouse_tracking = None
        except Exception:
            pass
        if self.rubber_band is not None:
            self.rubber_band.hide()
            self.rubber_band.deleteLater()
            self.rubber_band = None
        self.active = False

    def eventFilter(self, watched, event) -> bool:
        if watched is not self.widget:
            return False
        et = event.type()
        if et == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.stop()
            self.cancelled.emit()
            return True
        if et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self.origin = event.position().toPoint() if hasattr(event, "position") else event.pos()
            self.rubber_band = QRubberBand(QRubberBand.Shape.Rectangle, self.widget)
            self.rubber_band.setGeometry(QRect(self.origin, QSize()))
            self.rubber_band.show()
            self.active = True
            return True
        if et == QEvent.Type.MouseMove and self.active and self.rubber_band is not None:
            cur = event.position().toPoint() if hasattr(event, "position") else event.pos()
            self.rubber_band.setGeometry(QRect(self.origin, cur).normalized())
            return True
        if et == QEvent.Type.MouseButtonRelease and self.active and event.button() == Qt.MouseButton.LeftButton:
            cur = event.position().toPoint() if hasattr(event, "position") else event.pos()
            rect = QRect(self.origin, cur).normalized()
            self.stop()
            if rect.width() >= 4 and rect.height() >= 4:
                self.finished.emit(rect)
            else:
                self.cancelled.emit()
            return True
        return False


class _ComposerInput(QTextEdit):
    """Borderless auto-growing input with clipboard image paste and prompt history."""

    def __init__(
        self,
        on_submit: Callable[[], None],
        on_focus_change: Optional[Callable[[bool], None]] = None,
        on_image_pasted: Optional[Callable[[Any], None]] = None,
        on_history_prev: Optional[Callable[[], None]] = None,
        on_history_next: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self._on_submit = on_submit
        self._on_focus_change = on_focus_change
        self._on_image_pasted = on_image_pasted
        self._on_history_prev = on_history_prev
        self._on_history_next = on_history_next
        self.setAcceptRichText(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setPlaceholderText("Ask AeryQGIS or run a command...")
        self.setFixedHeight(38)
        self.setStyleSheet(
            f"QTextEdit {{ background:transparent; color:{TEXT_MAIN}; "
            f"border:none; padding:2px 3px; font-family:{FONT_SANS}; font-size:12px; }}"
        )
        self.textChanged.connect(self._autosize)

    def _autosize(self) -> None:
        doc_h = int(self.document().size().height()) + 8
        self.setFixedHeight(max(38, min(88, doc_h)))

    def insertFromMimeData(self, source) -> None:
        if source is not None and source.hasImage() and self._on_image_pasted is not None:
            self._on_image_pasted(source.imageData())
            if source.hasText():
                super().insertFromMimeData(source)
            return
        super().insertFromMimeData(source)

    def focusInEvent(self, event) -> None:
        if self._on_focus_change:
            self._on_focus_change(True)
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:
        if self._on_focus_change:
            self._on_focus_change(False)
        super().focusOutEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                event.accept()
                self._on_submit()
                return
        if event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.key() == Qt.Key.Key_Up and self._on_history_prev is not None:
                cur = self.textCursor()
                if cur.blockNumber() == 0:
                    self._on_history_prev()
                    event.accept()
                    return
            if event.key() == Qt.Key.Key_Down and self._on_history_next is not None:
                cur = self.textCursor()
                if cur.blockNumber() >= self.document().blockCount() - 1:
                    self._on_history_next()
                    event.accept()
                    return
        super().keyPressEvent(event)


class _ProjectGuardCard(QFrame):
    """Inline warm-stone save/load project guard shown before running on an unsaved project."""

    def __init__(
        self,
        on_ready: Callable[[str], None],
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self._on_ready = on_ready
        self._resolved = False
        self.setObjectName("AeryProjectGuard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setStyleSheet(
            f"#AeryProjectGuard {{ background:{BG_BUBBLE_AI}; border:1px solid {BORDER_STRONG}; "
            f"border-radius:10px; }}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 9, 10, 9)
        root.setSpacing(6)

        hdr = QLabel("⚠  NO PROJECT OPEN")
        hdr.setStyleSheet(
            f"color:{WARNING}; font-family:{FONT_MONO}; font-size:9.5px; "
            f"font-weight:700; letter-spacing:0.6px; background:transparent; border:none;"
        )
        root.addWidget(hdr)

        sub = QLabel("Save or load a QGIS project before running AeryQGIS.")
        sub.setWordWrap(True)
        sub.setStyleSheet(
            f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:11px; "
            f"background:transparent; border:none;"
        )
        root.addWidget(sub)

        input_qss = (
            f"QLineEdit {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER_INPUT}; "
            f"border-radius:6px; padding:4px 7px; font-family:{FONT_SANS}; font-size:10.5px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; background:#ffffff; }}"
        )

        name_row = QHBoxLayout()
        name_row.setSpacing(5)
        name_lbl = QLabel("Name")
        name_lbl.setFixedWidth(34)
        name_lbl.setStyleSheet(
            f"color:{TEXT_MUTED}; font-size:10px; font-weight:600; background:transparent; border:none;"
        )
        name_row.addWidget(name_lbl)
        self._name_input = QLineEdit("my_project")
        self._name_input.setStyleSheet(input_qss)
        name_row.addWidget(self._name_input, 1)
        root.addLayout(name_row)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(5)
        dir_lbl = QLabel("Dir")
        dir_lbl.setFixedWidth(34)
        dir_lbl.setStyleSheet(
            f"color:{TEXT_MUTED}; font-size:10px; font-weight:600; background:transparent; border:none;"
        )
        dir_row.addWidget(dir_lbl)
        self._dir_input = QLineEdit(os.path.expanduser("~/Documents"))
        self._dir_input.setStyleSheet(input_qss)
        dir_row.addWidget(self._dir_input, 1)

        browse_btn = QPushButton("…")
        browse_btn.setFixedSize(24, 24)
        browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        browse_btn.setToolTip("Choose project directory")
        browse_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; font-size:11px; padding:0; }}"
            f"QPushButton:hover {{ border-color:{BORDER_STRONG}; color:{ACCENT}; }}"
        )
        browse_btn.clicked.connect(self._browse)
        dir_row.addWidget(browse_btn)
        root.addLayout(dir_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        create_btn = QPushButton("Create Project")
        create_btn.setFixedHeight(27)
        create_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        create_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:6px; font-family:{FONT_SANS}; font-size:10px; font-weight:700; padding:0 10px; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        create_btn.clicked.connect(self._create_project)
        btn_row.addWidget(create_btn)

        load_btn = QPushButton("Load Existing")
        load_btn.setFixedHeight(27)
        load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        load_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; font-family:{FONT_SANS}; font-size:10px; font-weight:600; padding:0 10px; }}"
            f"QPushButton:hover {{ border-color:{BORDER_STRONG}; color:{ACCENT}; background:#ffffff; }}"
        )
        load_btn.clicked.connect(self._load_project)
        btn_row.addWidget(load_btn)
        btn_row.addStretch()
        root.addLayout(btn_row)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select Project Directory", self._dir_input.text())
        if path:
            self._dir_input.setText(path)

    def _create_project(self) -> None:
        if self._resolved:
            return
        from qgis.core import QgsProject
        from PyQt6.QtWidgets import QMessageBox

        name = self._name_input.text().strip() or "my_project"
        base_dir = self._dir_input.text().strip() or os.path.expanduser("~/Documents")
        project_dir = os.path.join(base_dir, name)
        os.makedirs(project_dir, exist_ok=True)
        project_path = os.path.join(project_dir, f"{name}.qgz")
        if os.path.exists(project_path):
            reply = QMessageBox.question(
                self,
                "Overwrite Project?",
                f"A project already exists at:\n{project_path}\n\nOverwrite it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._resolved = True
        proj = QgsProject.instance()
        proj.setFileName(project_path)
        proj.write()
        self._on_ready(project_path)
        self.dismiss()

    def _load_project(self) -> None:
        if self._resolved:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open QGIS Project",
            os.path.expanduser("~"),
            "QGIS Projects (*.qgz *.qgs)",
        )
        if path:
            from qgis.core import QgsProject

            self._resolved = True
            QgsProject.instance().read(path)
            self._on_ready(path)
            self.dismiss()

    def dismiss(self) -> None:
        self.setVisible(False)
        self.setParent(None)
        self.deleteLater()


class _ToolPill(QFrame):
    """Collapsible warm-stone tool execution pill matching Aerynel's transcript."""

    def __init__(self, tool_name: str, rationale: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.tool_name = tool_name
        self._expanded = False
        self.setObjectName("AeryToolPill")
        self.setMinimumWidth(0)
        self.setMaximumWidth(CAPSULE_WIDTH - 22)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setStyleSheet(
            f"#AeryToolPill {{ background:{BG_SURFACE}; border:1px solid {BORDER}; border-radius:8px; }}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(4)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)

        disp_name = tool_name if len(tool_name) <= 22 else (tool_name[:21] + "…")
        self._header_btn = QPushButton(f"TOOL  {disp_name}")
        self._header_btn.setToolTip(tool_name)
        self._header_btn.setMinimumWidth(0)
        self._header_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._header_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._header_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MAIN}; border:none; "
            f"text-align:left; font-family:{FONT_MONO}; font-size:10px; font-weight:700; padding:0; }}"
        )
        self._header_btn.clicked.connect(self._toggle_details)
        row.addWidget(self._header_btn, 1)

        self._status_lbl = QLabel("⟳ RUN")
        self._status_lbl.setStyleSheet(
            f"color:{ACCENT}; font-family:{FONT_MONO}; font-size:9px; font-weight:700; "
            f"background:transparent; border:none;"
        )
        row.addWidget(self._status_lbl)
        lay.addLayout(row)

        self._rationale = QLabel(rationale)
        self._rationale.setWordWrap(True)
        self._rationale.setMinimumWidth(0)
        self._rationale.setMaximumWidth(CAPSULE_WIDTH - 42)
        self._rationale.setStyleSheet(
            f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:9.5px; "
            f"background:transparent; border:none;"
        )
        self._rationale.setVisible(False)
        lay.addWidget(self._rationale)

        self._details = QLabel("")
        self._details.setWordWrap(True)
        self._details.setMinimumWidth(0)
        self._details.setMaximumWidth(CAPSULE_WIDTH - 42)
        self._details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._details.setStyleSheet(
            f"color:{TEXT_DIM}; font-family:{FONT_MONO}; font-size:9px; "
            f"background:rgba(255,255,255,180); border:1px solid {BORDER}; border-radius:5px; padding:4px;"
        )
        self._details.setVisible(False)
        lay.addWidget(self._details)

    def set_done(self, details: str = "") -> None:
        self._status_lbl.setText("✓ DONE")
        self._status_lbl.setStyleSheet(
            f"color:{SUCCESS}; font-family:{FONT_MONO}; font-size:9px; font-weight:700; "
            f"background:transparent; border:none;"
        )
        self._details.setText(details)

    def set_error(self, error_msg: str) -> None:
        self._status_lbl.setText("✗ FAILED")
        self._status_lbl.setStyleSheet(
            f"color:{ERROR}; font-family:{FONT_MONO}; font-size:9px; font-weight:700; "
            f"background:transparent; border:none;"
        )
        self._details.setText(error_msg)
        self._expanded = True
        self._details.setVisible(True)

    def _toggle_details(self) -> None:
        if not self._details.text():
            return
        self._expanded = not self._expanded
        self._details.setVisible(self._expanded)
        self._rationale.setVisible(self._expanded and bool(self._rationale.text()))


class _PermissionCard(QFrame):
    """Inline warm-amber approval card tuned for Aerynel's light glass theme."""

    def __init__(
        self,
        request_id: str,
        tool_name: str,
        message: str,
        on_resolve: Callable[[str, bool, bool], None],
        risk_level: str = "medium",
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self._request_id = request_id
        self._on_resolve = on_resolve
        self.setObjectName("AeryPermissionCard")
        self.setStyleSheet(
            f"#AeryPermissionCard {{ background:{WARNING_BG}; border:1px solid {WARNING_BORDER}; "
            f"border-radius:10px; }}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        title = QLabel(f"Approval required · {tool_name}")
        title.setStyleSheet(
            f"color:{WARNING}; font-family:{FONT_SANS}; font-size:10px; font-weight:700; "
            f"border:none; background:transparent;"
        )
        lay.addWidget(title)

        body = QLabel(message)
        body.setWordWrap(True)
        body.setStyleSheet(
            f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:10px; "
            f"border:none; background:transparent;"
        )
        lay.addWidget(body)

        row = QHBoxLayout()
        row.setSpacing(5)
        self._btns: list[QPushButton] = []
        always_label = "Allow for Session" if risk_level == "high" else "Always Allow"
        for label, approved, always, fg, bg, bdr in (
            ("Allow Once", True, False, ACCENT_FG, ACCENT, ACCENT),
            (always_label, True, True, TEXT_MAIN, "#eeeae2", BORDER),
            ("Deny", False, False, ERROR, "#fee2e2", "#fca5a5"),
        ):
            btn = QPushButton(label)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                f"QPushButton {{ background:{bg}; color:{fg}; border:1px solid {bdr}; "
                f"border-radius:6px; padding:3px 7px; font-size:9px; font-weight:700; }}"
            )
            btn.clicked.connect(
                lambda _c=False, a=approved, al=always, lbl=label: self._decide(a, al, lbl)
            )
            row.addWidget(btn)
            self._btns.append(btn)
        row.addStretch()
        lay.addLayout(row)

    def _decide(self, approved: bool, always: bool, label: str) -> None:
        for b in self._btns:
            b.setEnabled(False)
        self._on_resolve(self._request_id, approved, always)
        status = QLabel(f"Decision: {label}")
        status.setStyleSheet(
            f"color:{TEXT_DIM}; font-size:9px; border:none; background:transparent;"
        )
        self.layout().addWidget(status)


class AeryFloatingHud(QWidget):
    """Top-right floating AeryQGIS capsule pill + expandable light-glass HUD card."""

    def __init__(
        self,
        iface: Any,
        agent: Any,
        on_open_settings: Optional[Callable[[], None]] = None,
        on_open_tools: Optional[Callable[[], None]] = None,
    ):
        parent = None
        if iface is not None:
            try:
                canvas = iface.mapCanvas()
                if isinstance(canvas, QWidget):
                    parent = canvas
            except Exception:
                parent = None
            if parent is None:
                try:
                    mw = iface.mainWindow()
                    if isinstance(mw, QWidget):
                        parent = mw
                except Exception:
                    parent = None
        super().__init__(parent)
        self.iface = iface
        self.agent = agent
        self._on_open_settings = on_open_settings
        self._on_open_tools = on_open_tools

        self._expanded = False
        self._streaming_bubble: Optional[QTextBrowser] = None
        self._streaming_card: Optional[QFrame] = None
        self._streaming_text = ""
        self._active_tools: dict[str, _ToolPill] = {}
        self._attachments: list[tuple[str, str]] = []
        self._prompt_history: list[str] = []
        self._history_index: Optional[int] = None
        self._region_capture: Optional[CanvasRegionCapture] = None
        self._running = False
        self._turn_count = 0
        self._last_tool_name: Optional[str] = None
        self._turn_artifacts: list[dict[str, Any]] = []
        self._turn_mutated = False
        self._turn_outcome: Optional[dict[str, Any]] = None
        self._turn_plan_proposed = False
        self._pinned_aoi: Optional[dict[str, Any]] = None
        self._aoi_mode = "prompt"
        self._aoi_point_tool: Any = None
        self._aoi_prev_tool: Any = None
        self._aoi_preview: Any = None
        self._run_started_at = 0.0
        self._activity_base = ""
        self._step_count = 0
        self._planned_steps = 0
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._refresh_activity_label)
        self._history_popup: Any = None
        self._model_popup: Any = None
        self._project_guard: Optional[_ProjectGuardCard] = None
        self._pending_project_prompt: Optional[tuple[str, list[tuple[str, str]]]] = None
        self._permission_mode = "default"
        self._workspace_mode = "aery"
        self._gee_widget: Any = None

        self.setObjectName("AeryFloatingHud")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._build_ui()
        self._connect_agent()

        if parent is not None:
            parent.installEventFilter(self)

        self.refresh_provider_label()
        self.refresh_contextual_chips()
        self._reposition()
        self.show()
        self.raise_()

    # ── UI Construction ────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(CARD_GAP)
        root.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)

        # ── 1. Floating Capsule Pill (outer glass shell + inner rounded input) ──
        self._pill = QFrame()
        self._pill.setObjectName("AeryCapsulePill")
        self._pill.setFixedSize(CAPSULE_WIDTH, CAPSULE_HEIGHT)
        self._pill.setStyleSheet(
            f"#AeryCapsulePill {{ background:{BG_PILL}; border:1px solid {BORDER}; "
            f"border-radius:18px; }}"
            f"#AeryCapsulePill:hover {{ background:{BG_PILL_HOVER}; border-color:{BORDER_STRONG}; }}"
        )
        _apply_shadow(self._pill, blur=18, alpha=38, y_offset=4)

        pill_lay = QHBoxLayout(self._pill)
        pill_lay.setContentsMargins(4, 4, 4, 4)
        pill_lay.setSpacing(4)

        self._pill_input_wrap = QFrame()
        self._pill_input_wrap.setObjectName("AeryPillInputWrap")
        self._pill_input_wrap.setFixedHeight(28)
        self._pill_input_wrap.setStyleSheet(
            f"#AeryPillInputWrap {{ background:{BG_INPUT}; border:1px solid {BORDER_INPUT}; "
            f"border-radius:14px; }}"
        )
        inner_lay = QHBoxLayout(self._pill_input_wrap)
        inner_lay.setContentsMargins(6, 0, 3, 0)
        inner_lay.setSpacing(6)

        self._pill_logo = QLabel()
        self._pill_logo.setFixedSize(18, 18)
        self._pill_logo.setStyleSheet("background:transparent; border:none;")
        pill_pix = _render_logo_pixmap(18)
        if not pill_pix.isNull():
            self._pill_logo.setPixmap(pill_pix)
        else:
            self._pill_logo.setText("A")
            self._pill_logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._pill_logo.setStyleSheet(
                f"background:{ACCENT}; color:#ffffff; border-radius:5px; "
                f"font-family:{FONT_MONO}; font-size:10px; font-weight:700;"
            )
        inner_lay.addWidget(self._pill_logo)

        self._pill_input = QLineEdit()
        self._pill_input.setPlaceholderText("Ask AeryQGIS...")
        self._pill_input.setStyleSheet(
            f"QLineEdit {{ background:transparent; color:{TEXT_MAIN}; border:none; "
            f"font-family:{FONT_SANS}; font-size:12px; font-weight:500; padding:0; }}"
        )
        self._pill_input.returnPressed.connect(self._on_pill_submit)
        self._pill_input.textChanged.connect(self._update_pill_send_state)
        inner_lay.addWidget(self._pill_input, 1)

        self._pill_send_btn = QPushButton("→")
        self._pill_send_btn.setFixedSize(22, 22)
        self._pill_send_btn.setEnabled(False)
        self._pill_send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pill_send_btn.setToolTip("Execute AeryQGIS prompt")
        self._pill_send_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:11px; font-size:11px; font-weight:800; padding:0; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
            f"QPushButton:disabled {{ background:rgba(25,134,143,96); color:rgba(248,250,252,210); }}"
        )
        self._pill_send_btn.clicked.connect(self._on_pill_submit)
        inner_lay.addWidget(self._pill_send_btn)

        pill_lay.addWidget(self._pill_input_wrap, 1)

        self._toggle_btn = QPushButton("⌄")
        self._toggle_btn.setFixedSize(26, 26)
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setToolTip("Expand Assistant Transcript")
        self._toggle_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:none; "
            f"border-radius:13px; font-size:13px; font-weight:700; padding-bottom:2px; }}"
            f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{TEXT_MAIN}; }}"
        )
        self._toggle_btn.clicked.connect(self.toggle_expanded)
        pill_lay.addWidget(self._toggle_btn)

        root.addWidget(self._pill, 0, Qt.AlignmentFlag.AlignRight)

        # ── 2. Expandable Light-Glass HUD Card ──
        self._card = QFrame()
        self._card.setObjectName("AeryHudCard")
        self._card.setFixedWidth(CAPSULE_WIDTH)
        self._card.setStyleSheet(
            f"#AeryHudCard {{ background:{BG_CARD}; border:1px solid {BORDER}; "
            f"border-radius:12px; }}"
        )
        _apply_shadow(self._card, blur=28, alpha=48, y_offset=8)

        card_lay = QVBoxLayout(self._card)
        card_lay.setContentsMargins(1, 1, 1, 1)
        card_lay.setSpacing(0)

        # Header
        header = QFrame()
        header.setObjectName("AeryHudHeader")
        header.setFixedHeight(38)
        header.setStyleSheet(
            f"#AeryHudHeader {{ background:{BG_SURFACE}; border:none; "
            f"border-bottom:1px solid {BORDER}; border-top-left-radius:11px; "
            f"border-top-right-radius:11px; }}"
        )
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(6, 0, 4, 0)
        h_lay.setSpacing(2)

        badge_lbl = QLabel()
        badge_lbl.setFixedSize(18, 18)
        badge_lbl.setStyleSheet("background:transparent; border:none;")
        hdr_pix = _render_logo_pixmap(18)
        if not hdr_pix.isNull():
            badge_lbl.setPixmap(hdr_pix)
        else:
            badge_lbl.setText("A")
            badge_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge_lbl.setStyleSheet(
                f"background:{ACCENT}; color:#ffffff; border-radius:5px; "
                f"font-family:{FONT_MONO}; font-size:10px; font-weight:700;"
            )
        h_lay.addWidget(badge_lbl)

        self._brand_title = QLabel("AERYQGIS")
        self._brand_title.setStyleSheet(
            f"color:{ACCENT}; font-family:{FONT_MONO}; font-size:10px; font-weight:700; "
            f"letter-spacing:0.3px; background:transparent; border:none;"
        )
        h_lay.addWidget(self._brand_title)
        h_lay.addSpacing(4)

        self._provider_btn = QPushButton("Sign in ⌄")
        self._provider_btn.setObjectName("AeryProviderBtn")
        self._provider_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._provider_btn.setFixedHeight(20)
        self._provider_btn.setMinimumWidth(78)
        self._provider_btn.setMaximumWidth(116)
        self._provider_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._provider_btn.setToolTip("Switch AI provider or model")
        self._provider_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MAIN}; "
            f"border:1px solid {BORDER_INPUT}; border-radius:6px; "
            f"padding:2px 6px; font-family:{FONT_MONO}; font-size:8.5px; font-weight:600; "
            f"text-align:center; }}"
            f"QPushButton:hover {{ background:#ffffff; border-color:{BORDER_STRONG}; }}"
        )
        self._provider_btn.clicked.connect(self.open_model_switcher)
        h_lay.addWidget(self._provider_btn, 1)

        self._mode_switch_btn = QPushButton("GEE")
        self._mode_switch_btn.setObjectName("AeryModeSwitchBtn")
        self._mode_switch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mode_switch_btn.setFixedHeight(20)
        self._mode_switch_btn.setMaximumWidth(38)
        self._mode_switch_btn.setToolTip("Switch to Google Earth Engine Studio")
        self._mode_switch_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT_SOFT}; color:{ACCENT}; "
            f"border:1px solid {ACCENT_SOFT_BORDER}; border-radius:6px; "
            f"padding:1px 5px; font-family:{FONT_MONO}; font-size:8.5px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT}; color:{ACCENT_FG}; border-color:{ACCENT}; }}"
        )
        self._mode_switch_btn.clicked.connect(self.toggle_workspace_mode)
        h_lay.addWidget(self._mode_switch_btn)

        hdr_icon_qss = (
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:none; "
            f"border-radius:6px; font-size:11px; padding:0; }}"
            f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{TEXT_MAIN}; }}"
        )

        self._gee_load_btn = QPushButton()
        self._gee_load_btn.setObjectName("AeryGeeLoadBtn")
        self._gee_load_btn.setFixedSize(22, 22)
        self._gee_load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_load_btn.setToolTip("Load script (Ctrl+O)")
        load_icon = _load_svg_icon("icon_folder_open.svg")
        if not load_icon.isNull():
            self._gee_load_btn.setIcon(load_icon)
            self._gee_load_btn.setIconSize(QSize(14, 14))
        else:
            self._gee_load_btn.setText("📂")
        self._gee_load_btn.setStyleSheet(hdr_icon_qss)
        self._gee_load_btn.clicked.connect(self._on_gee_load)
        self._gee_load_btn.setVisible(False)
        h_lay.addWidget(self._gee_load_btn)

        self._gee_save_btn = QPushButton()
        self._gee_save_btn.setObjectName("AeryGeeSaveBtn")
        self._gee_save_btn.setFixedSize(22, 22)
        self._gee_save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_save_btn.setToolTip("Save script (Ctrl+S)")
        save_icon = _load_svg_icon("icon_save.svg")
        if not save_icon.isNull():
            self._gee_save_btn.setIcon(save_icon)
            self._gee_save_btn.setIconSize(QSize(14, 14))
        else:
            self._gee_save_btn.setText("💾")
        self._gee_save_btn.setStyleSheet(hdr_icon_qss)
        self._gee_save_btn.clicked.connect(self._on_gee_save)
        self._gee_save_btn.setVisible(False)
        h_lay.addWidget(self._gee_save_btn)

        self._history_btn = QPushButton()
        self._history_btn.setObjectName("AeryMapHistoryBtn")
        self._history_btn.setFixedSize(22, 22)
        self._history_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._history_btn.setToolTip("Chat history")
        hist_icon = _load_svg_icon("icon_history.svg")
        if not hist_icon.isNull():
            self._history_btn.setIcon(hist_icon)
            self._history_btn.setIconSize(QSize(14, 14))
        else:
            self._history_btn.setText("⟲")
        self._history_btn.setStyleSheet(hdr_icon_qss)
        self._history_btn.clicked.connect(self.open_history_popup)
        h_lay.addWidget(self._history_btn)

        self._clear_btn = QPushButton()
        self._clear_btn.setObjectName("AeryClearBtn")
        self._clear_btn.setFixedSize(22, 22)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setToolTip("New chat")
        new_chat_icon = _load_svg_icon("icon_new_chat.svg")
        if new_chat_icon.isNull():
            new_chat_icon = _load_svg_icon("icon_eraser.svg")
        if not new_chat_icon.isNull():
            self._clear_btn.setIcon(new_chat_icon)
            self._clear_btn.setIconSize(QSize(14, 14))
        else:
            self._clear_btn.setText("✎")
        self._clear_btn.setStyleSheet(hdr_icon_qss)
        self._clear_btn.clicked.connect(self._clear_conversation)
        h_lay.addWidget(self._clear_btn)

        self._settings_btn = QPushButton()
        self._settings_btn.setObjectName("AerySettingsBtn")
        self._settings_btn.setFixedSize(22, 22)
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.setToolTip("AI Settings")
        settings_icon = _load_svg_icon("icon_settings.svg")
        if not settings_icon.isNull():
            self._settings_btn.setIcon(settings_icon)
            self._settings_btn.setIconSize(QSize(15, 15))
            self._settings_btn.setStyleSheet(hdr_icon_qss)
        else:
            self._settings_btn.setText("⚙")
            self._settings_btn.setStyleSheet(
                f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:none; "
                f"border-radius:6px; font-size:15px; padding:0; }}"
                f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{TEXT_MAIN}; }}"
            )
        self._settings_btn.clicked.connect(self._open_settings)
        h_lay.addWidget(self._settings_btn)

        card_lay.addWidget(header)

        # Body stack: page 0 = AeryQGIS Assistant, page 1 = GEE Studio (Bot + IDE)
        self._body_stack = QStackedWidget()
        self._aery_page = QWidget()
        self._aery_page.setStyleSheet("background:transparent;")
        aery_lay = QVBoxLayout(self._aery_page)
        aery_lay.setContentsMargins(0, 0, 0, 0)
        aery_lay.setSpacing(0)

        # Scrollable transcript body
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet(
            "QScrollArea { background:transparent; border:none; }"
            "QScrollBar:vertical { background:transparent; width:5px; margin:2px; }"
            f"QScrollBar::handle:vertical {{ background:{BORDER}; border-radius:2px; min-height:24px; }}"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }"
        )
        self._feed_widget = QWidget()
        self._feed_widget.setMinimumWidth(0)
        self._feed_widget.setMaximumWidth(CAPSULE_WIDTH - 4)
        self._feed_widget.setStyleSheet("background:transparent;")
        self._feed_layout = QVBoxLayout(self._feed_widget)
        self._feed_layout.setContentsMargins(10, 10, 10, 10)
        self._feed_layout.setSpacing(7)

        self._empty_state = self._build_empty_state()
        self._feed_layout.addWidget(self._empty_state)
        self._feed_layout.addStretch()

        self._scroll.setWidget(self._feed_widget)
        aery_lay.addWidget(self._scroll, 1)

        # Activity strip (only visible while running)
        self._activity_lbl = QLabel("")
        self._activity_lbl.setVisible(False)
        self._activity_lbl.setStyleSheet(
            f"background:{ACCENT_SOFT}; color:{ACCENT}; "
            f"border-top:1px solid {ACCENT_SOFT_BORDER}; padding:4px 10px; "
            f"font-family:{FONT_MONO}; font-size:9.5px; font-weight:700;"
        )
        aery_lay.addWidget(self._activity_lbl)

        # Attachment strip
        self._attach_bar = QFrame()
        self._attach_bar.setVisible(False)
        self._attach_bar.setStyleSheet("background:transparent; border:none;")
        self._attach_layout = QHBoxLayout(self._attach_bar)
        self._attach_layout.setContentsMargins(10, 4, 10, 0)
        self._attach_layout.setSpacing(4)
        self._attach_layout.addStretch()
        aery_lay.addWidget(self._attach_bar)

        # Footer Composer (contextual chips appear ONLY when relevant!)
        composer = QFrame()
        composer.setObjectName("AeryHudComposer")
        composer.setStyleSheet(
            f"#AeryHudComposer {{ background:{BG_SURFACE}; border:none; "
            f"border-top:1px solid {BORDER}; border-bottom-left-radius:11px; "
            f"border-bottom-right-radius:11px; }}"
        )
        footer_lay = QVBoxLayout(composer)
        footer_lay.setContentsMargins(8, 7, 8, 8)
        footer_lay.setSpacing(6)

        self._chips_wrap = QWidget()
        self._chips_wrap.setMinimumWidth(0)
        self._chips_wrap.setMaximumWidth(CAPSULE_WIDTH - 16)
        self._chips_wrap.setStyleSheet("background:transparent;")
        self._chips_grid = QHBoxLayout(self._chips_wrap)
        self._chips_grid.setContentsMargins(0, 0, 0, 0)
        self._chips_grid.setSpacing(4)
        self._chips_wrap.setVisible(False)
        footer_lay.addWidget(self._chips_wrap)

        # 4-mode geodesic AOI selector bar (Prompt / View / Selected / Point+R)
        aoi_bar = QWidget()
        aoi_bar.setStyleSheet("background:transparent;")
        aoi_vlay = QVBoxLayout(aoi_bar)
        aoi_vlay.setContentsMargins(0, 0, 0, 0)
        aoi_vlay.setSpacing(3)

        aoi_row = QHBoxLayout()
        aoi_row.setContentsMargins(0, 0, 0, 0)
        aoi_row.setSpacing(3)
        self._aoi_group = QButtonGroup(self)
        self._aoi_group.setExclusive(True)
        self._aoi_btns: dict[str, QPushButton] = {}
        _aoi_chip_css = (
            f"QPushButton {{ background:{BG_CHIP}; color:{TEXT_DIM}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:1px 6px; font-family:{FONT_SANS}; font-size:9px; font-weight:600; }}"
            f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{TEXT_MAIN}; }}"
            f"QPushButton:checked {{ background:{ACCENT_SOFT}; color:{ACCENT}; border-color:{BORDER_STRONG}; font-weight:700; }}"
        )
        for _mode_key, _lbl, _tip in (
            ("prompt", "Prompt", "Resolve area from your text prompt"),
            ("extent", "View", "Pin current map canvas extent as AOI"),
            ("polygon", "Selected", "Pin selected polygon feature(s) as AOI"),
            ("radius", "Point+R", "Click map point and set geodesic radius"),
        ):
            btn = QPushButton(_lbl, aoi_bar)
            btn.setObjectName(f"AeryAoiChip_{_mode_key}")
            btn.setCheckable(True)
            btn.setChecked(_mode_key == "prompt")
            btn.setToolTip(_tip)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(_aoi_chip_css)
            btn.clicked.connect(lambda _c=False, m=_mode_key: self._set_aoi_mode(m))
            self._aoi_group.addButton(btn)
            self._aoi_btns[_mode_key] = btn
            aoi_row.addWidget(btn)

        self._aoi_radius_spin = QDoubleSpinBox(aoi_bar)
        self._aoi_radius_spin.setRange(10.0, 500000.0)
        self._aoi_radius_spin.setDecimals(0)
        self._aoi_radius_spin.setSingleStep(100.0)
        self._aoi_radius_spin.setValue(1000.0)
        self._aoi_radius_spin.setSuffix(" m")
        self._aoi_radius_spin.setFixedWidth(74)
        self._aoi_radius_spin.setVisible(False)
        self._aoi_radius_spin.setStyleSheet(
            f"QDoubleSpinBox {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; padding:1px 3px; font-family:{FONT_MONO}; font-size:9px; }}"
        )
        self._aoi_radius_spin.valueChanged.connect(self._on_aoi_radius_changed)
        aoi_row.addWidget(self._aoi_radius_spin)
        aoi_row.addStretch()
        aoi_vlay.addLayout(aoi_row)

        aoi_status_row = QHBoxLayout()
        aoi_status_row.setContentsMargins(2, 0, 0, 0)
        aoi_status_row.setSpacing(4)
        self._aoi_status_lbl = QLabel("")
        self._aoi_status_lbl.setWordWrap(True)
        self._aoi_status_lbl.setVisible(False)
        self._aoi_status_lbl.setStyleSheet(
            f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:8.5px; background:transparent; border:none;"
        )
        self._aoi_clear_btn = QPushButton("×", aoi_bar)
        self._aoi_clear_btn.setFixedSize(14, 14)
        self._aoi_clear_btn.setVisible(False)
        self._aoi_clear_btn.setToolTip("Clear pinned AOI")
        self._aoi_clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._aoi_clear_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:none; font-size:11px; padding:0; }}"
            f"QPushButton:hover {{ color:{ERROR}; }}"
        )
        self._aoi_clear_btn.clicked.connect(self._clear_pinned_aoi)
        aoi_status_row.addWidget(self._aoi_status_lbl, 1)
        aoi_status_row.addWidget(self._aoi_clear_btn)
        aoi_vlay.addLayout(aoi_status_row)
        footer_lay.addWidget(aoi_bar)

        # Unified full-width prompt box with attach & send tucked inside
        self._composer_box = QFrame()
        self._composer_box.setObjectName("AeryComposerBox")
        self._set_composer_box_focused(False)
        box_lay = QVBoxLayout(self._composer_box)
        box_lay.setContentsMargins(6, 5, 6, 5)
        box_lay.setSpacing(2)

        self._composer = _ComposerInput(
            on_submit=self._on_composer_submit,
            on_focus_change=self._set_composer_box_focused,
            on_image_pasted=self._on_clipboard_image,
            on_history_prev=self._history_prev,
            on_history_next=self._history_next,
        )
        box_lay.addWidget(self._composer)

        inner_actions = QHBoxLayout()
        inner_actions.setContentsMargins(0, 0, 0, 0)
        inner_actions.setSpacing(4)

        self._attach_btn = QPushButton()
        self._attach_btn.setObjectName("AeryAttachBtn")
        self._attach_btn.setFixedSize(24, 24)
        self._attach_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._attach_btn.setToolTip("Attach image or file")
        clip_icon = _load_svg_icon("icon_paperclip.svg")
        if not clip_icon.isNull():
            self._attach_btn.setIcon(clip_icon)
            self._attach_btn.setIconSize(QSize(13, 13))
        else:
            self._attach_btn.setText("📎")
        self._attach_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:none; "
            f"border-radius:7px; padding:0; }}"
            f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{ACCENT}; }}"
        )
        self._attach_btn.clicked.connect(self._on_attach_file)
        inner_actions.addWidget(self._attach_btn)

        self._region_btn = QPushButton("⌖")
        self._region_btn.setObjectName("AeryRegionBtn")
        self._region_btn.setFixedSize(24, 24)
        self._region_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._region_btn.setToolTip("Capture map region (drag rectangle; Esc cancels)")
        self._region_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_DIM}; border:none; "
            f"border-radius:7px; padding:0; font-size:13px; }}"
            f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{ACCENT}; }}"
        )
        self._region_btn.clicked.connect(self._start_region_capture)
        inner_actions.addWidget(self._region_btn)
        inner_actions.addStretch()

        self._composer_send_btn = QPushButton()
        self._composer_send_btn.setObjectName("AerySendBtn")
        self._composer_send_btn.setFixedSize(24, 24)
        self._composer_send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._composer_send_btn.setToolTip("Send command")
        self._send_icon = _load_svg_icon("icon_send.svg")
        if not self._send_icon.isNull():
            self._composer_send_btn.setIcon(self._send_icon)
            self._composer_send_btn.setIconSize(QSize(12, 12))
        else:
            self._composer_send_btn.setText("➤")
        self._composer_send_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:12px; font-size:11px; font-weight:700; padding:0; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._composer_send_btn.clicked.connect(self._on_composer_btn_clicked)
        inner_actions.addWidget(self._composer_send_btn)

        box_lay.addLayout(inner_actions)
        footer_lay.addWidget(self._composer_box)
        aery_lay.addWidget(composer)

        self._body_stack.addWidget(self._aery_page)

        from aery_plugin.gee.gee_widget import GeeStudioWidget
        self._gee_widget = GeeStudioWidget(iface=self.iface, agent=self.agent, parent=self._body_stack)
        self._gee_widget.request_open_settings.connect(lambda: self._open_settings(initial_tab="gee"))
        self._gee_widget.project_ready.connect(self._on_external_project_ready)
        if (
            self.agent is not None
            and getattr(self.agent, "tools", None) is not None
            and hasattr(self.agent.tools, "attach_gee_widget")
        ):
            self.agent.tools.attach_gee_widget(self._gee_widget)
        self._body_stack.addWidget(self._gee_widget)

        card_lay.addWidget(self._body_stack, 1)

        self._card.setVisible(False)
        root.addWidget(self._card, 0, Qt.AlignmentFlag.AlignRight)

    def _set_composer_box_focused(self, focused: bool) -> None:
        border_c = ACCENT if focused else BORDER_INPUT
        bg = "#ffffff" if focused else BG_INPUT_WHITE
        self._composer_box.setStyleSheet(
            f"#AeryComposerBox {{ background:{bg}; border:1px solid {border_c}; border-radius:11px; }}"
        )

    def _update_pill_send_state(self, text: str) -> None:
        self._pill_send_btn.setEnabled(bool(text.strip()))

    def _build_empty_state(self) -> QWidget:
        box = QWidget()
        box.setStyleSheet("background:transparent;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(4, 18, 4, 6)
        lay.setSpacing(9)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._empty_logo = QLabel()
        self._empty_logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_logo.setFixedSize(44, 44)
        self._empty_logo.setStyleSheet("background:transparent; border:none;")
        empty_pix = _render_logo_pixmap(44)
        if not empty_pix.isNull():
            self._empty_logo.setPixmap(empty_pix)
        else:
            self._empty_logo.setText("A")
            self._empty_logo.setStyleSheet(
                f"background:{ACCENT}; color:#ffffff; border-radius:12px; "
                f"font-family:{FONT_MONO}; font-size:20px; font-weight:700;"
            )
        lay.addWidget(self._empty_logo, 0, Qt.AlignmentFlag.AlignHCenter)

        heading = QLabel("How can I help in QGIS?")
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        heading.setStyleSheet(
            f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:14px; font-weight:700;"
        )
        lay.addWidget(heading)

        sub = QLabel("Manage layers, run processing, fetch satellite data, or style maps.")
        sub.setWordWrap(True)
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setStyleSheet(
            f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:11px;"
        )
        lay.addWidget(sub)

        lay.addSpacing(4)
        for icon, label, prompt in QUICK_ACTIONS:
            safe_label = label.replace("&", "&&")
            btn = QPushButton(f"{icon}  {safe_label}")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                f"QPushButton {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; "
                f"border:1px solid {BORDER}; border-radius:10px; padding:8px 10px; "
                f"text-align:left; font-family:{FONT_SANS}; font-size:11.5px; font-weight:500; }}"
                f"QPushButton:hover {{ border-color:{BORDER_STRONG}; background:#ffffff; color:{ACCENT}; }}"
            )
            btn.clicked.connect(lambda _c=False, p=prompt: self.send_prompt(p))
            lay.addWidget(btn)
        return box

    # ── Contextual Chips ───────────────────────────────────────────────────

    def refresh_contextual_chips(self) -> None:
        """Rebuild footer suggestion chips strictly from live QGIS/tool context."""
        while self._chips_grid.count():
            item = self._chips_grid.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

        layers, active_layer = _read_qgis_layer_state(self.iface)
        chips = compute_contextual_chips(
            project_saved=_is_project_saved(),
            layers=layers,
            active_layer=active_layer,
            last_tool=self._last_tool_name,
        )
        visible_chips = chips[:3]
        count = len(visible_chips)
        if count >= 3:
            chip_h, font_px, pad_x, radius = 21, "8.5px", "4px", "8px"
        else:
            chip_h, font_px, pad_x, radius = 22, "9.5px", "7px", "9px"
        chip_qss = (
            f"QPushButton {{ background:{BG_CHIP}; color:{TEXT_DIM}; "
            f"border:1px solid {BORDER}; border-radius:{radius}; padding:2px {pad_x}; "
            f"font-family:{FONT_SANS}; font-size:{font_px}; font-weight:500; }}"
            f"QPushButton:hover {{ background:#ffffff; color:{TEXT_MAIN}; border-color:{BORDER_STRONG}; }}"
        )
        for label, prompt in visible_chips:
            chip = QPushButton(label.replace("&", "&&"))
            chip.setToolTip(f"{label} — {prompt}")
            chip.setMinimumWidth(0)
            chip.setFixedHeight(chip_h)
            chip.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setStyleSheet(chip_qss)
            chip.clicked.connect(lambda _c=False, p=prompt: self.send_prompt(p))
            self._chips_grid.addWidget(chip, 1)

        if visible_chips:
            self._chips_wrap.setFixedHeight(chip_h)
        self._chips_wrap.setVisible(bool(visible_chips) and not self._running)
        if self._turn_count > 0:
            self._scroll_to_bottom_settled()

    # ── Expand / Collapse / Anchoring ──────────────────────────────────────

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def expand(self) -> None:
        if not self._expanded:
            self._expanded = True
            self._pill.setFixedSize(CAPSULE_WIDTH, CAPSULE_HEIGHT)
            self._card.setVisible(True)
            self._toggle_btn.setText("⌃")
            self._toggle_btn.setToolTip("Collapse Assistant Card")
            self._reposition()
            self.raise_()

    def collapse(self) -> None:
        self._cancel_aoi_point_tool()
        if self._aoi_preview is not None:
            try:
                self._aoi_preview.clear()
            except Exception:
                pass
        if self._expanded:
            self._expanded = False
            self._card.setVisible(False)
            self._pill.setFixedSize(CAPSULE_WIDTH, CAPSULE_HEIGHT)
            self._toggle_btn.setText("⌄")
            self._toggle_btn.setToolTip("Expand Assistant Transcript")
            self._reposition()

    # ── 4-Mode Geodesic AOI Selector ───────────────────────────────────────

    def _get_aoi_canvas(self):
        if self.iface is None:
            return None
        try:
            return self.iface.mapCanvas()
        except Exception:
            return None

    def _ensure_aoi_preview(self):
        if self._aoi_preview is None:
            canvas = self._get_aoi_canvas()
            if canvas is not None:
                try:
                    from aery_plugin.aoi_capture import AoiCanvasPreview
                    self._aoi_preview = AoiCanvasPreview(canvas, parent=self)
                except Exception:
                    return None
        return self._aoi_preview

    def _update_aoi_ui(self, error_text: str = "") -> None:
        btn = self._aoi_btns.get(self._aoi_mode)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        self._aoi_radius_spin.setVisible(self._aoi_mode == "radius")
        if error_text:
            self._aoi_status_lbl.setStyleSheet(
                f"color:{ERROR}; font-family:{FONT_SANS}; font-size:8.5px; background:transparent; border:none;"
            )
            self._aoi_status_lbl.setText(error_text)
            self._aoi_status_lbl.setVisible(True)
            self._aoi_clear_btn.setVisible(bool(self._pinned_aoi))
        elif self._pinned_aoi:
            lbl = str(self._pinned_aoi.get("label") or self._pinned_aoi.get("mode") or "AOI")
            area = self._pinned_aoi.get("area_km2")
            txt = f"AOI: {lbl}" + (f" (~{area} km²)" if area is not None else "")
            self._aoi_status_lbl.setStyleSheet(
                f"color:{ACCENT}; font-family:{FONT_SANS}; font-size:8.5px; font-weight:600; background:transparent; border:none;"
            )
            self._aoi_status_lbl.setText(txt)
            self._aoi_status_lbl.setVisible(True)
            self._aoi_clear_btn.setVisible(True)
        elif self._aoi_mode == "radius":
            self._aoi_status_lbl.setStyleSheet(
                f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:8.5px; background:transparent; border:none;"
            )
            self._aoi_status_lbl.setText("Click map to pick center (Esc cancels).")
            self._aoi_status_lbl.setVisible(True)
            self._aoi_clear_btn.setVisible(False)
        else:
            self._aoi_status_lbl.setVisible(False)
            self._aoi_clear_btn.setVisible(False)

    def _clear_pinned_aoi(self) -> None:
        self._cancel_aoi_point_tool()
        self._aoi_mode = "prompt"
        self._pinned_aoi = None
        if self._aoi_preview is not None:
            try:
                self._aoi_preview.clear()
            except Exception:
                pass
        if self.agent is not None and hasattr(self.agent, "set_active_aoi"):
            self.agent.set_active_aoi(None)
        self._update_aoi_ui()

    def _cancel_aoi_point_tool(self) -> None:
        tool = self._aoi_point_tool
        if tool is None:
            return
        self._aoi_point_tool = None
        canvas = self._get_aoi_canvas()
        if canvas is not None:
            try:
                if canvas.mapTool() == tool:
                    canvas.unsetMapTool(tool)
                    if self._aoi_prev_tool is not None:
                        canvas.setMapTool(self._aoi_prev_tool)
            except Exception:
                pass
        self._aoi_prev_tool = None
        try:
            tool.deleteLater()
        except Exception:
            pass

    def _set_aoi_mode(self, mode: str) -> None:
        m = str(mode or "prompt").lower()
        self._cancel_aoi_point_tool()
        self._aoi_mode = m
        if m == "prompt":
            self._clear_pinned_aoi()
            return
        canvas = self._get_aoi_canvas()
        if m in ("extent", "polygon"):
            try:
                from aery_plugin.aoi_capture import capture_aoi
                aoi = capture_aoi(m, canvas=canvas)
                self._pinned_aoi = aoi
                prev = self._ensure_aoi_preview()
                if prev is not None:
                    prev.set_aoi(aoi)
                self._update_aoi_ui()
            except Exception as exc:
                self._pinned_aoi = None
                if self._aoi_preview is not None:
                    self._aoi_preview.clear()
                self._update_aoi_ui(str(exc))
            return
        if m == "radius":
            self._update_aoi_ui()
            if canvas is None:
                self._update_aoi_ui("Open a map canvas to pick a point.")
                return
            try:
                from qgis.gui import QgsMapToolEmitPoint

                class _AoiPointTool(QgsMapToolEmitPoint):
                    cancelled = pyqtSignal()

                    def keyPressEvent(self, event):
                        if event.key() == Qt.Key.Key_Escape:
                            self.cancelled.emit()
                            event.accept()
                        else:
                            super().keyPressEvent(event)

                self._aoi_prev_tool = canvas.mapTool()
                tool = _AoiPointTool(canvas)
                tool.canvasClicked.connect(self._on_aoi_point_clicked)
                tool.cancelled.connect(lambda: (self._cancel_aoi_point_tool(), self._update_aoi_ui()))
                self._aoi_point_tool = tool
                canvas.setMapTool(tool)
            except Exception as exc:
                self._update_aoi_ui(str(exc))

    def _on_aoi_point_clicked(self, point, button) -> None:
        if button != Qt.MouseButton.LeftButton:
            return
        canvas = self._get_aoi_canvas()
        try:
            from aery_plugin.aoi_capture import capture_aoi
            aoi = capture_aoi(
                "radius",
                canvas=canvas,
                center=(point.x(), point.y()),
                radius_m=self._aoi_radius_spin.value(),
            )
            self._pinned_aoi = aoi
            prev = self._ensure_aoi_preview()
            if prev is not None:
                prev.set_aoi(aoi)
            self._update_aoi_ui()
        except Exception as exc:
            self._update_aoi_ui(str(exc))
        finally:
            self._cancel_aoi_point_tool()

    def _on_aoi_radius_changed(self, value: float) -> None:
        if not self._pinned_aoi or self._pinned_aoi.get("mode") != "radius":
            return
        center_wgs = self._pinned_aoi.get("center_wgs84")
        if not center_wgs:
            return
        try:
            from qgis.core import QgsCoordinateReferenceSystem
            from aery_plugin.aoi_capture import capture_aoi
            aoi = capture_aoi(
                "radius",
                canvas=self._get_aoi_canvas(),
                center=(center_wgs[0], center_wgs[1]),
                radius_m=float(value),
                center_crs=QgsCoordinateReferenceSystem("EPSG:4326"),
            )
            self._pinned_aoi = aoi
            prev = self._ensure_aoi_preview()
            if prev is not None:
                prev.set_aoi(aoi)
            self._update_aoi_ui()
        except Exception as exc:
            self._update_aoi_ui(str(exc))

    def toggle_expanded(self) -> None:
        if self._expanded:
            self.collapse()
        else:
            self.expand()

    def focus_capsule(self) -> None:
        self.show()
        self.raise_()
        self._pill_input.setFocus()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self.parent() and event.type() == QEvent.Type.Resize:
            self._reposition()
        return super().eventFilter(obj, event)

    def set_workspace_mode(self, mode: str) -> None:
        m = "gee" if str(mode).lower() == "gee" else "aery"
        self._workspace_mode = m
        if m == "gee":
            self._brand_title.setText("AERY GEE")
            self._mode_switch_btn.setText("Aery")
            self._mode_switch_btn.setToolTip("Switch back to AeryQGIS Assistant")
            self._pill_input.setPlaceholderText("Ask GEE IDE AI...")
            self._pill_input.setToolTip("Ask GEE AI to write, edit, convert JS→Py, or type /ndvi, /lulc, /sar, /dem, /stats, /rf")
            self._history_btn.setVisible(False)
            self._gee_load_btn.setVisible(True)
            self._gee_save_btn.setVisible(True)
            eraser_icon = _load_svg_icon("icon_eraser.svg")
            if not eraser_icon.isNull():
                self._clear_btn.setIcon(eraser_icon)
                self._clear_btn.setIconSize(QSize(14, 14))
            else:
                self._clear_btn.setText("⌫")
            self._clear_btn.setToolTip("Clear Editor")
            self._body_stack.setCurrentIndex(1)
            if self._gee_widget is not None:
                self._gee_widget.refresh_gee_status()
            if not self._expanded:
                self.expand()
                return
        else:
            self._brand_title.setText("AERYQGIS")
            self._mode_switch_btn.setText("GEE")
            self._mode_switch_btn.setToolTip("Switch to Google Earth Engine Studio")
            self._pill_input.setPlaceholderText("Ask AeryQGIS...")
            self._pill_input.setToolTip("")
            self._history_btn.setVisible(True)
            self._gee_load_btn.setVisible(False)
            self._gee_save_btn.setVisible(False)
            new_chat_icon = _load_svg_icon("icon_new_chat.svg")
            if new_chat_icon.isNull():
                new_chat_icon = _load_svg_icon("icon_eraser.svg")
            if not new_chat_icon.isNull():
                self._clear_btn.setIcon(new_chat_icon)
                self._clear_btn.setIconSize(QSize(14, 14))
            self._clear_btn.setToolTip("New chat")
            self._body_stack.setCurrentIndex(0)
        self._reposition()

    def _on_gee_load(self) -> None:
        if self._gee_widget is not None:
            self._gee_widget._open_script_dialog()

    def _on_gee_save(self) -> None:
        if self._gee_widget is not None:
            self._gee_widget._open_save_menu(anchor=self._gee_save_btn)

    def toggle_workspace_mode(self) -> None:
        self.set_workspace_mode("aery" if self._workspace_mode == "gee" else "gee")

    def refresh_gee_status(self) -> None:
        if self._gee_widget is not None:
            self._gee_widget.refresh_gee_status()

    def _reposition(self) -> None:
        parent = self.parentWidget()
        in_ide = (
            self._expanded
            and self._workspace_mode == "gee"
            and self._gee_widget is not None
        )
        if in_ide:
            max_w = (parent.width() - 32) if parent is not None else GEE_IDE_WIDTH
            width = max(CAPSULE_WIDTH, min(GEE_IDE_WIDTH, max_w))
        else:
            width = CAPSULE_WIDTH

        self._card.setFixedWidth(width)
        self._feed_widget.setMaximumWidth(CAPSULE_WIDTH - 4)
        if self._expanded:
            ph = parent.height() if parent is not None else 700
            max_h = 540 if in_ide else MAX_CARD_HEIGHT
            card_h = max(MIN_CARD_HEIGHT, min(max_h, ph - CAPSULE_HEIGHT - 40))
            self._card.setFixedHeight(card_h)
            total_h = CAPSULE_HEIGHT + CARD_GAP + card_h
        else:
            total_h = CAPSULE_HEIGHT

        self.setFixedSize(width, total_h)
        if parent is not None:
            x = max(0, parent.width() - width - ANCHOR_RIGHT_MARGIN)
            self.move(x, ANCHOR_TOP_MARGIN)
        self.raise_()

    # ── Provider / Tools / Clear / Project Sync ────────────────────────────

    def refresh_provider_label(self) -> None:
        if self.agent is None:
            self._provider_btn.setText("Sign in ⌄")
            self._provider_btn.setToolTip("Sign in to an AI provider")
            return
        try:
            _pid, name, model = self.agent.get_active_display()
            short = model.split("/")[-1] if "/" in model else model
            full = f"{name} · {short}" if short else name
            pill_text = short or name or "Sign in"
            if len(pill_text) > 15:
                pill_text = pill_text[:14] + "…"
            self._provider_btn.setText(f"{pill_text} ⌄")
            self._provider_btn.setToolTip(f"Active: {full} (click to switch)")
        except Exception:
            self._provider_btn.setText("Sign in ⌄")
            self._provider_btn.setToolTip("Sign in to an AI provider")

    def open_model_switcher(self) -> None:
        """Open the inline provider & model switcher dropdown below the model pill."""
        from aery_plugin.hud_widgets import ModelSwitcherPopup

        if self._model_popup is None:
            pop = ModelSwitcherPopup(parent=self)
            pop.model_selected.connect(self._on_model_switched)
            pop.open_settings_requested.connect(self._open_settings)
            self._model_popup = pop
        self._model_popup.refresh()
        if self._model_popup.isVisible():
            self._model_popup.hide()
            return
        pos = self._provider_btn.mapToGlobal(QPoint(0, self._provider_btn.height() + 6))
        self._model_popup.move(pos)
        self._model_popup.show()

    def _on_model_switched(self, provider_id: str, model_id: str) -> None:
        try:
            from aery_plugin import oauth_helper
            oauth_helper.set_active_provider(provider_id, model_id)
            if self.agent is not None and hasattr(self.agent, "reinitialize"):
                self.agent.reinitialize()
            self.refresh_provider_label()
            self._append_system_note(f"Switched model: {model_id}")
        except Exception as exc:
            self._append_bubble("error", f"Could not switch model: {exc}")

    def _complete_project_guard(self, project_path: str) -> None:
        """Idempotently dismiss the project guard and dispatch any queued prompt once."""
        if self._project_guard is None and self._pending_project_prompt is None:
            return
        guard = self._project_guard
        self._project_guard = None
        pending = self._pending_project_prompt
        self._pending_project_prompt = None
        if guard is not None:
            guard.dismiss()
        if not project_path:
            try:
                from qgis.core import QgsProject
                project_path = QgsProject.instance().fileName()
            except Exception:
                project_path = ""
        if self.agent is not None and project_path:
            try:
                self.agent.start_session(os.path.dirname(project_path))
            except Exception as exc:
                logger.debug("hud: start_session failed: %s", exc)
        if pending is not None:
            self._append_system_note(
                f"Project ready: {os.path.basename(project_path) if project_path else 'saved'}"
            )
            self.refresh_contextual_chips()
            self._dispatch_prompt(pending[0], pending[1])
        else:
            self.refresh_contextual_chips()
        if self._gee_widget is not None:
            self._gee_widget.on_project_changed(project_path)

    def _on_external_project_ready(self, project_path: str) -> None:
        """Called when the user creates/loads a project from the GEE IDE guard."""
        if self.agent is not None and project_path:
            try:
                self.agent.start_session(os.path.dirname(project_path))
            except Exception as exc:
                logger.debug("hud: start_session failed: %s", exc)
        self.on_project_changed()

    def on_project_changed(self) -> None:
        """Auto-dismiss the save/load guard and run any queued prompt once saved."""
        if self._project_guard is not None and _is_project_saved():
            project_path = ""
            try:
                from qgis.core import QgsProject
                project_path = QgsProject.instance().fileName()
            except Exception:
                pass
            self._complete_project_guard(project_path)
            if self._gee_widget is not None:
                self._gee_widget.on_project_changed(project_path)
            return
        if self._gee_widget is not None and _is_project_saved():
            self._gee_widget.on_project_changed()
        self.refresh_contextual_chips()

    def _edit_project_profile(self) -> None:
        """Let the user view, edit, or clear compact project facts."""
        project_dir = getattr(self.agent, "_project_dir", "") if self.agent else ""
        if not project_dir:
            self._append_system_note("Save or load a project before editing its profile.")
            return
        current = load_profile(project_dir)
        text, accepted = QInputDialog.getMultiLineText(
            self,
            "Project profile",
            "Facts Aery should remember for this project (blank clears; max 500 tokens):",
            current,
        )
        if not accepted:
            return
        if text.strip():
            save_profile(project_dir, text)
            self._append_system_note("Project profile saved.")
        else:
            clear_profile(project_dir)
            self._append_system_note("Project profile cleared.")
        if nxt == "bypassPermissions":
            self._append_system_note("WARNING: Auto mode disables all permission prompts. Use with caution.")

    def _open_settings(self, initial_tab: str = "ai") -> None:
        if callable(self._on_open_settings):
            try:
                self._on_open_settings(initial_tab=initial_tab)
            except TypeError:
                self._on_open_settings()
            self.refresh_provider_label()
            self.refresh_gee_status()
            return
        try:
            from aery_plugin.provider_settings import AerySettingsDialog
            project_dir = getattr(self.agent, "_project_dir", "") if self.agent is not None else ""
            dlg = AerySettingsDialog(
                self.window(),
                project_dir=project_dir,
                initial_tab=initial_tab,
                agent=self.agent,
            )
            dlg.exec()
            if self.agent is not None:
                self.agent.reinitialize()
            self.refresh_provider_label()
            self.refresh_gee_status()
        except Exception as exc:
            self._append_bubble("error", f"Settings error: {exc}")

    def _open_tools(self) -> None:
        if callable(self._on_open_tools):
            self._on_open_tools()
            return
        try:
            from aery_plugin.tool_registry import ToolRegistryDialog
            dlg = ToolRegistryDialog(parent=self.window(), registry=getattr(self.agent, "tools", None))
            dlg.exec()
        except Exception as exc:
            self._append_bubble("error", f"Tool registry error: {exc}")

    def open_history_popup(self) -> None:
        """Open the Chat History popover anchored beneath the header button."""
        from aery_plugin.hud_widgets import MapHistoryPopup

        project_dir = getattr(self.agent, "_project_dir", "") if self.agent is not None else ""
        if not project_dir:
            try:
                from qgis.core import QgsProject
                pf = QgsProject.instance().fileName()
                if pf:
                    project_dir = os.path.dirname(pf)
            except Exception:
                project_dir = ""
        active_sid = str(getattr(self.agent, "_session_id", "") or "")

        if self._history_popup is None:
            pop = MapHistoryPopup(project_dir=project_dir, active_session_id=active_sid, parent=self)
            pop.session_selected.connect(self._on_resume_session)
            pop.session_deleted.connect(self._on_delete_session)
            self._history_popup = pop
        else:
            self._history_popup.set_context(project_dir=project_dir, active_session_id=active_sid)

        if self._history_popup.isVisible():
            self._history_popup.hide()
            return
        pos = self._history_btn.mapToGlobal(QPoint(-self._history_popup.width() + self._history_btn.width(), self._history_btn.height() + 6))
        self._history_popup.move(pos)
        self._history_popup.show()

    def _on_save_checkpoint(self) -> None:
        try:
            from aery_plugin.tool_project_ops import _checkpoint_save
            res = _checkpoint_save(label="manual snapshot")
            self._append_system_note(f"Checkpoint saved: {res.get('label', res.get('id', 'ok'))}")
        except Exception as exc:
            self._append_bubble("error", f"Could not save checkpoint: {exc}")

    def _on_delete_checkpoint(self, checkpoint_id: str) -> None:
        try:
            from aery_plugin.tool_project_ops import _checkpoint_delete
            _checkpoint_delete(checkpoint_id)
        except Exception as exc:
            self._append_bubble("error", f"Could not delete checkpoint: {exc}")

    def _on_undo_checkpoint(self, checkpoint_id: str = "") -> None:
        try:
            from aery_plugin.tool_project_ops import _checkpoint_undo
            res = _checkpoint_undo(checkpoint_id=checkpoint_id or "")
            if self.iface is not None and hasattr(self.iface, "mapCanvas") and self.iface.mapCanvas() is not None:
                self.iface.mapCanvas().refresh()
            self._append_system_note(f"Restored map checkpoint: {res.get('label', res.get('id', 'ok'))}")
            self.refresh_contextual_chips()
        except Exception as exc:
            self._append_bubble("error", f"Could not restore checkpoint: {exc}")

    def _on_resume_session(self, session_id: str) -> None:
        if self.agent is None:
            return
        project_dir = getattr(self.agent, "_project_dir", "") or ""
        if not project_dir:
            return
        try:
            self.agent.resume_session(project_dir, session_id)
        except Exception as exc:
            self._append_bubble("error", f"Could not resume chat: {exc}")
            return
        self._rebuild_transcript_from_agent()

    def _on_delete_session(self, session_id: str) -> None:
        project_dir = getattr(self.agent, "_project_dir", "") if self.agent is not None else ""
        if not project_dir:
            return
        try:
            from aery_plugin.session import delete_session
            delete_session(project_dir, session_id)
            if self.agent is not None and getattr(self.agent, "_session_id", None) == session_id:
                self._clear_conversation()
        except Exception as exc:
            self._append_bubble("error", f"Could not delete chat: {exc}")

    def _rebuild_transcript_from_agent(self) -> None:
        """Clear feed widgets and replay user/assistant messages from active agent session."""
        while self._feed_layout.count() > 2:
            item = self._feed_layout.takeAt(1)
            w = item.widget()
            if w is not None:
                w.setVisible(False)
                w.setParent(None)
                w.deleteLater()
        msgs = list(getattr(self.agent, "_messages", []) or [])
        replayed = 0
        for m in msgs:
            role = m.get("role")
            content = m.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                self._append_bubble(role, content)
                replayed += 1
        self._empty_state.setVisible(replayed == 0)
        self._turn_count = replayed
        self._scroll_to_bottom_settled()

    def _clear_conversation(self) -> None:
        if self._workspace_mode == "gee" and self._gee_widget is not None:
            self._gee_widget.clear_editor()
            return
        if self.agent is not None:
            try:
                self.agent.reset()
            except Exception as exc:
                logger.debug("hud: reset failed: %s", exc)
            try:
                project_dir = getattr(self.agent, "_project_dir", "") or ""
                if project_dir and hasattr(self.agent, "start_session"):
                    self.agent.start_session(project_dir)
            except Exception as exc:
                logger.debug("hud: start_session on new chat failed: %s", exc)
        while self._feed_layout.count() > 2:
            item = self._feed_layout.takeAt(1)
            w = item.widget()
            if w is not None:
                w.setVisible(False)
                w.setParent(None)
                w.deleteLater()
        self._empty_state.setVisible(True)
        self._streaming_bubble = None
        self._streaming_card = None
        self._streaming_text = ""
        self._active_tools.clear()
        self._turn_artifacts = []
        self._turn_mutated = False
        self._turn_count = 0
        self._last_tool_name = None
        self._project_guard = None
        self._pending_project_prompt = None
        self._set_running(False)
        self.refresh_contextual_chips()

    # ── Prompt Submission & Project Guard ──────────────────────────────────

    def _on_pill_submit(self) -> None:
        text = self._pill_input.text().strip()
        if not text:
            return
        self._pill_input.clear()
        self.expand()
        if self._workspace_mode == "gee" and self._gee_widget is not None:
            self._gee_widget.ask_ide_ai(text)
            return
        self.send_prompt(text)

    def _on_composer_submit(self) -> None:
        text = self._composer.toPlainText().strip()
        if not text and not self._attachments:
            return
        self._composer.clear()
        self.send_prompt(text)

    def _on_composer_btn_clicked(self) -> None:
        if self._running:
            if self.agent is not None:
                self.agent.cancel()
            self._set_running(False, status="Stopped")
            return
        self._on_composer_submit()

    def _on_attach_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self.window(),
            "Attach image for AeryQGIS",
            os.path.expanduser("~"),
            "Images (*.png *.jpg *.jpeg *.webp);;All files (*)",
        )
        if not path:
            return
        try:
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("utf-8")
            ext = os.path.splitext(path.lower())[1]
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            self._attachments.append((path, f"data:{mime};base64,{b64}"))
            self._rebuild_attach_bar()
        except Exception as exc:
            self._append_bubble("error", f"Could not attach file: {exc}")

    def _on_clipboard_image(self, image_data: Any) -> None:
        """Encode a pasted QImage/QPixmap as a PNG attachment chip."""
        if image_data is None:
            return
        try:
            qimg = image_data.toImage() if isinstance(image_data, QPixmap) else image_data
            if not isinstance(qimg, QImage) or qimg.isNull():
                return
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QBuffer.OpenModeFlag.WriteOnly)
            if not qimg.save(buf, "PNG"):
                buf.close()
                return
            buf.close()
            b64 = base64.b64encode(bytes(ba)).decode("utf-8")
            name = f"clipboard_{len(self._attachments) + 1}.png"
            self._attachments.append((name, f"data:image/png;base64,{b64}"))
            self._rebuild_attach_bar()
        except Exception as exc:
            self._append_bubble("error", f"Could not paste image: {exc}")

    def _start_region_capture(self) -> None:
        canvas = self.iface.mapCanvas() if self.iface is not None and hasattr(self.iface, "mapCanvas") else None
        if canvas is None:
            return
        if self._region_capture is not None:
            self._region_capture.stop()
        cap = CanvasRegionCapture(canvas, parent=self)
        self._region_capture = cap

        def _on_done(rect: QRect) -> None:
            self._region_capture = None
            try:
                pix = canvas.grab(rect)
                if not pix.isNull():
                    self._on_clipboard_image(pix)
            except Exception as exc:
                self._append_bubble("error", f"Could not capture region: {exc}")

        def _on_cancel() -> None:
            self._region_capture = None

        cap.finished.connect(_on_done)
        cap.cancelled.connect(_on_cancel)
        cap.start()

    def _history_prev(self) -> None:
        if not self._prompt_history:
            return
        if self._history_index is None:
            self._history_index = len(self._prompt_history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        self._composer.setPlainText(self._prompt_history[self._history_index])

    def _history_next(self) -> None:
        if self._history_index is None:
            return
        if self._history_index < len(self._prompt_history) - 1:
            self._history_index += 1
            self._composer.setPlainText(self._prompt_history[self._history_index])
        else:
            self._history_index = None
            self._composer.clear()

    def _rebuild_attach_bar(self) -> None:
        while self._attach_layout.count() > 1:
            item = self._attach_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for idx, (path, _uri) in enumerate(self._attachments):
            chip = QPushButton(f"{os.path.basename(path)}  ×")
            chip.setStyleSheet(
                f"QPushButton {{ background:{ACCENT_SOFT}; color:{ACCENT}; "
                f"border:1px solid {ACCENT_SOFT_BORDER}; border-radius:8px; padding:2px 6px; font-size:9px; }}"
            )
            chip.clicked.connect(lambda _c=False, i=idx: self._remove_attachment(i))
            self._attach_layout.insertWidget(self._attach_layout.count() - 1, chip)
        self._attach_bar.setVisible(bool(self._attachments))

    def _remove_attachment(self, index: int) -> None:
        if 0 <= index < len(self._attachments):
            self._attachments.pop(index)
            self._rebuild_attach_bar()

    def send_prompt(self, text: str) -> None:
        self.expand()
        if self._empty_state.isVisible():
            self._empty_state.setVisible(False)
        if text and (not self._prompt_history or self._prompt_history[-1] != text):
            self._prompt_history.append(text)
            if len(self._prompt_history) > 50:
                self._prompt_history = self._prompt_history[-50:]
        self._history_index = None
        self._turn_count += 1
        images = list(self._attachments)
        self._attachments.clear()
        self._rebuild_attach_bar()

        display = text or f"[Attached {len(images)} image(s)]"
        if not _is_project_saved():
            self._append_bubble("user", display)
            self._pending_project_prompt = (text, images)
            if self._project_guard is None:
                guard = _ProjectGuardCard(on_ready=self._on_project_ready)
                self._project_guard = guard
                self._insert_feed_widget(guard)
            self.refresh_contextual_chips()
            return

        if (
            self._running
            and not images
            and text.strip()
            and self.agent is not None
            and hasattr(self.agent, "steer")
            and self.agent.steer(text) is True
        ):
            self._append_bubble("user", f"↪ [Steer] {text}")
            self._activity_lbl.setText("↪ steering queued for next turn...")
            self._activity_lbl.setVisible(True)
            return

        self._append_bubble("user", display)
        self._dispatch_prompt(text, images)

    def _on_project_ready(self, project_path: str) -> None:
        self._complete_project_guard(project_path)

    def _dispatch_prompt(self, text: str, images: list[tuple[str, str]]) -> None:
        self._streaming_bubble = None
        self._streaming_card = None
        self._streaming_text = ""
        self._active_tools.clear()
        self._turn_artifacts = []
        self._turn_mutated = False
        self._turn_outcome = None
        self._turn_plan_proposed = False
        if self.agent is not None and hasattr(self.agent, "set_active_aoi"):
            self.agent.set_active_aoi(self._pinned_aoi)
        self._set_running(True, status="✻ working... · AeryQGIS Agent")

        if self.agent is None:
            self._set_running(False)
            self._append_bubble("error", "Agent is not initialized.")
            return
        try:
            if images:
                self.agent.start_with_images(text, images)
            else:
                self.agent.start(text)
        except Exception as exc:
            self._set_running(False)
            self._append_bubble("error", str(exc))

    # ── Transcript Rendering ───────────────────────────────────────────────

    def _insert_feed_widget(self, widget: QWidget, force: bool = True) -> None:
        self._feed_layout.insertWidget(self._feed_layout.count() - 1, widget)
        self._scroll_to_bottom_settled(force=force)

    def _is_near_bottom(self) -> bool:
        sb = self._scroll.verticalScrollBar()
        return (sb.maximum() - sb.value()) <= 48

    def _scroll_to_bottom(self, force: bool = True) -> None:
        if not force and not self._is_near_bottom():
            return
        self._feed_layout.activate()
        self._feed_widget.adjustSize()
        sb = self._scroll.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _scroll_to_bottom_settled(self, force: bool = True) -> None:
        QTimer.singleShot(0, lambda f=force: self._scroll_to_bottom(force=f))
        QTimer.singleShot(50, lambda f=force: self._scroll_to_bottom(force=f))

    def _append_system_note(self, text: str) -> None:
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setMinimumWidth(0)
        lbl.setMaximumWidth(CAPSULE_WIDTH - 22)
        lbl.setStyleSheet(
            f"background:{BG_BUBBLE_SYSTEM}; color:{TEXT_DIM}; border:1px solid {BORDER}; "
            f"border-radius:7px; padding:4px 8px; font-family:{FONT_MONO}; font-size:9px;"
        )
        self._insert_feed_widget(lbl)

    def _append_bubble(self, role: str, text: str) -> QTextBrowser:
        card = QFrame()
        card.setObjectName(f"AeryTurn_{role}")
        card.setMinimumWidth(0)
        card.setMaximumWidth(CAPSULE_WIDTH - 22)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        if role == "user":
            bg, border_c, label_text, label_fg = BG_BUBBLE_USER, BORDER_USER, "YOU", ACCENT
        elif role == "error":
            bg, border_c, label_text, label_fg = ERROR_BG, "#fca5a5", "ERROR", ERROR
        else:
            bg, border_c, label_text, label_fg = BG_BUBBLE_AI, BORDER, "AERYQGIS", ACCENT
        card.setStyleSheet(
            f"#AeryTurn_{role} {{ background:{bg}; border:1px solid {border_c}; border-radius:10px; }}"
        )

        lay = QVBoxLayout(card)
        lay.setContentsMargins(9, 6, 9, 7)
        lay.setSpacing(2)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        hdr = QLabel(label_text)
        hdr.setStyleSheet(
            f"color:{label_fg}; font-family:{FONT_MONO}; font-size:9.5px; font-weight:700; "
            f"letter-spacing:0.8px; background:transparent; border:none;"
        )
        top.addWidget(hdr)
        top.addStretch()

        body = _AutoFitBubble()
        body.setStyleSheet(
            f"QTextBrowser {{ background:transparent; border:none; padding:0; margin:0; "
            f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:12px; }}"
        )
        body.document().setDefaultStyleSheet(
            f"body {{ color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:12px; margin:0; }}"
        )
        body.setHtml(_md_to_html(text))

        if role == "assistant":
            copy_btn = QPushButton("Copy")
            copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            copy_btn.setStyleSheet(
                f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:none; "
                f"border-radius:4px; padding:1px 4px; font-family:{FONT_SANS}; font-size:9.5px; }}"
                f"QPushButton:hover {{ background:{BG_CHIP_HOVER}; color:{TEXT_MAIN}; }}"
            )
            copy_btn.clicked.connect(lambda _c=False, b=body, btn=copy_btn: self._copy_bubble_text(b, btn))
            top.addWidget(copy_btn)
            self._streaming_card = card

        lay.addLayout(top)
        lay.addWidget(body)
        self._fit_bubble_height(body)
        self._insert_feed_widget(card)
        QTimer.singleShot(0, lambda b=body: self._safe_refit_bubble(b))
        return body

    def _safe_refit_bubble(self, bubble: QTextBrowser) -> None:
        try:
            if bubble is not None and bubble.parentWidget() is not None:
                self._fit_bubble_height(bubble)
                self._scroll_to_bottom(force=False)
        except RuntimeError:
            pass

    @staticmethod
    def _copy_bubble_text(body: QTextBrowser, btn: QPushButton) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(body.toPlainText())
        btn.setText("✓ Copied")
        QTimer.singleShot(1400, lambda: btn.setText("Copy"))

    def _fit_bubble_height(self, bubble: QTextBrowser) -> None:
        doc = bubble.document()
        max_w = max(180, CAPSULE_WIDTH - 48)
        vp_w = bubble.viewport().width()
        width = vp_w if (140 < vp_w <= max_w) else max_w
        doc.setTextWidth(width)
        doc.adjustSize()
        if isinstance(bubble, _AutoFitBubble):
            bubble._sync_height()
            return
        h = int(doc.documentLayout().documentSize().height()) + 10
        bubble.setFixedHeight(max(22, h))
        bubble.updateGeometry()
        parent = bubble.parentWidget()
        if parent is not None:
            parent.updateGeometry()

    def _append_visual_qa_card(self, message: str, data_uri: str, diagnostics: Optional[dict] = None) -> None:
        """Render a distinct bordered Visual QA card with header, optional defect badge, and thumbnail."""
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        has_defects = bool(
            diag.get("is_blank")
            or diag.get("dark_opaque_raster_cover")
            or diag.get("occluded_layers")
            or diag.get("off_extent_layers")
            or diag.get("out_of_scale_layers")
            or diag.get("structural_warnings")
            or (
                isinstance(diag.get("furniture"), dict)
                and (
                    diag["furniture"].get("basemaps_in_legend")
                    or diag["furniture"].get("overlay_overlaps")
                    or diag["furniture"].get("missing")
                )
            )
        )
        border_col = "#dc2626" if has_defects else ACCENT
        card = QFrame()
        card.setMaximumWidth(CAPSULE_WIDTH - 22)
        card.setStyleSheet(
            f"QFrame {{ background:{BG_BUBBLE_SYSTEM}; border:1px solid {border_col}; border-radius:8px; }}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(6, 5, 6, 6)
        lay.setSpacing(4)

        tgt = str(diag.get("target") or ("layout" if "layout" in message.lower() else "canvas"))
        title_txt = "👁 Visual QA — Print Layout" if tgt in ("layout", "file") else "👁 Visual QA — Map Canvas"
        hdr = QLabel(title_txt)
        hdr.setWordWrap(True)
        hdr.setStyleSheet(f"border:none; background:transparent; color:{TEXT_MAIN}; font-size:10px; font-weight:700;")
        lay.addWidget(hdr)

        if has_defects:
            reasons = []
            if diag.get("dark_opaque_raster_cover"):
                reasons.append(f"near-black background ({diag.get('dark_background_pct', '?')}%)")
            if diag.get("is_blank"):
                reasons.append("blank frame")
            if diag.get("occluded_layers"):
                reasons.append(f"{len(diag['occluded_layers'])} occluded")
            if diag.get("structural_warnings"):
                reasons.append(f"{len(diag['structural_warnings'])} warning(s)")
            badge = QLabel("⚠ Defects: " + (", ".join(reasons) if reasons else "see diagnostics"))
            badge.setWordWrap(True)
            badge.setStyleSheet(
                "border:none; background:#fee2e2; color:#991b1b; border-radius:4px; "
                "padding:2px 5px; font-size:9px; font-weight:600;"
            )
            lay.addWidget(badge)

        if data_uri:
            try:
                b64 = data_uri.split(",", 1)[1] if "," in data_uri else data_uri
                raw = base64.b64decode(b64)
                pix = QPixmap()
                if pix.loadFromData(raw):
                    img_lbl = QLabel()
                    img_lbl.setPixmap(
                        pix.scaledToWidth(CAPSULE_WIDTH - 40, Qt.TransformationMode.SmoothTransformation)
                    )
                    img_lbl.setStyleSheet("border:1px solid #cbd5e1; border-radius:4px; background:#ffffff;")
                    lay.addWidget(img_lbl)
            except Exception:
                pass
        self._insert_feed_widget(card)

    def _append_image_preview(self, data_uri: str) -> None:
        try:
            b64 = data_uri.split(",", 1)[1] if "," in data_uri else data_uri
            raw = base64.b64decode(b64)
            pix = QPixmap()
            if not pix.loadFromData(raw):
                return
            lbl = QLabel()
            lbl.setPixmap(pix.scaledToWidth(CAPSULE_WIDTH - 36, Qt.TransformationMode.SmoothTransformation))
            lbl.setStyleSheet(f"border:1px solid {BORDER}; border-radius:8px; padding:2px; background:#ffffff;")
            self._insert_feed_widget(lbl)
        except Exception:
            pass

    def _refresh_activity_label(self) -> None:
        if not self._running:
            return
        base = self._activity_base or "✻ working... · AeryQGIS Agent"
        elapsed = max(0, int(time.monotonic() - self._run_started_at)) if self._run_started_at else 0
        m, s = divmod(elapsed, 60)
        parts = [base, f"{m}:{s:02d}"]
        if self._step_count > 0:
            if self._planned_steps > 0:
                parts.append(f"step {self._step_count}/{self._planned_steps}")
            else:
                parts.append(f"step {self._step_count}")
        self._activity_lbl.setText(" · ".join(parts))

    def _set_running(self, running: bool, status: str = "") -> None:
        was_running = self._running
        self._running = running
        if running:
            if not was_running:
                self._run_started_at = time.monotonic()
                self._step_count = 0
                if not self._elapsed_timer.isActive():
                    self._elapsed_timer.start()
            self._chips_wrap.setVisible(False)
            self._activity_base = status or "✻ working... · AeryQGIS Agent"
            self._refresh_activity_label()
            self._activity_lbl.setVisible(True)
            self._composer_send_btn.setIcon(QIcon())
            self._composer_send_btn.setText("■")
            self._composer_send_btn.setToolTip("Stop execution")
            self._composer_send_btn.setStyleSheet(
                f"QPushButton {{ background:{ERROR}; color:#ffffff; border:none; "
                f"border-radius:12px; font-size:10px; font-weight:800; padding:0; }}"
            )
        else:
            self._elapsed_timer.stop()
            self._activity_base = ""
            self._activity_lbl.setVisible(False)
            if not self._send_icon.isNull():
                self._composer_send_btn.setText("")
                self._composer_send_btn.setIcon(self._send_icon)
                self._composer_send_btn.setIconSize(QSize(12, 12))
            else:
                self._composer_send_btn.setText("➤")
            self._composer_send_btn.setToolTip("Send command")
            self._composer_send_btn.setStyleSheet(
                f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
                f"border-radius:12px; font-size:11px; font-weight:700; padding:0; }}"
                f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
            )
            self.refresh_contextual_chips()

    def _handle_question(self, payload: dict) -> None:
        """Render an inline ActionQuestionCard for qgis_executor.__ask_user__."""
        from aery_plugin.hud_widgets import ActionQuestionCard
        from aery_plugin.qgis_executor import _resolve_question

        data = payload if isinstance(payload, dict) else {}
        quest_id = str(data.get("questId") or data.get("quest_id") or "")
        question = str(data.get("question") or data.get("text") or data.get("prompt") or "Please clarify:")
        options = data.get("options") if isinstance(data.get("options"), list) else []
        multi = bool(data.get("multi_select") or data.get("multiSelect") or False)
        allow_free = bool(data.get("allow_free_text", True))

        self.expand()
        card = ActionQuestionCard(
            quest_id=quest_id,
            question=question,
            options=options,
            multi_select=multi,
            allow_free_text=allow_free,
            on_submit=lambda qid, ans: _resolve_question(qid, ans),
            on_cancel=lambda qid: _resolve_question(qid, ""),
        )
        self._insert_feed_widget(card)

    # ── Agent Signal Slots ─────────────────────────────────────────────────

    def _connect_agent(self) -> None:
        if self.agent is None:
            return
        if getattr(self.agent, "agent_event", None) is not None:
            self.agent.agent_event.connect(self._on_agent_event)
        if getattr(self.agent, "finished", None) is not None:
            self.agent.finished.connect(self._on_agent_finished)
        if getattr(self.agent, "error", None) is not None:
            self.agent.error.connect(self._on_agent_error)

    @pyqtSlot(dict)
    def _on_agent_event(self, ev: dict) -> None:
        etype = ev.get("type", "")
        if etype == "thinking":
            self._set_running(True, status="✻ working... · AeryQGIS Agent")
        elif etype == "text_chunk":
            chunk = ev.get("text", "")
            if not chunk:
                return
            self._streaming_text += chunk
            if self._streaming_bubble is None:
                self._streaming_bubble = self._append_bubble("assistant", self._streaming_text)
            else:
                self._streaming_bubble.setHtml(_md_to_html(self._streaming_text))
                self._fit_bubble_height(self._streaming_bubble)
            self._scroll_to_bottom(force=False)
        elif etype == "tool_start":
            name = ev.get("tool", "tool")
            self._streaming_bubble = None
            self._streaming_card = None
            self._streaming_text = ""
            pill = _ToolPill(name, str(ev.get("rationale", "")))
            self._active_tools[name] = pill
            self._insert_feed_widget(pill, force=False)
            self._set_running(True, status=f"✻ Running {name}...")
            self._step_count += 1
            self._refresh_activity_label()
        elif etype == "tool_done":
            name = ev.get("tool", "tool")
            self._last_tool_name = name
            try:
                from aery_plugin.tool_policy import READ_ONLY_TOOLS
                if name and name not in READ_ONLY_TOOLS:
                    self._turn_mutated = True
            except Exception:
                pass
            arts = ev.get("artifacts")
            if isinstance(arts, list):
                for a in arts:
                    if isinstance(a, dict):
                        self._turn_artifacts.append(a)
            pill = self._active_tools.pop(name, None)
            if pill is not None:
                pill.set_done(str(ev.get("result", "")))
        elif etype == "self_correction":
            self._append_system_note(str(ev.get("message", "Correcting tool failure.")))
        elif etype == "tool_error":
            name = ev.get("tool", "tool")
            err = str(ev.get("error", "Tool error"))
            pill = self._active_tools.pop(name, None)
            if pill is not None:
                pill.set_error(err)
            else:
                self._append_bubble("error", f"{name}: {err}")
        elif etype == "canvas_capture":
            b64 = ev.get("b64_data", "")
            if b64:
                self._append_image_preview(b64)
        elif etype == "visual_qa":
            msg = str(ev.get("message") or "Visually inspecting map...")
            self._set_running(True, status=f"👁 {msg}")
            b64 = ev.get("b64_data", "")
            if isinstance(self, AeryFloatingHud) and hasattr(self, "_feed_layout"):
                self._append_visual_qa_card(msg, b64, ev.get("diagnostics") or {})
            else:
                self._append_system_note(f"👁 {msg}")
                if b64:
                    self._append_image_preview(b64)
        elif etype == "permission_request":
            self._activity_lbl.setText(f"Waiting for approval: {ev.get('tool_name', '')}")
            self._activity_lbl.setVisible(True)
            card = _PermissionCard(
                request_id=str(ev.get("request_id", "")),
                tool_name=str(ev.get("tool_name", "")),
                message=str(ev.get("message", "Allow this action?")),
                risk_level=str(ev.get("risk_level", "medium")),
                on_resolve=lambda rid, ap, al: self.agent.resolve_permission(rid, ap, al),
            )
            self._insert_feed_widget(card)
        elif etype == "pre_layout_check":
            note = str(ev.get("message") or "Pre-layout cross-check completed.")
            if ev.get("status") == "issues_found" and ev.get("issues"):
                preview = "; ".join(str(x)[:90] for x in list(ev["issues"])[:2])
                note = f"{note}: {preview}"
            self._append_system_note(note)
        elif etype == "steer_applied":
            self._append_system_note(f"↪ Applied steering: {str(ev.get('message', ''))[:120]}")
        elif etype == "plan_proposed":
            self._turn_plan_proposed = True
            plan_txt = str(ev.get("plan") or "")
            self._planned_steps = len(re.findall(r"(?m)^\s*\d+[\.\)]\s+", plan_txt))
        elif etype == "run_outcome":
            outcome = ev.get("outcome")
            if isinstance(outcome, dict):
                self._turn_outcome = outcome

    @pyqtSlot(str)
    def _on_agent_finished(self, reply: str) -> None:
        if self._streaming_bubble is not None:
            self._safe_refit_bubble(self._streaming_bubble)
        self._set_running(False)
        if reply and self._streaming_bubble is None and not self._streaming_text:
            self._append_bubble("assistant", reply)
        if self._streaming_card is not None and self._turn_outcome:
            try:
                from aery_plugin.hud_widgets import OutcomeGradeBanner
                banner = OutcomeGradeBanner(self._turn_outcome, parent=self._streaming_card)
                self._streaming_card.layout().addWidget(banner)
            except Exception as exc:
                logger.debug("hud: OutcomeGradeBanner failed: %s", exc)
        if self._streaming_card is not None and (self._turn_artifacts or self._turn_mutated):
            try:
                from aery_plugin.hud_widgets import ResultArtifactsTray
                tray = ResultArtifactsTray(
                    artifacts=list(self._turn_artifacts),
                    show_undo=bool(self._turn_mutated),
                    iface=self.iface,
                    on_undo=self._on_undo_checkpoint,
                    parent=self._streaming_card,
                )
                self._streaming_card.layout().addWidget(tray)
            except Exception as exc:
                logger.debug("hud: ResultArtifactsTray failed: %s", exc)
        if self._turn_plan_proposed:
            try:
                from aery_plugin.hud_widgets import PlanApprovalCard
                plan_card = PlanApprovalCard(
                    on_approve=lambda: self.send_prompt("Proceed with the approved plan."),
                    on_revise=lambda fb: self.send_prompt(f"Revise the plan with these changes: {fb}"),
                )
                self._insert_feed_widget(plan_card)
            except Exception as exc:
                logger.debug("hud: PlanApprovalCard failed: %s", exc)
        if self._turn_mutated:
            self._planned_steps = 0
        self._turn_artifacts = []
        self._turn_mutated = False
        self._turn_outcome = None
        self._turn_plan_proposed = False
        self._streaming_bubble = None
        self._streaming_card = None
        self._streaming_text = ""
        self.refresh_provider_label()
        self.refresh_contextual_chips()
        self._scroll_to_bottom_settled()

    @pyqtSlot(str)
    def _on_agent_error(self, message: str) -> None:
        self._set_running(False)
        self._append_bubble("error", message)
        self.refresh_provider_label()
        self._scroll_to_bottom_settled()

    def closeEvent(self, event) -> None:
        self._elapsed_timer.stop()
        self._cancel_aoi_point_tool()
        if self._aoi_preview is not None:
            try:
                self._aoi_preview.close()
            except Exception:
                pass
        if self._gee_widget is not None:
            try:
                self._gee_widget.cleanup()
            except Exception:
                pass
        parent = self.parent()
        if parent is not None:
            try:
                parent.removeEventFilter(self)
            except Exception:
                pass
        super().closeEvent(event)
