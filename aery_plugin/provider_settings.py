"""Modern, advanced, enterprise-grade Aery AI Settings Dialog.

Matches native QGIS / Aerynel Workstation aesthetic:
- Compact, high-finish UI styling (460x440 for Settings)
- Direct browser launch via QDesktopServices & xdg-open & webbrowser fallback
- Clean enterprise account status card with token metadata and disconnect confirmation
- Aery SVG logo header
- Model Selection (Curated free models)
"""

import json
import os
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from typing import Optional

from PyQt6.QtCore import QByteArray, QEvent, QPoint, QRectF, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QGuiApplication, QIcon, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QAbstractButton,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import oauth_helper

# ── Aerynel "signal" warm-stone light palette (matches hud_capsule.py) ───────
BG_DARK      = "#faf8f5"   # content pane (matches hud_capsule.BG_BACKGROUND)
BG_PANEL     = "#eeeae2"   # left sidebar (matches hud_capsule.BG_SURFACE)
BG_CARD      = "#ffffff"   # raised cards & selected sidebar pill
BG_INPUT     = "#ffffff"   # inputs & combo boxes
BG_INNER     = "#f5f2ec"   # nested inner cards, keycap badges, ghost button base
BORDER       = "#d5cfc4"   # hairline stone border
BORDER_LIGHT = "#bfb8aa"   # stronger border for buttons/hover
ACCENT       = "#19868f"   # Aery teal
ACCENT_HOVER = "#14727a"
ACCENT_FG    = "#f8fafc"   # crisp white text on primary teal buttons
TEXT_PRIMARY = "#101520"
TEXT_MUTED   = "#4b5363"
TEXT_DIM     = "#6b7280"
SUCCESS      = "#137250"
DANGER       = "#dc2626"
DANGER_HOVER = "#b91c1c"

# Crisp 16×16 Lucide-style inline SVG icon bodies (stroke-only, zero external deps)
_NAV_ICONS: dict[str, str] = {
    "ai": '<path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9Z"/>'
          '<path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9Z"/>',
    "profile": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/>'
               '<path d="M14 2v6h6"/><path d="M8 13h8"/><path d="M8 17h6"/>',
    "gee": '<circle cx="12" cy="12" r="9"/><path d="M3.6 9h16.8"/><path d="M3.6 15h16.8"/>'
           '<path d="M12 3a14 14 0 0 0 0 18"/><path d="M12 3a14 14 0 0 1 0 18"/>',
    "workflow": '<path d="M12 3l7 3v6c0 4.5-3 7.8-7 9-4-1.2-7-4.5-7-9V6Z"/>'
                '<path d="M9 12l2 2 4-4"/>',
    "tools": '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L4 17l3 3 5.3-5.3a4 4 0 0 0 5.4-5.4l-2.4 2.4-2.8-.6-.6-2.8Z"/>',
    "sources": '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/>'
               '<path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
    "shortcuts": '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01"/>'
                 '<path d="M6 13h.01M10 13h.01M14 13h.01M18 13h.01"/><path d="M8 16h8"/>',
}


def _nav_icon(key: str, color: str = TEXT_MUTED, size: int = 16) -> QIcon:
    body = _NAV_ICONS.get(key, "")
    if not body:
        return QIcon()
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        f'{body}</svg>'
    )
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    ren = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    p = QPainter(pix)
    ren.render(p)
    p.end()
    return QIcon(pix)


def _open_url(url_str: str) -> None:
    """Robust URL opener across Linux (Wayland/X11), Windows, and macOS."""
    if not url_str:
        return
    import subprocess
    import sys
    # 1. Try QDesktopServices
    try:
        if QDesktopServices.openUrl(QUrl(url_str)):
            return
    except Exception:
        pass
    # 2. Try xdg-open directly on Linux
    if sys.platform.startswith("linux"):
        try:
            subprocess.Popen(["xdg-open", url_str], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            pass
    # 3. Fallback to Python standard webbrowser
    try:
        webbrowser.open(url_str, new=2)
    except Exception:
        pass


def _svg_pixmap(path: str, size: int) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    if os.path.exists(path):
        ren = QSvgRenderer(path)
        painter = QPainter(pix)
        ren.render(painter)
        painter.end()
    return pix


def _dialog_stylesheet() -> str:
    return f"""
        QDialog {{
            background-color: {BG_DARK};
            color: {TEXT_PRIMARY};
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
        }}
        QLabel {{
            background: transparent;
            color: {TEXT_PRIMARY};
        }}
        QFrame#card {{
            background-color: {BG_CARD};
            border: 1px solid {BORDER};
            border-radius: 10px;
        }}
        QFrame#settingsRow {{
            background: transparent;
            border: none;
        }}
        QFrame#innerCard {{
            background-color: {BG_INNER};
            border: 1px solid {BORDER};
            border-radius: 8px;
        }}
        QComboBox {{
            background-color: {BG_INPUT};
            color: {TEXT_PRIMARY};
            border: 1px solid {BORDER};
            border-radius: 7px;
            padding: 4px 12px;
            font-size: 11.5px;
            font-weight: 500;
        }}
        QComboBox:hover {{
            border-color: {BORDER_LIGHT};
        }}
        QComboBox:focus {{
            border-color: {ACCENT};
        }}
        QScrollBar:vertical {{
            background: transparent;
            width: 7px;
            margin: 2px;
        }}
        QScrollBar::handle:vertical {{
            background: {BORDER_LIGHT};
            border-radius: 3px;
            min-height: 28px;
        }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0px;
        }}
        QComboBox::drop-down {{
            border: none;
            width: 20px;
        }}
        QComboBox QAbstractItemView {{
            background-color: {BG_CARD};
            color: {TEXT_PRIMARY};
            border: 1px solid {BORDER};
            selection-background-color: {BG_PANEL};
            selection-color: {ACCENT};
            padding: 4px;
        }}
    """


class _DeviceFlowDialog(QDialog):
    """Refined OAuth Device Authorization Dialog with instant feedback & responsive polling."""

    def __init__(self, pid: str = "kilo", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._pid = pid
        self._user_code = ""
        self._verification_url = "https://app.kilo.ai/device-auth"
        self._cancelled = False
        
        self.setWindowTitle("Authorize Kilo AI Assistant")
        self.setFixedSize(420, 340)
        self.setModal(True)
        self.setStyleSheet(_dialog_stylesheet())

        self._build_ui()
        threading.Thread(target=self._start_flow, daemon=True).start()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)

        icon_lbl = QLabel()
        svg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "icons", "aery.svg")
        icon_lbl.setPixmap(_svg_pixmap(svg_path, 30))
        icon_lbl.setFixedSize(30, 30)
        header.addWidget(icon_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        title = QLabel("Device Authorization")
        title.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {TEXT_PRIMARY};")
        subtitle = QLabel("Confirm sign-in to activate Kilo AI models")
        subtitle.setStyleSheet(f"font-size: 11px; color: {TEXT_MUTED};")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col)
        header.addStretch()

        root.addLayout(header)

        self._status_box = QFrame()
        self._status_box.setObjectName("card")
        status_lay = QVBoxLayout(self._status_box)
        status_lay.setContentsMargins(12, 12, 12, 12)
        status_lay.setSpacing(8)

        inst_label = QLabel("Copy verification code and confirm in the browser tab:")
        inst_label.setStyleSheet(f"font-size: 11px; color: {TEXT_MUTED};")
        status_lay.addWidget(inst_label)

        code_box = QHBoxLayout()
        code_box.setSpacing(6)

        self._code_display = QLabel("REQUESTING…")
        self._code_display.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._code_display.setFixedHeight(38)
        self._code_display.setStyleSheet(
            f"font-family: 'SF Mono', Consolas, Menlo, monospace; font-size: 16px; font-weight: 700;"
            f" color: {ACCENT}; background: {BG_INPUT}; border: 1px dashed {ACCENT}; border-radius: 6px;"
            f" letter-spacing: 0.12em;"
        )
        code_box.addWidget(self._code_display, 1)

        self._copy_btn = QPushButton("Copy")
        self._copy_btn.setFixedSize(60, 38)
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setStyleSheet(
            f"QPushButton {{ background: {BG_CARD}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER};"
            f" border-radius: 6px; font-size: 11px; font-weight: 600; }}"
            f" QPushButton:hover {{ background: {BORDER}; color: {ACCENT}; }}"
        )
        self._copy_btn.clicked.connect(self._copy_code)
        code_box.addWidget(self._copy_btn)

        status_lay.addLayout(code_box)

        self._poll_status = QLabel("⏳ Waiting for confirmation in browser...")
        self._poll_status.setStyleSheet(f"font-size: 10px; color: {TEXT_DIM};")
        status_lay.addWidget(self._poll_status)

        root.addWidget(self._status_box)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._open_browser_btn = QPushButton("Open Browser")
        self._open_browser_btn.setFixedHeight(30)
        self._open_browser_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_browser_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER};"
            f" border-radius: 6px; font-size: 11px; font-weight: 600; padding: 0 10px;"
            f" text-align: center; }}"
            f" QPushButton:hover {{ background: {BG_CARD}; color: {TEXT_PRIMARY}; border-color: {TEXT_DIM}; }}"
        )
        self._open_browser_btn.clicked.connect(self._open_browser)
        btn_row.addWidget(self._open_browser_btn)

        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setFixedHeight(30)
        cancel_btn.setFixedWidth(70)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER};"
            f" border-radius: 6px; font-size: 11px; font-weight: 600; }}"
            f" QPushButton:hover {{ background: {BG_CARD}; color: {DANGER}; border-color: {DANGER}; }}"
        )
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        root.addLayout(btn_row)

    def _copy_code(self) -> None:
        if self._user_code:
            cb = QGuiApplication.clipboard()
            if cb:
                cb.setText(self._user_code)
                self._copy_btn.setText("Copied!")
                self._copy_btn.setStyleSheet(
                    f"QPushButton {{ background: {SUCCESS}; color: {ACCENT_FG}; border: none;"
                    f" border-radius: 6px; font-size: 11px; font-weight: 700; }}"
                )
                QTimer.singleShot(1800, lambda: self._copy_btn.setText("Copy"))

    def _open_browser(self) -> None:
        if self._verification_url:
            _open_url(self._verification_url)

    def reject(self) -> None:
        self._cancelled = True
        super().reject()

    def _start_flow(self) -> None:
        cfg = oauth_helper.OAUTH_CONFIGS.get(self._pid, {})
        auth_url = cfg.get("auth_url", "https://api.kilo.ai/api/device-auth/codes")
        token_url = cfg.get("token_url", "https://api.kilo.ai/api/device-auth/codes")

        try:
            req = urllib.request.Request(
                auth_url,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
        except Exception as e:
            if not self._cancelled:
                QTimer.singleShot(0, lambda: self._on_error(f"Failed to request device code: {e}"))
            return

        self._user_code = data.get("code", "")
        self._verification_url = data.get("verificationUrl", "https://app.kilo.ai/device-auth")

        def update_ui():
            self._code_display.setText(self._user_code)
            self._copy_code()
            self._open_browser()

        QTimer.singleShot(0, update_ui)

        poll_endpoint = f"{token_url}/{urllib.parse.quote(self._user_code)}"
        deadline = time.time() + 180

        while time.time() < deadline and not self._cancelled:
            time.sleep(1.5)
            if self._cancelled:
                break

            poll_req = urllib.request.Request(
                poll_endpoint,
                headers={"Accept": "application/json"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(poll_req, timeout=8) as resp:
                    if resp.status == 202:
                        continue
                    token_data = json.loads(resp.read().decode())
                    if token_data.get("status") == "approved" and token_data.get("token"):
                        from aery_plugin.vault import get_vault
                        vault = get_vault("auth")
                        vault.set_oauth_tokens(
                            self._pid,
                            token_data["token"],
                            "",
                            int(time.time() * 1000) + 31536000 * 1000,
                        )
                        if not oauth_helper.get_active_provider():
                            models = oauth_helper._oauth_models(self._pid)
                            oauth_helper.set_active_provider(self._pid, models[0][0] if models else "")
                        
                        if not self._cancelled:
                            QTimer.singleShot(0, self.accept)
                        return
                    elif token_data.get("status") == "rejected":
                        if not self._cancelled:
                            QTimer.singleShot(0, lambda: self._on_error("Authorization declined by user."))
                        return
                    elif token_data.get("status") == "expired":
                        if not self._cancelled:
                            QTimer.singleShot(0, lambda: self._on_error("Code expired. Please try again."))
                        return
            except urllib.error.HTTPError as e:
                if e.code == 202:
                    continue
            except Exception:
                pass

        if not self._cancelled:
            QTimer.singleShot(0, lambda: self._on_error("Authorization timed out. Please try again."))

    def _on_error(self, msg: str) -> None:
        QMessageBox.critical(self, "Authorization Error", msg)
        self.reject()


class SessionSwitcherDialog(QDialog):
    """Compact dialog to switch between conversation sessions or create a new session."""

    session_switched = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Conversation Sessions")
        self.setFixedSize(420, 460)
        self.setModal(True)
        self.setStyleSheet(_dialog_stylesheet())
        self._agent = getattr(parent, "agent", None)
        self._project_dir = None

        self._build_ui()
        self._resolve_project_dir()
        self._populate_sessions()

    def _resolve_project_dir(self) -> None:
        """Resolve the current QGIS project directory (sessions are per-project)."""
        try:
            from qgis.core import QgsProject
            path = QgsProject.instance().fileName()
            if path:
                import os
                self._project_dir = os.path.dirname(path)
        except Exception:
            self._project_dir = None
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        hdr = QHBoxLayout()
        icon_lbl = QLabel("💬")
        icon_lbl.setFixedSize(28, 28)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet(f"background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 6px; font-size: 14px;")
        hdr.addWidget(icon_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        t = QLabel("Conversation Sessions")
        t.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {TEXT_PRIMARY};")
        s = QLabel("Switch between active workspaces")
        s.setStyleSheet(f"font-size: 10px; color: {TEXT_MUTED};")
        title_col.addWidget(t)
        title_col.addWidget(s)
        hdr.addLayout(title_col)
        hdr.addStretch()

        root.addLayout(hdr)

        new_btn = QPushButton("+ Start New Session")
        new_btn.setFixedHeight(30)
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(
            f"QPushButton {{ background: {ACCENT}; color: {ACCENT_FG}; border: none;"
            f" border-radius: 6px; font-size: 11px; font-weight: 700; }}"
            f" QPushButton:hover {{ background: {ACCENT_HOVER}; }}"
        )
        new_btn.clicked.connect(self._create_new_session)
        root.addWidget(new_btn)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"QScrollArea {{ background: transparent; border: 1px solid {BORDER}; border-radius: 6px; }}")

        self._list_container = QWidget()
        self._list_lay = QVBoxLayout(self._list_container)
        self._list_lay.setContentsMargins(6, 6, 6, 6)
        self._list_lay.setSpacing(4)
        scroll.setWidget(self._list_container)

        root.addWidget(scroll, 1)

        close_btn = QPushButton("Close")
        close_btn.setFixedHeight(26)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER};"
            f" border-radius: 4px; font-size: 11px; }}"
            f" QPushButton:hover {{ background: {BG_CARD}; color: {TEXT_PRIMARY}; }}"
        )
        close_btn.clicked.connect(self.accept)
        root.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignRight)

    def _populate_sessions(self) -> None:
        while self._list_lay.count():
            item = self._list_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not self._project_dir:
            lbl = QLabel(
                "No saved project.\n\nSave your QGIS project first — sessions are stored "
                "per project in its .aery/ folder."
            )
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 10px; padding: 8px;")
            self._list_lay.addWidget(lbl)
            self._list_lay.addStretch()
            return

        try:
            from aery_plugin.session import list_sessions
            sessions = list_sessions(self._project_dir)
        except Exception:
            sessions = []

        # Active session id comes from the agent when available
        active_id = None
        agent = self._agent
        if agent is not None:
            active_id = getattr(agent, "_session_id", None)

        if not sessions:
            lbl = QLabel("No sessions yet for this project.\n\nStart chatting and sessions are saved automatically.")
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 10px; padding: 8px;")
            self._list_lay.addWidget(lbl)
            self._list_lay.addStretch()
            return

        for s in sessions:
            s_id = s.get("session_id", "")
            is_active = (s_id == active_id)

            row = QFrame()
            row.setObjectName("innerCard" if is_active else "card")
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(8, 6, 8, 6)
            row_lay.setSpacing(6)

            dot = QLabel("●" if is_active else "○")
            dot.setStyleSheet(f"color: {SUCCESS if is_active else TEXT_DIM}; font-size: 11px;")
            row_lay.addWidget(dot)

            info_col = QVBoxLayout()
            info_col.setSpacing(1)
            created_str = time.strftime("%b %d, %H:%M", time.localtime(s.get("timestamp", 0)))
            first_prompt = (s.get("first_prompt") or "").strip()
            if not first_prompt:
                first_prompt = "(empty session)"
            name = QLabel(first_prompt[:60])
            name.setStyleSheet(f"font-size: 11px; font-weight: {700 if is_active else 500}; color: {ACCENT if is_active else TEXT_PRIMARY};")
            meta = QLabel(f"{s_id[:8]} • {created_str} • {s.get('message_count', 0)} msgs")
            meta.setStyleSheet(f"font-size: 9px; color: {TEXT_DIM};")
            info_col.addWidget(name)
            info_col.addWidget(meta)
            row_lay.addLayout(info_col, 1)

            if not is_active:
                resume_btn = QPushButton("Resume")
                resume_btn.setFixedHeight(22)
                resume_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                resume_btn.setStyleSheet(
                    f"QPushButton {{ background: {BG_PANEL}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER};"
                    f" border-radius: 4px; font-size: 10px; font-weight: 600; padding: 0 6px; }}"
                    f" QPushButton:hover {{ background: {ACCENT}; color: {ACCENT_FG}; border: none; }}"
                )
                resume_btn.clicked.connect(lambda _, sid=s_id: self._switch_to_session(sid))
                row_lay.addWidget(resume_btn)
            delete_btn = QPushButton("Delete")
            delete_btn.setFixedHeight(22)
            delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            delete_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER};"
                f" border-radius: 4px; font-size: 10px; font-weight: 600; padding: 0 6px; }}"
                f" QPushButton:hover {{ background: rgba(220, 38, 38, 0.12); color: {DANGER}; border-color: {DANGER}; }}"
            )
            delete_btn.clicked.connect(lambda _, sid=s_id: self._delete_session(sid))
            row_lay.addWidget(delete_btn)
            self._list_lay.addWidget(row)

        self._list_lay.addStretch()

    def _switch_to_session(self, session_id: str) -> None:
        """Resume the selected session via the agent's persistent session store."""
        agent = self._agent
        if agent is None or not self._project_dir:
            QMessageBox.warning(self, "Error", "Agent or project directory unavailable.")
            return
        try:
            agent.resume_session(self._project_dir, session_id)
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not resume session: {e}")
            return
        self.session_switched.emit(session_id)
        self.accept()

    def _delete_session(self, session_id: str) -> None:
        """Delete a saved session after user confirmation and refresh the list."""
        if not self._project_dir:
            QMessageBox.warning(self, "Error", "Project directory unavailable.")
            return

        reply = QMessageBox.question(
            self,
            "Delete Session",
            "Are you sure you want to delete this conversation session? "
            "This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            from aery_plugin.session import delete_session
            deleted = delete_session(self._project_dir, session_id)
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not delete session: {e}")
            return

        if not deleted:
            QMessageBox.warning(self, "Error", "Could not delete session: file not found.")
            return

        # If the deleted session is the active one, start a fresh session so the
        # agent does not keep pointing at a removed conversation.
        agent = self._agent
        if agent is not None and getattr(agent, "_session_id", None) == session_id:
            try:
                agent.start_session(self._project_dir)
                self.session_switched.emit(agent._session_id)
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Could not start a new session: {e}")

        self._populate_sessions()

    def _create_new_session(self) -> None:
        """Start a fresh persisted session for this project."""
        agent = self._agent
        if agent is None or not self._project_dir:
            QMessageBox.warning(self, "Error", "Agent or project directory unavailable.")
            return
        try:
            agent.start_session(self._project_dir)
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not create session: {e}")
            return
        self.session_switched.emit(agent._session_id)
        self.accept()



class _ToggleSwitch(QAbstractButton):
    """Crisp 40x22 rounded toggle switch for boolean settings."""

    def __init__(self, checked: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(bool(checked))
        self.setFixedSize(40, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        track = QColor(ACCENT) if self.isChecked() else QColor(BORDER)
        if not self.isEnabled():
            track.setAlphaF(0.45)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(r, r.height() / 2.0, r.height() / 2.0)
        d = r.height() - 6.0
        x = (r.right() - d - 3.0) if self.isChecked() else (r.left() + 3.0)
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QRectF(x, r.top() + 3.0, d, d))
        p.end()


class _DialogDropdown(QWidget):
    """In-window Wayland-proof dropdown menu with explicit light palette and QComboBox-compatible API."""

    currentIndexChanged = pyqtSignal(int)
    _active_open: Optional["_DialogDropdown"] = None

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._items: list[tuple[str, object]] = []
        self._current_index: int = -1
        self._popup: Optional[QFrame] = None
        self._installed_win: Optional[QWidget] = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._btn = QPushButton("")
        self._btn.setObjectName("AeryDialogDropdownBtn")
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setFixedHeight(32)
        self._btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._btn.clicked.connect(self._toggle_popup)
        lay.addWidget(self._btn, 1)

        btn_lay = QHBoxLayout(self._btn)
        btn_lay.setContentsMargins(12, 0, 10, 0)
        btn_lay.setSpacing(6)
        self._label = QLabel("")
        self._label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._label.setStyleSheet(
            f"color:{TEXT_PRIMARY}; background:transparent; border:none; "
            "font-size:11.5px; font-weight:500;"
        )
        self._arrow = QLabel("▾")
        self._arrow.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._arrow.setStyleSheet(
            f"color:{TEXT_MUTED}; background:transparent; border:none; font-size:11px;"
        )
        btn_lay.addWidget(self._label, 1)
        btn_lay.addWidget(self._arrow, 0)

        self._apply_btn_style(opened=False)

    @classmethod
    def close_active(cls) -> None:
        if cls._active_open is not None:
            cls._active_open.hidePopup()

    def _apply_btn_style(self, opened: bool = False) -> None:
        bdr = ACCENT if opened else BORDER
        self._btn.setStyleSheet(
            f"QPushButton#AeryDialogDropdownBtn {{ background:{BG_INPUT}; color:{TEXT_PRIMARY}; "
            f"border:1px solid {bdr}; border-radius:7px; text-align:left; padding:0; }}"
            f"QPushButton#AeryDialogDropdownBtn:hover {{ border-color:{ACCENT if opened else BORDER_LIGHT}; }}"
        )

    def _sync_label(self) -> None:
        if 0 <= self._current_index < len(self._items):
            txt = self._items[self._current_index][0]
            fm = self._label.fontMetrics()
            avail = max(40, self.width() - 40) if self.width() > 60 else 420
            self._label.setText(fm.elidedText(txt, Qt.TextElideMode.ElideRight, avail))
            self._btn.setToolTip(txt)
        else:
            self._label.setText("")
            self._btn.setToolTip("")

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_label()

    def hideEvent(self, event) -> None:
        self.hidePopup()
        super().hideEvent(event)

    def setFixedHeight(self, h: int) -> None:
        super().setFixedHeight(h)
        self._btn.setFixedHeight(h)

    def setSizeAdjustPolicy(self, *_args, **_kwargs) -> None:
        pass

    def setMinimumContentsLength(self, *_args, **_kwargs) -> None:
        pass

    def addItem(self, text: str, userData=None) -> None:
        self._items.append((str(text), userData))
        if self._current_index < 0:
            self._current_index = 0
            self._sync_label()
            if not self.signalsBlocked():
                self.currentIndexChanged.emit(0)

    def clear(self) -> None:
        self.hidePopup()
        self._items.clear()
        self._current_index = -1
        self._sync_label()

    def count(self) -> int:
        return len(self._items)

    def currentIndex(self) -> int:
        return self._current_index

    def setCurrentIndex(self, index: int) -> None:
        idx = int(index)
        if not (0 <= idx < len(self._items)):
            return
        changed = (idx != self._current_index)
        self._current_index = idx
        self._sync_label()
        if changed and not self.signalsBlocked():
            self.currentIndexChanged.emit(idx)

    def currentData(self):
        return self.itemData(self._current_index)

    def currentText(self) -> str:
        return self.itemText(self._current_index)

    def itemData(self, index: int):
        if 0 <= index < len(self._items):
            return self._items[index][1]
        return None

    def itemText(self, index: int) -> str:
        if 0 <= index < len(self._items):
            return self._items[index][0]
        return ""

    def findData(self, data) -> int:
        for i, (_t, d) in enumerate(self._items):
            if d == data:
                return i
        return -1

    def isPopupVisible(self) -> bool:
        return self._popup is not None and self._popup.isVisible()

    def _toggle_popup(self) -> None:
        if self.isPopupVisible():
            self.hidePopup()
        else:
            self.showPopup()

    def showPopup(self) -> None:
        if not self._items:
            return
        if _DialogDropdown._active_open is not None and _DialogDropdown._active_open is not self:
            _DialogDropdown._active_open.hidePopup()
        self.hidePopup()
        win = self.window()
        if win is None or win is self:
            return

        popup = QFrame(win)
        popup.setObjectName("AeryDialogDropdownMenu")
        popup.setAutoFillBackground(True)
        popup.setStyleSheet(
            f"#AeryDialogDropdownMenu {{ background:{BG_CARD}; border:1px solid {BORDER_LIGHT}; border-radius:8px; }}"
        )
        p_lay = QVBoxLayout(popup)
        p_lay.setContentsMargins(4, 4, 4, 4)
        p_lay.setSpacing(0)

        scroll = QScrollArea(popup)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(f"QScrollArea {{ background:{BG_CARD}; border:none; }}")

        host = QWidget()
        host.setAutoFillBackground(True)
        host.setStyleSheet(f"background:{BG_CARD};")
        h_lay = QVBoxLayout(host)
        h_lay.setContentsMargins(0, 0, 0, 0)
        h_lay.setSpacing(2)

        for i, (text, data) in enumerate(self._items):
            is_sel = (i == self._current_index)
            opt = QPushButton(f"✓  {text}" if is_sel else text)
            opt.setObjectName("AeryDropdownOption")
            opt.setProperty("option_index", i)
            opt.setProperty("option_data", data)
            opt.setToolTip(text)
            opt.setFixedHeight(28)
            opt.setCursor(Qt.CursorShape.PointingHandCursor)
            if is_sel:
                opt.setStyleSheet(
                    f"QPushButton {{ background:{BG_PANEL}; color:{ACCENT}; border:none; "
                    "border-radius:6px; padding:0 10px; text-align:left; font-size:11.5px; font-weight:700; }"
                )
            else:
                opt.setStyleSheet(
                    f"QPushButton {{ background:{BG_CARD}; color:{TEXT_PRIMARY}; border:none; "
                    "border-radius:6px; padding:0 10px; text-align:left; font-size:11.5px; font-weight:500; }}"
                    f"QPushButton:hover {{ background:{BG_INNER}; color:{ACCENT}; }}"
                )
            opt.clicked.connect(lambda _c=False, _idx=i: self._on_option_clicked(_idx))
            h_lay.addWidget(opt)

        h_lay.addStretch(1)
        scroll.setWidget(host)
        p_lay.addWidget(scroll)

        win_w = max(240, win.width())
        win_h = max(200, win.height())
        popup_w = min(max(self.width(), 220), max(120, win_w - 16))
        popup_h = min(220, len(self._items) * 30 + 12)
        origin = self.mapTo(win, QPoint(0, 0))
        x = max(8, min(origin.x(), win_w - popup_w - 8))
        y = origin.y() + self.height() + 4
        if y + popup_h > win_h - 8 and origin.y() - popup_h - 4 >= 8:
            y = origin.y() - popup_h - 4
        elif y + popup_h > win_h - 8:
            y = max(8, win_h - popup_h - 8)

        popup.setGeometry(x, y, popup_w, popup_h)
        popup.raise_()
        popup.show()

        self._popup = popup
        self._installed_win = win
        win.installEventFilter(self)
        _DialogDropdown._active_open = self
        self._apply_btn_style(opened=True)

    def _on_option_clicked(self, idx: int) -> None:
        self.hidePopup()
        self.setCurrentIndex(idx)

    def hidePopup(self) -> None:
        if self._installed_win is not None:
            try:
                self._installed_win.removeEventFilter(self)
            except Exception:
                pass
            self._installed_win = None
        if self._popup is not None:
            try:
                self._popup.hide()
                self._popup.setParent(None)
                self._popup.deleteLater()
            except Exception:
                pass
            self._popup = None
        if _DialogDropdown._active_open is self:
            _DialogDropdown._active_open = None
        self._apply_btn_style(opened=False)

    def eventFilter(self, obj, event) -> bool:
        if self._popup is None or obj is not self._installed_win:
            return False
        etype = event.type()
        if etype in (QEvent.Type.Resize, QEvent.Type.Hide):
            self.hidePopup()
            return False
        if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.hidePopup()
            return True
        if etype == QEvent.Type.MouseButtonPress:
            gp = event.position().toPoint() if hasattr(event, "position") else event.pos()
            trig_top_left = self.mapTo(self._installed_win, QPoint(0, 0))
            trig_rect = self.rect().translated(trig_top_left)
            if not self._popup.geometry().contains(gp) and not trig_rect.contains(gp):
                self.hidePopup()
        return False


class _SettingRow(QFrame):
    """Label + optional note on the left, control widget on the right."""

    def __init__(self, title: str, note: str = "", control: Optional[QWidget] = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("settingsRow")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(14)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        t = QLabel(title)
        t.setStyleSheet(f"font-size:12.5px; font-weight:600; color:{TEXT_PRIMARY}; background:transparent;")
        text_col.addWidget(t)
        if note:
            n = QLabel(note)
            n.setWordWrap(True)
            n.setMinimumWidth(0)
            n.setStyleSheet(f"font-size:11px; color:{TEXT_MUTED}; background:transparent;")
            text_col.addWidget(n)
        lay.addLayout(text_col, 1)
        if control is not None:
            lay.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)


class _SettingGroup(QFrame):
    """Rounded matte card grouping related setting rows with hairline dividers."""

    def __init__(self, heading: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(0, 2, 0, 4)
        self._outer.setSpacing(0)
        self._has_rows = False
        if heading:
            h = QLabel(heading)
            h.setStyleSheet(
                f"font-size:12.5px; font-weight:600; color:{TEXT_PRIMARY}; "
                f"padding:14px 16px 4px 16px; background:transparent;"
            )
            self._outer.addWidget(h)

    def add_row(self, row: QWidget) -> None:
        if self._has_rows:
            div = QFrame()
            div.setFixedHeight(1)
            div.setStyleSheet(f"background:{BORDER}; border:none; margin:0 16px;")
            self._outer.addWidget(div)
        self._outer.addWidget(row)
        self._has_rows = True

    def add_content(self, widget: QWidget, margins: tuple[int, int, int, int] = (16, 10, 16, 14)) -> None:
        wrap = QWidget()
        wrap.setMinimumWidth(0)
        wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        wrap.setStyleSheet("background:transparent;")
        wl = QVBoxLayout(wrap)
        wl.setContentsMargins(*margins)
        wl.setSpacing(8)
        wl.addWidget(widget)
        self._outer.addWidget(wrap)
        self._has_rows = True


class _SettingsPage(QWidget):
    """Scrollable right-hand page with title, subtitle, and grouped matte cards."""

    def __init__(self, title: str, subtitle: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(f"QScrollArea {{ background:{BG_DARK}; border:none; }}")

        host = QWidget()
        host.setMinimumWidth(0)
        host.setStyleSheet(f"background:{BG_DARK};")
        self.body = QVBoxLayout(host)
        self.body.setContentsMargins(28, 24, 28, 24)
        self.body.setSpacing(14)

        t = QLabel(title)
        t.setStyleSheet(f"font-size:18px; font-weight:700; color:{TEXT_PRIMARY}; background:transparent;")
        self.body.addWidget(t)
        if subtitle:
            s = QLabel(subtitle)
            s.setWordWrap(True)
            s.setMinimumWidth(0)
            s.setStyleSheet(f"font-size:11.5px; color:{TEXT_MUTED}; background:transparent; margin-bottom:2px;")
            self.body.addWidget(s)

        scroll.setWidget(host)
        outer.addWidget(scroll, 1)

    def finish(self) -> None:
        self.body.addStretch(1)


class _TabCompatAdapter:
    """Backward-compatibility wrapper presenting core sidebar pages as a 3-tab interface."""

    def __init__(self, dialog: "AerySettingsDialog"):
        self._dlg = dialog

    def count(self) -> int:
        return 3

    def currentIndex(self) -> int:
        return self._dlg._pages.currentIndex()

    def setCurrentIndex(self, idx: int) -> None:
        self._dlg._select_page_index(int(idx))


class AerySettingsDialog(QDialog):
    """Sidebar-organized AI, Project Profile, Earth Engine, Workflow & Tools settings dialog."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        project_dir: str = "",
        initial_tab: str = "ai",
        agent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("AeryQGIS Settings")
        self.resize(820, 560)
        self.setMinimumSize(680, 480)
        self.setModal(True)
        self.setStyleSheet(_dialog_stylesheet())
        self._agent = agent
        self._project_dir = (project_dir or "").strip()
        if not self._project_dir:
            try:
                from qgis.core import QgsProject
                pf = QgsProject.instance().fileName()
                if pf:
                    self._project_dir = os.path.dirname(pf)
            except Exception:
                self._project_dir = ""

        self._page_row_map: dict[int, int] = {}
        self._tabs = _TabCompatAdapter(self)
        self._build_ui()
        self._refresh()
        self._refresh_gee_tab()
        self._refresh_workflow_tab()
        self._refresh_tools_tab()
        tab_map = {"ai": 0, "profile": 1, "gee": 2, "workflow": 3, "tools": 4, "sources": 5, "shortcuts": 6}
        self._select_page_index(tab_map.get(str(initial_tab).lower(), 0))
        if hasattr(self, "_prov_combo") and self._prov_combo.currentData():
            self._refresh_models_async(str(self._prov_combo.currentData()), force=False)

    def _select_page_index(self, page_idx: int) -> None:
        _DialogDropdown.close_active()
        idx = max(0, min(self._pages.count() - 1, int(page_idx)))
        self._pages.setCurrentIndex(idx)
        row = self._page_row_map.get(idx)
        if row is not None and self._nav.currentRow() != row:
            self._nav.blockSignals(True)
            self._nav.setCurrentRow(row)
            self._nav.blockSignals(False)

    def _show_saved_hint(self, text: str = "✓ Saved") -> None:
        self._saved_hint.setText(text)
        self._saved_hint.adjustSize()
        self._saved_hint.move(self._right_host.width() - self._saved_hint.width() - 26, 22)
        self._saved_hint.raise_()
        self._saved_hint.show()
        self._saved_timer.start(1600)

    def _add_nav_page(self, label: str, page: QWidget, icon_key: str = "") -> int:
        pidx = self._pages.addWidget(page)
        item = QListWidgetItem(_nav_icon(icon_key), label) if icon_key else QListWidgetItem(label)
        item.setSizeHint(QSize(0, 34))
        item.setData(Qt.ItemDataRole.UserRole, pidx)
        self._nav.addItem(item)
        self._page_row_map[pidx] = self._nav.count() - 1
        return pidx

    def _add_nav_separator(self) -> None:
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        item.setSizeHint(QSize(0, 13))
        self._nav.addItem(item)
        host = QWidget(self._nav)
        hl = QVBoxLayout(host)
        hl.setContentsMargins(10, 6, 10, 6)
        rule = QFrame(host)
        rule.setFixedHeight(1)
        rule.setStyleSheet(f"background:{BORDER}; border:none;")
        hl.addWidget(rule)
        host.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._nav.setItemWidget(item, host)

    def _on_nav_row_changed(self, row: int) -> None:
        _DialogDropdown.close_active()
        item = self._nav.item(row) if row >= 0 else None
        pidx = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if isinstance(pidx, int):
            self._pages.setCurrentIndex(pidx)
            if pidx == 3:
                self._refresh_workflow_tab()
            elif pidx == 4:
                self._refresh_tools_tab()

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Left Sidebar ──
        sidebar = QFrame()
        sidebar.setFixedWidth(212)
        sidebar.setStyleSheet(f"QFrame {{ background:{BG_PANEL}; border-right:1px solid {BORDER}; }}")
        s_lay = QVBoxLayout(sidebar)
        s_lay.setContentsMargins(0, 0, 0, 14)
        s_lay.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(16, 18, 12, 12)
        hdr.setSpacing(9)
        icon_lbl = QLabel()
        svg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "icons", "aery.svg")
        icon_lbl.setPixmap(_svg_pixmap(svg_path, 24))
        icon_lbl.setFixedSize(24, 24)
        icon_lbl.setStyleSheet(f"background:{BG_CARD}; border:1px solid {BORDER}; border-radius:6px; padding:1px;")
        hdr.addWidget(icon_lbl)
        tcol = QVBoxLayout()
        tcol.setSpacing(0)
        h_title = QLabel("AeryQGIS")
        h_title.setStyleSheet(f"font-size:13px; font-weight:700; color:{TEXT_PRIMARY}; border:none; background:transparent;")
        h_sub = QLabel("Settings")
        h_sub.setStyleSheet(f"font-size:10px; color:{TEXT_MUTED}; border:none; background:transparent;")
        tcol.addWidget(h_title)
        tcol.addWidget(h_sub)
        hdr.addLayout(tcol)
        hdr.addStretch()
        s_lay.addLayout(hdr)

        self._nav = QListWidget()
        self._nav.setIconSize(QSize(16, 16))
        self._nav.setSpacing(1)
        self._nav.setStyleSheet(
            f"QListWidget {{ background:transparent; border:none; outline:none; padding:4px 10px; font-size:12px; }}"
            f"QListWidget::item {{ color:{TEXT_MUTED}; padding:6px 10px; border-radius:7px; border:none; }}"
            f"QListWidget::item:hover {{ background:rgba(255, 255, 255, 160); color:{TEXT_PRIMARY}; }}"
            f"QListWidget::item:selected {{ background:{BG_CARD}; color:{ACCENT}; font-weight:600; }}"
        )
        self._nav.currentRowChanged.connect(self._on_nav_row_changed)
        s_lay.addWidget(self._nav, 1)

        foot_note = QLabel("Local · BYO key · No quotas")
        foot_note.setStyleSheet(f"font-size:10px; color:{TEXT_DIM}; padding:0 16px; border:none; background:transparent;")
        s_lay.addWidget(foot_note)
        root.addWidget(sidebar)

        # ── Right Content Pane (no heavy footer bar; live-save + quiet toast) ──
        self._right_host = QWidget()
        self._right_host.setStyleSheet(f"background:{BG_DARK};")
        r_lay = QVBoxLayout(self._right_host)
        r_lay.setContentsMargins(0, 0, 0, 0)
        r_lay.setSpacing(0)

        self._pages = QStackedWidget()
        r_lay.addWidget(self._pages, 1)
        root.addWidget(self._right_host, 1)

        self._saved_hint = QLabel("✓ Saved", self._right_host)
        self._saved_hint.setStyleSheet(
            f"background:{BG_CARD}; color:{SUCCESS}; border:1px solid {BORDER}; border-radius:7px; "
            f"padding:3px 10px; font-size:10.5px; font-weight:600;"
        )
        self._saved_hint.hide()
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self._saved_timer.timeout.connect(self._saved_hint.hide)

        # ── Page 0: AI Provider ──
        ai_page = _SettingsPage("AI Provider", "Choose your AI gateway, sign in, and pick the active model.")
        prov_grp = _SettingGroup("Provider & credentials")
        self._status_badge = QLabel("Not Connected")
        self._status_badge.setFixedHeight(22)
        prov_grp.add_row(_SettingRow("Connection status", "OAuth credentials stay in your local vault.", self._status_badge))

        self._prov_combo = _DialogDropdown()
        self._prov_combo.addItem("Kilo Gateway (free active models)", "kilo")
        self._prov_combo.addItem("Google Antigravity (active models)", "google-antigravity")
        self._prov_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._prov_combo.setMinimumContentsLength(18)
        self._prov_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        init_pid = ""
        try:
            active = oauth_helper.get_active_provider() or {}
            init_pid = str(active.get("id") or active.get("provider") or active.get("provider_id") or "")
        except Exception:
            init_pid = ""
        init_idx = self._prov_combo.findData(init_pid) if init_pid else -1
        if init_idx < 0:
            for i in range(self._prov_combo.count()):
                cand_pid = str(self._prov_combo.itemData(i) or "")
                if cand_pid and self._provider_has_creds(cand_pid):
                    init_idx = i
                    break
        if init_idx >= 0:
            self._prov_combo.blockSignals(True)
            self._prov_combo.setCurrentIndex(init_idx)
            self._prov_combo.blockSignals(False)
        self._prov_combo.currentIndexChanged.connect(self._on_provider_changed)
        self._prov_combo.setFixedHeight(32)
        prov_grp.add_content(self._prov_combo)

        auth_inner = QFrame()
        auth_inner.setObjectName("innerCard")
        auth_inner.setMinimumWidth(0)
        auth_lay = QHBoxLayout(auth_inner)
        auth_lay.setContentsMargins(14, 10, 14, 10)
        auth_lay.setSpacing(10)
        auth_text = QVBoxLayout()
        auth_text.setSpacing(2)
        self._auth_status_title = QLabel("Device Flow Authentication")
        self._auth_status_title.setStyleSheet(f"font-size:11.5px; font-weight:600; color:{TEXT_PRIMARY};")
        self._auth_status_sub = QLabel("One-click sign in via browser")
        self._auth_status_sub.setStyleSheet(f"font-size:10.5px; color:{TEXT_MUTED};")
        auth_text.addWidget(self._auth_status_title)
        auth_text.addWidget(self._auth_status_sub)
        auth_lay.addLayout(auth_text, 1)

        self._auth_btn = QPushButton("Sign in with Kilo")
        self._auth_btn.setFixedHeight(30)
        self._auth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._auth_btn.clicked.connect(self._on_auth_clicked)
        auth_lay.addWidget(self._auth_btn)
        prov_grp.add_content(auth_inner, margins=(16, 0, 16, 16))
        ai_page.body.addWidget(prov_grp)

        model_grp = _SettingGroup("Active model")
        model_row = QHBoxLayout()
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(6)
        self._model_combo = _DialogDropdown()
        self._model_combo.setFixedHeight(32)
        self._model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._model_combo.setMinimumContentsLength(18)
        self._model_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._populate_models()
        self._model_combo.currentIndexChanged.connect(self._on_model_changed)
        model_row.addWidget(self._model_combo, 1)
        self._sync_models_btn = QPushButton("Sync")
        self._sync_models_btn.setFixedHeight(32)
        self._sync_models_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_models_btn.setToolTip("Verify and sync live active models for this provider")
        self._sync_models_btn.clicked.connect(
            lambda _c=False: self._refresh_models_async(str(self._prov_combo.currentData() or ""), force=True)
        )
        model_row.addWidget(self._sync_models_btn)
        model_wrap = QWidget()
        model_wrap.setLayout(model_row)
        model_grp.add_content(model_wrap)
        ai_page.body.addWidget(model_grp)
        ai_page.finish()
        self._add_nav_page("AI Provider", ai_page, "ai")

        # ── Page 1: Project Profile ──
        prof_page = _SettingsPage(
            "Project Profile",
            "Facts AeryQGIS remembers for this project (AOI, CRS conventions, goals). Max 500 tokens.",
        )
        prof_grp = _SettingGroup("Saved project profile")
        self._profile_edit = QPlainTextEdit()
        self._profile_edit.setMinimumHeight(180)
        self._profile_edit.setPlaceholderText("e.g. Study area is Kumasi metro, EPSG:32630, prioritize local QGIS tools...")
        self._profile_edit.setStyleSheet(
            f"QPlainTextEdit {{ background:{BG_INPUT}; color:{TEXT_PRIMARY}; border:1px solid {BORDER}; "
            f"border-radius:7px; padding:10px; font-size:11.5px; }}"
            f"QPlainTextEdit:focus {{ border-color:{ACCENT}; }}"
        )
        prof_grp.add_content(self._profile_edit)

        self._profile_status = QLabel("")
        self._profile_status.setStyleSheet(f"font-size:10.5px; color:{TEXT_MUTED};")
        p_footer = QWidget()
        p_footer.setStyleSheet("background:transparent;")
        pf_lay = QHBoxLayout(p_footer)
        pf_lay.setContentsMargins(0, 0, 0, 0)
        pf_lay.setSpacing(8)
        self._profile_save_btn = QPushButton("Save Profile")
        self._profile_save_btn.setFixedHeight(29)
        self._profile_save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._profile_save_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:7px; font-size:11px; font-weight:700; padding:0 14px; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._profile_save_btn.clicked.connect(self._save_project_profile)
        self._profile_clear_btn = QPushButton("Clear")
        self._profile_clear_btn.setFixedHeight(29)
        self._profile_clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._profile_clear_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:1px solid {BORDER_LIGHT}; "
            f"border-radius:7px; font-size:11px; font-weight:600; padding:0 12px; }}"
            f"QPushButton:hover {{ color:{DANGER}; border-color:{DANGER}; }}"
        )
        self._profile_clear_btn.clicked.connect(self._clear_project_profile)
        pf_lay.addWidget(self._profile_save_btn)
        pf_lay.addWidget(self._profile_clear_btn)
        pf_lay.addStretch()
        pf_lay.addWidget(self._profile_status)
        prof_grp.add_content(p_footer, margins=(16, 0, 16, 16))
        prof_page.body.addWidget(prof_grp)
        prof_page.finish()
        self._load_project_profile_tab()
        self._add_nav_page("Project Profile", prof_page, "profile")

        # ── Page 2: Earth Engine ──
        gee_page = _SettingsPage(
            "Earth Engine",
            "Connect Google Earth Engine using your local Python earthengine-api OAuth credentials.",
        )
        gee_grp = _SettingGroup("Google Earth Engine")
        self._gee_badge = QLabel("Not Signed In")
        self._gee_badge.setFixedHeight(22)
        gee_grp.add_row(_SettingRow("Status", "Uses ~/.config/earthengine OAuth credentials.", self._gee_badge))

        self._gee_project_edit = QLineEdit()
        self._gee_project_edit.setPlaceholderText("e.g. ee-your-project-id")
        self._gee_project_edit.setFixedHeight(32)
        self._gee_project_edit.setFixedWidth(230)
        self._gee_project_edit.setStyleSheet(
            f"QLineEdit {{ background:{BG_INPUT}; color:{TEXT_PRIMARY}; border:1px solid {BORDER}; "
            f"border-radius:7px; padding:0 10px; font-size:11.5px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; }}"
        )
        self._gee_project_edit.editingFinished.connect(self._autosave_gee_project_id)
        gee_grp.add_row(_SettingRow("Cloud Project ID", "Required by Google Earth Engine API.", self._gee_project_edit))

        picker_host = QWidget()
        picker_host.setFixedWidth(230)
        picker_host.setStyleSheet("background:transparent;")
        ph_lay = QHBoxLayout(picker_host)
        ph_lay.setContentsMargins(0, 0, 0, 0)
        ph_lay.setSpacing(6)
        self._gee_projects_combo = _DialogDropdown()
        self._gee_projects_combo.setFixedHeight(30)
        self._gee_projects_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._gee_projects_combo.setMinimumContentsLength(10)
        self._gee_projects_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._gee_projects_combo.addItem("Click Find to list…", "")
        self._gee_projects_combo.currentIndexChanged.connect(self._on_gee_project_picked)
        ph_lay.addWidget(self._gee_projects_combo, 1)

        self._gee_find_btn = QPushButton("Find")
        self._gee_find_btn.setFixedSize(52, 30)
        self._gee_find_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_find_btn.setToolTip("Discover active Google Cloud Projects on your account")
        self._gee_find_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INNER}; color:{TEXT_PRIMARY}; border:1px solid {BORDER}; "
            f"border-radius:7px; font-size:11px; font-weight:600; padding:0; }}"
            f"QPushButton:hover {{ background:{BG_CARD}; border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        self._gee_find_btn.clicked.connect(self._on_gee_find_projects)
        ph_lay.addWidget(self._gee_find_btn, 0)
        gee_grp.add_row(_SettingRow("Available projects", "Pick a project linked to your Gmail account.", picker_host))

        self._gee_action_url = "https://code.earthengine.google.com/register"
        self._gee_msg = QLabel("Uses local Python earthengine-api OAuth credentials (~/.config/earthengine).")
        self._gee_msg.setWordWrap(True)
        self._gee_msg.setStyleSheet(f"font-size:11px; color:{TEXT_MUTED};")
        gee_grp.add_content(self._gee_msg, margins=(16, 10, 16, 4))

        g_btn_host = QWidget()
        g_btn_host.setStyleSheet("background:transparent;")
        g_btns = QHBoxLayout(g_btn_host)
        g_btns.setContentsMargins(0, 0, 0, 0)
        g_btns.setSpacing(8)
        self._gee_signin_btn = QPushButton("Sign in with Google")
        self._gee_signin_btn.setFixedHeight(30)
        self._gee_signin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_signin_btn.setStyleSheet(
            f"QPushButton {{ background:{ACCENT}; color:{ACCENT_FG}; border:none; "
            f"border-radius:7px; font-size:11px; font-weight:700; padding:0 13px; }}"
            f"QPushButton:hover {{ background:{ACCENT_HOVER}; }}"
        )
        self._gee_signin_btn.clicked.connect(self._on_gee_signin)
        self._gee_init_btn = QPushButton("Save && Test")
        self._gee_init_btn.setFixedHeight(30)
        self._gee_init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_init_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INNER}; color:{TEXT_PRIMARY}; border:1px solid {BORDER}; "
            f"border-radius:7px; font-size:11px; font-weight:600; padding:0 12px; }}"
            f"QPushButton:hover {{ background:{BG_CARD}; border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        self._gee_init_btn.clicked.connect(self._on_gee_save_and_test)
        self._gee_signout_btn = QPushButton("Disconnect")
        self._gee_signout_btn.setFixedHeight(30)
        self._gee_signout_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_signout_btn.setStyleSheet(
            f"QPushButton {{ background:transparent; color:{TEXT_MUTED}; border:1px solid {BORDER_LIGHT}; "
            f"border-radius:7px; font-size:11px; font-weight:600; padding:0 12px; }}"
            f"QPushButton:hover {{ color:{DANGER}; border-color:{DANGER}; }}"
        )
        self._gee_signout_btn.clicked.connect(self._on_gee_signout)
        g_btns.addWidget(self._gee_signin_btn)
        g_btns.addWidget(self._gee_init_btn)
        g_btns.addWidget(self._gee_signout_btn)
        g_btns.addStretch()
        gee_grp.add_content(g_btn_host, margins=(16, 4, 16, 6))

        self._gee_action_btn = QPushButton("Create / Register GEE Project ↗")
        self._gee_action_btn.setObjectName("AeryGeeActionBtn")
        self._gee_action_btn.setFixedHeight(28)
        self._gee_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_action_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INNER}; color:{ACCENT}; border:1px solid {BORDER}; "
            f"border-radius:7px; font-size:11px; font-weight:600; padding:0 12px; text-align:left; }}"
            f"QPushButton:hover {{ border-color:{ACCENT}; background:{BG_CARD}; }}"
        )
        self._gee_action_btn.clicked.connect(lambda: _open_url(self._gee_action_url))
        gee_grp.add_content(self._gee_action_btn, margins=(16, 2, 16, 16))
        gee_page.body.addWidget(gee_grp)
        gee_page.finish()
        self._add_nav_page("Earth Engine", gee_page, "gee")

        self._add_nav_separator()

        # ── Page 3: Workflow & Safety ──
        wf_page = _SettingsPage(
            "Workflow & Safety",
            "Control automatic checkpoints, memory-layer persistence, and tool approval policy.",
        )
        safety_grp = _SettingGroup("Protection & persistence")
        self._auto_ckpt_switch = _ToggleSwitch(checked=bool(getattr(self._agent, "auto_checkpoint", True)))
        self._auto_ckpt_switch.toggled.connect(self._on_auto_checkpoint_toggled)
        safety_grp.add_row(_SettingRow(
            "Auto-checkpoint before mutations",
            "Saves a restorable snapshot before the agent modifies your project.",
            self._auto_ckpt_switch,
        ))
        self._auto_persist_switch = _ToggleSwitch(checked=bool(getattr(self._agent, "auto_persist_memory", True)))
        self._auto_persist_switch.toggled.connect(self._on_auto_persist_toggled)
        safety_grp.add_row(_SettingRow(
            "Auto-persist memory layers",
            "Automatically writes temporary memory layers into the project GeoPackage.",
            self._auto_persist_switch,
        ))
        self._perm_combo = _DialogDropdown()
        self._perm_combo.addItem("Ask (default)", "default")
        self._perm_combo.addItem("Accept edits", "acceptEdits")
        self._perm_combo.addItem("Plan only", "plan")
        self._perm_combo.addItem("Auto (no prompts)", "bypassPermissions")
        self._perm_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._perm_combo.setMinimumContentsLength(14)
        self._perm_combo.setFixedWidth(200)
        self._perm_combo.setFixedHeight(31)
        self._perm_combo.currentIndexChanged.connect(self._on_permission_mode_changed)
        safety_grp.add_row(_SettingRow(
            "Permission mode",
            "Controls whether potentially destructive tools ask before running.",
            self._perm_combo,
        ))
        wf_page.body.addWidget(safety_grp)

        ckpt_grp = _SettingGroup("Checkpoints")
        self._ckpt_info_lbl = QLabel("No checkpoints saved yet.")
        self._ckpt_info_lbl.setWordWrap(True)
        self._ckpt_info_lbl.setStyleSheet(f"font-size:11px; color:{TEXT_MUTED};")
        self._open_ckpt_btn = QPushButton("Open folder")
        self._open_ckpt_btn.setFixedHeight(29)
        self._open_ckpt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_ckpt_btn.setStyleSheet(
            f"QPushButton {{ background:{BG_INNER}; color:{TEXT_PRIMARY}; border:1px solid {BORDER}; "
            f"border-radius:7px; font-size:11px; font-weight:600; padding:0 12px; }}"
            f"QPushButton:hover {{ background:{BG_CARD}; border-color:{ACCENT}; color:{ACCENT}; }}"
        )
        self._open_ckpt_btn.clicked.connect(self._open_checkpoints_folder)
        ckpt_grp.add_row(_SettingRow("Local snapshots", "Stored in .aery_checkpoints/ next to your project.", self._open_ckpt_btn))
        ckpt_grp.add_content(self._ckpt_info_lbl, margins=(16, 0, 16, 14))
        wf_page.body.addWidget(ckpt_grp)
        wf_page.finish()
        self._add_nav_page("Workflow & Safety", wf_page, "workflow")

        # ── Page 4: Tools & Plugins ──
        tools_page = _SettingsPage(
            "Tools & Plugins",
            "Overview of built-in AeryQGIS capabilities and detected QGIS plugins.",
        )
        cap_grp = _SettingGroup("Built-in capabilities")
        self._tools_summary_lbl = QLabel("Loading tool inventory...")
        self._tools_summary_lbl.setWordWrap(True)
        self._tools_summary_lbl.setStyleSheet(f"font-size:11.5px; color:{TEXT_PRIMARY}; line-height:1.45;")
        cap_grp.add_content(self._tools_summary_lbl)
        tools_page.body.addWidget(cap_grp)

        plug_grp = _SettingGroup("Installed QGIS plugins")
        self._plugins_list_lbl = QLabel("Scanning installed plugins...")
        self._plugins_list_lbl.setWordWrap(True)
        self._plugins_list_lbl.setStyleSheet(f"font-size:11px; color:{TEXT_MUTED};")
        plug_grp.add_content(self._plugins_list_lbl)
        tools_page.body.addWidget(plug_grp)
        tools_page.finish()
        self._add_nav_page("Tools & Plugins", tools_page, "tools")

        self._add_nav_separator()

        # ── Page 5: Data Sources ──
        src_page = _SettingsPage(
            "Data Sources",
            "Free and open geospatial catalogs AeryQGIS accesses directly — no subscription or quota limits.",
        )
        src_grp = _SettingGroup()
        for title, note in (
            ("OpenStreetMap & Overpass", "Roads, buildings, rivers, amenities, and administrative boundaries."),
            ("Overture Maps", "Global GeoParquet themes loaded directly over HTTPS/S3 via GDAL /vsicurl/."),
            ("Microsoft ML & Google Open Buildings", "Quadkey-indexed building footprints with heights and confidence scores."),
            ("Copernicus STAC & Planetary Computer", "Sentinel-1 RTC, Sentinel-2 L2A, and Copernicus DEM GLO-30 COGs."),
            ("Google Earth Engine", "Cloud-scale satellite collections and exports via your own OAuth account."),
            ("Open Data Portals", "Live search across HDX, CKAN, OpenDataSoft, Socrata, and ArcGIS Hub."),
            ("OGC Web Services", "Hardened WMS, WMTS, WFS (with hits guard), WCS GeoTIFF, OAPIF, and vector tiles."),
        ):
            src_grp.add_row(_SettingRow(title, note))
        src_page.body.addWidget(src_grp)
        src_page.finish()
        self._add_nav_page("Data Sources", src_page, "sources")

        # ── Page 6: Keyboard Shortcuts ──
        kb_page = _SettingsPage(
            "Keyboard Shortcuts",
            "Quick shortcuts for controlling the floating AeryQGIS capsule and composer.",
        )
        kb_grp = _SettingGroup()
        for desc, keys in (
            ("Toggle or focus AeryQGIS capsule", "Ctrl+Shift+A"),
            ("Send prompt", "Enter"),
            ("Insert new line in prompt", "Shift+Enter"),
            ("Browse previous / next prompt", "↑ / ↓"),
            ("Cancel map region capture", "Esc"),
        ):
            badge = QLabel(keys)
            badge.setStyleSheet(
                f"background:{BG_INNER}; color:{TEXT_PRIMARY}; border:1px solid {BORDER}; "
                f"border-radius:5px; padding:3px 9px; font-family:'JetBrains Mono', monospace; font-size:10.5px;"
            )
            kb_grp.add_row(_SettingRow(desc, "", badge))
        kb_page.body.addWidget(kb_grp)
        kb_page.finish()
        self._add_nav_page("Keyboard Shortcuts", kb_page, "shortcuts")

    def _autosave_gee_project_id(self) -> None:
        try:
            from aery_plugin.gee.gee_auth import save_gee_project_id
            pid = self._gee_project_edit.text().strip()
            if pid:
                save_gee_project_id(pid)
                self._show_saved_hint("✓ Saved")
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        self._autosave_gee_project_id()
        super().closeEvent(event)

    def _on_done(self) -> None:
        try:
            from aery_plugin.gee.gee_auth import save_gee_project_id
            pid = self._gee_project_edit.text().strip()
            if pid:
                save_gee_project_id(pid)
        except Exception:
            pass
        self.accept()

    # ── Project Profile Tab Helpers ────────────────────────────────────────

    def _load_project_profile_tab(self) -> None:
        if not self._project_dir:
            self._profile_edit.setEnabled(False)
            self._profile_save_btn.setEnabled(False)
            self._profile_clear_btn.setEnabled(False)
            self._profile_status.setText("Save or open a QGIS project to edit its profile.")
            return
        from aery_plugin.project_profile import load_profile
        self._profile_edit.setPlainText(load_profile(self._project_dir))
        self._profile_status.setText(f"Project folder: {self._project_dir}")

    def _save_project_profile(self) -> None:
        if not self._project_dir:
            return
        from aery_plugin.project_profile import clear_profile, save_profile
        text = self._profile_edit.toPlainText().strip()
        if text:
            save_profile(self._project_dir, text)
            self._profile_status.setText("Project profile saved.")
            self._show_saved_hint("✓ Saved")
        else:
            clear_profile(self._project_dir)
            self._profile_status.setText("Project profile cleared.")
            self._show_saved_hint("Cleared")

    def _clear_project_profile(self) -> None:
        if not self._project_dir:
            return
        from aery_plugin.project_profile import clear_profile
        clear_profile(self._project_dir)
        self._profile_edit.clear()
        self._profile_status.setText("Project profile cleared.")

    # ── Workflow & Safety Tab Helpers ──────────────────────────────────────

    def _on_auto_checkpoint_toggled(self, checked: bool) -> None:
        if self._agent is not None:
            self._agent.auto_checkpoint = bool(checked)
        self._show_saved_hint("✓ Saved")

    def _on_auto_persist_toggled(self, checked: bool) -> None:
        if self._agent is not None:
            self._agent.auto_persist_memory = bool(checked)
        self._show_saved_hint("✓ Saved")

    def _on_permission_mode_changed(self, idx: int) -> None:
        mode = self._perm_combo.itemData(idx)
        if mode and self._agent is not None and getattr(self._agent, "tools", None) is not None:
            try:
                self._agent.tools.set_permission_mode(str(mode))
                self._show_saved_hint("✓ Saved")
            except Exception:
                pass

    def _refresh_workflow_tab(self) -> None:
        self._auto_ckpt_switch.blockSignals(True)
        self._auto_ckpt_switch.setChecked(bool(getattr(self._agent, "auto_checkpoint", True)))
        self._auto_ckpt_switch.blockSignals(False)
        self._auto_persist_switch.blockSignals(True)
        self._auto_persist_switch.setChecked(bool(getattr(self._agent, "auto_persist_memory", True)))
        self._auto_persist_switch.blockSignals(False)
        cur_mode = "default"
        if self._agent is not None and getattr(self._agent, "tools", None) is not None:
            cur_mode = str(getattr(self._agent.tools, "_permission_mode", "default") or "default")
        pos = self._perm_combo.findData(cur_mode)
        if pos >= 0:
            self._perm_combo.blockSignals(True)
            self._perm_combo.setCurrentIndex(pos)
            self._perm_combo.blockSignals(False)
        try:
            from aery_plugin.tool_project_ops import _checkpoint_root
            croot = _checkpoint_root()
            count = sum(
                1 for d in os.listdir(croot)
                if os.path.isfile(os.path.join(croot, d, "manifest.json"))
            )
            self._ckpt_info_lbl.setText(f"{count} checkpoint(s) stored at {croot}")
        except Exception:
            self._ckpt_info_lbl.setText("No checkpoints saved yet.")

    def _open_checkpoints_folder(self) -> None:
        try:
            from aery_plugin.tool_project_ops import _checkpoint_root
            from aery_plugin.hud_widgets import reveal_in_folder
            reveal_in_folder(_checkpoint_root())
        except Exception:
            pass

    # ── Tools & Plugins Tab Helpers ────────────────────────────────────────

    def _refresh_tools_tab(self) -> None:
        try:
            from aery_plugin.tool_policy import CURATED_QGIS_TOOLS
            total = len(CURATED_QGIS_TOOLS)
            gee_n = sum(1 for t in CURATED_QGIS_TOOLS if t.endswith("gee_script") or "_gee_" in t)
        except Exception:
            total, gee_n = 59, 6
        self._tools_summary_lbl.setText(
            f"<b>{total} curated tools</b> enabled ({gee_n} Google Earth Engine tools always visible).<br>"
            "Includes local QGIS Processing (300+ algorithms), GDAL/STAC/COG, Overture/Microsoft/Google "
            "buildings, hydrology, network isochrones, spatial statistics, terrain relief/LISA, "
            "SpatiaLite SQL, hardened OGC (WMS/WFS/WCS/OAPIF/Vector Tiles), batch geocoding, and report exports."
        )
        try:
            from aery_plugin.tool_project_ops import _list_plugins
            res = _list_plugins()
            plugins = res.get("plugins") or []
            if plugins:
                lines = [
                    f"• <b>{p.get('name') or p.get('id')}</b>"
                    + (f" ({p.get('version')})" if p.get("version") else "")
                    for p in plugins[:25]
                ]
                self._plugins_list_lbl.setText("<br>".join(lines))
            else:
                self._plugins_list_lbl.setText("No third-party QGIS plugins detected in this session.")
        except Exception:
            self._plugins_list_lbl.setText("Plugin scanning is available inside a live QGIS session.")

    # ── Earth Engine Tab Helpers ───────────────────────────────────────────

    def _refresh_gee_tab(self) -> None:
        from aery_plugin.gee.gee_auth import GEE_REGISTER_URL, get_gee_status, load_gee_project_id
        st = get_gee_status()
        saved_pid = load_gee_project_id()
        self._gee_project_edit.setText(saved_pid)
        if st.get("initialized"):
            self._gee_badge.setText("● Connected")
            self._gee_badge.setStyleSheet(
                f"background: rgba(19, 114, 80, 0.12); color: {SUCCESS}; border: 1px solid rgba(19, 114, 80, 0.28);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._gee_msg.setText(f"Earth Engine initialized (project: {st.get('project_id') or 'default'}).")
            self._gee_action_btn.setVisible(False)
        elif st.get("authenticated"):
            self._gee_badge.setText("● Credentials Ready")
            self._gee_badge.setStyleSheet(
                f"background: rgba(25, 134, 143, 0.12); color: {ACCENT}; border: 1px solid rgba(25, 134, 143, 0.28);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._gee_msg.setText(
                "OAuth credentials found. Click 'Find' to pick a Cloud Project, or 'Save & Test' to connect."
            )
            self._gee_action_url = GEE_REGISTER_URL
            self._gee_action_btn.setText("Create / Register GEE Project ↗")
            self._gee_action_btn.setVisible(True)
        else:
            self._gee_badge.setText("● Not Signed In")
            self._gee_badge.setStyleSheet(
                f"background: rgba(220, 38, 38, 0.10); color: {DANGER}; border: 1px solid rgba(220, 38, 38, 0.28);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._gee_action_url = GEE_REGISTER_URL
            self._gee_action_btn.setText("Create / Register GEE Project ↗")
            self._gee_action_btn.setVisible(True)
            if not st.get("ee_installed"):
                self._gee_msg.setText(st.get("error") or "earthengine-api is not installed.")

    def _populate_gee_projects(self, projects: list[dict]) -> None:
        self._gee_projects_combo.blockSignals(True)
        self._gee_projects_combo.clear()
        if not projects:
            self._gee_projects_combo.addItem("No projects found", "")
        else:
            self._gee_projects_combo.addItem(f"Select project ({len(projects)})…", "")
            for p in projects:
                pid = str(p.get("project_id") or "")
                name = str(p.get("name") or pid)
                label = pid if name == pid else f"{pid} — {name}"
                self._gee_projects_combo.addItem(label, pid)
        self._gee_projects_combo.blockSignals(False)

    def _on_gee_project_picked(self, index: int) -> None:
        pid = str(self._gee_projects_combo.itemData(index) or "").strip()
        if not pid:
            return
        self._gee_project_edit.setText(pid)
        self._autosave_gee_project_id()

    def _on_gee_find_projects(self) -> None:
        from aery_plugin.gee.gee_auth import GEE_REGISTER_URL, list_gee_projects

        self._gee_find_btn.setEnabled(False)
        self._gee_msg.setText("Looking up active Google Cloud Projects on your account…")
        res: dict = {}

        def _work() -> None:
            res.update(list_gee_projects())

        t = threading.Thread(target=_work, daemon=True)
        t.start()

        def _poll() -> None:
            if t.is_alive():
                QTimer.singleShot(250, _poll)
                return
            self._gee_find_btn.setEnabled(True)
            if res.get("ok"):
                projs = list(res.get("projects") or [])
                self._populate_gee_projects(projs)
                if projs:
                    self._gee_msg.setText(
                        f"Found {len(projs)} project(s). Pick one from 'Available projects' and click 'Save & Test'."
                    )
                else:
                    self._gee_action_url = GEE_REGISTER_URL
                    self._gee_action_btn.setText("Create / Register GEE Project ↗")
                    self._gee_action_btn.setVisible(True)
                    self._gee_msg.setText(
                        "No active Google Cloud Projects found on this Gmail account. "
                        "Click 'Create / Register GEE Project ↗' to create a free one."
                    )
            else:
                self._gee_msg.setText(f"Could not list projects: {res.get('error') or 'unknown error'}")

        QTimer.singleShot(250, _poll)

    def _on_gee_save_and_test(self) -> None:
        from aery_plugin.gee.gee_auth import GEE_REGISTER_URL, initialize_gee, save_gee_project_id
        pid = self._gee_project_edit.text().strip()
        save_gee_project_id(pid)
        st = initialize_gee(project_id=pid)
        self._refresh_gee_tab()
        if st.get("available_projects"):
            self._populate_gee_projects(list(st["available_projects"]))
        if st.get("initialized"):
            resolved = st.get("project_id") or pid or "default"
            self._gee_project_edit.setText(st.get("project_id") or pid)
            self._gee_msg.setText(f"Connected to Earth Engine (project: {resolved}).")
            self._gee_action_btn.setVisible(False)
            self._show_saved_hint("● Connected")
        else:
            self._gee_msg.setText(str(st.get("error") or "Initialization failed."))
            act_url = str(st.get("action_url") or GEE_REGISTER_URL)
            act_lbl = str(st.get("action_label") or "Create / Register GEE Project")
            self._gee_action_url = act_url
            self._gee_action_btn.setText(f"{act_lbl} ↗")
            self._gee_action_btn.setVisible(True)

    def _on_gee_signin(self) -> None:
        from aery_plugin.gee.gee_auth import authenticate_gee_browser, save_gee_project_id
        pid = self._gee_project_edit.text().strip()
        if pid:
            save_gee_project_id(pid)
        self._gee_signin_btn.setEnabled(False)
        self._gee_msg.setText("Opening browser for Google Earth Engine sign-in...")
        res: dict = {}

        def _done(ok: bool, msg: str) -> None:
            res["ok"] = ok
            res["msg"] = msg

        def _on_url(url: str) -> None:
            res["url"] = url

        t = authenticate_gee_browser(on_done=_done, on_url=_on_url, project_id=pid, force=True)

        def _poll() -> None:
            if t.is_alive():
                QTimer.singleShot(350, _poll)
                return
            self._gee_signin_btn.setEnabled(True)
            self._gee_msg.setText(res.get("msg") or "Done.")
            self._refresh_gee_tab()
            if not res.get("ok") and not self._gee_project_edit.text().strip():
                self._on_gee_find_projects()

        QTimer.singleShot(350, _poll)

    def _on_gee_signout(self) -> None:
        from aery_plugin.gee.gee_auth import sign_out_gee
        sign_out_gee()
        self._refresh_gee_tab()
        self._gee_msg.setText("Earth Engine disconnected from AeryQGIS.")
    def _populate_models(self) -> None:
        pid = self._prov_combo.currentData() or "kilo"
        self._model_combo.blockSignals(True)
        self._model_combo.clear()
        models = oauth_helper._oauth_models(pid)
        if not models and pid == "google-antigravity" and self._provider_has_creds(pid):
            summary = (
                oauth_helper.get_last_antigravity_sync_summary()
                if hasattr(oauth_helper, "get_last_antigravity_sync_summary")
                else None
            )
            self._model_combo.addItem(
                summary or "No working HTTP 200 models found — click Sync",
                "",
            )
        else:
            for mid, mname in models:
                self._model_combo.addItem(f"{mname}  ({mid})", mid)
        self._model_combo.blockSignals(False)

    def _activate_provider(self, pid: str, model_id: str = "", hint: str = "") -> None:
        if not pid or not self._provider_has_creds(pid):
            return
        chosen = str(model_id or "")
        if not chosen:
            if self._prov_combo.currentData() == pid:
                chosen = str(self._model_combo.currentData() or "")
            if not chosen:
                models = oauth_helper._oauth_models(pid) or []
                chosen = str(models[0][0]) if models else ""
        oauth_helper.set_active_provider(pid, chosen)
        if self._agent is not None and hasattr(self._agent, "reinitialize"):
            try:
                self._agent.reinitialize()
            except Exception:
                pass
        if hint:
            self._show_saved_hint(hint)

    def _refresh_models_async(self, pid: str, force: bool = False) -> None:
        """Refresh live model catalog in the background without blocking the Qt UI."""
        if not pid or pid not in ("google-antigravity", "kilo"):
            return
        if not force and not self._provider_has_creds(pid) and pid == "google-antigravity":
            return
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
                    if self.isVisible() and str(self._prov_combo.currentData() or "") == pid:
                        self._populate_models()
                        self._refresh()
                except RuntimeError:
                    pass

            try:
                QTimer.singleShot(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _on_provider_changed(self) -> None:
        self._populate_models()
        self._refresh()
        pid = str(self._prov_combo.currentData() or "kilo")
        if self._provider_has_creds(pid):
            active = oauth_helper.get_active_provider() or {}
            active_pid = str(active.get("id") or active.get("provider") or active.get("provider_id") or "")
            active_model = str(active.get("model") or "")
            if active_pid == pid and active_model and self._model_combo.findData(active_model) >= 0:
                chosen_model = active_model
            else:
                chosen_model = str(self._model_combo.currentData() or "")
            self._activate_provider(pid, chosen_model, hint=f"✓ Active: {self._provider_name()}")
            self._refresh_models_async(pid, force=False)

    def _provider_name(self) -> str:
        pid = self._prov_combo.currentData() or "kilo"
        return (oauth_helper.OAUTH_CONFIGS.get(pid) or {}).get("name", pid)

    def _provider_has_creds(self, pid: str) -> bool:
        auth = oauth_helper._load_auth()
        entry = auth.get(pid, {})
        return bool(
            entry.get("access")
            or entry.get("accessToken")
            or entry.get("access_token")
            or entry.get("refresh")
            or entry.get("refreshToken")
            or entry.get("key")
        )

    def _refresh(self) -> None:
        pid = self._prov_combo.currentData() or "kilo"
        has_creds = self._provider_has_creds(pid)

        if has_creds:
            self._status_badge.setText("● Connected")
            self._status_badge.setStyleSheet(
                f"background: rgba(19, 114, 80, 0.12); color: {SUCCESS}; border: 1px solid rgba(19, 114, 80, 0.28);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._auth_status_title.setText("Authenticated Session")
            self._auth_status_sub.setText(f"{self._provider_name()} credentials verified & active in Vault")
            self._auth_btn.setText("Disconnect Account")
            self._auth_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER_LIGHT};"
                f" border-radius: 6px; font-size: 11px; font-weight: 600; padding: 0 12px; }}"
                f" QPushButton:hover {{ background: rgba(220, 38, 38, 0.12); color: {DANGER}; border-color: {DANGER}; }}"
            )
        else:
            self._status_badge.setText("● Not Connected")
            self._status_badge.setStyleSheet(
                f"background: rgba(220, 38, 38, 0.10); color: {DANGER}; border: 1px solid rgba(220, 38, 38, 0.28);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            if pid == "kilo":
                self._auth_status_title.setText("Device Flow Authentication")
                self._auth_status_sub.setText("One-click sign in via browser")
                self._auth_btn.setText("Sign in with Kilo")
            else:
                self._auth_status_title.setText("Google OAuth Authentication")
                self._auth_status_sub.setText("Sign in with Google to enable Antigravity models")
                self._auth_btn.setText("Sign in with Google")
            self._auth_btn.setStyleSheet(
                f"QPushButton {{ background: {ACCENT}; color: {ACCENT_FG}; border: none;"
                f" border-radius: 6px; font-size: 11px; font-weight: 700; padding: 0 12px; }}"
                f" QPushButton:hover {{ background: {ACCENT_HOVER}; }}"
            )

        active = oauth_helper.get_active_provider() or {}
        active_pid = str(active.get("id") or active.get("provider") or active.get("provider_id") or "")
        current_model = str(active.get("model") or "") if active_pid == pid else ""
        if current_model and self._model_combo.findData(current_model) >= 0:
            self._model_combo.blockSignals(True)
            self._model_combo.setCurrentIndex(self._model_combo.findData(current_model))
            self._model_combo.blockSignals(False)

    def _on_auth_clicked(self) -> None:
        pid = str(self._prov_combo.currentData() or "kilo")
        if self._provider_has_creds(pid):
            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Disconnect Account")
            msg_box.setText(f"Are you sure you want to disconnect {self._provider_name()}?")
            msg_box.setInformativeText("Your stored credentials will be removed from the local vault.")
            msg_box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            msg_box.setDefaultButton(QMessageBox.StandardButton.No)
            msg_box.setStyleSheet(_dialog_stylesheet())
            if msg_box.exec() == QMessageBox.StandardButton.Yes:
                oauth_helper.logout_provider(pid)
                next_active = oauth_helper.get_active_provider() or {}
                next_pid = str(next_active.get("id") or next_active.get("provider") or next_active.get("provider_id") or "")
                if next_pid:
                    nidx = self._prov_combo.findData(next_pid)
                    if nidx >= 0:
                        self._prov_combo.blockSignals(True)
                        self._prov_combo.setCurrentIndex(nidx)
                        self._prov_combo.blockSignals(False)
                    self._populate_models()
                if self._agent is not None and hasattr(self._agent, "reinitialize"):
                    try:
                        self._agent.reinitialize()
                    except Exception:
                        pass
                self._refresh()
        else:
            if pid == "kilo":
                dlg = _DeviceFlowDialog("kilo", self)
                if dlg.exec():
                    self._populate_models()
                    self._activate_provider(pid, hint=f"✓ Active: {self._provider_name()}")
                    self._refresh()
            else:
                self._run_pkce_login(pid)

    def _run_pkce_login(self, pid: str) -> None:
        """Run the PKCE browser login off the GUI thread (it blocks up to 120s)."""
        self._auth_btn.setEnabled(False)
        self._auth_btn.setText("Waiting for browser sign-in...")
        result: dict = {}

        def _work():
            try:
                result["ok"] = oauth_helper.login_provider(pid)
            except Exception as e:  # noqa: BLE001 - surfaced to the user below
                result["error"] = str(e)

        t = threading.Thread(target=_work, daemon=True)
        t.start()

        def _poll():
            if t.is_alive():
                QTimer.singleShot(500, _poll)
                return
            self._auth_btn.setEnabled(True)
            if result.get("error"):
                QMessageBox.critical(self, "Sign-in Failed", result["error"])
            elif result.get("ok"):
                self._populate_models()
                self._activate_provider(pid, hint=f"✓ Active: {self._provider_name()}")
                QMessageBox.information(self, "Connected", f"{self._provider_name()} connected successfully.")
            else:
                QMessageBox.warning(self, "Timed Out", "Sign-in timed out. Please try again.")
            self._refresh()

        QTimer.singleShot(500, _poll)

    def _on_model_changed(self, index: int) -> None:
        pid = str(self._prov_combo.currentData() or "kilo")
        model_id = str(self._model_combo.itemData(index) or "")
        if model_id and self._provider_has_creds(pid):
            self._activate_provider(pid, model_id, hint="✓ Model saved")


# Backward-compatibility aliases
AeryConfigDialog = AerySettingsDialog
AuthMethodWizard = AerySettingsDialog
ModelSwitcherDialog = AerySettingsDialog
