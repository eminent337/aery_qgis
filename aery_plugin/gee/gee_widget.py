"""AI-native light-glass Google Earth Engine IDE for AeryQGIS."""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Optional

from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QSize, QStringListModel, QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QShortcut,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QWheelEvent,
)
from PyQt6.QtWidgets import (
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from aery_plugin.gee.gee_autocomplete import GEE_COMPLETIONS
from aery_plugin.gee.gee_recipes import (
    GEE_CATALOG,
    GEE_RECIPES,
    build_catalog_python_snippet,
    delete_script,
    extract_python_code_block,
    get_recipe_by_slash,
    load_saved_scripts,
    save_script,
)
from aery_plugin.gee.gee_runtime import (
    GeeCanvasInspectorTool,
    GeeRuntime,
    mount_gee_results_in_qgis,
)

# Match AeryQGIS warm-stone "signal" light-glass tokens
BG_SURFACE = "#fbfaf7"
BG_CARD = "#f5f4f0"
BG_GUTTER = "#f3f2ec"
BG_INPUT = "#ecebe5"
BG_INPUT_WHITE = "#ffffff"
BG_CHIP_HOVER = "#e8e7e1"
BORDER = "#d7d4cb"
BORDER_STRONG = "#b8b4aa"
ACCENT = "#19868f"
ACCENT_HOVER = "#146f77"
ACCENT_FG = "#f8fafc"
ACCENT_SOFT = "#e3f2f3"
ACCENT_SOFT_BORDER = "#b6dcdf"
TEXT_MAIN = "#1c1917"
TEXT_DIM = "#646159"
TEXT_GHOST = "#9ca3af"
SUCCESS = "#137250"
ERROR = "#b91c1c"
ERROR_BG = "#fef2f2"
ERROR_BORDER = "#fecaca"
FONT_SANS = "'Inter', 'Segoe UI', 'Noto Sans', sans-serif"
FONT_MONO = "'JetBrains Mono', 'Fira Code', 'DejaVu Sans Mono', monospace"

_VERIFIED_GEE_DATASETS = (
    "VERIFIED REAL GEE ASSET IDS & EXACT BANDS (NEVER INVENT OR GUESS FAKE `users/...` OR `USGS/...` IDs):\n"
    "- `COPERNICUS/S2_SR_HARMONIZED` (ImageCollection): B2 Blue, B3 Green, B4 Red, B8 NIR, B11 SWIR1, B12 SWIR2, SCL, property `CLOUDY_PIXEL_PERCENTAGE`.\n"
    "  * Sentinel-2 NDVI = `normalizedDifference(['B8', 'B4'])` (NEVER `B5`!), NDWI = `['B3', 'B8']`, NDBI = `['B11', 'B8']`.\n"
    "- `LANDSAT/LC09/C02/T1_L2` & `LANDSAT/LC08/C02/T1_L2` (ImageCollection): SR_B4 Red, SR_B5 NIR.\n"
    "- `COPERNICUS/S1_GRD` (ImageCollection): VV, VH.\n"
    "- `GOOGLE/DYNAMICWORLD/V1` (ImageCollection): label (0-8).\n"
    "- `ESA/WorldCover/v200` (ImageCollection): Map.\n"
    "- `COPERNICUS/DEM/GLO30` (ImageCollection): DEM (call `.mosaic()`).\n"
    "- `USGS/SRTMGL1_003` (Image): elevation.\n"
    "- `JRC/GSW1_4/GlobalSurfaceWater` (Image): occurrence.\n"
    "- `UCSB-CHG/CHIRPS/DAILY` (precipitation), `ECMWF/ERA5_LAND/DAILY_AGGR` (temperature_2m), "
    "`MODIS/061/MOD13Q1` (NDVI), `NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG` (avg_rad), "
    "`COPERNICUS/S5P/OFFL/L3_NO2` (tropospheric_NO2_column_number_density), "
    "`UMD/hansen/global_forest_change_2023_v1_11` (treecover2000, lossyear).\n"
    "- OpenStreetMap (OSM) and ESRI web basemap tiles are NOT GEE `ee.Image` assets. "
    "If asked for OSM/ESRI basemaps, DO NOT invent fake assets; instead output a short comment: "
    "`# Note: OSM/ESRI web basemaps are loaded in the Aery tab (not GEE assets); use COPERNICUS/S2_SR_HARMONIZED or ESA/WorldCover/v200 in GEE.`"
)

_PYTHON_EE_RULES = (
    "STRICT PYTHON 3 EARTH ENGINE RULES:\n"
    "- NEVER write JavaScript (`var`, `//`, `function()`, `===`).\n"
    "- NEVER call `ee.Initialize()`, `ee.Authenticate()`, or `import qgis` — `ee` and `Map` are pre-initialized.\n"
    "- ALWAYS use `ee.Geometry.Rectangle(Map.getBounds())` (NEVER `Map.getBounds(True)`).\n"
    "- ALWAYS use `.And()`, `.Or()`, `.Not()` (never lowercase `.and()`/`.or()`/`.not()`).\n"
    "- Pass `maxError` to geometry operations (e.g. `roi.centroid(1)`).\n"
    "- Use `Map.addLayer(image, vis, name)` to mount layers on the live QGIS canvas.\n"
    + _VERIFIED_GEE_DATASETS
)

_GEE_EDIT_SYSTEM_PROMPT = (
    "You are Aery GEE, an expert AI code editor assistant inside QGIS.\n"
    "Given the current Python `ee` script, live QGIS context, and instruction, return the COMPLETE updated runnable Python 3 `ee` script "
    "inside a single ```python ... ``` fenced code block.\n"
    + _PYTHON_EE_RULES
)

_GEE_FIX_SYSTEM_PROMPT = (
    "You are Aery GEE, a Google Earth Engine Python debugger.\n"
    "Fix ALL syntax and runtime errors (converting any JavaScript syntax to valid Python 3 `ee` code).\n"
    "Return ONLY the complete fixed runnable Python 3 `ee` script inside a single ```python ... ``` fenced code block.\n"
    + _PYTHON_EE_RULES
)

_GEE_SUGGEST_SYSTEM_PROMPT = (
    "You are a silent inline Python Google Earth Engine autocomplete engine (like GitHub Copilot / Claude Code / Gemini Code Assist).\n"
    "In this IDE, `# comments` are how the user speaks to you to request Earth Engine scripts.\n"
    "CRITICAL FORMATTING RULES:\n"
    "- When the cursor is at the end of a `# comment` line:\n"
    "  * Same-line text may ONLY finish an incomplete comment in plain English words (NO Python code, NO quotes, NO parens, NO brackets).\n"
    "  * Actual Python code MUST ALWAYS start on a new line (`\\n`).\n"
    "  * If the comment is already complete, start IMMEDIATELY with `\\n` followed by the runnable Python 3 `ee` script (up to 12 concise lines).\n"
    "  * If the comment is incomplete, finish the comment words on line 1, then `\\n`, then the runnable Python 3 `ee` script (up to 12 concise lines).\n"
    "- When the cursor is on a blank line right below a `# comment`, output the runnable Python 3 `ee` script directly (no leading blank line, no repeating the comment).\n"
    "- Otherwise (mid-code Python line), output only the exact inline continuation (1 to 3 concise Python lines).\n"
    "- Return ONLY raw text/code — NO markdown fences, NO explanations.\n"
    + _PYTHON_EE_RULES
)

_PROSE_PY_KEYWORDS = (
    "def ", "class ", "import ", "from ", "for ", "if ", "elif ", "while ",
    "return ", "with ", "try:", "except ", "print", "raise ", "assert ", "del ",
)


def _looks_like_code_or_junk(line: str) -> bool:
    s = (line or "").strip()
    if not s:
        return False
    if s.startswith("#"):
        return True
    if any(tok in s for tok in ("=", "(", ")", "[", "]", "{", "}", '"', "'", ";", "ee.", "Map.")):
        return True
    if s.startswith(_PROSE_PY_KEYWORDS):
        return True
    return False


def _strip_stray_leading_junk(line: str) -> str:
    """Strip broken leading quote/paren fragments like `\")` or `')` emitted after prose."""
    return re.sub(r"""^[\s"'`)\]}]+""", "", line)


def _normalize_ghost_suggestion(raw: str, line_text: str, prev_line_text: str = "") -> str:
    """Guarantee comments stay plain-English and Python code always starts on a new line."""
    if not raw:
        return ""
    fenced = extract_python_code_block(raw)
    cleaned = (fenced if fenced is not None else raw).replace("\r\n", "\n")
    if not cleaned.strip():
        return ""

    stripped = line_text.strip()
    indent = line_text[: len(line_text) - len(line_text.lstrip())]

    if stripped.startswith("#"):
        had_leading_nl = cleaned.startswith("\n")
        lines = cleaned.split("\n")
        # Drop leading blank lines only after recording had_leading_nl
        while lines and not lines[0].strip():
            lines.pop(0)
        # Drop duplicated comment line
        if lines and lines[0].strip() == stripped:
            lines.pop(0)
            had_leading_nl = True
        if not lines:
            return ""

        first = lines[0]
        rest = [ln for ln in lines[1:]]
        # Trim trailing empty lines
        while rest and not rest[-1].strip():
            rest.pop()

        if had_leading_nl or _looks_like_code_or_junk(first):
            first_fixed = _strip_stray_leading_junk(first) if re.match(r"""^[\s"'`)\]}]+""", first) else first
            code_lines = []
            if first_fixed.strip():
                code_lines.append(first_fixed)
            elif rest:
                # first was pure junk like `")`
                pass
            code_lines.extend(rest)
            while code_lines and not code_lines[0].strip():
                code_lines.pop(0)
            if not code_lines:
                return ""
            indented = "\n".join((indent + ln if ln.strip() else ln) for ln in code_lines)
            return "\n" + indented

        # Genuinely plain-text comment continuation on line 1, optional script starting on line 2!
        cont = first.rstrip()
        if line_text and not line_text[-1].isspace() and cont and cont[0].isalnum():
            cont = " " + cont
        while rest and not rest[0].strip():
            rest.pop(0)
        if rest:
            indented_rest = "\n".join((indent + ln if ln.strip() else ln) for ln in rest)
            return cont + "\n" + indented_rest
        return cont

    if stripped == "":
        lines = cleaned.split("\n")
        while lines and not lines[0].strip():
            lines.pop(0)
        prev_stripped = prev_line_text.strip()
        if lines and prev_stripped and lines[0].strip() == prev_stripped:
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
        if not lines:
            return ""
        if re.match(r"""^[\s"'`)\]}]+$""", lines[0]):
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
        elif re.match(r"""^[\s"'`)\]}]+""", lines[0]):
            lines[0] = _strip_stray_leading_junk(lines[0])
        return "\n".join(lines).rstrip()

    return cleaned


class _PythonGeeHighlighter(QSyntaxHighlighter):
    """Compact syntax highlighter for Python Earth Engine scripts."""

    def __init__(self, doc):
        super().__init__(doc)
        self._rules: list[tuple[re.Pattern[str], QTextCharFormat]] = []

        def fmt(color: str, bold: bool = False, italic: bool = False) -> QTextCharFormat:
            f = QTextCharFormat()
            f.setForeground(QColor(color))
            if bold:
                f.setFontWeight(QFont.Weight.Bold)
            if italic:
                f.setFontItalic(True)
            return f

        kw = fmt("#7c3aed", bold=True)
        for word in (
            "and", "as", "assert", "bool", "break", "class", "continue", "def",
            "dict", "elif", "else", "False", "float", "for", "from", "if",
            "import", "in", "int", "is", "lambda", "list", "None", "not", "or",
            "pass", "print", "return", "str", "True", "try", "except", "while",
        ):
            self._rules.append((re.compile(rf"\b{word}\b"), kw))

        self._rules.append((re.compile(r"\b(?:ee|Map)\.[A-Za-z_][A-Za-z0-9_\.]*"), fmt(ACCENT, bold=True)))
        self._rules.append((re.compile(r"\b\d+(?:\.\d+)?(?:e[+-]?\d+)?\b", re.IGNORECASE), fmt("#b45309")))
        self._rules.append((re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""), fmt("#15803d")))
        self._rules.append((re.compile(r"#[^\n]*"), fmt("#78716c", italic=True)))

    def highlightBlock(self, text: str) -> None:
        for pat, f in self._rules:
            for m in pat.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), f)


class _LineNumberArea(QWidget):
    """Compact line-number gutter attached to ``_GeeCodeEditor``."""

    def __init__(self, editor: "_GeeCodeEditor"):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self._editor.line_number_area_width(), 0)

    def paintEvent(self, event) -> None:
        self._editor.paint_line_numbers(event)


class _GeeCodeEditor(QPlainTextEdit):
    """Python Earth Engine editor with line numbers, comment-driven ghost-text AI, and offline ``QCompleter``."""

    auto_suggest_requested = pyqtSignal(str, str, int)  # (prefix, suffix, cursor_pos)
    ghost_changed = pyqtSignal(bool, int)  # (has_ghost, line_count)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._ghost_text: str = ""
        self._ghost_pos: int = -1
        self._ghost_scroll_lines: int = 0
        self._suppress_suggest: bool = False

        self._line_number_area = _LineNumberArea(self)
        self.blockCountChanged.connect(self._update_line_number_area_width)
        self.updateRequest.connect(self._update_line_number_area)
        self._update_line_number_area_width(0)

        self._suggest_timer = QTimer(self)
        self._suggest_timer.setSingleShot(True)
        self._suggest_timer.setInterval(650)
        self._suggest_timer.timeout.connect(self._maybe_emit_auto_suggest)

        self._insert_map: dict[str, str] = {item["label"]: item["insert_text"] for item in GEE_COMPLETIONS}
        self._completer = QCompleter(self)
        self._completer.setModel(QStringListModel(list(self._insert_map.keys()), self._completer))
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self._completer.setWidget(self)
        self._completer.activated.connect(self._insert_completion)
        popup = self._completer.popup()
        if popup is not None:
            popup.setStyleSheet(
                f"QListView {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; "
                f"border:1px solid {BORDER_STRONG}; font-family:{FONT_MONO}; font-size:11.5px; }}"
                f"QListView::item:selected {{ background:{ACCENT_SOFT}; color:{ACCENT}; }}"
            )

        self.textChanged.connect(self._on_text_changed)
        self.cursorPositionChanged.connect(self._on_cursor_moved)

    # ── Line Number Gutter ─────────────────────────────────────────────────

    def line_number_area_width(self) -> int:
        digits = max(2, len(str(max(1, self.blockCount()))))
        return 10 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_line_number_area_width(self, _count: int) -> None:
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def _update_line_number_area(self, rect: QRect, dy: int) -> None:
        if dy:
            self._line_number_area.scroll(0, dy)
        else:
            self._line_number_area.update(0, rect.y(), self._line_number_area.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_line_number_area_width(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._line_number_area.setGeometry(QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height()))

    def paint_line_numbers(self, event) -> None:
        painter = QPainter(self._line_number_area)
        painter.fillRect(event.rect(), QColor(BG_GUTTER))
        painter.setPen(QColor(BORDER))
        right_x = self._line_number_area.width() - 1
        painter.drawLine(right_x, event.rect().top(), right_x, event.rect().bottom())

        painter.setFont(self.font())
        painter.setPen(QColor("#9a968c"))
        block = self.firstVisibleBlock()
        block_number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        line_h = self.fontMetrics().height()

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.drawText(
                    0,
                    top,
                    self._line_number_area.width() - 5,
                    line_h,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    str(block_number + 1),
                )
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_number += 1
        painter.end()

    # ── Inline Ghost-Text AI ───────────────────────────────────────────────

    def ghost_text(self) -> str:
        return self._ghost_text

    def is_cursor_at_last_block(self) -> bool:
        return not self.textCursor().block().next().isValid()

    def _emit_ghost_state(self) -> None:
        if not self._ghost_text:
            self.ghost_changed.emit(False, 0)
            return
        lines = [ln for ln in self._ghost_text.split("\n") if ln]
        self.ghost_changed.emit(True, max(1, len(lines)))

    def _ghost_layout_lines(self) -> tuple[str, list[str]]:
        lines = self._ghost_text.split("\n")
        if lines[0] == "" and len(lines) > 1:
            return "", lines[1:]
        return lines[0], lines[1:]

    def _ghost_visible_below_slots(self) -> int:
        fm = self.fontMetrics()
        baseline_y = self.cursorRect().top() + fm.ascent()
        avail_h = self.viewport().height() - baseline_y - 6
        return max(1, avail_h // max(1, fm.lineSpacing()))

    def ghost_overflows_viewport(self) -> bool:
        """Return True when the active ghost suggestion overflows vertically or horizontally."""
        if not self._ghost_text:
            return False
        _first_line, below_lines = self._ghost_layout_lines()
        if len(below_lines) > self._ghost_visible_below_slots():
            return True
        fm = self.fontMetrics()
        left_x = int(self.contentOffset().x() + self.document().documentMargin() + 2)
        avail_w = max(60, self.viewport().width() - left_x - 16)
        return any(fm.horizontalAdvance(ln) > avail_w for ln in self._ghost_text.split("\n"))

    def set_ghost_text(self, text: str, expected_pos: Optional[int] = None) -> None:
        """Display dimmed inline completion right at the cursor (drops stale responses)."""
        cur_pos = self.textCursor().position()
        if expected_pos is not None and cur_pos != expected_pos:
            return
        cleaned = (text or "").replace("\r\n", "\n")
        if not cleaned.strip():
            self.clear_ghost_text()
            return
        self._ghost_text = cleaned
        self._ghost_pos = cur_pos
        self._ghost_scroll_lines = 0
        self._emit_ghost_state()
        self.viewport().update()

    def clear_ghost_text(self) -> None:
        if self._ghost_text:
            self._ghost_text = ""
            self._ghost_pos = -1
            self._ghost_scroll_lines = 0
            self._emit_ghost_state()
            self.viewport().update()

    def _accept_ghost_text(self) -> bool:
        if not self._ghost_text:
            return False
        text = self._ghost_text
        self._ghost_text = ""
        self._ghost_pos = -1
        self._ghost_scroll_lines = 0
        self._suppress_suggest = True
        try:
            cursor = self.textCursor()
            cursor.beginEditBlock()
            cursor.insertText(text)
            cursor.endEditBlock()
            self.setTextCursor(cursor)
        finally:
            self._suppress_suggest = False
        self._emit_ghost_state()
        self.viewport().update()
        return True

    def _accept_ghost_line(self) -> bool:
        """Accept just the first line of the active ghost suggestion (Ctrl+Right)."""
        if not self._ghost_text:
            return False
        text = self._ghost_text
        if text.startswith("\n"):
            # Include leading newline so the accepted line lands cleanly below the comment
            nl_idx = text.find("\n", 1)
        else:
            nl_idx = text.find("\n")

        if nl_idx == -1:
            return self._accept_ghost_text()

        accepted = text[:nl_idx]
        remaining = text[nl_idx:]
        self._suppress_suggest = True
        try:
            cursor = self.textCursor()
            cursor.beginEditBlock()
            cursor.insertText(accepted)
            cursor.endEditBlock()
            self.setTextCursor(cursor)
            self._ghost_pos = cursor.position()
        finally:
            self._suppress_suggest = False

        self._ghost_scroll_lines = 0
        if remaining.strip():
            self._ghost_text = remaining
        else:
            self._ghost_text = ""
            self._ghost_pos = -1
        self._emit_ghost_state()
        self.viewport().update()
        return True

    def _on_text_changed(self) -> None:
        if self._suppress_suggest:
            return
        self.clear_ghost_text()
        self._suggest_timer.start()

    def _on_cursor_moved(self) -> None:
        if self._ghost_text and self.textCursor().position() != self._ghost_pos:
            self.clear_ghost_text()

    def _collect_auto_suggest_context(self, force: bool = False) -> Optional[tuple[str, str, int]]:
        """Return ``(prefix, suffix, cursor_pos)`` when inline/comment auto-suggest should fire."""
        cursor = self.textCursor()
        block = cursor.block()
        block_text = block.text()
        col = cursor.positionInBlock()
        if not force and col < len(block_text.rstrip()):
            return None
        stripped = block_text[:col].strip()
        if force:
            should_suggest = bool(stripped or (block.previous().isValid() and block.previous().text().strip()))
        elif stripped.startswith("#"):
            # Case 2: User paused at end of a substantive comment line
            should_suggest = len(stripped.lstrip("#").strip()) >= 4
        elif stripped == "":
            # Case 3: Blank/indented line right below a substantive comment
            prev = block.previous()
            if prev.isValid():
                prev_stripped = prev.text().strip()
                should_suggest = prev_stripped.startswith("#") and len(prev_stripped.lstrip("#").strip()) >= 4
            else:
                should_suggest = False
        else:
            # Case 1: Regular non-trivial code line (ignore plain prose / stray quoted text)
            if stripped.startswith(('"', "'")):
                should_suggest = False
            elif (
                len(stripped.split()) >= 3
                and not any(ch in stripped for ch in "=().:[]{}+-*/")
                and not stripped.startswith(_PROSE_PY_KEYWORDS)
            ):
                should_suggest = False
            else:
                should_suggest = len(stripped) >= 4
        if not should_suggest:
            return None
        full = self.toPlainText()
        pos = cursor.position()
        return full[:pos], full[pos:], pos

    def trigger_manual_suggest(self) -> None:
        """Immediately emit a suggestion request (``Alt+\\``)."""
        ctx = self._collect_auto_suggest_context(force=True)
        if ctx is not None:
            self.auto_suggest_requested.emit(*ctx)

    def _maybe_emit_auto_suggest(self) -> None:
        if self._suppress_suggest or not self.hasFocus():
            return
        popup = self._completer.popup()
        if popup is not None and popup.isVisible():
            return
        ctx = self._collect_auto_suggest_context()
        if ctx is None:
            return
        self.auto_suggest_requested.emit(*ctx)

    # ── Offline QCompleter ─────────────────────────────────────────────────

    def _current_token(self) -> tuple[str, int, int]:
        cursor = self.textCursor()
        pos_in_block = cursor.positionInBlock()
        text = cursor.block().text()[:pos_in_block]
        m = re.search(r"([A-Za-z0-9_./]+)$", text)
        if not m:
            return "", cursor.position(), cursor.position()
        token = m.group(1)
        if "." in token and not token.startswith(("ee.", "Map.")):
            token = token[token.rfind("."):]
        end = cursor.position()
        return token, end - len(token), end

    def _insert_completion(self, label: str) -> None:
        insert_text = self._insert_map.get(label, label)
        _token, start, end = self._current_token()
        self._suppress_suggest = True
        try:
            cursor = self.textCursor()
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText(insert_text)
            self.setTextCursor(cursor)
        finally:
            self._suppress_suggest = False

    def _show_completer(self, force: bool = False) -> None:
        token, _s, _e = self._current_token()
        should_open = force or (
            len(token) >= 2 and (
                token.startswith(("ee.", "Map.", "."))
                or any(k in token.upper() for k in ("COPERNICUS", "GOOGLE", "LANDSAT", "MODIS", "ESA", "USGS", "UMD", "JRC"))
            )
        )
        if not should_open:
            self._completer.popup().hide()
            return
        self._completer.setCompletionPrefix(token)
        if self._completer.completionCount() == 0:
            self._completer.popup().hide()
            return
        rect = self.cursorRect()
        rect.setWidth(max(220, self._completer.popup().sizeHintForColumn(0) + 24))
        self._completer.complete(rect)

    def replace_all_undoable(self, new_code: str) -> None:
        """Replace editor text inside one undo block so Ctrl+Z reverts AI edits."""
        self.clear_ghost_text()
        self._suggest_timer.stop()
        self._suppress_suggest = True
        try:
            cursor = self.textCursor()
            cursor.beginEditBlock()
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.insertText(new_code)
            cursor.endEditBlock()
            self.setTextCursor(cursor)
        finally:
            self._suppress_suggest = False

    def setPlainTextSilent(self, text: str) -> None:
        self.clear_ghost_text()
        self._suggest_timer.stop()
        self._suppress_suggest = True
        try:
            self.setPlainText(text)
        finally:
            self._suppress_suggest = False

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self._ghost_text or self.textCursor().position() != self._ghost_pos:
            return
        lines = self._ghost_text.split("\n")
        at_last_line = self.is_cursor_at_last_block()
        rect = self.cursorRect()
        fm = self.fontMetrics()
        line_h = fm.lineSpacing()
        baseline_y = rect.top() + fm.ascent()
        left_x = int(self.contentOffset().x() + self.document().documentMargin() + 2)

        painter = QPainter(self.viewport())
        painter.setFont(self.font())
        painter.setPen(QColor(TEXT_GHOST))
        vp_w = self.viewport().width()

        def _draw_elided(x: int, y: int, text: str) -> None:
            avail = max(60, vp_w - x - 6)
            painter.drawText(x, y, fm.elidedText(text, Qt.TextElideMode.ElideRight, avail))

        if lines[0] == "" and len(lines) > 1:
            preview = lines[1:]
            if at_last_line:
                slots = self._ghost_visible_below_slots()
                max_scroll = max(0, len(preview) - slots)
                offset = max(0, min(self._ghost_scroll_lines, max_scroll))
                self._ghost_scroll_lines = offset
                shown = preview[offset : offset + slots]
                remaining = len(preview) - (offset + len(shown))
                suffix = f"  (+{remaining}L · scroll/Tab)" if remaining > 0 else "  (Tab)"
                for i, ln in enumerate(shown):
                    _draw_elided(left_x, baseline_y + (i + 1) * line_h, ln + (suffix if i == len(shown) - 1 else ""))
            else:
                extra = f"  (+{len(preview) - 1}L · Tab)" if len(preview) > 1 else "  (Tab)"
                _draw_elided(rect.right() + 2, baseline_y, f"↵ {preview[0]}{extra}")
        else:
            if len(lines) > 1 and at_last_line:
                _draw_elided(rect.right() + 2, baseline_y, lines[0])
                preview = lines[1:]
                slots = self._ghost_visible_below_slots()
                max_scroll = max(0, len(preview) - slots)
                offset = max(0, min(self._ghost_scroll_lines, max_scroll))
                self._ghost_scroll_lines = offset
                shown = preview[offset : offset + slots]
                remaining = len(preview) - (offset + len(shown))
                suffix = f"  (+{remaining}L · scroll/Tab)" if remaining > 0 else "  (Tab)"
                for i, ln in enumerate(shown):
                    _draw_elided(left_x, baseline_y + (i + 1) * line_h, ln + (suffix if i == len(shown) - 1 else ""))
            else:
                extra = f"  (+{len(lines) - 1}L · Tab)" if len(lines) > 1 else "  (Tab)"
                _draw_elided(rect.right() + 2, baseline_y, lines[0] + extra)
        painter.end()

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._ghost_text and self.is_cursor_at_last_block():
            _first_line, below_lines = self._ghost_layout_lines()
            slots = self._ghost_visible_below_slots()
            max_scroll = max(0, len(below_lines) - slots)
            if max_scroll > 0:
                delta_y = event.angleDelta().y()
                if delta_y != 0:
                    step = -2 if delta_y > 0 else 2
                    if abs(delta_y) < 120:
                        step = -1 if delta_y > 0 else 1
                    self._ghost_scroll_lines = max(0, min(max_scroll, self._ghost_scroll_lines + step))
                    self.viewport().update()
                    event.accept()
                    return
        super().wheelEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        popup = self._completer.popup()
        if popup is not None and popup.isVisible():
            if event.key() in (
                Qt.Key.Key_Enter,
                Qt.Key.Key_Return,
                Qt.Key.Key_Escape,
                Qt.Key.Key_Tab,
                Qt.Key.Key_Backtab,
            ):
                event.ignore()
                return

        if self._ghost_text:
            if event.key() == Qt.Key.Key_Tab:
                self._accept_ghost_text()
                return
            if event.key() == Qt.Key.Key_Right and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self._accept_ghost_line()
                return
            if event.key() == Qt.Key.Key_Escape:
                self.clear_ghost_text()
                return

        if event.key() == Qt.Key.Key_Backslash and (event.modifiers() & Qt.KeyboardModifier.AltModifier):
            self.trigger_manual_suggest()
            return

        if event.key() == Qt.Key.Key_Space and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self._show_completer(force=True)
            return

        super().keyPressEvent(event)
        if event.text() and (event.text().isalnum() or event.text() in "._/"):
            self._show_completer(force=False)
        elif popup is not None and popup.isVisible() and event.key() == Qt.Key.Key_Backspace:
            self._show_completer(force=False)
        elif popup is not None and popup.isVisible() and event.text().isspace():
            popup.hide()


class _GeeRunWorker(QObject):
    finished = pyqtSignal(dict)

    def __init__(self, runtime: GeeRuntime, code: str, bounds: Optional[list[float]]):
        super().__init__()
        self._runtime = runtime
        self._code = code
        self._bounds = bounds

    def run(self) -> None:
        res = self._runtime.execute_script(self._code, bounds=self._bounds, auto_init=True)
        self.finished.emit(res)


def looks_like_gee_javascript(code: str) -> bool:
    """Return True when editor text contains high-confidence GEE JavaScript syntax."""
    src = code or ""
    if not src.strip():
        return False
    return any(
        (
            re.search(r"^\s*var\s+[A-Za-z_$]\w*\s*=", src, re.M),
            re.search(r"^\s*//", src, re.M),
            re.search(r"\bfunction\s*\(", src),
            re.search(r"(?:===|!==)", src),
            re.search(r"^\s*(?:Map|Export|ui|Chart)\.[A-Za-z_]\w*\([^#\n]*\);\s*$", src, re.M),
        )
    )


class _GeeInspectWorker(QObject):
    finished = pyqtSignal(dict)

    def __init__(self, runtime: GeeRuntime, lon: float, lat: float):
        super().__init__()
        self._runtime = runtime
        self._lon = lon
        self._lat = lat

    def run(self) -> None:
        res = self._runtime.inspect_point(self._lon, self._lat)
        self.finished.emit(res)


class _GeeTasksWorker(QObject):
    finished = pyqtSignal(str, dict)  # (action, result)

    def __init__(self, runtime: GeeRuntime, action: str = "list", task_id: Optional[str] = None):
        super().__init__()
        self._runtime = runtime
        self._action = str(action or "list")
        self._task_id = task_id

    def run(self) -> None:
        res = self._runtime.manage_batch_tasks(self._action, task_id=self._task_id, auto_init=True)
        self.finished.emit(self._action, res)


class _GeeLlmWorker(QObject):
    """Background LLM worker for IDE Edit (multi-turn), IDE Fix, and comment-driven ghost-text suggest."""

    finished = pyqtSignal(str, str, str, int)  # (mode, reply_text, error_text, cursor_pos)

    def __init__(
        self,
        agent: Any,
        mode: str,
        prompt: str,
        bounds: Optional[list[float]] = None,
        layer_names: Optional[list[str]] = None,
        current_code: str = "",
        error_text: str = "",
        cursor_prefix: str = "",
        cursor_suffix: str = "",
        cursor_pos: int = -1,
        history: Optional[list[dict[str, str]]] = None,
    ):
        super().__init__()
        self._agent = agent
        self._mode = mode
        self._prompt = prompt
        self._bounds = bounds
        self._layer_names = list(layer_names or [])
        self._current_code = current_code
        self._error_text = error_text
        self._cursor_prefix = cursor_prefix
        self._cursor_suffix = cursor_suffix
        self._cursor_pos = cursor_pos
        self._history = list(history or [])

    def _context_block(self) -> str:
        parts: list[str] = []
        if self._bounds:
            parts.append(f"Active QGIS viewport WGS84 bbox [west, south, east, north]: {self._bounds}")
        else:
            parts.append("Active QGIS viewport unavailable (use ee.Geometry.Rectangle(Map.getBounds())).")
        if self._layer_names:
            parts.append(f"Loaded QGIS layers: {', '.join(self._layer_names[:10])}")
        return "\n".join(parts)

    def _build_messages(self) -> list[dict[str, str]]:
        ctx = self._context_block()
        if self._mode == "edit":
            msgs: list[dict[str, str]] = [{"role": "system", "content": _GEE_EDIT_SYSTEM_PROMPT}]
            # Rolling multi-turn memory so follow-up edits ("make it 2024", "use viridis") work cleanly
            for h in self._history[-12:]:
                role = str(h.get("role") or "")
                content = str(h.get("content") or "")
                if role in ("user", "assistant") and content:
                    msgs.append({"role": role, "content": content})
            msgs.append({
                "role": "user",
                "content": (
                    f"{ctx}\n\n"
                    f"Current script:\n```python\n{self._current_code}\n```\n\n"
                    f"Instruction: {self._prompt}"
                ),
            })
            return msgs
        if self._mode == "fix":
            return [
                {"role": "system", "content": _GEE_FIX_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"{ctx}\n\n"
                        f"Broken script:\n```python\n{self._current_code}\n```\n\n"
                        f"Error:\n{self._error_text}"
                    ),
                },
            ]
        return [
            {"role": "system", "content": _GEE_SUGGEST_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{ctx}\n\n"
                    f"CODE BEFORE CURSOR:\n{self._cursor_prefix[-1400:]}\n\n"
                    f"CODE AFTER CURSOR:\n{self._cursor_suffix[:400]}"
                ),
            },
        ]

    def run(self) -> None:
        try:
            client = getattr(self._agent, "_client", None) if self._agent is not None else None
            model = getattr(self._agent, "_model", "") if self._agent is not None else ""
            provider_id = getattr(self._agent, "_provider_id", "") if self._agent is not None else ""
            session_id = getattr(self._agent, "_session_id", "") if self._agent is not None else ""
            if client is None and self._agent is not None:
                try:
                    self._agent.reinitialize()
                    client = getattr(self._agent, "_client", None)
                    model = getattr(self._agent, "_model", "")
                    provider_id = getattr(self._agent, "_provider_id", "")
                    session_id = getattr(self._agent, "_session_id", "")
                except Exception:
                    pass
            if client is None:
                self.finished.emit(self._mode, "", "No AI provider connected. Sign in under Settings → AI Provider.", self._cursor_pos)
                return

            messages = self._build_messages()
            max_tokens = 450 if self._mode == "suggest" else 4096

            async def _call() -> str:
                chunks: list[str] = []
                if hasattr(client, "chat_stream"):
                    async for chunk in client.chat_stream(
                        messages=messages,
                        model=model,
                        max_tokens=max_tokens,
                        temperature=0.1,
                        tools=None,
                        provider=provider_id,
                        session_id=session_id or "",
                    ):
                        if not isinstance(chunk, dict):
                            continue
                        if chunk.get("type") == "error":
                            raise RuntimeError(str(chunk.get("error") or "LLM error"))
                        choice = (chunk.get("choices") or [{}])[0]
                        delta = choice.get("delta") if isinstance(choice, dict) else {}
                        text_part = (delta or {}).get("content") or ""
                        if not text_part and chunk.get("type") == "text_chunk":
                            text_part = chunk.get("text") or ""
                        if text_part:
                            chunks.append(str(text_part))
                    return "".join(chunks).strip()
                if hasattr(client, "chat"):
                    resp = await client.chat(
                        messages=messages,
                        model=model,
                        max_tokens=max_tokens,
                        temperature=0.1,
                        tools=None,
                    )
                    if isinstance(resp, dict):
                        choices = resp.get("choices") or []
                        if choices and isinstance(choices[0], dict):
                            msg = choices[0].get("message") or {}
                            if msg.get("content"):
                                return str(msg["content"]).strip()
                        return str(resp.get("content") or "").strip()
                    return str(resp).strip()
                raise RuntimeError("Configured AI client does not support chat completions.")

            reply = asyncio.run(_call())
            self.finished.emit(self._mode, reply, "", self._cursor_pos)
        except Exception as exc:
            self.finished.emit(self._mode, "", str(exc), self._cursor_pos)


class _GeeScriptBrowserDialog(QDialog):
    """Organized loader for Pre-existing recipes/catalog, Saved scripts, and Local files."""

    def __init__(self, parent: Optional[QWidget] = None, start_dir: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Load Earth Engine Script")
        self.resize(440, 390)
        self._start_dir = start_dir or os.path.expanduser("~")
        self.selected_code: str = ""
        self.selected_title: str = ""
        self.selected_local_path: str = ""
        self._pre_entries: list[dict[str, Any]] = []

        self.setStyleSheet(
            f"QDialog {{ background:{BG_SURFACE}; color:{TEXT_MAIN}; font-family:{FONT_SANS}; }}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self._tabs = QTabWidget()
        self._tabs.setStyleSheet(
            f"QTabWidget::pane {{ border:1px solid {BORDER}; background:{BG_INPUT_WHITE}; border-radius:6px; }}"
            f"QTabBar::tab {{ background:{BG_INPUT}; color:{TEXT_DIM}; padding:5px 12px; font-size:11px; font-weight:600; }}"
            f"QTabBar::tab:selected {{ background:{BG_INPUT_WHITE}; color:{ACCENT}; }}"
        )

        # Tab 1: Pre-existing (Recipes + Catalog starters)
        pre_page = QWidget()
        pre_lay = QVBoxLayout(pre_page)
        pre_lay.setContentsMargins(8, 8, 8, 8)
        pre_lay.setSpacing(6)
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search recipes & Earth Engine datasets…")
        self._search_input.setFixedHeight(26)
        self._search_input.setStyleSheet(
            f"QLineEdit {{ background:{BG_CARD}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:0 8px; font-size:12px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; background:{BG_INPUT_WHITE}; }}"
        )
        self._search_input.textChanged.connect(self._filter_preexisting)
        pre_lay.addWidget(self._search_input)

        self._pre_list = QListWidget()
        self._pre_list.setStyleSheet(
            f"QListWidget {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; font-size:12px; }}"
            f"QListWidget::item {{ padding:5px 7px; border-bottom:1px solid {BG_CARD}; }}"
            f"QListWidget::item:selected {{ background:{ACCENT_SOFT}; color:{ACCENT}; font-weight:600; }}"
        )
        self._pre_list.itemDoubleClicked.connect(lambda _it: self._accept_selected())
        pre_lay.addWidget(self._pre_list, 1)
        self._tabs.addTab(pre_page, "Pre-existing")

        # Tab 2: Saved Scripts
        saved_page = QWidget()
        saved_lay = QVBoxLayout(saved_page)
        saved_lay.setContentsMargins(8, 8, 8, 8)
        saved_lay.setSpacing(6)
        self._saved_list = QListWidget()
        self._saved_list.setStyleSheet(self._pre_list.styleSheet())
        self._saved_list.itemDoubleClicked.connect(lambda _it: self._accept_selected())
        saved_lay.addWidget(self._saved_list, 1)

        saved_actions = QHBoxLayout()
        saved_actions.addStretch()
        self._delete_saved_btn = QPushButton("Delete")
        self._delete_saved_btn.setFixedHeight(24)
        self._delete_saved_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_saved_btn.setStyleSheet(
            f"QPushButton {{ background:{ERROR_BG}; color:{ERROR}; border:1px solid {ERROR_BORDER}; "
            f"border-radius:6px; padding:0 10px; font-size:11px; font-weight:600; }}"
        )
        self._delete_saved_btn.clicked.connect(self._delete_selected_saved)
        saved_actions.addWidget(self._delete_saved_btn)
        saved_lay.addLayout(saved_actions)
        self._tabs.addTab(saved_page, "Saved")
        root.addWidget(self._tabs, 1)

        # Footer
        footer = QHBoxLayout()
        footer.setSpacing(6)
        self._local_btn = QPushButton("From Local File…")
        self._local_btn.setFixedHeight(26)
        self._local_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._local_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:0 10px; font-size:11px; font-weight:600; }}"
            f"QPushButton:hover {{ border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        self._local_btn.clicked.connect(self._pick_local_file)
        footer.addWidget(self._local_btn)
        footer.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setFixedHeight(26)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT_WHITE}; color:{TEXT_DIM}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:0 12px; font-size:11px; font-weight:600; }}"
        )
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(cancel_btn)

        load_btn = QPushButton("Load")
        load_btn.setFixedHeight(26)
        load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        load_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:6px; padding:0 14px; font-size:11px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        load_btn.clicked.connect(self._accept_selected)
        footer.addWidget(load_btn)
        root.addLayout(footer)

        self._populate_preexisting()
        self._refresh_saved_list()

    def _populate_preexisting(self) -> None:
        self._pre_entries = []
        for rec in GEE_RECIPES:
            self._pre_entries.append({
                "kind": "recipe",
                "title": rec["title"],
                "category": rec.get("category", "Recipe"),
                "label": f"[Recipe · {rec.get('category', 'Recipe')}] {rec['title']}",
                "detail": rec.get("description", ""),
                "hay": " ".join([
                    rec["title"],
                    rec.get("category", ""),
                    rec.get("asset_id", ""),
                    rec.get("slash", ""),
                    rec.get("description", ""),
                ]).lower(),
                "code": rec["code"],
            })
        for entry in GEE_CATALOG:
            self._pre_entries.append({
                "kind": "catalog",
                "title": entry["title"],
                "category": entry.get("category", "Dataset"),
                "label": f"[Catalog · {entry.get('category', 'Dataset')}] {entry['title']} ({entry['id']})",
                "detail": f"{entry.get('provider', '')} · {entry.get('type', '')}",
                "hay": " ".join([
                    entry["id"],
                    entry["title"],
                    entry.get("provider", ""),
                    entry.get("category", ""),
                    " ".join(entry.get("tags", [])),
                ]).lower(),
                "catalog_entry": entry,
            })
        self._filter_preexisting("")

    def _filter_preexisting(self, text: str) -> None:
        tokens = [t for t in (text or "").strip().lower().split() if t]
        self._pre_list.clear()
        for item in self._pre_entries:
            if tokens and not all(tok in item["hay"] for tok in tokens):
                continue
            lw = QListWidgetItem(item["label"])
            if item.get("detail"):
                lw.setToolTip(item["detail"])
            lw.setData(Qt.ItemDataRole.UserRole, item)
            self._pre_list.addItem(lw)
        if self._pre_list.count() > 0:
            self._pre_list.setCurrentRow(0)

    def _refresh_saved_list(self) -> None:
        self._saved_list.clear()
        saved = load_saved_scripts()
        if not saved:
            placeholder = QListWidgetItem("No saved scripts yet — use Save → Save to Saved Scripts…")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self._saved_list.addItem(placeholder)
            self._delete_saved_btn.setEnabled(False)
            return
        self._delete_saved_btn.setEnabled(True)
        for entry in saved:
            ts = entry.get("updated_at") or ""
            label = f"{entry.get('title', 'Untitled')}  ({ts})" if ts else str(entry.get("title", "Untitled"))
            lw = QListWidgetItem(label)
            lw.setData(Qt.ItemDataRole.UserRole, entry)
            self._saved_list.addItem(lw)
        self._saved_list.setCurrentRow(0)

    def _delete_selected_saved(self) -> None:
        it = self._saved_list.currentItem()
        if it is None:
            return
        data = it.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict) or not data.get("id"):
            return
        if delete_script(str(data["id"])):
            self._refresh_saved_list()

    def _pick_local_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load Earth Engine Script",
            self._start_dir,
            "Scripts (*.py *.js *.txt);;All Files (*)",
        )
        if path:
            self.selected_local_path = path
            self.selected_title = os.path.basename(path)
            self.accept()

    def _accept_selected(self) -> None:
        if self._tabs.currentIndex() == 0:
            it = self._pre_list.currentItem()
            if it is None:
                return
            data = it.data(Qt.ItemDataRole.UserRole)
            if not isinstance(data, dict):
                return
            if data.get("kind") == "catalog":
                self.selected_code = build_catalog_python_snippet(data["catalog_entry"])
            else:
                self.selected_code = str(data.get("code") or "")
            self.selected_title = str(data.get("title") or "Script")
            self.accept()
            return
        it = self._saved_list.currentItem()
        if it is None:
            return
        data = it.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict) or not data.get("code"):
            return
        self.selected_code = str(data["code"])
        self.selected_title = str(data.get("title") or "Saved Script")
        self.accept()


def _is_project_saved() -> bool:
    try:
        from qgis.core import QgsProject
        return bool(QgsProject.instance().fileName())
    except Exception:
        return False


class _GeeProjectGuardBanner(QFrame):
    """Compact inline save/load project guard shared across QGIS, AeryQGIS, and GEE."""

    def __init__(self, on_ready, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._on_ready = on_ready
        self._resolved = False
        self.setObjectName("GeeProjectGuard")
        self.setStyleSheet(
            f"#GeeProjectGuard {{ background:{BG_CARD}; border:1px solid {BORDER_STRONG}; border-radius:6px; }}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        hdr = QLabel("⚠  NO PROJECT OPEN — Save or load a QGIS project once before running GEE.")
        hdr.setWordWrap(True)
        hdr.setStyleSheet(
            f"color:#b45309; font-family:{FONT_MONO}; font-size:10.5px; font-weight:700; "
            f"background:transparent; border:none;"
        )
        root.addWidget(hdr)

        self._err_lbl = QLabel("")
        self._err_lbl.setWordWrap(True)
        self._err_lbl.setVisible(False)
        self._err_lbl.setStyleSheet(
            f"color:{ERROR}; font-family:{FONT_SANS}; font-size:11px; background:transparent; border:none;"
        )
        root.addWidget(self._err_lbl)

        input_qss = (
            f"QLineEdit {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; padding:2px 6px; font-family:{FONT_SANS}; font-size:11.5px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; }}"
        )
        fields = QHBoxLayout()
        fields.setSpacing(4)
        self._name_input = QLineEdit("my_project")
        self._name_input.setPlaceholderText("Project name")
        self._name_input.setFixedWidth(120)
        self._name_input.setStyleSheet(input_qss)
        fields.addWidget(self._name_input)

        self._dir_input = QLineEdit(os.path.expanduser("~/Documents"))
        self._dir_input.setPlaceholderText("Folder")
        self._dir_input.setStyleSheet(input_qss)
        fields.addWidget(self._dir_input, 1)

        browse_btn = QPushButton("…")
        browse_btn.setFixedSize(22, 22)
        browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        browse_btn.setToolTip("Choose project directory")
        browse_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; font-size:11px; padding:0; }}"
            f"QPushButton:hover {{ border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        browse_btn.clicked.connect(self._browse)
        fields.addWidget(browse_btn)
        root.addLayout(fields)

        btns = QHBoxLayout()
        btns.setSpacing(5)
        create_btn = QPushButton("Create Project")
        create_btn.setFixedHeight(23)
        create_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        create_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:5px; font-family:{FONT_SANS}; font-size:11px; font-weight:700; padding:0 10px; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        create_btn.clicked.connect(self._create_project)
        btns.addWidget(create_btn)

        load_btn = QPushButton("Load Existing")
        load_btn.setFixedHeight(23)
        load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        load_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; font-family:{FONT_SANS}; font-size:11px; font-weight:600; padding:0 10px; }}"
            f"QPushButton:hover {{ border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        load_btn.clicked.connect(self._load_existing)
        btns.addWidget(load_btn)
        btns.addStretch()
        root.addLayout(btns)

    def reset_for_show(self) -> None:
        self._resolved = False
        self._err_lbl.setVisible(False)
        self.setVisible(True)

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose project folder", self._dir_input.text())
        if d:
            self._dir_input.setText(d)

    def _emit_ready(self, path: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        self.setVisible(False)
        self._on_ready(path)

    def _create_project(self) -> None:
        name = (self._name_input.text() or "").strip() or "my_project"
        if not name.lower().endswith((".qgz", ".qgs")):
            name += ".qgz"
        folder = (self._dir_input.text() or "").strip() or os.path.expanduser("~/Documents")
        try:
            os.makedirs(folder, exist_ok=True)
            full_path = os.path.join(folder, name)
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            proj.setFileName(full_path)
            if not proj.write():
                raise RuntimeError("QGIS could not write the project file.")
            self._emit_ready(full_path)
        except Exception as exc:
            self._err_lbl.setText(str(exc))
            self._err_lbl.setVisible(True)

    def _load_existing(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load QGIS Project",
            self._dir_input.text() or os.path.expanduser("~"),
            "QGIS Projects (*.qgz *.qgs);;All Files (*)",
        )
        if not path:
            return
        try:
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            if not proj.read(path):
                raise RuntimeError(f"Could not read project: {path}")
            self._emit_ready(path)
        except Exception as exc:
            self._err_lbl.setText(str(exc))
            self._err_lbl.setVisible(True)


class GeeStudioWidget(QWidget):
    """Focused AI-native Google Earth Engine IDE (comment-to-script + multi-turn Ask AI)."""

    request_open_settings = pyqtSignal()
    project_ready = pyqtSignal(str)
    _sync_script_signal = pyqtSignal(str, str)

    def __init__(self, iface: Any = None, agent: Any = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.iface = iface
        self.agent = agent
        self.runtime = GeeRuntime()
        self._threads: list[tuple[QThread, QObject]] = []
        self._inspect_tool: Any = None
        self._prev_map_tool: Any = None
        self._inspecting = False
        self._last_error_text = ""
        self._suggest_in_flight = False
        self._current_script_path = ""
        self._current_script_title = ""
        self._ai_history: list[dict[str, str]] = []
        self._pending_run_code: Optional[str] = None
        self._ai_busy = False
        self._dirty = False
        self._suppress_dirty = False
        self._js_banner_dismissed = False
        self._tasks_in_flight = False
        self._tasks_loaded_once = False
        self._recent_local_paths: list[str] = []

        self._sync_script_signal.connect(self._apply_synced_script, Qt.ConnectionType.QueuedConnection)
        self._build_ui()

    def sync_script_from_agent(self, code: str, title: str = "") -> None:
        """Thread-safe hook for AeryQGIS to sync a GEE script straight into the IDE editor."""
        self._sync_script_signal.emit(str(code or ""), str(title or ""))

    def _apply_synced_script(self, code: str, title: str) -> None:
        self._set_editor_clean(code, undoable=True)
        self._error_bar.setVisible(False)
        self._last_error_text = ""
        if title:
            self._set_script_title(title, dirty=False)
        self._append_console("ok", f"Synced from Aery: {title or 'GEE script'}")

    # ── UI Construction ────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Slim top bar: script title + AI status indicator (Load & Save live in HUD header)
        topbar = QFrame()
        topbar.setFixedHeight(22)
        topbar.setStyleSheet(
            f"QFrame {{ background:{BG_CARD}; border:none; border-bottom:1px solid {BORDER}; }}"
        )
        tb_lay = QHBoxLayout(topbar)
        tb_lay.setContentsMargins(8, 0, 8, 0)
        tb_lay.setSpacing(6)

        self._script_title_lbl = QPushButton("Untitled.py")
        self._script_title_lbl.setFlat(True)
        self._script_title_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self._script_title_lbl.setToolTip("Untitled.py — Click for recent scripts")
        self._script_title_lbl.setStyleSheet(
            f"QPushButton {{ color:{TEXT_DIM}; font-family:{FONT_MONO}; font-size:9.5px; font-weight:600; "
            f"border:none; background:transparent; text-align:left; padding:0 2px; }}"
            f"QPushButton:hover {{ color:{ACCENT}; }}"
        )
        self._script_title_lbl.clicked.connect(self._open_recent_scripts_menu)
        tb_lay.addWidget(self._script_title_lbl)

        self._ai_status_lbl = QLabel("")
        self._ai_status_lbl.setFixedHeight(17)
        self._ai_status_lbl.setVisible(False)
        self._ai_status_lbl.setStyleSheet(
            f"color:{ACCENT}; background:{ACCENT_SOFT}; border:1px solid {ACCENT_SOFT_BORDER}; "
            f"border-radius:5px; padding:0 6px; font-family:{FONT_MONO}; font-size:9px; font-weight:700;"
        )
        tb_lay.addWidget(self._ai_status_lbl)
        tb_lay.addStretch()
        root.addWidget(topbar)

        body = QWidget()
        body.setStyleSheet(
            f"background:{BG_SURFACE}; border-bottom-left-radius:11px; border-bottom-right-radius:11px;"
        )
        lay = QVBoxLayout(body)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(5)

        # Shared save/load project guard (hidden unless user runs GEE on an unsaved project)
        self._project_guard = _GeeProjectGuardBanner(on_ready=self._on_gee_project_ready)
        self._project_guard.setVisible(False)
        lay.addWidget(self._project_guard)

        # Error / 1-click AI Fix bar
        self._error_bar = QFrame()
        self._error_bar.setVisible(False)
        self._error_bar.setStyleSheet(
            f"QFrame {{ background:{ERROR_BG}; border:1px solid {ERROR_BORDER}; border-radius:6px; }}"
        )
        eb_lay = QHBoxLayout(self._error_bar)
        eb_lay.setContentsMargins(7, 4, 7, 4)
        eb_lay.setSpacing(6)
        self._error_summary_lbl = QLabel("")
        self._error_summary_lbl.setWordWrap(True)
        self._error_summary_lbl.setStyleSheet(
            f"color:{ERROR}; font-family:{FONT_SANS}; font-size:11px; font-weight:600; border:none; background:transparent;"
        )
        eb_lay.addWidget(self._error_summary_lbl, 1)
        self._fix_ai_btn = QPushButton("Fix with AI")
        self._fix_ai_btn.setFixedHeight(24)
        self._fix_ai_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fix_ai_btn.setStyleSheet(
            f"QPushButton {{ background:{ERROR}; color:#ffffff; border:none; border-radius:5px; padding:0 9px; font-size:11px; font-weight:700; }}"
        )
        self._fix_ai_btn.clicked.connect(self.fix_code_with_ai)
        eb_lay.addWidget(self._fix_ai_btn)
        lay.addWidget(self._error_bar)

        # JS → Python paste/edit auto-convert banner
        self._js_banner = QFrame()
        self._js_banner.setVisible(False)
        self._js_banner.setStyleSheet(
            "QFrame { background:#fef9ee; border:1px solid #e6cfa0; border-radius:6px; }"
        )
        jsb_lay = QHBoxLayout(self._js_banner)
        jsb_lay.setContentsMargins(7, 3, 5, 3)
        jsb_lay.setSpacing(6)
        js_lbl = QLabel("JavaScript detected")
        js_lbl.setStyleSheet(
            "color:#92400e; font-size:10.5px; font-weight:700; border:none; background:transparent;"
        )
        jsb_lay.addWidget(js_lbl, 1)
        self._convert_js_btn = QPushButton("Convert JS → Py")
        self._convert_js_btn.setFixedHeight(22)
        self._convert_js_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._convert_js_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:5px; padding:0 8px; font-family:{FONT_SANS}; font-size:10.5px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._convert_js_btn.clicked.connect(self.convert_js_to_python)
        jsb_lay.addWidget(self._convert_js_btn)
        self._dismiss_js_btn = QPushButton("×")
        self._dismiss_js_btn.setFixedSize(20, 20)
        self._dismiss_js_btn.setFlat(True)
        self._dismiss_js_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dismiss_js_btn.setToolTip("Dismiss")
        self._dismiss_js_btn.setStyleSheet(
            "QPushButton { color:#92400e; border:none; background:transparent; font-size:13px; font-weight:700; padding:0; }"
            "QPushButton:hover { color:#78350f; }"
        )
        self._dismiss_js_btn.clicked.connect(self._dismiss_js_banner)
        jsb_lay.addWidget(self._dismiss_js_btn)
        lay.addWidget(self._js_banner)

        # Code Editor + scrollable AI Preview card over Console | Inspector | Tasks (with ▶ Run at far right)
        vsplit = QSplitter(Qt.Orientation.Vertical)

        editor_pane = QWidget()
        ep_lay = QVBoxLayout(editor_pane)
        ep_lay.setContentsMargins(0, 0, 0, 0)
        ep_lay.setSpacing(4)

        self._editor = _GeeCodeEditor()
        self._editor.setPlaceholderText("# Write a comment describing what to map or analyze — press Tab to accept AI suggestions…")
        self._editor.setStyleSheet(
            f"QPlainTextEdit {{ background:#fcfcfa; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:6px; padding:4px; font-family:{FONT_MONO}; font-size:12px; }}"
        )
        self._editor._update_line_number_area_width(0)
        self._editor.auto_suggest_requested.connect(self._on_auto_suggest_requested)
        self._editor.ghost_changed.connect(self._on_ghost_changed)
        self._editor.textChanged.connect(self._on_editor_text_changed)
        self._highlighter = _PythonGeeHighlighter(self._editor.document())
        ep_lay.addWidget(self._editor, 1)

        # Scrollable AI ghost preview card shown right below the editor for multi-line / overflowing suggestions
        self._ghost_card = QFrame()
        self._ghost_card.setObjectName("GeeGhostCard")
        self._ghost_card.setVisible(False)
        self._ghost_card.setStyleSheet(
            f"QFrame#GeeGhostCard {{ background:{ACCENT_SOFT}; border:1px solid {ACCENT_SOFT_BORDER}; border-radius:6px; }}"
        )
        gc_lay = QVBoxLayout(self._ghost_card)
        gc_lay.setContentsMargins(0, 0, 0, 0)
        gc_lay.setSpacing(0)

        gc_hdr = QHBoxLayout()
        gc_hdr.setContentsMargins(6, 3, 4, 2)
        gc_hdr.setSpacing(4)
        self._ghost_card_title = QLabel("AI Preview")
        self._ghost_card_title.setStyleSheet(
            f"color:{ACCENT}; font-family:{FONT_MONO}; font-size:9.5px; font-weight:700; "
            f"border:none; background:transparent;"
        )
        gc_hdr.addWidget(self._ghost_card_title)
        gc_hdr.addStretch()

        self._ghost_accept_line_btn = QPushButton("+1 Line")
        self._ghost_accept_line_btn.setFixedHeight(20)
        self._ghost_accept_line_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ghost_accept_line_btn.setToolTip("Accept next line (Ctrl+Right)")
        self._ghost_accept_line_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {ACCENT_SOFT_BORDER}; "
            f"border-radius:4px; padding:0 6px; font-family:{FONT_SANS}; font-size:9.5px; font-weight:600; }}"
            f"QPushButton:hover {{ border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        self._ghost_accept_line_btn.clicked.connect(self._accept_ghost_line_from_ui)
        gc_hdr.addWidget(self._ghost_accept_line_btn)

        self._ghost_accept_btn = QPushButton("Accept (Tab)")
        self._ghost_accept_btn.setFixedHeight(20)
        self._ghost_accept_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ghost_accept_btn.setToolTip("Accept full suggestion (Tab)")
        self._ghost_accept_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:4px; padding:0 7px; font-family:{FONT_SANS}; font-size:9.5px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._ghost_accept_btn.clicked.connect(self._accept_ghost_from_ui)
        gc_hdr.addWidget(self._ghost_accept_btn)

        self._ghost_dismiss_btn = QPushButton("×")
        self._ghost_dismiss_btn.setFixedSize(20, 20)
        self._ghost_dismiss_btn.setFlat(True)
        self._ghost_dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ghost_dismiss_btn.setToolTip("Dismiss suggestion (Esc)")
        self._ghost_dismiss_btn.setStyleSheet(
            f"QPushButton {{ color:{TEXT_DIM}; border:none; background:transparent; font-size:13px; font-weight:700; padding:0; }}"
            f"QPushButton:hover {{ color:{ERROR}; }}"
        )
        self._ghost_dismiss_btn.clicked.connect(self._dismiss_ghost_from_ui)
        gc_hdr.addWidget(self._ghost_dismiss_btn)
        gc_lay.addLayout(gc_hdr)

        self._ghost_preview = QPlainTextEdit()
        self._ghost_preview.setReadOnly(True)
        self._ghost_preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._ghost_preview.setMinimumHeight(72)
        self._ghost_preview.setMaximumHeight(145)
        self._ghost_preview.setStyleSheet(
            f"QPlainTextEdit {{ background:#f3fafb; color:{TEXT_MAIN}; border:none; "
            f"border-top:1px solid {ACCENT_SOFT_BORDER}; border-bottom-left-radius:6px; "
            f"border-bottom-right-radius:6px; padding:4px 6px; font-family:{FONT_MONO}; font-size:11px; }}"
            f"QScrollBar:vertical {{ background:transparent; width:6px; margin:2px 0; }}"
            f"QScrollBar::handle:vertical {{ background:{ACCENT_SOFT_BORDER}; border-radius:3px; min-height:18px; }}"
            f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0px; }}"
            f"QScrollBar:horizontal {{ background:transparent; height:6px; margin:0 2px; }}"
            f"QScrollBar::handle:horizontal {{ background:{ACCENT_SOFT_BORDER}; border-radius:3px; min-width:18px; }}"
            f"QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width:0px; }}"
        )
        self._ghost_preview_highlighter = _PythonGeeHighlighter(self._ghost_preview.document())
        self._ghost_preview.installEventFilter(self)
        gc_lay.addWidget(self._ghost_preview)
        ep_lay.addWidget(self._ghost_card)

        vsplit.addWidget(editor_pane)

        self._bottom_tabs = QTabWidget()
        self._bottom_tabs.setMinimumHeight(96)
        self._bottom_tabs.setStyleSheet(
            f"QTabWidget::pane {{ border:1px solid {BORDER}; background:{BG_INPUT_WHITE}; border-radius:6px; }}"
            f"QTabBar::tab {{ background:{BG_INPUT}; color:{TEXT_DIM}; padding:4px 10px; font-size:11px; font-weight:600; }}"
            f"QTabBar::tab:selected {{ background:{BG_INPUT_WHITE}; color:{ACCENT}; }}"
        )

        # Run button placed at the far right end of Console | Inspector tab bar
        self._run_btn = QPushButton("▶ Run")
        self._run_btn.setFixedHeight(25)
        self._run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._run_btn.setToolTip("Run script on live QGIS canvas (Ctrl+Enter)")
        self._run_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:6px; padding:0 12px; margin-bottom:2px; font-family:{FONT_SANS}; font-size:11.5px; font-weight:700; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._run_btn.clicked.connect(self.run_editor_script)
        self._bottom_tabs.setCornerWidget(self._run_btn, Qt.Corner.TopRightCorner)

        self._console = QPlainTextEdit()
        self._console.setReadOnly(True)
        self._console.setPlaceholderText("Run output, print() stats, and QGIS layer confirmations appear here.")
        self._console.setStyleSheet(
            f"QPlainTextEdit {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:none; "
            f"padding:5px; font-family:{FONT_MONO}; font-size:11px; }}"
        )
        self._bottom_tabs.addTab(self._console, "Console")

        insp_wrap = QWidget()
        insp_lay = QVBoxLayout(insp_wrap)
        insp_lay.setContentsMargins(6, 5, 6, 5)
        insp_lay.setSpacing(4)
        insp_hdr = QHBoxLayout()
        insp_hdr.setSpacing(5)
        self._inspect_btn = QPushButton("Click Map")
        self._inspect_btn.setCheckable(True)
        self._inspect_btn.setFixedHeight(24)
        self._inspect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._inspect_btn.setToolTip("Click anywhere on the QGIS canvas to inspect GEE band values")
        self._inspect_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; padding:0 8px; font-size:11px; font-weight:600; }}"
            f"QPushButton:checked {{ background:{ACCENT_SOFT}; color:{ACCENT}; border-color:{ACCENT}; }}"
        )
        self._inspect_btn.toggled.connect(self._toggle_inspect_tool)
        insp_hdr.addWidget(self._inspect_btn)

        pick_btn = QPushButton("Inspect Map Center")
        pick_btn.setFixedHeight(24)
        pick_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        pick_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; padding:0 8px; font-size:11px; font-weight:600; }}"
        )
        pick_btn.clicked.connect(self._inspect_map_center)
        insp_hdr.addWidget(pick_btn)
        insp_hdr.addStretch()
        insp_lay.addLayout(insp_hdr)

        self._inspector_out = QPlainTextEdit()
        self._inspector_out.setReadOnly(True)
        self._inspector_out.setPlaceholderText("Toggle Click Map and click the QGIS canvas to sample active GEE layers.")
        self._inspector_out.setStyleSheet(
            f"QPlainTextEdit {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:none; "
            f"font-family:{FONT_MONO}; font-size:11px; }}"
        )
        insp_lay.addWidget(self._inspector_out, 1)
        self._bottom_tabs.addTab(insp_wrap, "Inspector")

        tasks_wrap = QWidget()
        tasks_lay = QVBoxLayout(tasks_wrap)
        tasks_lay.setContentsMargins(6, 5, 6, 5)
        tasks_lay.setSpacing(4)
        tasks_hdr = QHBoxLayout()
        tasks_hdr.setSpacing(6)
        self._tasks_refresh_btn = QPushButton("Refresh")
        self._tasks_refresh_btn.setFixedHeight(24)
        self._tasks_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._tasks_refresh_btn.setToolTip("Load recent Google Earth Engine batch export tasks")
        self._tasks_refresh_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INPUT}; color:{TEXT_MAIN}; border:1px solid {BORDER}; "
            f"border-radius:5px; padding:0 8px; font-size:11px; font-weight:600; }}"
            f"QPushButton:hover {{ border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        self._tasks_refresh_btn.clicked.connect(self.refresh_tasks)
        tasks_hdr.addWidget(self._tasks_refresh_btn)

        self._tasks_status_lbl = QLabel("Click Refresh to load exports.")
        self._tasks_status_lbl.setMinimumWidth(0)
        self._tasks_status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._tasks_status_lbl.setStyleSheet(
            f"color:{TEXT_DIM}; font-family:{FONT_SANS}; font-size:10.5px; background:transparent; border:none;"
        )
        tasks_hdr.addWidget(self._tasks_status_lbl, 1)
        tasks_lay.addLayout(tasks_hdr)

        self._tasks_scroll = QScrollArea()
        self._tasks_scroll.setWidgetResizable(True)
        self._tasks_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._tasks_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tasks_scroll.setStyleSheet(
            f"QScrollArea {{ background:{BG_INPUT_WHITE}; border:none; }}"
            f"QScrollBar:vertical {{ background:transparent; width:6px; margin:2px 0; }}"
            f"QScrollBar::handle:vertical {{ background:{BORDER_STRONG}; border-radius:3px; min-height:20px; }}"
            f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0px; }}"
        )

        self._tasks_host = QWidget()
        self._tasks_host.setMinimumWidth(0)
        self._tasks_host.setStyleSheet(f"background:{BG_INPUT_WHITE};")
        self._tasks_layout = QVBoxLayout(self._tasks_host)
        self._tasks_layout.setContentsMargins(0, 0, 0, 0)
        self._tasks_layout.setSpacing(4)
        self._tasks_layout.addStretch()
        self._tasks_scroll.setWidget(self._tasks_host)
        tasks_lay.addWidget(self._tasks_scroll, 1)

        self._bottom_tabs.addTab(tasks_wrap, "Tasks")
        self._bottom_tabs.currentChanged.connect(self._on_bottom_tab_changed)

        vsplit.addWidget(self._bottom_tabs)
        vsplit.setSizes([265, 140])
        lay.addWidget(vsplit, 1)

        QShortcut(QKeySequence("Ctrl+Return"), body).activated.connect(self.run_editor_script)
        QShortcut(QKeySequence("Ctrl+S"), body).activated.connect(self._open_save_menu)
        QShortcut(QKeySequence("Ctrl+O"), body).activated.connect(self._open_script_dialog)
        root.addWidget(body, 1)

    # ── Public API for AeryFloatingHud ─────────────────────────────────────

    def current_submode(self) -> str:
        """GEE is IDE-only now; retained for compatibility."""
        return "ide"

    def refresh_gee_status(self) -> None:
        """Retained for callers in hud_capsule/plugin (top-right pill removed)."""
        return

    def _update_script_title_label(self) -> None:
        base = self._current_script_title or "Untitled.py"
        short = base if len(base) <= 26 else base[:23] + "…"
        self._script_title_lbl.setText(f"{short} •" if self._dirty else short)
        suffix = " (unsaved)" if self._dirty else ""
        self._script_title_lbl.setToolTip(f"{base}{suffix} — Click for recent scripts")

    def _set_script_title(self, title: str, *, dirty: Optional[bool] = None) -> None:
        clean = (title or "").strip() or "Untitled.py"
        self._current_script_title = "" if clean == "Untitled.py" else clean
        if dirty is not None:
            self._dirty = bool(dirty)
        self._update_script_title_label()

    def _set_editor_clean(self, code: str, *, undoable: bool = True) -> None:
        self._suppress_dirty = True
        try:
            if undoable:
                self._editor.replace_all_undoable(code)
            else:
                self._editor.setPlainTextSilent(code)
        finally:
            self._suppress_dirty = False
        self._dirty = False
        self._js_banner_dismissed = False
        self._update_script_title_label()
        self._check_js_banner()

    def _record_recent_local_path(self, path: str) -> None:
        p = str(path or "").strip()
        if not p:
            return
        self._recent_local_paths = [p] + [x for x in self._recent_local_paths if x != p]
        self._recent_local_paths = self._recent_local_paths[:5]

    def _on_editor_text_changed(self) -> None:
        if not self._suppress_dirty:
            has_text = bool(self._editor.toPlainText())
            new_dirty = has_text or bool(self._current_script_title)
            if new_dirty != self._dirty:
                self._dirty = new_dirty
                self._update_script_title_label()
        self._check_js_banner()

    def _check_js_banner(self) -> None:
        is_js = looks_like_gee_javascript(self._editor.toPlainText())
        if not is_js:
            self._js_banner_dismissed = False
            self._js_banner.setVisible(False)
            return
        if not self._js_banner_dismissed:
            self._js_banner.setVisible(True)

    def _dismiss_js_banner(self) -> None:
        self._js_banner_dismissed = True
        self._js_banner.setVisible(False)

    def convert_js_to_python(self) -> None:
        self._js_banner_dismissed = False
        self._js_banner.setVisible(False)
        self.ask_ide_ai(
            "Convert this Google Earth Engine JavaScript script into clean, runnable Python 3 ee code for QGIS. "
            "Keep the exact datasets, dates, region/bounds, band math, and Map.addLayer visualization parameters. "
            "Remove var declarations, semicolons, and JS comments."
        )

    def clear_editor(self) -> None:
        self._set_editor_clean("", undoable=False)
        self._console.clear()
        self._inspector_out.clear()
        self._error_bar.setVisible(False)
        self._last_error_text = ""
        self._ai_history.clear()
        self._current_script_path = ""
        self._pending_run_code = None
        self._project_guard.setVisible(False)
        self._js_banner_dismissed = False
        self._js_banner.setVisible(False)
        self._set_script_title("Untitled.py", dirty=False)
        self._ai_status_lbl.setVisible(False)
        self._ghost_card.setVisible(False)

    # ── Load / Save Library & Local Files ──────────────────────────────────

    def save_script_to_path(self, path: str) -> bool:
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self._editor.toPlainText())
            self._current_script_path = path
            self._record_recent_local_path(path)
            self._set_script_title(os.path.basename(path), dirty=False)
            self._append_console("ok", f"Saved script: {path}")
            return True
        except Exception as exc:
            self._append_console("error", f"Failed to save script: {exc}")
            return False

    def save_script_to_library(self, title: str) -> dict[str, Any]:
        entry = save_script(title, self._editor.toPlainText())
        self._set_script_title(entry["title"], dirty=False)
        self._append_console("ok", f"Saved to library: {entry['title']}")
        return entry

    def open_script_from_path(self, path: str) -> bool:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            self._set_editor_clean(content, undoable=True)
            self._error_bar.setVisible(False)
            self._last_error_text = ""
            self._current_script_path = path
            self._record_recent_local_path(path)
            self._set_script_title(os.path.basename(path), dirty=False)
            self._append_console("ok", f"Loaded script: {path}")
            return True
        except Exception as exc:
            self._append_console("error", f"Failed to load script: {exc}")
            return False

    load_script_from_path = open_script_from_path

    def _load_saved_entry(self, entry: dict[str, Any]) -> None:
        code = str(entry.get("code") or "")
        title = str(entry.get("title") or "Saved Script")
        self._current_script_path = ""
        self._set_editor_clean(code, undoable=True)
        self._error_bar.setVisible(False)
        self._last_error_text = ""
        self._set_script_title(title, dirty=False)
        self._append_console("ok", f"Loaded script: {title}")

    def build_recent_scripts_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER_STRONG}; "
            f"border-radius:6px; padding:4px; font-family:{FONT_SANS}; font-size:11.5px; }}"
            f"QMenu::item {{ padding:5px 12px; border-radius:4px; }}"
            f"QMenu::item:selected {{ background:{ACCENT_SOFT}; color:{ACCENT}; }}"
            f"QMenu::separator {{ height:1px; background:{BORDER}; margin:4px 6px; }}"
        )
        added = 0
        for entry in (load_saved_scripts() or [])[:8]:
            title = str(entry.get("title") or "Saved Script")
            act = menu.addAction(title)
            act.triggered.connect(lambda _checked=False, e=entry: self._load_saved_entry(e))
            added += 1
        for path in self._recent_local_paths:
            if not os.path.exists(path):
                continue
            act = menu.addAction(os.path.basename(path))
            act.setToolTip(path)
            act.triggered.connect(lambda _checked=False, p=path: self.open_script_from_path(p))
            added += 1
        if added == 0:
            empty_act = menu.addAction("No saved scripts yet")
            empty_act.setEnabled(False)
        menu.addSeparator()
        browse_act = menu.addAction("Browse all scripts & recipes…")
        browse_act.triggered.connect(self._open_script_dialog)
        return menu

    def _open_recent_scripts_menu(self) -> None:
        menu = self.build_recent_scripts_menu()
        pos = self._script_title_lbl.mapToGlobal(self._script_title_lbl.rect().bottomLeft())
        menu.exec(pos)

    def _open_save_menu(self, anchor: Optional[QWidget] = None) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background:{BG_INPUT_WHITE}; color:{TEXT_MAIN}; border:1px solid {BORDER_STRONG}; "
            f"border-radius:6px; padding:4px; font-family:{FONT_SANS}; font-size:11.5px; }}"
            f"QMenu::item {{ padding:5px 12px; border-radius:4px; }}"
            f"QMenu::item:selected {{ background:{ACCENT_SOFT}; color:{ACCENT}; }}"
        )
        act_lib = menu.addAction("Save to Saved Scripts…")
        act_file = menu.addAction("Save to Local File…")
        target = anchor if anchor is not None else self
        pos = (
            target.mapToGlobal(target.rect().bottomLeft())
            if anchor is not None
            else self.mapToGlobal(QPoint(0, 22))
        )
        chosen = menu.exec(pos)
        if chosen is act_lib:
            self._save_to_library_dialog()
        elif chosen is act_file:
            self._save_script_dialog()

    def _save_to_library_dialog(self) -> None:
        default_title = self._current_script_title
        if not default_title:
            first_line = (self._editor.toPlainText().splitlines() or [""])[0].strip()
            if first_line.startswith("#"):
                default_title = first_line.lstrip("#").strip()[:48]
        title, ok = QInputDialog.getText(
            self,
            "Save to Saved Scripts",
            "Script name:",
            text=default_title or "Untitled GEE Script",
        )
        if ok and title.strip():
            self.save_script_to_library(title.strip())

    def _save_script_dialog(self) -> None:
        default_path = self._current_script_path or os.path.expanduser("~/gee_script.py")
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Earth Engine Script",
            default_path,
            "Python Files (*.py);;All Files (*)",
        )
        if path:
            self.save_script_to_path(path)

    def _open_script_dialog(self) -> None:
        start_dir = (
            os.path.dirname(self._current_script_path)
            if self._current_script_path
            else os.path.expanduser("~")
        )
        dlg = _GeeScriptBrowserDialog(self, start_dir=start_dir)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        if dlg.selected_local_path:
            self.open_script_from_path(dlg.selected_local_path)
            return
        if dlg.selected_code:
            self._current_script_path = ""
            self._set_editor_clean(dlg.selected_code, undoable=True)
            self._error_bar.setVisible(False)
            self._last_error_text = ""
            self._set_script_title(dlg.selected_title, dirty=False)
            self._append_console("ok", f"Loaded script: {dlg.selected_title}")

    # ── AI Status & Ghost Preview ──────────────────────────────────────────

    def _set_ai_status(self, text: str) -> None:
        if text:
            self._ai_status_lbl.setText(text)
            self._ai_status_lbl.setVisible(True)
        else:
            self._ai_status_lbl.clear()
            self._ai_status_lbl.setVisible(False)

    def eventFilter(self, obj, event) -> bool:
        if obj is self._ghost_preview and event.type() == QEvent.Type.KeyPress and self._editor.ghost_text():
            key = event.key()
            if key == Qt.Key.Key_Tab:
                self._accept_ghost_from_ui()
                return True
            if key == Qt.Key.Key_Right and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self._accept_ghost_line_from_ui()
                return True
            if key == Qt.Key.Key_Escape:
                self._dismiss_ghost_from_ui()
                return True
        return super().eventFilter(obj, event)

    def _accept_ghost_from_ui(self) -> None:
        self._editor._accept_ghost_text()
        self._editor.setFocus()

    def _accept_ghost_line_from_ui(self) -> None:
        self._editor._accept_ghost_line()
        self._editor.setFocus()

    def _dismiss_ghost_from_ui(self) -> None:
        self._editor.clear_ghost_text()
        self._editor.setFocus()

    def _on_ghost_changed(self, has_ghost: bool, line_count: int) -> None:
        if not has_ghost:
            self._ghost_card.setVisible(False)
            if not self._suggest_in_flight and not self._ai_busy:
                self._set_ai_status("")
            return
        if line_count > 1:
            self._set_ai_status("Tab accept · Ctrl+→ line · Esc")
        else:
            self._set_ai_status("Tab accept · Esc")

        show_panel = (
            line_count > 1
            or not self._editor.is_cursor_at_last_block()
            or self._editor.ghost_overflows_viewport()
        )
        if show_panel:
            self._ghost_card_title.setText(f"AI Preview · {line_count} line{'s' if line_count != 1 else ''}")
            self._ghost_accept_line_btn.setVisible(line_count > 1)
            self._ghost_preview.setPlainText(self._editor.ghost_text().lstrip("\n"))
            self._ghost_preview.verticalScrollBar().setValue(0)
            self._ghost_preview.horizontalScrollBar().setValue(0)
            self._ghost_card.setVisible(True)
        else:
            self._ghost_card.setVisible(False)

    # ── IDE AI Actions (Comment-to-script + Multi-turn Edit + Fix) ─────────

    def _capture_layer_names(self) -> list[str]:
        try:
            from qgis.core import QgsProject
            return [l.name() for l in QgsProject.instance().mapLayers().values()]
        except Exception:
            return []

    def _on_auto_suggest_requested(self, prefix: str, suffix: str, cursor_pos: int) -> None:
        if self._suggest_in_flight or self.agent is None:
            return
        self._suggest_in_flight = True
        self._set_ai_status("● AI suggesting…")
        worker = _GeeLlmWorker(
            self.agent,
            mode="suggest",
            prompt="",
            bounds=self._capture_canvas_bounds(),
            layer_names=self._capture_layer_names(),
            cursor_prefix=prefix,
            cursor_suffix=suffix,
            cursor_pos=cursor_pos,
        )
        self._start_worker(worker, self._on_llm_finished)

    def ask_ide_ai(self, prompt: str) -> None:
        clean = (prompt or "").strip()
        if not clean:
            return
        recipe = get_recipe_by_slash(clean)
        if recipe is not None:
            self._current_script_path = ""
            self._set_editor_clean(recipe["code"], undoable=True)
            self._error_bar.setVisible(False)
            self._last_error_text = ""
            self._set_script_title(recipe["title"], dirty=False)
            self._ai_history.append({"role": "user", "content": clean})
            self._ai_history.append({"role": "assistant", "content": f"Loaded recipe: {recipe['title']}"})
            self._ai_history = self._ai_history[-12:]
            self._append_console("ok", f"Loaded recipe '{recipe['title']}'. Click ▶ Run to display on canvas.")
            return

        self._ai_busy = True
        self._set_ai_status("● AI editing…")
        self._append_console("info", f"AI prompt: {clean}")
        self._last_edit_prompt = clean
        worker = _GeeLlmWorker(
            self.agent,
            mode="edit",
            prompt=clean,
            bounds=self._capture_canvas_bounds(),
            layer_names=self._capture_layer_names(),
            current_code=self._editor.toPlainText(),
            history=list(self._ai_history),
        )
        self._start_worker(worker, self._on_llm_finished)

    def fix_code_with_ai(self) -> None:
        err = self._last_error_text.strip()
        if not err:
            return
        self._ai_busy = True
        self._fix_ai_btn.setEnabled(False)
        self._fix_ai_btn.setText("Fixing…")
        self._set_ai_status("● AI fixing…")
        self._append_console("info", "Asking AI to fix script error…")
        worker = _GeeLlmWorker(
            self.agent,
            mode="fix",
            prompt="",
            bounds=self._capture_canvas_bounds(),
            layer_names=self._capture_layer_names(),
            current_code=self._editor.toPlainText(),
            error_text=err,
        )
        self._start_worker(worker, self._on_llm_finished)

    def _on_llm_finished(self, mode: str, reply: str, err: str, cursor_pos: int) -> None:
        if mode == "suggest":
            self._suggest_in_flight = False
            if err or not reply:
                self._set_ai_status("")
                return
            full = self._editor.toPlainText()
            safe_pos = max(0, min(cursor_pos, len(full)))
            line_start = full.rfind("\n", 0, safe_pos) + 1
            line_text = full[line_start:safe_pos]
            prev_end = line_start - 1
            prev_line_text = ""
            if prev_end >= 0:
                prev_start = full.rfind("\n", 0, prev_end) + 1
                prev_line_text = full[prev_start:prev_end]
            suggestion = _normalize_ghost_suggestion(reply, line_text, prev_line_text)
            if not suggestion.strip():
                self._set_ai_status("")
                return
            self._editor.set_ghost_text(suggestion, expected_pos=cursor_pos)
            if not self._editor.ghost_text():
                self._set_ai_status("")
            return

        self._ai_busy = False
        self._fix_ai_btn.setEnabled(True)
        self._fix_ai_btn.setText("Fix with AI")
        self._set_ai_status("")

        if err:
            self._append_console("error", f"AI {mode} failed: {err}")
            return
        code = extract_python_code_block(reply)
        if code:
            self._editor.replace_all_undoable(code)
            self._error_bar.setVisible(False)
            self._last_error_text = ""
            if mode == "edit":
                user_p = getattr(self, "_last_edit_prompt", "")
                if user_p:
                    self._ai_history.append({"role": "user", "content": user_p})
                    self._ai_history.append({"role": "assistant", "content": "Updated the Python Earth Engine script in the editor."})
                    self._ai_history = self._ai_history[-12:]
            self._append_console("ok", f"AI updated script ({'fixed errors' if mode == 'fix' else 'applied edit'}). Ctrl+Z to undo.")
        else:
            self._append_console("warn", reply or "AI returned no code block.")

    # ── Runtime & Canvas Actions ───────────────────────────────────────────

    def _capture_canvas_bounds(self) -> Optional[list[float]]:
        if self.iface is None:
            return None
        try:
            from qgis.core import QgsProject
            from aery_plugin.eo_stac import get_canvas_wgs84_bbox
            bbox = get_canvas_wgs84_bbox(self.iface)
            if not bbox:
                return None
            w, s, e, n = bbox
            if (e - w) > 300.0:
                return None
            if len(QgsProject.instance().mapLayers()) == 0:
                # Ignore QGIS startup Null Island ocean extent so Map.getBounds() uses DEFAULT_BOUNDS
                if (
                    abs(w + e) < 0.08
                    and abs(s + n) < 0.08
                    and -2.5 <= w <= -0.5
                    and 0.5 <= e <= 2.5
                    and -2.0 <= s <= -0.5
                    and 0.5 <= n <= 2.0
                ):
                    return None
            return bbox
        except Exception:
            return None

    def _on_gee_project_ready(self, project_path: str) -> None:
        self.on_project_changed(project_path)
        self.project_ready.emit(project_path)

    def on_project_changed(self, project_path: str = "") -> None:
        """Auto-dismiss the GEE guard and dispatch any queued run once a project is saved/loaded."""
        if not _is_project_saved():
            return
        self._project_guard.setVisible(False)
        if self._pending_run_code is not None:
            code = self._pending_run_code
            self._pending_run_code = None
            resolved = project_path
            if not resolved:
                try:
                    from qgis.core import QgsProject
                    resolved = QgsProject.instance().fileName()
                except Exception:
                    resolved = ""
            label = os.path.basename(resolved) if resolved else "saved"
            self._append_console("ok", f"Project ready: {label}")
            self._execute_code_with_ui(code)

    def run_editor_script(self) -> None:
        code = self._editor.toPlainText()
        if not _is_project_saved():
            self._pending_run_code = code
            if self._project_guard.isHidden():
                self._project_guard.reset_for_show()
                self._append_console("warn", "Save or load a QGIS project first (shared across QGIS, Aery, and GEE).")
            return
        self._project_guard.setVisible(False)
        self._execute_code_with_ui(code)

    def _execute_code_with_ui(self, code: str) -> None:
        self._run_btn.setEnabled(False)
        self._run_btn.setText("Running…")
        self._error_bar.setVisible(False)
        self._last_error_text = ""
        worker = _GeeRunWorker(self.runtime, code, self._capture_canvas_bounds())
        self._start_worker(worker, self._on_run_finished)

    def _on_run_finished(self, res: dict[str, Any]) -> None:
        self._run_btn.setEnabled(True)
        self._run_btn.setText("▶ Run")

        for entry in res.get("console") or []:
            self._append_console(entry.get("level", "info"), entry.get("text", ""))

        if not res.get("ok"):
            err = str(res.get("error") or "Execution failed.")
            self._last_error_text = err
            short = err if len(err) <= 120 else err[:117] + "…"
            self._error_summary_lbl.setText(short)
            self._error_bar.setVisible(True)
            self._bottom_tabs.setCurrentIndex(0)
            return

        mount_info: dict[str, Any] = {"mounted_layers": [], "replaced_count": 0, "errors": []}
        if res.get("layers") or res.get("center_action"):
            try:
                mount_info = mount_gee_results_in_qgis(res, iface=self.iface)
            except Exception as exc:
                mount_info["errors"].append(str(exc))

        for name in mount_info.get("mounted_layers") or []:
            self._append_console("ok", f"Mounted live QGIS layer: {name}")
        for err in mount_info.get("errors") or []:
            self._append_console("error", err)
        self._bottom_tabs.setCurrentIndex(0)

    def _append_console(self, level: str, text: str) -> None:
        prefix = {"error": "[ERR] ", "warn": "[WARN] ", "ok": "[OK] "}.get(level, "")
        self._console.appendPlainText(f"{prefix}{text}")

    # ── Canvas Inspector ───────────────────────────────────────────────────

    def _toggle_inspect_tool(self, enabled: bool) -> None:
        canvas = self.iface.mapCanvas() if self.iface is not None and hasattr(self.iface, "mapCanvas") else None
        if enabled:
            if GeeCanvasInspectorTool is None or canvas is None:
                self._inspector_out.setPlainText("Canvas inspector requires an active QGIS map canvas.")
                self._inspect_btn.setChecked(False)
                return
            self._prev_map_tool = canvas.mapTool()
            self._inspect_tool = GeeCanvasInspectorTool(canvas)
            self._inspect_tool.point_picked.connect(self._on_canvas_point_picked)
            canvas.setMapTool(self._inspect_tool)
            self._inspecting = True
            self._bottom_tabs.setCurrentIndex(1)
        else:
            self._restore_map_tool()

    def _restore_map_tool(self) -> None:
        if not self._inspecting:
            return
        self._inspecting = False
        canvas = self.iface.mapCanvas() if self.iface is not None and hasattr(self.iface, "mapCanvas") else None
        if canvas is not None and self._prev_map_tool is not None:
            try:
                canvas.setMapTool(self._prev_map_tool)
            except Exception:
                pass
        self._prev_map_tool = None
        self._inspect_tool = None

    def _inspect_map_center(self) -> None:
        bounds = self._capture_canvas_bounds()
        if not bounds:
            self._inspector_out.setPlainText("No active QGIS canvas extent available.")
            return
        lon = (bounds[0] + bounds[2]) / 2.0
        lat = (bounds[1] + bounds[3]) / 2.0
        self._on_canvas_point_picked(lon, lat)

    def _on_canvas_point_picked(self, lon: float, lat: float) -> None:
        import json as _json
        self._inspector_out.setPlainText(f"Sampling ({lon:.5f}, {lat:.5f})…")
        self._bottom_tabs.setCurrentIndex(1)
        worker = _GeeInspectWorker(self.runtime, lon, lat)
        self._start_worker(worker, lambda res: self._inspector_out.setPlainText(_json.dumps(res, indent=2)))

    # ── Batch Export Tasks ─────────────────────────────────────────────────

    def _is_ee_session_active(self) -> bool:
        if self.runtime._ee_override is not None:
            return True
        try:
            import sys
            ee_mod = sys.modules.get("ee")
            if ee_mod is None:
                return False
            data_mod = getattr(ee_mod, "data", None)
            return bool(getattr(data_mod, "_credentials", None))
        except Exception:
            return False

    def _on_bottom_tab_changed(self, idx: int) -> None:
        if idx == 2 and not self._tasks_loaded_once and not self._tasks_in_flight:
            if self._is_ee_session_active():
                self.refresh_tasks()

    def refresh_tasks(self) -> None:
        if self._tasks_in_flight:
            return
        self._tasks_in_flight = True
        self._tasks_refresh_btn.setEnabled(False)
        self._tasks_status_lbl.setText("Loading tasks…")
        worker = _GeeTasksWorker(self.runtime, action="list")
        self._start_worker(worker, self._on_tasks_finished)

    def cancel_task(self, task_id: str) -> None:
        tid = str(task_id or "").strip()
        if not tid or self._tasks_in_flight:
            return
        self._tasks_in_flight = True
        self._tasks_refresh_btn.setEnabled(False)
        self._tasks_status_lbl.setText(f"Cancelling {tid}…")
        worker = _GeeTasksWorker(self.runtime, action="cancel", task_id=tid)
        self._start_worker(worker, self._on_tasks_finished)

    def _on_tasks_finished(self, action: str, res: dict[str, Any]) -> None:
        self._tasks_in_flight = False
        self._tasks_refresh_btn.setEnabled(True)
        if action == "cancel":
            if res.get("ok"):
                self._append_console("ok", str(res.get("message") or "Task cancelled."))
                self.refresh_tasks()
            else:
                err = str(res.get("error") or "Failed to cancel task.")
                self._tasks_status_lbl.setText(err)
                self._append_console("error", err)
            return
        self._tasks_loaded_once = True
        self._render_tasks(res)

    def _render_tasks(self, res: dict[str, Any]) -> None:
        while self._tasks_layout.count() > 0:
            item = self._tasks_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        if not res.get("ok"):
            err = str(res.get("error") or "Could not load tasks.")
            self._tasks_status_lbl.setText(err)
            self._tasks_layout.addStretch()
            return

        tasks = list(res.get("tasks") or [])
        if not tasks:
            self._tasks_status_lbl.setText("No Earth Engine export tasks found.")
            self._tasks_layout.addStretch()
            return

        active_states = {"READY", "RUNNING", "SUBMITTED", "UNSUBMITTED"}
        badge_styles = {
            "RUNNING": (ACCENT_SOFT, ACCENT, ACCENT_SOFT_BORDER),
            "READY": ("#fef3c7", "#92400e", "#fcd34d"),
            "SUBMITTED": ("#fef3c7", "#92400e", "#fcd34d"),
            "UNSUBMITTED": ("#fef3c7", "#92400e", "#fcd34d"),
            "COMPLETED": ("#dcfce7", "#166534", "#86efac"),
            "FAILED": (ERROR_BG, ERROR, ERROR_BORDER),
            "CANCELLED": (BG_INPUT, TEXT_DIM, BORDER),
            "CANCEL_REQUESTED": (BG_INPUT, TEXT_DIM, BORDER),
        }

        active_count = 0
        for task in tasks:
            tid = str(task.get("id") or "")
            desc = str(task.get("description") or tid or "Untitled export")
            state = str(task.get("state") or "UNKNOWN").upper()
            ttype = str(task.get("task_type") or "").strip()
            is_active = state in active_states
            if is_active:
                active_count += 1

            row = QFrame()
            row.setObjectName("GeeTaskRow")
            row.setMinimumWidth(0)
            row.setStyleSheet(
                f"QFrame#GeeTaskRow {{ background:{BG_CARD}; border:1px solid {BORDER}; border-radius:5px; }}"
            )
            rl = QHBoxLayout(row)
            rl.setContentsMargins(6, 4, 5, 4)
            rl.setSpacing(5)

            bg_c, fg_c, br_c = badge_styles.get(state, (BG_INPUT, TEXT_DIM, BORDER))
            badge = QLabel(state[:9])
            badge.setFixedHeight(17)
            badge.setStyleSheet(
                f"background:{bg_c}; color:{fg_c}; border:1px solid {br_c}; border-radius:4px; "
                f"padding:0 5px; font-family:{FONT_MONO}; font-size:8.5px; font-weight:700;"
            )
            rl.addWidget(badge)

            name_lbl = QLabel(desc)
            name_lbl.setMinimumWidth(0)
            name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            tip = f"{desc} · {tid}" + (f" ({ttype})" if ttype else "")
            name_lbl.setToolTip(tip)
            name_lbl.setStyleSheet(
                f"color:{TEXT_MAIN}; font-family:{FONT_SANS}; font-size:10.5px; font-weight:600; "
                f"border:none; background:transparent;"
            )
            rl.addWidget(name_lbl, 1)

            if is_active and tid:
                cancel_btn = QPushButton("Cancel")
                cancel_btn.setFixedHeight(20)
                cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                cancel_btn.setStyleSheet(
                    f"QPushButton {{ background:{ERROR_BG}; color:{ERROR}; border:1px solid {ERROR_BORDER}; "
                    f"border-radius:4px; padding:0 6px; font-size:9.5px; font-weight:600; }}"
                    f"QPushButton:hover {{ background:{ERROR}; color:#ffffff; }}"
                )
                cancel_btn.clicked.connect(lambda _checked=False, t=tid: self.cancel_task(t))
                rl.addWidget(cancel_btn)

            self._tasks_layout.addWidget(row)

        self._tasks_layout.addStretch()
        total = len(tasks)
        self._tasks_status_lbl.setText(f"{total} task{'s' if total != 1 else ''} ({active_count} active)")

    # ── Thread Management & Cleanup ────────────────────────────────────────

    def _start_worker(self, worker: QObject, on_done: Any) -> None:
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)

        def _cleanup_entry(*_args) -> None:
            thread.quit()
            self._threads = [(t, w) for (t, w) in self._threads if t is not thread]

        worker.finished.connect(on_done)
        worker.finished.connect(_cleanup_entry)
        self._threads.append((thread, worker))
        thread.start()

    def cleanup(self) -> None:
        self._restore_map_tool()
        for t, _w in list(self._threads):
            try:
                t.quit()
                t.wait(1000)
            except Exception:
                pass
        self._threads.clear()
