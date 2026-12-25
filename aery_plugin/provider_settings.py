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

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QGuiApplication, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import oauth_helper

# ── Aesthetic Palette ───────────────────────────────────────────────────────────
BG_DARK      = "#0d1117"
BG_PANEL     = "#161b22"
BG_CARD      = "#21262d"
BG_INPUT     = "#090d12"
BORDER       = "#30363d"
BORDER_LIGHT = "#3d444d"
ACCENT       = "#2dd4bf"      # Teal from Aerynel
ACCENT_HOVER = "#5eead4"
TEXT_PRIMARY = "#f0f6fc"
TEXT_MUTED   = "#8b949e"
TEXT_DIM     = "#6e7681"
SUCCESS      = "#3fb950"
DANGER       = "#f85149"
DANGER_HOVER = "#ff7b72"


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
            background-color: {BG_PANEL};
            border: 1px solid {BORDER};
            border-radius: 8px;
        }}
        QFrame#innerCard {{
            background-color: {BG_CARD};
            border: 1px solid {BORDER};
            border-radius: 6px;
        }}
        QComboBox {{
            background-color: {BG_INPUT};
            color: {TEXT_PRIMARY};
            border: 1px solid {BORDER};
            border-radius: 6px;
            padding: 4px 10px;
            font-size: 11px;
            font-weight: 500;
        }}
        QComboBox:hover {{
            border-color: {TEXT_DIM};
        }}
        QComboBox:focus {{
            border-color: {ACCENT};
        }}
        QComboBox::drop-down {{
            border: none;
            width: 20px;
        }}
        QComboBox QAbstractItemView {{
            background-color: {BG_PANEL};
            color: {TEXT_PRIMARY};
            border: 1px solid {BORDER};
            selection-background-color: {BG_CARD};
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
                    f"QPushButton {{ background: {SUCCESS}; color: {BG_DARK}; border: none;"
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
            f"QPushButton {{ background: {ACCENT}; color: {BG_DARK}; border: none;"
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
                    f" QPushButton:hover {{ background: {ACCENT}; color: {BG_DARK}; border: none; }}"
                )
                resume_btn.clicked.connect(lambda _, sid=s_id: self._switch_to_session(sid))
                row_lay.addWidget(resume_btn)
            delete_btn = QPushButton("Delete")
            delete_btn.setFixedHeight(22)
            delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            delete_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER};"
                f" border-radius: 4px; font-size: 10px; font-weight: 600; padding: 0 6px; }}"
                f" QPushButton:hover {{ background: rgba(248, 81, 73, 0.15); color: {DANGER}; border-color: {DANGER}; }}"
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



class AerySettingsDialog(QDialog):
    """Enterprise-grade, modern AI, Project Profile & Earth Engine settings dialog."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        project_dir: str = "",
        initial_tab: str = "ai",
    ):
        super().__init__(parent)
        self.setWindowTitle("AeryQGIS Settings")
        self.setFixedSize(480, 500)
        self.setModal(True)
        self.setStyleSheet(_dialog_stylesheet())
        self._project_dir = (project_dir or "").strip()
        if not self._project_dir:
            try:
                from qgis.core import QgsProject
                pf = QgsProject.instance().fileName()
                if pf:
                    self._project_dir = os.path.dirname(pf)
            except Exception:
                self._project_dir = ""

        self._build_ui()
        self._refresh()
        self._refresh_gee_tab()
        tab_map = {"ai": 0, "profile": 1, "gee": 2}
        self._tabs.setCurrentIndex(tab_map.get(str(initial_tab).lower(), 0))

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        # Header with Logo
        header = QHBoxLayout()
        header.setSpacing(12)

        icon_lbl = QLabel()
        svg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "icons", "aery.svg")
        icon_lbl.setPixmap(_svg_pixmap(svg_path, 34))
        icon_lbl.setFixedSize(34, 34)
        icon_lbl.setStyleSheet(f"background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 6px; padding: 1px;")
        header.addWidget(icon_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        h_title = QLabel("AeryQGIS Settings")
        h_title.setStyleSheet(f"font-size: 15px; font-weight: 800; color: {TEXT_PRIMARY}; letter-spacing: -0.01em;")
        h_sub = QLabel("AI providers, project profile, and Google Earth Engine")
        h_sub.setStyleSheet(f"font-size: 11px; color: {TEXT_MUTED};")
        title_col.addWidget(h_title)
        title_col.addWidget(h_sub)
        header.addLayout(title_col)
        header.addStretch()

        root.addLayout(header)

        # Tabbed body
        self._tabs = QTabWidget()
        self._tabs.setStyleSheet(
            f"QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 8px; background: {BG_DARK}; top: -1px; }}"
            f"QTabBar::tab {{ background: {BG_PANEL}; color: {TEXT_MUTED}; border: 1px solid {BORDER}; "
            f"border-bottom: none; border-top-left-radius: 6px; border-top-right-radius: 6px; "
            f"padding: 6px 14px; font-size: 11px; font-weight: 600; margin-right: 3px; }}"
            f"QTabBar::tab:selected {{ background: {BG_CARD}; color: {ACCENT}; border-color: {BORDER_LIGHT}; }}"
        )

        # ── Tab 0: AI Provider ──
        ai_tab = QWidget()
        ai_lay = QVBoxLayout(ai_tab)
        ai_lay.setContentsMargins(12, 12, 12, 12)
        ai_lay.setSpacing(12)

        # Provider Card
        prov_card = QFrame()
        prov_card.setObjectName("card")
        prov_lay = QVBoxLayout(prov_card)
        prov_lay.setContentsMargins(14, 14, 14, 14)
        prov_lay.setSpacing(12)

        c1_hdr = QHBoxLayout()
        c1_title = QLabel("PROVIDER & CREDENTIALS")
        c1_title.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {TEXT_MUTED}; letter-spacing: 0.08em;")
        c1_hdr.addWidget(c1_title)
        c1_hdr.addStretch()

        self._status_badge = QLabel("Not Connected")
        self._status_badge.setFixedHeight(22)
        self._status_badge.setStyleSheet(
            f"background: rgba(248, 81, 73, 0.12); color: {DANGER}; border: 1px solid rgba(248, 81, 73, 0.3);"
            f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
        )
        c1_hdr.addWidget(self._status_badge)
        prov_lay.addLayout(c1_hdr)

        self._prov_combo = QComboBox()
        self._prov_combo.addItem("Kilo Gateway (free active models)", "kilo")
        self._prov_combo.addItem("Google Antigravity (Claude / Gemini)", "google-antigravity")
        self._prov_combo.currentIndexChanged.connect(self._on_provider_changed)
        self._prov_combo.setFixedHeight(32)
        prov_lay.addWidget(self._prov_combo)

        # Enterprise Auth Container
        auth_inner = QFrame()
        auth_inner.setObjectName("innerCard")
        auth_lay = QHBoxLayout(auth_inner)
        auth_lay.setContentsMargins(12, 10, 12, 10)
        auth_lay.setSpacing(10)

        auth_text = QVBoxLayout()
        auth_text.setSpacing(2)
        self._auth_status_title = QLabel("Device Flow Authentication")
        self._auth_status_title.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {TEXT_PRIMARY};")
        self._auth_status_sub = QLabel("One-click sign in via browser")
        self._auth_status_sub.setStyleSheet(f"font-size: 10px; color: {TEXT_MUTED};")
        auth_text.addWidget(self._auth_status_title)
        auth_text.addWidget(self._auth_status_sub)
        auth_lay.addLayout(auth_text, 1)

        self._auth_btn = QPushButton("Sign in with Kilo")
        self._auth_btn.setFixedHeight(30)
        self._auth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._auth_btn.setStyleSheet(
            f"QPushButton {{ background: {ACCENT}; color: {BG_DARK}; border: none;"
            f" border-radius: 6px; font-size: 11px; font-weight: 700; padding: 0 12px; }}"
            f" QPushButton:hover {{ background: {ACCENT_HOVER}; }}"
        )
        self._auth_btn.clicked.connect(self._on_auth_clicked)
        auth_lay.addWidget(self._auth_btn)

        prov_lay.addWidget(auth_inner)
        ai_lay.addWidget(prov_card)

        # Model Selection Card
        model_card = QFrame()
        model_card.setObjectName("card")
        model_lay = QVBoxLayout(model_card)
        model_lay.setContentsMargins(14, 14, 14, 14)
        model_lay.setSpacing(10)

        c2_title = QLabel("ACTIVE MODEL")
        c2_title.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {TEXT_MUTED}; letter-spacing: 0.08em;")
        model_lay.addWidget(c2_title)

        self._model_combo = QComboBox()
        self._model_combo.setFixedHeight(32)
        self._populate_models()
        self._model_combo.currentIndexChanged.connect(self._on_model_changed)
        model_lay.addWidget(self._model_combo)

        ai_lay.addWidget(model_card)
        ai_lay.addStretch()
        self._tabs.addTab(ai_tab, "AI Provider")

        # ── Tab 1: Project Profile ──
        prof_tab = QWidget()
        prof_lay = QVBoxLayout(prof_tab)
        prof_lay.setContentsMargins(12, 12, 12, 12)
        prof_lay.setSpacing(10)

        prof_card = QFrame()
        prof_card.setObjectName("card")
        pc_lay = QVBoxLayout(prof_card)
        pc_lay.setContentsMargins(14, 14, 14, 14)
        pc_lay.setSpacing(8)

        p_hdr = QLabel("SAVED PROJECT PROFILE")
        p_hdr.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {TEXT_MUTED}; letter-spacing: 0.08em;")
        pc_lay.addWidget(p_hdr)

        p_hint = QLabel(
            "Facts Aery remembers for this QGIS project (AOI, CRS conventions, goals). Max 500 tokens."
        )
        p_hint.setWordWrap(True)
        p_hint.setStyleSheet(f"font-size: 10.5px; color: {TEXT_MUTED};")
        pc_lay.addWidget(p_hint)

        self._profile_edit = QPlainTextEdit()
        self._profile_edit.setPlaceholderText("e.g. Study area is Tarkwa mining basin, EPSG:32630, focus on Sentinel-1 subsidence...")
        self._profile_edit.setStyleSheet(
            f"QPlainTextEdit {{ background: {BG_INPUT}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; "
            f"border-radius: 6px; padding: 8px; font-size: 11px; }}"
        )
        pc_lay.addWidget(self._profile_edit, 1)

        self._profile_status = QLabel("")
        self._profile_status.setStyleSheet(f"font-size: 10px; color: {TEXT_MUTED};")
        pc_lay.addWidget(self._profile_status)

        p_btns = QHBoxLayout()
        self._profile_save_btn = QPushButton("Save Profile")
        self._profile_save_btn.setFixedHeight(28)
        self._profile_save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._profile_save_btn.setStyleSheet(
            f"QPushButton {{ background: {ACCENT}; color: {BG_DARK}; border: none; "
            f"border-radius: 6px; font-size: 11px; font-weight: 700; padding: 0 12px; }}"
        )
        self._profile_save_btn.clicked.connect(self._save_project_profile)

        self._profile_clear_btn = QPushButton("Clear Profile")
        self._profile_clear_btn.setFixedHeight(28)
        self._profile_clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._profile_clear_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER_LIGHT}; "
            f"border-radius: 6px; font-size: 11px; font-weight: 600; padding: 0 12px; }}"
            f"QPushButton:hover {{ color: {DANGER}; border-color: {DANGER}; }}"
        )
        self._profile_clear_btn.clicked.connect(self._clear_project_profile)
        p_btns.addWidget(self._profile_save_btn)
        p_btns.addWidget(self._profile_clear_btn)
        p_btns.addStretch()
        pc_lay.addLayout(p_btns)

        prof_lay.addWidget(prof_card, 1)
        self._load_project_profile_tab()
        self._tabs.addTab(prof_tab, "Project Profile")

        # ── Tab 2: Earth Engine ──
        gee_tab = QWidget()
        gee_lay = QVBoxLayout(gee_tab)
        gee_lay.setContentsMargins(12, 12, 12, 12)
        gee_lay.setSpacing(12)

        gee_card = QFrame()
        gee_card.setObjectName("card")
        gc_lay = QVBoxLayout(gee_card)
        gc_lay.setContentsMargins(14, 14, 14, 14)
        gc_lay.setSpacing(10)

        g_hdr = QHBoxLayout()
        g_title = QLabel("GOOGLE EARTH ENGINE")
        g_title.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {TEXT_MUTED}; letter-spacing: 0.08em;")
        g_hdr.addWidget(g_title)
        g_hdr.addStretch()
        self._gee_badge = QLabel("Not Signed In")
        self._gee_badge.setFixedHeight(22)
        g_hdr.addWidget(self._gee_badge)
        gc_lay.addLayout(g_hdr)

        g_lbl = QLabel("Google Cloud Project ID")
        g_lbl.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {TEXT_PRIMARY};")
        gc_lay.addWidget(g_lbl)

        self._gee_project_edit = QLineEdit()
        self._gee_project_edit.setPlaceholderText("e.g. ee-your-project-id")
        self._gee_project_edit.setFixedHeight(32)
        self._gee_project_edit.setStyleSheet(
            f"QLineEdit {{ background: {BG_INPUT}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; "
            f"border-radius: 6px; padding: 0 10px; font-size: 11px; }}"
            f"QLineEdit:focus {{ border-color: {ACCENT}; }}"
        )
        gc_lay.addWidget(self._gee_project_edit)

        self._gee_msg = QLabel("Uses local Python earthengine-api OAuth credentials (~/.config/earthengine).")
        self._gee_msg.setWordWrap(True)
        self._gee_msg.setStyleSheet(f"font-size: 10px; color: {TEXT_MUTED};")
        gc_lay.addWidget(self._gee_msg)

        g_btns = QHBoxLayout()
        self._gee_signin_btn = QPushButton("Sign in with Google")
        self._gee_signin_btn.setFixedHeight(30)
        self._gee_signin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_signin_btn.setStyleSheet(
            f"QPushButton {{ background: {ACCENT}; color: {BG_DARK}; border: none; "
            f"border-radius: 6px; font-size: 11px; font-weight: 700; padding: 0 12px; }}"
        )
        self._gee_signin_btn.clicked.connect(self._on_gee_signin)

        self._gee_init_btn = QPushButton("Save && Test")
        self._gee_init_btn.setFixedHeight(30)
        self._gee_init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_init_btn.setStyleSheet(
            f"QPushButton {{ background: {BG_CARD}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER_LIGHT}; "
            f"border-radius: 6px; font-size: 11px; font-weight: 600; padding: 0 10px; }}"
        )
        self._gee_init_btn.clicked.connect(self._on_gee_save_and_test)

        self._gee_signout_btn = QPushButton("Disconnect")
        self._gee_signout_btn.setFixedHeight(30)
        self._gee_signout_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gee_signout_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER_LIGHT}; "
            f"border-radius: 6px; font-size: 11px; font-weight: 600; padding: 0 10px; }}"
            f"QPushButton:hover {{ color: {DANGER}; border-color: {DANGER}; }}"
        )
        self._gee_signout_btn.clicked.connect(self._on_gee_signout)

        g_btns.addWidget(self._gee_signin_btn)
        g_btns.addWidget(self._gee_init_btn)
        g_btns.addWidget(self._gee_signout_btn)
        g_btns.addStretch()
        gc_lay.addLayout(g_btns)

        gee_lay.addWidget(gee_card)
        gee_lay.addStretch()
        self._tabs.addTab(gee_tab, "Earth Engine")

        root.addWidget(self._tabs, 1)

        # Footer Actions
        footer = QHBoxLayout()
        footer.addStretch()

        done_btn = QPushButton("Done")
        done_btn.setFixedHeight(32)
        done_btn.setFixedWidth(85)
        done_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        done_btn.setStyleSheet(
            f"QPushButton {{ background: {ACCENT}; color: {BG_DARK}; border: none;"
            f" border-radius: 6px; font-size: 11px; font-weight: 700; }}"
            f" QPushButton:hover {{ background: {ACCENT_HOVER}; }}"
        )
        done_btn.clicked.connect(self._on_done)
        footer.addWidget(done_btn)

        root.addLayout(footer)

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
        else:
            clear_profile(self._project_dir)
            self._profile_status.setText("Project profile cleared.")

    def _clear_project_profile(self) -> None:
        if not self._project_dir:
            return
        from aery_plugin.project_profile import clear_profile
        clear_profile(self._project_dir)
        self._profile_edit.clear()
        self._profile_status.setText("Project profile cleared.")

    # ── Earth Engine Tab Helpers ───────────────────────────────────────────

    def _refresh_gee_tab(self) -> None:
        from aery_plugin.gee.gee_auth import get_gee_status, load_gee_project_id
        st = get_gee_status()
        self._gee_project_edit.setText(load_gee_project_id())
        if st.get("initialized"):
            self._gee_badge.setText("● Connected")
            self._gee_badge.setStyleSheet(
                f"background: rgba(63, 185, 80, 0.15); color: {SUCCESS}; border: 1px solid rgba(63, 185, 80, 0.3);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._gee_msg.setText(f"Earth Engine initialized (project: {st.get('project_id') or 'default'}).")
        elif st.get("authenticated"):
            self._gee_badge.setText("● Credentials Ready")
            self._gee_badge.setStyleSheet(
                f"background: rgba(45, 212, 191, 0.15); color: {ACCENT}; border: 1px solid rgba(45, 212, 191, 0.3);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._gee_msg.setText("OAuth credentials found. Click 'Save & Test' to initialize Earth Engine.")
        else:
            self._gee_badge.setText("● Not Signed In")
            self._gee_badge.setStyleSheet(
                f"background: rgba(248, 81, 73, 0.12); color: {DANGER}; border: 1px solid rgba(248, 81, 73, 0.3);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            if not st.get("ee_installed"):
                self._gee_msg.setText(st.get("error") or "earthengine-api is not installed.")

    def _on_gee_save_and_test(self) -> None:
        from aery_plugin.gee.gee_auth import initialize_gee, save_gee_project_id
        pid = self._gee_project_edit.text().strip()
        save_gee_project_id(pid)
        st = initialize_gee(project_id=pid)
        self._refresh_gee_tab()
        if st.get("initialized"):
            self._gee_msg.setText(f"Connected to Earth Engine (project: {pid or 'default'}).")
        else:
            self._gee_msg.setText(f"Error: {st.get('error') or 'Initialization failed.'}")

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
        for mid, mname in models:
            self._model_combo.addItem(f"{mname}  ({mid})", mid)
        self._model_combo.blockSignals(False)

    def _on_provider_changed(self) -> None:
        self._populate_models()
        self._refresh()

    def _provider_name(self) -> str:
        pid = self._prov_combo.currentData() or "kilo"
        return (oauth_helper.OAUTH_CONFIGS.get(pid) or {}).get("name", pid)

    def _provider_has_creds(self, pid: str) -> bool:
        auth = oauth_helper._load_auth()
        entry = auth.get(pid, {})
        return bool(
            entry.get("access") or entry.get("accessToken")
            or entry.get("access_token")
        )

    def _refresh(self) -> None:
        pid = self._prov_combo.currentData() or "kilo"
        has_creds = self._provider_has_creds(pid)

        if has_creds:
            self._status_badge.setText("● Connected")
            self._status_badge.setStyleSheet(
                f"background: rgba(63, 185, 80, 0.15); color: {SUCCESS}; border: 1px solid rgba(63, 185, 80, 0.3);"
                f" border-radius: 11px; font-size: 10px; font-weight: 600; padding: 0 8px;"
            )
            self._auth_status_title.setText("Authenticated Session")
            self._auth_status_sub.setText(f"{self._provider_name()} credentials verified & active in Vault")
            self._auth_btn.setText("Disconnect Account")
            self._auth_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {TEXT_MUTED}; border: 1px solid {BORDER_LIGHT};"
                f" border-radius: 6px; font-size: 11px; font-weight: 600; padding: 0 12px; }}"
                f" QPushButton:hover {{ background: rgba(248, 81, 73, 0.15); color: {DANGER}; border-color: {DANGER}; }}"
            )
        else:
            self._status_badge.setText("● Not Connected")
            self._status_badge.setStyleSheet(
                f"background: rgba(248, 81, 73, 0.12); color: {DANGER}; border: 1px solid rgba(248, 81, 73, 0.3);"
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
                f"QPushButton {{ background: {ACCENT}; color: {BG_DARK}; border: none;"
                f" border-radius: 6px; font-size: 11px; font-weight: 700; padding: 0 12px; }}"
                f" QPushButton:hover {{ background: {ACCENT_HOVER}; }}"
            )

        active = oauth_helper.get_active_provider()
        current_model = active.get("model", "") if active else ""
        if current_model and self._model_combo.findData(current_model) >= 0:
            self._model_combo.blockSignals(True)
            self._model_combo.setCurrentIndex(self._model_combo.findData(current_model))
            self._model_combo.blockSignals(False)

    def _on_auth_clicked(self) -> None:
        pid = self._prov_combo.currentData() or "kilo"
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
                self._refresh()
        else:
            if pid == "kilo":
                dlg = _DeviceFlowDialog("kilo", self)
                if dlg.exec():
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
                QMessageBox.information(self, "Connected", f"{self._provider_name()} connected successfully.")
            else:
                QMessageBox.warning(self, "Timed Out", "Sign-in timed out. Please try again.")
            self._refresh()

        QTimer.singleShot(500, _poll)

    def _on_model_changed(self, index: int) -> None:
        pid = self._prov_combo.currentData() or "kilo"
        model_id = self._model_combo.itemData(index)
        if model_id:
            oauth_helper.set_active_provider(pid, model_id)


# Backward-compatibility aliases
AeryConfigDialog = AerySettingsDialog
AuthMethodWizard = AerySettingsDialog
ModelSwitcherDialog = AerySettingsDialog
