"""Aery QGIS v2 plugin entry point — floating Aerynel-style capsule HUD."""

from __future__ import annotations

import os
import threading
from typing import Optional

from PyQt6.QtGui import QAction, QIcon, QKeySequence
from qgis.core import QgsProject

from aery_plugin.agent import Agent
from aery_plugin.hud_capsule import AeryFloatingHud
from aery_plugin.logger import logger
from aery_plugin.provider_settings import AerySettingsDialog
from aery_plugin.qgis_executor import QGISCodeExecutor


class AeryPlugin:
    """Mounts the floating GeoAI capsule over QGIS's map canvas."""

    def __init__(self, iface):
        self.iface = iface
        self.executor: Optional[QGISCodeExecutor] = None
        self.agent: Optional[Agent] = None
        self.hud: Optional[AeryFloatingHud] = None
        self.action: Optional[QAction] = None

    def initGui(self) -> None:
        try:
            from aery_plugin.processing_hardening import restore_datum_prompt_after_crash
            restore_datum_prompt_after_crash()
        except Exception as exc:
            logger.debug("v2: restore_datum_prompt_after_crash skipped: %s", exc)
        try:
            from aery_plugin.context_utils import install_qgis_log_watcher
            install_qgis_log_watcher()
        except Exception as exc:
            logger.debug("v2: install_qgis_log_watcher skipped: %s", exc)

        self.executor = QGISCodeExecutor(iface=self.iface)
        self.executor.start_socket_server()

        self.agent = Agent(executor=self.executor, iface=self.iface)
        project_path = QgsProject.instance().fileName()
        if project_path:
            try:
                self.agent.start_session(os.path.dirname(project_path))
            except Exception as exc:
                logger.debug("v2: start_session skipped: %s", exc)

        self.hud = AeryFloatingHud(
            iface=self.iface,
            agent=self.agent,
            on_open_settings=self._open_settings,
        )
        # Default to plan mode: agent proposes, user approves the whole plan.
        try:
            self.agent.tools.set_permission_mode("default")
        except Exception:
            pass

        icon_path = os.path.join(os.path.dirname(__file__), "resources", "icons", "aery.svg")
        icon = QIcon(icon_path) if os.path.exists(icon_path) else QIcon()
        self.action = QAction(icon, "Aery GeoAI", self.iface.mainWindow())
        self.action.setShortcut(QKeySequence("Ctrl+Shift+A"))
        self.action.setToolTip("Toggle or focus the floating Aery GeoAI capsule (Ctrl+Shift+A)")
        self.action.triggered.connect(self._toggle_or_focus)
        self.iface.addPluginToMenu("Aery", self.action)
        if hasattr(self.iface, "addToolBarIcon"):
            self.iface.addToolBarIcon(self.action)

        # Refresh live model catalogs in background (non-blocking)
        threading.Thread(target=self._refresh_model_catalogs, daemon=True).start()

        # Invalidate diff-gated context cache & refresh contextual HUD chips
        proj = QgsProject.instance()
        proj.readProject.connect(self._on_project_changed)
        proj.projectSaved.connect(self._on_project_changed)
        proj.layersAdded.connect(self._on_layers_changed)
        proj.layersRemoved.connect(self._on_layers_changed)
        if hasattr(self.iface, "currentLayerChanged"):
            try:
                self.iface.currentLayerChanged.connect(self._on_layers_changed)
            except Exception as exc:
                logger.debug("v2: currentLayerChanged connect skipped: %s", exc)

    def _toggle_or_focus(self) -> None:
        if self.hud is None:
            return
        if not self.hud.is_expanded:
            self.hud.expand()
            self.hud.focus_capsule()
        else:
            self.hud.collapse()

    def _open_settings(self, initial_tab: str = "ai") -> None:
        parent = self.iface.mainWindow() if self.iface is not None else None
        project_dir = getattr(self.agent, "_project_dir", "") if self.agent is not None else ""
        dlg = AerySettingsDialog(
            parent,
            project_dir=project_dir,
            initial_tab=initial_tab,
            agent=self.agent,
        )
        dlg.exec()
        if self.agent is not None:
            try:
                self.agent.reinitialize()
            except Exception as exc:
                logger.debug("v2: reinitialize after settings failed: %s", exc)
        if self.hud is not None:
            self.hud.refresh_provider_label()
            if hasattr(self.hud, "refresh_gee_status"):
                self.hud.refresh_gee_status()

    def _refresh_model_catalogs(self) -> None:
        try:
            from aery_plugin.core.ai import auth
            if hasattr(auth, "refresh_kilo_models"):
                auth.refresh_kilo_models()
            if hasattr(auth, "refresh_antigravity_models"):
                auth.refresh_antigravity_models()
        except Exception as exc:
            logger.debug("v2: background model refresh skipped: %s", exc)

    def _on_project_changed(self, *_args) -> None:
        if self.agent is not None:
            project_path = QgsProject.instance().fileName()
            if project_path:
                project_dir = os.path.dirname(project_path)
                if (
                    ".aery_checkpoints" not in project_dir
                    and getattr(self.agent, "_project_dir", None) != project_dir
                ):
                    try:
                        self.agent.start_session(project_dir)
                    except Exception as exc:
                        logger.debug("v2: start_session on project change skipped: %s", exc)
            self.agent.invalidate_project_context()
        if self.hud is not None and hasattr(self.hud, "on_project_changed"):
            self.hud.on_project_changed()

    def _on_layers_changed(self, *_args) -> None:
        if self.agent is not None:
            self.agent.invalidate_project_context()
        if self.hud is not None and hasattr(self.hud, "refresh_contextual_chips"):
            self.hud.refresh_contextual_chips()

    def unload(self) -> None:
        proj = QgsProject.instance()
        for sig, slot in (
            (proj.readProject, self._on_project_changed),
            (proj.projectSaved, self._on_project_changed),
            (proj.layersAdded, self._on_layers_changed),
            (proj.layersRemoved, self._on_layers_changed),
        ):
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        if hasattr(self.iface, "currentLayerChanged"):
            try:
                self.iface.currentLayerChanged.disconnect(self._on_layers_changed)
            except Exception:
                pass

        if self.hud is not None:
            self.hud.close()
            self.hud.deleteLater()
            self.hud = None

        if self.action is not None:
            try:
                self.iface.removePluginMenu("Aery", self.action)
            except Exception:
                pass
            if hasattr(self.iface, "removeToolBarIcon"):
                try:
                    self.iface.removeToolBarIcon(self.action)
                except Exception:
                    pass
            self.action = None

        if self.executor is not None:
            try:
                self.executor.shutdown()
            except Exception:
                pass
            self.executor = None
