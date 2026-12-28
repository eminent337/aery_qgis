"""Lean Aery QGIS v2 Agent matching Aerynel's AssistantSession design.

Key design guarantees:
  - Single source of truth for provider/model (`oauth_helper.get_active_provider`).
  - Strictly pinned model (no silent failover to unconfigured providers).
  - Static system prompt + diff-gated live `Current viewport:` & `Current layers:`
    injected only onto outbound API messages (history & bubbles stay clean).
  - Full Gemini 3 `thoughtSignature` preservation across streamed tool calls.
  - Background QThread running asyncio cleanly without freezing QGIS.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import threading
from typing import Callable, Optional

from aery_plugin import oauth_helper
from aery_plugin.agent_dispatcher import ToolDispatcher
from aery_plugin.agent_permissions import PermissionManager
from aery_plugin.context_utils import format_compact_layers, format_compact_viewport
from aery_plugin.llm_client import APIError, _split_data_uri, create_client, parse_render_look_payload
from aery_plugin.logger import logger
from aery_plugin.prompts import build_system_prompt, classify_task_profile
from aery_plugin.project_profile import load_profile
from aery_plugin.tool_policy import READ_ONLY_TOOLS
from aery_plugin.tools import ToolRegistry

try:
    from PyQt6.QtCore import QObject, QThread, pyqtSignal, pyqtSlot
    _HAS_PYQT6 = True
except ImportError:
    QObject = object  # type: ignore[misc,assignment]
    QThread = None  # type: ignore[assignment]
    pyqtSignal = None  # type: ignore[assignment]
    pyqtSlot = lambda *a, **k: (lambda fn: fn)  # type: ignore[assignment]
    _HAS_PYQT6 = False

DESTRUCTIVE_TOOLS = frozenset({
    "remove_layer",
    "run_shell",
    "run_python_script",
    "pip_install",
    "delete_layers",
    "project.write",
    "layer.commitChanges",
})


def _format_llm_recovery_error(exc: Exception) -> str:
    """Convert low-level token-limit or malformed-JSON LLM failures into actionable guidance."""
    text = f"{type(exc).__name__}: {exc}".lower()
    original = str(exc).strip() or type(exc).__name__
    if any(
        m in text
        for m in (
            "maxtokensreachedexception",
            "max_tokens",
            "stop_reason=max_tokens",
            "stop reason: max_tokens",
            "maximum token limit",
            "exceeded the maximum output token",
        )
    ):
        return (
            "The model reached its output-token limit before completing this step.\n"
            f"Details: {original}\n"
            "How to recover: retry with a smaller single step, specify exact layer names, "
            "or switch to a model with a higher output token cap."
        )
    if any(
        m in text
        for m in (
            "failed to parse json",
            "jsondecodeerror",
            "unexpected end of json",
            "expecting value",
            "unterminated string",
        )
    ):
        return (
            "The model returned malformed or truncated JSON while forming a tool call.\n"
            f"Details: {original}\n"
            "How to recover: break the request into smaller steps or name the exact layer "
            "and desired output file."
        )
    return f"API error: {original}"


def _is_image_data_uri(value: object) -> bool:
    return isinstance(value, str) and value.lstrip().startswith("data:image/")


def _content_has_images(content: object) -> bool:
    if isinstance(content, str):
        return _is_image_data_uri(content)
    if isinstance(content, list):
        return any(
            isinstance(b, dict) and b.get("type") == "image_url"
            for b in content
        )
    return False


def _unpack_qa_capture(val: object) -> tuple[Optional[str], dict]:
    """Normalize visual QA capture output (plain data URI str or ``(data_uri, diagnostics)``)."""
    if val is None:
        return None, {}
    if isinstance(val, str):
        if val.startswith("data:image/") and len(val) > 64:
            return val, {}
        return None, {}
    if isinstance(val, (tuple, list)) and len(val) >= 2:
        uri = val[0]
        diag = val[1] if isinstance(val[1], dict) else {}
        if isinstance(uri, str) and uri.startswith("data:image/") and len(uri) > 64:
            return uri, diag
    return None, {}


def _attach_visual_qa_to_pair(pair: list[dict], note_text: str, data_uri: str) -> None:
    """Attach a multimodal visual QA image + text note to OpenAI/Gemini or Anthropic tool pairs."""
    if not isinstance(pair, list) or len(pair) < 2 or not isinstance(pair[1], dict):
        return
    msg = pair[1]
    if msg.get("role") == "tool":
        existing = msg.get("content", "")
        if isinstance(existing, list):
            blocks = list(existing)
            blocks.append({"type": "text", "text": note_text.strip()})
            blocks.append({"type": "image_url", "image_url": {"url": data_uri}})
            msg["content"] = blocks
        else:
            msg["content"] = [
                {"type": "text", "text": str(existing) + note_text},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ]
    elif msg.get("role") == "user" and isinstance(msg.get("content"), list):
        mime, b64 = _split_data_uri(data_uri)
        if not b64:
            return
        for block in msg["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                c = block.get("content")
                if isinstance(c, list):
                    blocks = list(c)
                else:
                    blocks = [{"type": "text", "text": str(c or "")}]
                blocks.append({"type": "text", "text": note_text.strip()})
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime or "image/png", "data": b64},
                })
                block["content"] = blocks
                return


def _format_qa_diagnostics(diag: dict) -> str:
    if not isinstance(diag, dict) or not diag:
        return ""
    import json as _json
    extra = ""
    occ = diag.get("occluded_layers")
    sw = diag.get("structural_warnings")
    has_hillshade_occ = isinstance(occ, list) and any(
        isinstance(item, dict) and "hillshade" in str(item.get("covered_by") or "").lower()
        for item in occ
    )
    has_overlap_sw = isinstance(sw, list) and any(
        any(tok in str(w).lower() for tok in ("covered by opaque", "hidden below", "below "))
        for w in sw
    )
    if has_hillshade_occ:
        extra = (
            "\nRemediation: Do NOT hide Hillshade or WorldCover — set Hillshade "
            "blend_mode='multiply', opacity=0.35 so terrain relief blends cleanly over basemap/land cover."
        )
    elif has_overlap_sw or (isinstance(occ, list) and occ):
        extra = (
            "\nRemediation: Fix overlapping layers by adjusting opacity (0.40–0.65), "
            "setting blend_mode='multiply' on Hillshade, or reordering — do NOT hide "
            "requested GEE/WorldCover/JRC/Hillshade layers."
        )
    try:
        return f"\nDiagnostics: {_json.dumps(diag, ensure_ascii=False)}{extra}"
    except Exception:
        return extra


def _qa_has_defects(diag: dict) -> bool:
    if not isinstance(diag, dict):
        return False
    if diag.get("is_blank") or diag.get("dark_opaque_raster_cover"):
        return True
    for k in (
        "occluded_layers",
        "off_extent_layers",
        "out_of_scale_layers",
        "structural_warnings",
        "color_collisions",
        "partial_raster_coverage",
    ):
        if diag.get(k):
            return True
    if isinstance(diag.get("layout_qa"), dict) and diag["layout_qa"].get("numeric_audit_warnings"):
        return True
    furn = diag.get("furniture")
    if isinstance(furn, dict):
        if furn.get("basemaps_in_legend") or furn.get("overlay_overlaps") or furn.get("missing") or furn.get("legend_layers_without_swatches"):
            return True
    return False


def _extract_qa_defect_summaries(diag: dict) -> list[str]:
    """Return short human-readable summaries for all detected visual QA defects."""
    if not isinstance(diag, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(msg: str) -> None:
        clean = str(msg or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)

    if diag.get("is_blank"):
        _add("Canvas/layout appears blank.")
    if diag.get("dark_opaque_raster_cover"):
        _add("Opaque dark raster cover detected (adjust opacity/blend_mode or styling).")
    for w in diag.get("structural_warnings") or []:
        _add(str(w))
    for item in diag.get("occluded_layers") or []:
        if isinstance(item, dict):
            _add(f"Layer '{item.get('layer')}' is occluded by '{item.get('covered_by')}'.")
        else:
            _add(str(item))
    for item in diag.get("off_extent_layers") or []:
        _add(f"Layer off current extent: {item}")
    for item in diag.get("out_of_scale_layers") or []:
        _add(f"Layer hidden by scale visibility: {item}")
    for item in diag.get("color_collisions") or []:
        _add(str(item))
    for item in diag.get("partial_raster_coverage") or []:
        if isinstance(item, dict):
            _add(item.get("warning") or f"Partial raster coverage: {item}")
        else:
            _add(str(item))
    lqa = diag.get("layout_qa")
    if isinstance(lqa, dict):
        for w in lqa.get("numeric_audit_warnings") or []:
            _add(str(w))
    furn = diag.get("furniture")
    if isinstance(furn, dict):
        if furn.get("basemaps_in_legend"):
            _add(f"Basemap/reference layer(s) in legend: {furn.get('basemaps_in_legend')}")
        if furn.get("overlay_overlaps"):
            _add(f"Layout overlay overlap(s): {furn.get('overlay_overlaps')}")
        if furn.get("missing"):
            _add(f"Missing layout furniture: {furn.get('missing')}")
        if furn.get("legend_layers_without_swatches"):
            _add(
                f"Legend layer(s) without color swatches (pre-rendered XYZ/WMS/GEE tiles): "
                f"{furn.get('legend_layers_without_swatches')} — add a styled vector/local raster copy or a manual legend key/note."
            )
    return out


class _AgentWorker(QObject):
    """Runs one async agent turn on a background QThread."""

    finished = pyqtSignal(str) if _HAS_PYQT6 else None
    error = pyqtSignal(str) if _HAS_PYQT6 else None
    agent_event = pyqtSignal(dict) if _HAS_PYQT6 else None

    def __init__(self, agent: "Agent"):
        super().__init__()
        self._agent = agent
        self._message = ""

    def set_message(self, message: str) -> None:
        self._message = message

    @pyqtSlot()
    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        cancel_ev = asyncio.Event()
        self._agent._cancel_event = cancel_ev
        self._agent._cancel_loop = loop
        try:
            reply = loop.run_until_complete(
                self._agent.run(self._message, on_event=self._emit_event)
            )
            if self.finished:
                self.finished.emit(reply or "")
        except asyncio.CancelledError:
            if self.finished:
                self.finished.emit("[cancelled by user]")
        except Exception as exc:
            logger.exception("[Aery v2] worker error")
            if self.error:
                self.error.emit(str(exc))
        finally:
            self._agent._cancel_event = None
            self._agent._cancel_loop = None
            try:
                loop.close()
            except Exception:
                pass

    def _emit_event(self, payload: dict) -> None:
        if self.agent_event:
            self.agent_event.emit(payload)


class Agent(QObject):
    """Geospatial AI agent with Aerynel-style floating HUD lifecycle."""

    finished = pyqtSignal(str) if _HAS_PYQT6 else None
    error = pyqtSignal(str) if _HAS_PYQT6 else None
    agent_event = pyqtSignal(dict) if _HAS_PYQT6 else None

    MAX_TOOL_RESULT_CHARS = 12_000
    MAX_HISTORY_MESSAGES = 120
    MAX_TURNS = 60
    _STYLE_VISUAL_TOOLS = frozenset({
        "set_layer_style",
        "reorder_layers",
        "toggle_layer_visibility",
        "zoom_to_layer",
    })
    _QUIET_NON_MILESTONE_TOOLS = frozenset({
        "zoom_to_layer",
        "export_layer",
        "export_webmap",
        "multi_map_layout",
        "save_project",
        "project_hygiene",
        "run_qgis_code",
        "create_qgis_model",
        "run_qgis_model",
        "capture_canvas",
        "inspect_image",
        "read_image",
    })
    _SCOPING_DISCOVERY_TOOLS = frozenset({
        "get_project_context",
        "get_layer_schema",
        "query_features",
        "capture_canvas",
        "discover_qgis_algorithms",
        "get_algorithm_parameters",
        "validate_algorithm_run",
        "search_gee_catalog",
        "search_stac",
        "search_sentinel1_live_scenes",
        "search_sentinel2_recent_scenes",
        "search_open_data",
        "geocode_place",
        "list_map_themes",
        "web_search",
        "web_fetch",
    })
    _MAX_SCOPING_TURNS = 3

    def __init__(
        self,
        executor=None,
        iface=None,
        auto_checkpoint: bool = True,
        auto_persist_memory: bool = True,
        auto_visual_qa: bool = True,
    ):
        super().__init__()
        self.executor = executor
        self.iface = iface
        self.auto_checkpoint = bool(auto_checkpoint)
        self.auto_persist_memory = bool(auto_persist_memory)
        self.auto_visual_qa = bool(auto_visual_qa)
        self._last_auto_checkpoint_id: Optional[str] = None
        self.permissions = PermissionManager()
        self.tools = ToolRegistry(executor, iface, agent=self)
        self.tools._permissions = self.permissions
        self.dispatcher = ToolDispatcher(self)

        self._client = None
        self._provider_id: str = ""
        self._provider_name: str = ""
        self._model: str = ""
        self._system_prompt: str = build_system_prompt("", "")

        self._messages: list[dict] = []
        self._session_id: Optional[str] = None
        self._project_dir: Optional[str] = None
        # Baseline layer IDs distinguish layers present when the session began
        # from layers added later. We deliberately call these "session-added"
        # rather than "agent-created" because users can add layers too.
        self._initial_layer_ids: set[str] = set()

        self._last_viewport: Optional[str] = None
        self._last_layer_context: Optional[str] = None
        self._pending_turn_snapshot: Optional[tuple[Optional[str], Optional[str]]] = None

        self._lock = threading.RLock()
        self._cancelled = False
        self._is_running = False
        self._steer_queue: list[str] = []
        self._active_plan: str = ""
        self._active_aoi: Optional[dict[str, Any]] = None
        self._cancel_event: Optional[asyncio.Event] = None
        self._cancel_loop: Optional[asyncio.AbstractEventLoop] = None

        if _HAS_PYQT6:
            self._worker = _AgentWorker(self)
            self._thread = QThread()
            self._worker.moveToThread(self._thread)
            self._thread.started.connect(self._worker.run)
            self._worker.finished.connect(self._on_worker_finished)
            self._worker.error.connect(self._on_worker_error)
            self._worker.agent_event.connect(self._on_worker_event)
            self._worker.finished.connect(self._thread.quit)
            self._worker.error.connect(self._thread.quit)
        else:
            self._worker = None
            self._thread = None

    # ── Provider & Credential Resolution (single source of truth) ──────────

    @staticmethod
    def _resolve_active_selection() -> tuple[str, str, dict]:
        """Return `(provider_id, model, auth_entry)` from oauth_helper alone."""
        active = oauth_helper.get_active_provider()
        if active and active.get("id"):
            pid = str(active["id"])
            model = str(active.get("model") or "")
            entry = oauth_helper.get_auth_entry(pid) or {}
            return pid, model, entry

        # Fallback: first connected provider in oauth_helper
        for p in oauth_helper.get_all_providers():
            if p.get("connected"):
                pid = str(p["id"])
                models = p.get("models") or []
                model = str(models[0]) if models else ""
                entry = oauth_helper.get_auth_entry(pid) or {}
                return pid, model, entry

        raise RuntimeError(
            "No AI provider is signed in. Click the provider pill to sign in with "
            "Google Antigravity or Kilo Gateway."
        )

    def get_active_display(self) -> tuple[str, str, str]:
        """Return `(provider_id, display_name, model)` matching what run() calls."""
        pid = self._provider_id
        model = self._model
        if not pid:
            try:
                pid, model, _ = self._resolve_active_selection()
            except Exception:
                return "", "Sign in", ""
        cfg = oauth_helper.OAUTH_CONFIGS.get(pid, {})
        name = cfg.get("name") or pid
        if pid == "google-antigravity":
            name = "Antigravity"
        return pid, name, model

    def initialize(self) -> None:
        pid, model, entry = self._resolve_active_selection()
        client, resolved_model = create_client(pid, entry, model)
        self._client = client
        self._provider_id = pid
        self._model = resolved_model
        cfg = oauth_helper.OAUTH_CONFIGS.get(pid, {})
        self._provider_name = "Antigravity" if pid == "google-antigravity" else (cfg.get("name") or pid)

    def reinitialize(self) -> None:
        """Close previous client safely (Python 3.14+) and reload active provider."""
        if self._client is not None and hasattr(self._client, "close"):
            try:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(self._client.close())
            except Exception:
                logger.debug("[Aery v2] client close during reinitialize failed")
        self._client = None
        self._provider_id = ""
        self._provider_name = ""
        self._model = ""
        self._last_viewport = None
        self._last_layer_context = None
        self.initialize()

    # ── Qt Thread Lifecycle ────────────────────────────────────────────────

    def is_busy(self) -> bool:
        return bool(self._thread and self._thread.isRunning())

    def start(self, user_message: str) -> None:
        if not self._worker or not self._thread:
            raise RuntimeError("PyQt6 QThread unavailable; call await agent.run(...) directly.")
        if self._thread.isRunning():
            return
        self._cancelled = False
        # Capture viewport, layer snapshot, and session-added layers safely on
        # the Qt main thread before the background QThread starts.
        try:
            self._pending_turn_snapshot = (
                format_compact_viewport(self.iface),
                format_compact_layers(iface=self.iface),
                self._session_added_layers(),
            )
        except Exception:
            self._pending_turn_snapshot = None
        self._worker.set_message(user_message)
        self._thread.start()

    def start_with_images(self, user_message: str, images: list[tuple[str, str]]) -> None:
        blocks: list[dict] = []
        if user_message:
            blocks.append({"type": "text", "text": user_message})
        notes: list[str] = []
        for path, data_url in images:
            blocks.append({"type": "image_url", "image_url": {"url": data_url}})
            notes.append(f"Attached image file: {path}")
        if notes:
            blocks.append({
                "type": "text",
                "text": "[" + "; ".join(notes) + "]",
            })
        with self._lock:
            self._messages.append({"role": "user", "content": blocks})
        self.start(user_message)

    def cancel(self) -> None:
        self._cancelled = True
        self.permissions.cancel_all()
        if self.executor is not None and hasattr(self.executor, "cancel"):
            try:
                self.executor.cancel()
            except Exception:
                pass
        if self._cancel_event is not None and self._cancel_loop is not None:
            try:
                self._cancel_loop.call_soon_threadsafe(self._cancel_event.set)
            except Exception:
                pass

    def resolve_permission(self, request_id: str, approved: bool, always: bool = False) -> None:
        self.permissions.resolve(request_id, approved, always)

    def _on_worker_finished(self, reply: str) -> None:
        if self.finished:
            self.finished.emit(reply)

    def _on_worker_error(self, msg: str) -> None:
        if self.error:
            self.error.emit(msg)

    def _on_worker_event(self, payload: dict) -> None:
        if self.agent_event:
            self.agent_event.emit(payload)

    # ── Session & History ──────────────────────────────────────────────────

    def invalidate_project_context(self) -> None:
        self._last_viewport = None
        self._last_layer_context = None
        if hasattr(self.tools, "invalidate_project_context"):
            try:
                self.tools.invalidate_project_context()
            except Exception:
                pass

    def start_session(self, project_dir: str) -> str:
        import uuid
        with self._lock:
            self._project_dir = project_dir
            self._session_id = uuid.uuid4().hex[:12]
            self._last_viewport = None
            self._last_layer_context = None
            if self._is_gui_thread():
                try:
                    from qgis.core import QgsProject
                    self._initial_layer_ids = set(QgsProject.instance().mapLayers().keys())
                except Exception:
                    self._initial_layer_ids = set()
            else:
                self._initial_layer_ids = set()
        return self._session_id

    def resume_session(self, project_dir: str, session_id: str) -> list[dict]:
        """Load a saved project chat session into active agent state."""
        from aery_plugin.session import load_session
        self.cancel()
        loaded = load_session(project_dir, session_id)
        msgs = [
            m for m in loaded
            if isinstance(m, dict) and m.get("role") in ("user", "assistant", "tool")
        ]
        with self._lock:
            if self._thread and self._thread.isRunning():
                self._thread.quit()
                self._thread.wait(500)
            self._project_dir = project_dir
            self._session_id = session_id
            self._messages = list(msgs)
            self._active_plan = ""
            self._last_viewport = None
            self._last_layer_context = None
            self.permissions.reset_session()
            return list(self._messages)

    def get_history(self) -> list[dict]:
        with self._lock:
            return list(self._messages)

    def reset(self) -> None:
        self.cancel()
        with self._lock:
            if self._thread and self._thread.isRunning():
                self._thread.quit()
                self._thread.wait(500)
            self._messages = []
            self._last_viewport = None
            self._last_layer_context = None
            self._active_plan = ""
            self.permissions.reset_session()
            if self.executor is not None and hasattr(self.executor, "clear_user_vars"):
                try:
                    self.executor.clear_user_vars()
                except Exception:
                    pass
            if self._project_dir:
                import uuid
                self._session_id = uuid.uuid4().hex[:12]

    def _persist_message(self, msg: dict) -> None:
        if not self._project_dir or not self._session_id:
            return
        try:
            from aery_plugin.session import append_message
            append_message(self._project_dir, self._session_id, msg)
        except Exception:
            pass

    def _trim_messages(self) -> None:
        with self._lock:
            for msg in self._messages:
                if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
                    if len(msg["content"]) > self.MAX_TOOL_RESULT_CHARS and not _is_image_data_uri(msg["content"]):
                        msg["content"] = msg["content"][: self.MAX_TOOL_RESULT_CHARS] + " ...[truncated]"

            def _last_user_index() -> int:
                for i in range(len(self._messages) - 1, -1, -1):
                    if self._messages[i].get("role") == "user":
                        return i
                return -1

            while len(self._messages) > self.MAX_HISTORY_MESSAGES:
                last_user_idx = _last_user_index()
                if last_user_idx > 0:
                    # Drop the oldest completed turn up to (never past) the active user message.
                    next_user_idx = last_user_idx
                    for i in range(1, last_user_idx):
                        if self._messages[i].get("role") == "user":
                            next_user_idx = i
                            break
                    del self._messages[:next_user_idx]
                elif last_user_idx == 0 and len(self._messages) > 3:
                    # Preserve the active user prompt at index 0; drop oldest assistant+tool group.
                    self._messages.pop(1)
                    while len(self._messages) > 1 and self._messages[1].get("role") == "tool":
                        self._messages.pop(1)
                else:
                    break

            # Only strip orphaned assistant(tool_calls)/tool messages strictly before last_user_idx.
            last_user_idx = _last_user_index()
            while self._messages and last_user_idx > 0:
                head = self._messages[0]
                role = head.get("role")
                if role == "tool" or (role == "assistant" and head.get("tool_calls")):
                    self._messages.pop(0)
                    last_user_idx -= 1
                else:
                    break

    # ── Error Diagnosis ────────────────────────────────────────────────────

    @staticmethod
    def _diagnose_error(error_str: str, tool_name: str = "") -> str:
        try:
            from aery_plugin.error_classifier import classify_from_string, wrap_tool_error
            return wrap_tool_error(tool_name, error_str)
        except Exception:
            lines = error_str.strip().splitlines()
            return "\n".join(lines[-12:]) if len(lines) > 15 else error_str

    def _model_max_tokens(self) -> int:
        try:
            from aery_plugin.providers import get_model
            m = get_model(self._provider_id, self._model)
            if m and getattr(m, "max_tokens", None):
                return int(m.max_tokens)
        except Exception:
            pass
        return 8192

    # ── Core Turn Loop ─────────────────────────────────────────────────────

    def _capture_compact_layers(self, query_text: str = "") -> str:
        """Read compact layer summary safely on the QGIS main GUI thread."""
        try:
            if self._is_gui_thread():
                return format_compact_layers(iface=self.iface, query_text=query_text)
            if self.executor is None:
                return "(unavailable)"
            code = (
                "from aery_plugin.context_utils import format_compact_layers\n"
                f"result = format_compact_layers(iface=iface, query_text={query_text!r})\n"
            )
            res = self._run_hook_on_main_thread(code, timeout=15, parse_json=False)
            return res if isinstance(res, str) and res else "(unavailable)"
        except Exception:
            return "(unavailable)"

    def _capture_compact_viewport(self) -> Optional[str]:
        """Read compact viewport summary safely on the QGIS main GUI thread."""
        try:
            if self._is_gui_thread():
                return format_compact_viewport(self.iface)
            if self.executor is None:
                return None
            code = (
                "from aery_plugin.context_utils import format_compact_viewport\n"
                "result = format_compact_viewport(iface)\n"
            )
            res = self._run_hook_on_main_thread(code, timeout=15, parse_json=False)
            return res if isinstance(res, str) and res else None
        except Exception:
            return None

    def _session_added_layers(self) -> str:
        """Return a compact, honest list of layers added after session start."""
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return ""
                init_ids = sorted(str(x) for x in self._initial_layer_ids)
                code = (
                    "from qgis.core import QgsProject\n"
                    f"_init_ids = set({init_ids!r})\n"
                    "_current = QgsProject.instance().mapLayers()\n"
                    "_names = [l.name() for lid, l in _current.items() if lid not in _init_ids]\n"
                    "result = ', '.join(_names[:12]) + (' …' if len(_names) > 12 else '')\n"
                )
                res = self._run_hook_on_main_thread(code, timeout=15, parse_json=False)
                return res if isinstance(res, str) else ""
            from qgis.core import QgsProject
            current = QgsProject.instance().mapLayers()
            names = [layer.name() for lid, layer in current.items() if lid not in self._initial_layer_ids]
            return ", ".join(names[:12]) + (" …" if len(names) > 12 else "")
        except Exception:
            return ""

    def set_active_aoi(self, aoi: Optional[dict[str, Any]]) -> None:
        """Pin a user-selected AOI dict (or None to clear) for subsequent turns."""
        with self._lock:
            self._active_aoi = dict(aoi) if isinstance(aoi, dict) and aoi.get("mode") else None

    def get_active_aoi(self) -> Optional[dict[str, Any]]:
        """Return a copy of the currently pinned AOI dict, if any."""
        with self._lock:
            return dict(self._active_aoi) if isinstance(self._active_aoi, dict) else None

    def _build_turn_context_prefix(self, user_message: str = "") -> str:
        sections: list[str] = []
        aoi = self.get_active_aoi()
        if aoi:
            try:
                from aery_plugin.aoi_capture import format_aoi_context
                aoi_txt = format_aoi_context(aoi)
                if aoi_txt:
                    sections.append(aoi_txt)
            except Exception:
                pass
        snap = self._pending_turn_snapshot
        self._pending_turn_snapshot = None
        if snap is not None:
            if len(snap) >= 3:
                viewport, layers_ctx, session_added = snap[0], snap[1], snap[2]
            else:
                viewport, layers_ctx = snap[0], snap[1]
                session_added = self._session_added_layers()
        else:
            viewport = self._capture_compact_viewport()
            layers_ctx = self._capture_compact_layers(query_text=user_message)
            session_added = self._session_added_layers()
        # State is compact and included every turn: correctness matters more
        # than saving a small number of prompt tokens.
        if viewport:
            sections.append(f"Current viewport: {viewport}")
            self._last_viewport = viewport
        if layers_ctx and layers_ctx != "(unavailable)":
            sections.append(f"Current layers:\n{layers_ctx}")
            self._last_layer_context = layers_ctx
        if session_added:
            sections.append(f"Layers added since this session started: {session_added}")
        try:
            from aery_plugin.context_utils import recent_qgis_log_problems
            probs = recent_qgis_log_problems(3)
            if probs:
                sections.append("Recent QGIS log warnings:\n" + "\n".join(f"- {w}" for w in probs))
        except Exception:
            pass
        try:
            if self.executor is not None and hasattr(self.executor, "get_kept_var_names"):
                kept = self.executor.get_kept_var_names()
                if kept:
                    sections.append("Kept Python variables (run_qgis_code): " + ", ".join(kept))
        except Exception:
            pass
        if self._active_plan and len(self._messages) >= 2:
            sections.append(
                "Active approved plan (complete every phase & deliverable; verify each phase before advancing):\n"
                + self._active_plan
            )
        try:
            prof = load_profile(getattr(self, "_project_dir", None))
            if prof:
                sections.append(f"Project profile (curated facts):\n{prof}")
        except Exception:
            pass
        try:
            mode = self.tools._permission_mode
            sections.append(f"Permission mode: {mode} ({'propose only, no execution' if mode == 'plan' else 'per-tool approval' if mode == 'default' else 'auto, no prompts'})")
        except Exception:
            pass
        return ("\n\n".join(sections) + "\n\n") if sections else ""

    def _is_gui_thread(self) -> bool:
        try:
            from PyQt6.QtCore import QCoreApplication, QThread
            app = QCoreApplication.instance()
            if app is not None:
                return QThread.currentThread() == app.thread()
        except Exception:
            pass
        return threading.current_thread() is threading.main_thread()

    def _run_hook_on_main_thread(self, code: str, timeout: int = 30, parse_json: bool = True):
        """Execute a QGIS-mutating or reading hook snippet on the main GUI thread via executor."""
        if self.executor is None:
            return None
        resp = self.executor.execute(code, timeout=timeout, priority=True)
        if not isinstance(resp, dict) or not resp.get("success"):
            err_msg = resp.get("error") if isinstance(resp, dict) else f"unexpected response {type(resp).__name__}"
            logger.warning(f"main-thread hook failed: {err_msg}")
            return None
        res = resp.get("result")
        if parse_json and isinstance(res, str):
            import json as _json
            try:
                return _json.loads(res)
            except Exception:
                return None
        return res

    def _maybe_auto_checkpoint(self, user_message: str) -> Optional[dict]:
        """Save an automatic pre-run checkpoint on the main GUI thread when mutating a saved QGIS project."""
        if not self.auto_checkpoint:
            return None
        label = f"auto: {str(user_message or '').strip()[:40]}"
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    logger.warning("auto-checkpoint skipped: off main thread with no executor")
                    return None
                code = (
                    "from qgis.core import QgsProject\n"
                    "from aery_plugin.tool_project_ops import _checkpoint_save\n"
                    "result = _checkpoint_save(label=" + repr(label) + ") if QgsProject.instance().fileName() else None\n"
                )
                res = self._run_hook_on_main_thread(code, timeout=30)
            else:
                from qgis.core import QgsProject
                if not QgsProject.instance().fileName():
                    return None
                from aery_plugin.tool_project_ops import _checkpoint_save
                res = _checkpoint_save(label=label)
            if isinstance(res, dict) and res.get("id"):
                self._last_auto_checkpoint_id = str(res["id"])
            return res
        except Exception as exc:
            logger.warning(f"auto-checkpoint skipped: {exc}")
            return None

    def _maybe_auto_persist_memory(self, on_event: Optional[Callable[[dict], None]] = None) -> Optional[dict]:
        """Auto-persist in-memory vector layers into GeoPackage and save project on the main GUI thread."""
        if not self.auto_persist_memory:
            return None
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    logger.warning("auto-persist skipped: off main thread with no executor")
                    return None
                code = (
                    "from qgis.core import QgsProject\n"
                    "from aery_plugin.tool_project_ops import _make_layers_permanent\n"
                    "_proj = QgsProject.instance()\n"
                    "if _proj.fileName():\n"
                    "    result = _make_layers_permanent()\n"
                    "    if isinstance(result, dict):\n"
                    "        try:\n"
                    "            result['project_saved'] = bool(_proj.write())\n"
                    "        except Exception:\n"
                    "            result['project_saved'] = False\n"
                    "else:\n"
                    "    result = None\n"
                )
                res = self._run_hook_on_main_thread(code, timeout=60)
            else:
                from qgis.core import QgsProject
                proj = QgsProject.instance()
                if not proj.fileName():
                    return None
                from aery_plugin.tool_project_ops import _make_layers_permanent
                res = _make_layers_permanent()
                if isinstance(res, dict):
                    try:
                        res["project_saved"] = bool(proj.write())
                    except Exception:
                        res["project_saved"] = False
            if isinstance(res, dict) and int(res.get("count") or 0) > 0 and on_event:
                on_event({
                    "type": "auto_persist",
                    "gpkg": res.get("gpkg"),
                    "count": res.get("count"),
                    "persisted": res.get("persisted"),
                })
            return res
        except Exception as exc:
            logger.warning(f"auto-persist skipped: {exc}")
            return None

    def _maybe_enforce_cartographic_hygiene(self) -> Optional[dict]:
        """Enforce boundary outline, catchment opacity, and layer ordering on the main GUI thread."""
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    logger.warning("cartographic hygiene skipped: off main thread with no executor")
                    return None
                code = (
                    "from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene\n"
                    "result = enforce_cartographic_layer_hygiene(iface=iface)\n"
                )
                return self._run_hook_on_main_thread(code, timeout=30)
            from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
            return enforce_cartographic_layer_hygiene(iface=self.iface)
        except Exception as exc:
            logger.warning(f"cartographic hygiene skipped: {exc}")
            return None

    def _capture_structural_audit(self) -> list[str]:
        """Run lightweight _verify_run() structural checks on the main GUI thread."""
        vr = self._capture_full_verify_run()
        if not isinstance(vr, dict):
            return []
        return list((vr.get("warnings") or [])[:8])

    def _capture_full_verify_run(self) -> Optional[dict[str, Any]]:
        """Run full _verify_run() on the main GUI thread and return its structured dict."""
        if self.iface is None and self.executor is None:
            return None
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return None
                code = (
                    "import json\n"
                    "from aery_plugin.tool_project_ops import _verify_run\n"
                    "result = json.dumps(_verify_run())\n"
                )
                res = self._run_hook_on_main_thread(code, timeout=15, parse_json=True)
                return res if isinstance(res, dict) else None
            from aery_plugin.tool_project_ops import _verify_run
            vr = _verify_run()
            return vr if isinstance(vr, dict) else None
        except Exception as exc:
            logger.debug(f"structural audit skipped: {exc}")
            return None

    def _capture_visual_qa_canvas(self) -> Optional[tuple[str, dict]]:
        """Capture a live canvas image data URI + diagnostics on the main GUI thread."""
        if self.iface is None and self.executor is None:
            return None
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return None
                code = (
                    "import json\n"
                    "from aery_plugin.layout_engine import render_look\n"
                    "_r = render_look(iface=iface, target='canvas', max_dim=1024)\n"
                    "result = json.dumps(_r) if isinstance(_r, dict) and _r.get('image_base64') else None\n"
                )
                raw = self._run_hook_on_main_thread(code, timeout=20, parse_json=False)
                parsed = parse_render_look_payload(raw)
                return parsed if parsed is not None else None
            else:
                if self.iface is None:
                    return None
                from aery_plugin.layout_engine import render_look
                r = render_look(iface=self.iface, target="canvas", max_dim=1024)
                parsed = parse_render_look_payload(r)
                return parsed if parsed is not None else None
        except Exception as exc:
            logger.debug(f"visual QA canvas capture skipped: {exc}")
            return None

    def _capture_visual_qa_pdf(
        self,
        pdf_path: str,
        layout_qa: Optional[dict] = None,
    ) -> Optional[tuple[str, dict]]:
        """Render page 1 of an already-exported PDF via pdftoppm (~0.2s, zero /vsicurl/ re-fetch)."""
        fp = str(pdf_path or "").strip()
        if not fp or not os.path.isfile(fp):
            return None
        try:
            from aery_plugin.layout_engine import render_look
            r = render_look(iface=None, target="file", file_path=fp, max_dim=1024)
            parsed = parse_render_look_payload(r)
            if parsed is None:
                logger.warning(f"visual QA PDF render returned empty image for '{fp}'")
                return None
            uri, diag = parsed
            if isinstance(layout_qa, dict):
                diag = {**diag, "layout_qa": layout_qa}
                if isinstance(layout_qa.get("furniture"), dict):
                    diag["furniture"] = layout_qa["furniture"]
            return uri, diag
        except Exception as exc:
            logger.warning(f"visual QA PDF render failed for '{fp}': {exc}")
            return None

    def _capture_visual_qa_layout(self, layout_name: str) -> Optional[tuple[str, dict]]:
        """Render page 1 of a QGIS print layout to a data URI + diagnostics for visual QA."""
        lname = str(layout_name or "").strip()
        if not lname:
            return None
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return None
                code = (
                    "import json\n"
                    "from aery_plugin.layout_engine import render_look\n"
                    f"_r = render_look(iface=iface, target='layout', layout_name={lname!r}, max_dim=1024)\n"
                    "result = json.dumps(_r) if isinstance(_r, dict) and _r.get('image_base64') else None\n"
                )
                raw = self._run_hook_on_main_thread(code, timeout=25, parse_json=False)
                parsed = parse_render_look_payload(raw)
                return parsed if parsed is not None else None
            else:
                from aery_plugin.layout_engine import render_look
                r = render_look(iface=self.iface, target="layout", layout_name=lname, max_dim=1024)
                parsed = parse_render_look_payload(r)
                return parsed if parsed is not None else None
        except Exception as exc:
            logger.debug(f"visual QA layout capture skipped: {exc}")
            return None

    def _snapshot_project_layer_ids(self) -> Optional[set[str]]:
        """Snapshot existing QgsProject layer IDs at run start for TerraLab-parity remove_layer checks."""
        if self.iface is None and self.executor is None:
            return None
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return None
                code = (
                    "import json\n"
                    "from qgis.core import QgsProject\n"
                    "result = json.dumps(list(QgsProject.instance().mapLayers().keys()))\n"
                )
                raw = self._run_hook_on_main_thread(code, timeout=10, parse_json=True)
                return set(str(x) for x in raw) if isinstance(raw, list) else None
            from qgis.core import QgsProject
            return set(str(k) for k in QgsProject.instance().mapLayers().keys())
        except Exception as exc:
            logger.debug(f"initial layer snapshot skipped: {exc}")
            return None

    def steer(self, message: str) -> bool:
        """Queue a mid-run steering instruction for the next agent turn."""
        msg = str(message or "").strip()
        if not msg:
            return False
        with self._lock:
            thread_running = False
            try:
                thread_running = bool(self._thread is not None and self._thread.isRunning())
            except Exception:
                thread_running = False
            if self._is_running or thread_running:
                self._steer_queue.append(msg)
                return True
            return False

    def _capture_processing_providers(self) -> list[str]:
        """Return active QGIS Processing provider IDs for Ferment scoping."""
        if self.iface is None and self.executor is None:
            return []
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return []
                code = (
                    "import json\n"
                    "from qgis.core import QgsApplication\n"
                    "_provs = [p.id() for p in QgsApplication.processingRegistry().providers() if p.isActive()]\n"
                    "result = json.dumps(_provs)\n"
                )
                raw = self._run_hook_on_main_thread(code, timeout=10, parse_json=True)
                return [str(x) for x in raw] if isinstance(raw, list) else []
            from qgis.core import QgsApplication
            return [p.id() for p in QgsApplication.processingRegistry().providers() if p.isActive()]
        except Exception:
            return []

    def _original_project_request(self, fallback: str = "") -> str:
        """Return the opening user project request (without the Ferment brief suffix)."""
        with self._lock:
            for msg in self._messages:
                if msg.get("role") == "user":
                    content = msg.get("content", "")
                    if isinstance(content, str) and content.strip():
                        return content.split("\n\n[Ferment Scoping", 1)[0].strip()
        return str(fallback or "").split("\n\n[Ferment Scoping", 1)[0].strip()

    def _check_reply_ungrounded_numbers(self, reply_text: str) -> list[str]:
        """Flag unit-bearing metrics (%, °C, km²) in the final reply that never appeared in tool outputs."""
        import re as _re
        text = str(reply_text or "")
        if not text:
            return []
        tool_blobs: list[str] = []
        for msg in getattr(self, "_messages", []) or []:
            if isinstance(msg, dict) and msg.get("role") == "tool":
                c = msg.get("content", "")
                if isinstance(c, str):
                    tool_blobs.append(c)
                elif isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "text":
                            tool_blobs.append(str(part.get("text", "")))
        if not tool_blobs:
            return []
        tool_text = "\n".join(tool_blobs)
        # Extract all numeric literals from tool outputs for tolerance matching (±0.15)
        tool_nums: list[float] = []
        for m in _re.finditer(r"(?<![A-Za-z0-9_])-?\d{1,3}(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?", tool_text):
            try:
                tool_nums.append(abs(float(m.group(0).replace(",", ""))))
            except ValueError:
                pass
        if not tool_nums:
            return []
        ungrounded: list[str] = []
        seen: set[str] = set()
        pat = _re.compile(r"([+\-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(%|°C|km²|sq\s*km|km2)(?=$|[\s,.;:!?)\]])", _re.I)
        for m in pat.finditer(text):
            raw_token = m.group(0).strip()
            if raw_token in seen:
                continue
            try:
                val = abs(float(m.group(1).replace(",", "")))
            except ValueError:
                continue
            tol = max(0.15, val * 0.005)
            if not any(abs(tn - val) <= tol for tn in tool_nums):
                seen.add(raw_token)
                ungrounded.append(raw_token)
        return ungrounded[:10]

    def _collect_tools_used(self) -> list[str]:
        """Collect distinct tool names executed in the current session history."""
        names: set[str] = set()
        for msg in getattr(self, "_messages", []) or []:
            if not isinstance(msg, dict):
                continue
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    nm = str(fn.get("name") or "").strip()
                    if nm:
                        names.add(nm)
            tname = str(msg.get("tool_name") or "").strip()
            if tname:
                names.add(tname)
        return sorted(names)

    def _capture_pre_layout_crosscheck(
        self,
        user_request: str,
        active_plan: str,
        notes: str = "",
        tools_used: Optional[list[str]] = None,
    ) -> Optional[dict]:
        """Run the AGY-style pre-layout cross-check on the main GUI thread."""
        if self.iface is None and self.executor is None:
            return None
        if tools_used is None:
            tools_used = self._collect_tools_used()
        try:
            if not self._is_gui_thread():
                if self.executor is None:
                    return None
                code = (
                    "import json\n"
                    "from aery_plugin.tool_project_ops import build_pre_layout_crosscheck\n"
                    f"_r = build_pre_layout_crosscheck(user_request={user_request!r}, active_plan={active_plan!r}, notes={notes!r}, tools_used={tools_used!r})\n"
                    "result = json.dumps(_r)\n"
                )
                raw = self._run_hook_on_main_thread(code, timeout=15, parse_json=True)
                return raw if isinstance(raw, dict) else None
            from aery_plugin.tool_project_ops import build_pre_layout_crosscheck
            return build_pre_layout_crosscheck(
                user_request=user_request,
                active_plan=active_plan,
                notes=notes,
                tools_used=tools_used,
            )
        except Exception as exc:
            logger.debug(f"pre-layout cross-check skipped: {exc}")
            return None

    async def run(self, user_message: str, on_event: Optional[Callable[[dict], None]] = None) -> str:
        self._cancelled = False
        _scoping_plan_phase = False
        _scoping_turns = 0
        profile = classify_task_profile(user_message)
        if profile == "complex" and len(self._messages) < 2:
            # Read-only discovery pass first, then propose a verified plan before executing.
            _scoping_plan_phase = True
            try:
                from aery_plugin.context_utils import build_ferment_scope_brief
                _avail = list(getattr(self.tools, "_tools", {}).keys())
                _layers_hint = self._last_layer_context or self._capture_compact_layers(query_text=user_message)
                _gee_ready = bool(getattr(self.tools, "gee_runtime", None))
                _providers = self._capture_processing_providers()
                user_message = user_message + build_ferment_scope_brief(
                    user_message,
                    _avail,
                    layers_summary=_layers_hint,
                    gee_ready=_gee_ready,
                    processing_providers=_providers,
                )
            except Exception:
                user_message = user_message + "\n\n[This is a complex multi-step request. Run read-only discovery first, then propose a numbered plan before executing.]"
        if profile == "chat":
            reply = "Hi — what would you like to do in QGIS?"
            with self._lock:
                self._messages.append({"role": "user", "content": user_message})
                self._messages.append({"role": "assistant", "content": reply})
            self._persist_message({"role": "user", "content": user_message})
            self._persist_message({"role": "assistant", "content": reply})
            if on_event:
                on_event({"type": "text_chunk", "text": reply})
            return reply

        if self._client is None:
            self.initialize()

        self._system_prompt = build_system_prompt(user_message, "")
        with self._lock:
            if not self._messages or self._messages[-1].get("role") != "user":
                self._messages.append({"role": "user", "content": user_message})
                self._persist_message({"role": "user", "content": user_message})

        turn_prefix = self._build_turn_context_prefix(user_message)
        last_hash = ""
        loop_hits = 0
        error_corrections = 0
        _did_mutate = False
        _did_visual_mutation = False
        _visual_checked = False
        _canvas_qa_count = 0
        _layout_qa_count = 0
        _pre_layout_checks = 0
        _dirty_since_last_canvas_qa = False
        _pending_visual_defects: list[str] = []
        _defect_fix_retries = 0
        _waiting_for_defect_fix_tool = False
        _final_canvas_qa_done = False
        _checkpointed_this_run = False
        self.permissions.set_run_initial_layer_ids(self._snapshot_project_layer_ids())
        _prev_layer_snap = self._last_layer_context or self._capture_compact_layers(query_text=user_message)

        with self._lock:
            self._is_running = True
        try:
          for _turn in range(self.MAX_TURNS):
            if self._cancelled:
                return "[cancelled by user]"
            with self._lock:
                steers = list(self._steer_queue)
                self._steer_queue.clear()
            if steers:
                joined_steer = "\n".join(steers)
                steer_msg = {
                    "role": "user",
                    "content": (
                        "[Mid-run steering from user — incorporate immediately without restarting]:\n"
                        + joined_steer
                    ),
                }
                with self._lock:
                    self._messages.append(steer_msg)
                    self._persist_message(steer_msg)
                if on_event:
                    on_event({"type": "steer_applied", "message": joined_steer})
            self.permissions.reset()
            if on_event:
                on_event({"type": "thinking"})

            api_messages: list[dict] = [{"role": "system", "content": self._system_prompt}]
            with self._lock:
                history = list(self._messages)
            for idx, msg in enumerate(history):
                if turn_prefix and idx == len(history) - 1 and msg.get("role") == "user":
                    content = msg.get("content", "")
                    if isinstance(content, str):
                        api_messages.append({**msg, "content": turn_prefix + content})
                    elif isinstance(content, list):
                        api_messages.append({
                            **msg,
                            "content": [{"type": "text", "text": turn_prefix.rstrip()}] + list(content),
                        })
                    else:
                        api_messages.append(msg)
                else:
                    api_messages.append(msg)

            if not any(m.get("role") != "system" for m in api_messages):
                api_messages.append({"role": "user", "content": user_message})

            tools = self.tools.retrieve_tools(query=user_message)
            max_tokens = self._model_max_tokens()
            full_text = ""
            tool_calls: list[dict] = []

            try:
                async for chunk in self._client.chat_stream(
                    messages=api_messages,
                    model=self._model,
                    max_tokens=max_tokens,
                    temperature=0.0,
                    tools=tools if tools else None,
                    provider=self._provider_id,
                    session_id=self._session_id or "",
                ):
                    if self._cancel_event is not None and self._cancel_event.is_set():
                        raise asyncio.CancelledError()
                    choice = (chunk.get("choices") or [{}])[0]
                    delta = choice.get("delta") or {}
                    text_part = delta.get("content") or ""
                    if text_part:
                        full_text += text_part
                        if on_event:
                            on_event({"type": "text_chunk", "text": text_part})
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        while len(tool_calls) <= idx:
                            tool_calls.append({
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            })
                        existing = tool_calls[idx]
                        if tc.get("id"):
                            existing["id"] = tc["id"]
                        if tc.get("thought_signature"):
                            existing["thought_signature"] = tc["thought_signature"]
                        elif tc.get("thoughtSignature"):
                            existing["thought_signature"] = tc["thoughtSignature"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            existing["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            existing["function"]["arguments"] += fn["arguments"]

                tool_calls = self._client.filter_tool_calls(tool_calls)

                if not full_text and not tool_calls:
                    resp = await self._client.chat(
                        messages=api_messages,
                        model=self._model,
                        max_tokens=max_tokens,
                        temperature=0.0,
                        tools=tools if tools else None,
                        provider=self._provider_id,
                        session_id=self._session_id or "",
                    )
                    msg = (resp.get("choices") or [{}])[0].get("message") or {}
                    full_text = msg.get("content") or ""
                    tool_calls = msg.get("tool_calls") or []
                    if full_text and on_event:
                        on_event({"type": "text_chunk", "text": full_text})
            except APIError as exc:
                if exc.status_code == 402:
                    return (
                        "API Error 402 (quota/credits exhausted). Switch models or check "
                        "your provider account."
                    )
                return _format_llm_recovery_error(exc)
            except Exception as exc:
                low = f"{type(exc).__name__}: {exc}".lower()
                if any(m in low for m in ("jsondecodeerror", "max_tokens", "unterminated string", "failed to parse json")):
                    return _format_llm_recovery_error(exc)
                raise

            if tool_calls:
                sig = "".join(
                    f"{t.get('function', {}).get('name')}:{t.get('function', {}).get('arguments')}"
                    for t in tool_calls
                )
                digest = hashlib.md5(sig.encode()).hexdigest()
                loop_hits = loop_hits + 1 if digest == last_hash else 0
                last_hash = digest
                if loop_hits >= 2:
                    return "Loop detected: stopped after repeated identical tool calls."

                intercepted_map: dict[int, tuple[dict, str, str, bool]] = {}
                pre_layout_qa_uri: Optional[str] = None
                pre_layout_qa_diag: dict = {}
                if _scoping_plan_phase:
                    allowed_tcs: list[dict] = []
                    blocked_map: dict[int, tuple[dict, str, str, bool]] = {}
                    can_discover = _scoping_turns < self._MAX_SCOPING_TURNS
                    for _idx, _tc in enumerate(tool_calls):
                        _tname = str((_tc.get("function") or {}).get("name") or "")
                        if _tname not in self._SCOPING_DISCOVERY_TOOLS:
                            blocked_map[_idx] = (
                                _tc,
                                _tname,
                                (
                                    f"[scoping_read_only] Tool '{_tname}' is mutating and blocked during the "
                                    "Ferment Scoping & Planning phase. Finish read-only discovery, present your "
                                    "verified plan, and wait for user approval before executing."
                                ),
                                True,
                            )
                        elif not can_discover:
                            blocked_map[_idx] = (
                                _tc,
                                _tname,
                                (
                                    f"[scoping_complete] Scoping turn budget reached ({self._MAX_SCOPING_TURNS} turns). "
                                    "You now have enough discovered tool/process context — present your structured "
                                    "plan and wait for user approval."
                                ),
                                True,
                            )
                        else:
                            allowed_tcs.append(_tc)
                    allowed_results: list[tuple[dict, str, str, bool]] = []
                    if allowed_tcs:
                        _scoping_turns += 1
                        allowed_results, _ = await self.dispatcher.execute_all(allowed_tcs, on_event)
                    _a_iter = iter(allowed_results)
                    exec_results = [
                        blocked_map[_idx] if _idx in blocked_map else next(_a_iter)
                        for _idx in range(len(tool_calls))
                    ]
                else:
                    to_exec_tcs = tool_calls
                    if (
                        _pre_layout_checks < 2
                        and self.auto_visual_qa
                        and any(str((t.get("function") or {}).get("name") or "") == "multi_map_layout" for t in tool_calls)
                    ):
                        _check_idx = _pre_layout_checks
                        _pre_layout_checks += 1
                        _notes_arg = ""
                        for _t in tool_calls:
                            if str((_t.get("function") or {}).get("name") or "") == "multi_map_layout":
                                try:
                                    import json as _json
                                    _raw_args = (_t.get("function") or {}).get("arguments") or "{}"
                                    _parsed_args = _json.loads(_raw_args) if isinstance(_raw_args, str) else dict(_raw_args)
                                    _notes_arg = str(_parsed_args.get("notes") or "")
                                except Exception:
                                    _notes_arg = ""
                                break
                        _chk = self._capture_pre_layout_crosscheck(
                            self._original_project_request(user_message),
                            self._active_plan,
                            notes=_notes_arg,
                        )
                        _issues = list(_chk.get("issues") or []) if isinstance(_chk, dict) else []
                        _vis_info = list(_chk.get("visible_layers") or []) if isinstance(_chk, dict) else []
                        _hid_info = list(_chk.get("hidden_layers") or []) if isinstance(_chk, dict) else []
                        _deliv_info = list(_chk.get("deliverables") or []) if isinstance(_chk, dict) else []
                        _seen_iss = {str(x).strip() for x in _issues if str(x).strip()}
                        if _check_idx == 0 and (_dirty_since_last_canvas_qa or _issues):
                            pre_layout_qa_uri, pre_layout_qa_diag = _unpack_qa_capture(self._capture_visual_qa_canvas())
                            if pre_layout_qa_uri:
                                _pre_sw = self._capture_structural_audit()
                                if _pre_sw:
                                    pre_layout_qa_diag = {**pre_layout_qa_diag, "structural_warnings": _pre_sw}
                                for _dsum in _extract_qa_defect_summaries(pre_layout_qa_diag):
                                    if _dsum not in _seen_iss:
                                        _seen_iss.add(_dsum)
                                        _issues.append(_dsum)
                        if _check_idx == 0:
                            _should_pause = bool(_issues) or (
                                isinstance(_chk, dict) and bool(self._active_plan) and bool(_hid_info)
                            ) or (_dirty_since_last_canvas_qa and bool(pre_layout_qa_uri))
                        else:
                            _should_pause = bool(_issues)
                        if _should_pause:
                            if pre_layout_qa_uri is None:
                                pre_layout_qa_uri, pre_layout_qa_diag = _unpack_qa_capture(self._capture_visual_qa_canvas())
                                if pre_layout_qa_uri:
                                    _pre_sw = self._capture_structural_audit()
                                    if _pre_sw:
                                        pre_layout_qa_diag = {**pre_layout_qa_diag, "structural_warnings": _pre_sw}
                                    for _dsum in _extract_qa_defect_summaries(pre_layout_qa_diag):
                                        if _dsum not in _seen_iss:
                                            _seen_iss.add(_dsum)
                                            _issues.append(_dsum)
                            _reason_msg = (
                                f"🔍 Pre-layout cross-check caught {len(_issues)} issue(s) before PDF export"
                                if _issues
                                else (
                                    f"🔍 Pre-layout cross-check: confirm {len(_hid_info)} hidden layer(s) before PDF export"
                                    if (self._active_plan and _hid_info)
                                    else "🔍 Pre-layout live canvas inspection before PDF export"
                                )
                            )
                            if on_event:
                                on_event({
                                    "type": "pre_layout_check",
                                    "status": "issues_found",
                                    "issues": _issues,
                                    "message": _reason_msg,
                                })
                            _sections = ["[Pre-Layout Cross-Check — Validate Against Project Before Exporting PDF]"]
                            if _issues:
                                _sections.append("Detected issues:\n" + "\n".join(f"{i + 1}. {iss}" for i, iss in enumerate(_issues)))
                            if _vis_info:
                                _vlines = []
                                for _vl in _vis_info[:12]:
                                    _vp = [str(_vl.get("kind") or "layer")]
                                    if _vl.get("crs"):
                                        _vp.append(str(_vl["crs"]))
                                    if _vl.get("feature_count") is not None:
                                        _vp.append(f"{_vl['feature_count']} feats")
                                    if _vl.get("area_km2") is not None:
                                        _vp.append(f"{_vl['area_km2']} km²")
                                    if _vl.get("length_km") is not None:
                                        _vp.append(f"{_vl['length_km']} km")
                                    if _vl.get("style"):
                                        _vp.append(f"style={_vl['style']}")
                                    if _vl.get("labels_enabled"):
                                        _vp.append("labeled")
                                    _vlines.append(f"- {_vl.get('name')} ({', '.join(_vp)})")
                                _sections.append("Visible project layers:\n" + "\n".join(_vlines))
                            if _hid_info:
                                _hlines = [
                                    f"- {_hl.get('name')} ({_hl.get('kind') or 'layer'}, {_hl.get('crs') or 'no CRS'})"
                                    for _hl in _hid_info[:12]
                                ]
                                _sections.append(
                                    "Hidden project layers (confirm each is intentionally hidden or make visible/translucent instead):\n"
                                    + "\n".join(_hlines)
                                )
                            if _deliv_info:
                                _dlines = []
                                for _d in _deliv_info:
                                    _st = "EXISTS" if _d.get("exists") else "MISSING"
                                    _tb = ""
                                    if _d.get("tables"):
                                        _tb = " tables=" + str([f"{t['name']}({t['features']})" for t in _d["tables"]])
                                    _dlines.append(f"- {_d.get('target')}: {_st}{_tb}")
                                _sections.append("On-disk deliverables checked:\n" + "\n".join(_dlines))
                            _sections.append(
                                "Cross-check EVERY requirement in the user's request and your approved plan "
                                "against the live project state above (all requested layers visible & styled properly, "
                                "exact requested CRS/classes/labels, all requested files/GPKG tables present, "
                                "and all notes numbers matching verified metrics). Fix any gap now, then call "
                                "multi_map_layout again to export the verified PDF."
                            )
                            _report = "\n\n".join(_sections)
                            to_exec_tcs = []
                            for _idx, _t in enumerate(tool_calls):
                                if str((_t.get("function") or {}).get("name") or "") == "multi_map_layout":
                                    intercepted_map[_idx] = (_t, "multi_map_layout", _report, False)
                                else:
                                    to_exec_tcs.append(_t)
                        elif isinstance(_chk, dict) and _chk.get("status") == "ready" and on_event:
                            on_event({
                                "type": "pre_layout_check",
                                "status": "ready",
                                "issues": [],
                                "message": "✓ Pre-layout cross-check passed — exporting PDF",
                            })

                    if any(
                        str((t.get("function") or {}).get("name") or "") not in READ_ONLY_TOOLS
                        for t in to_exec_tcs
                    ):
                        _did_mutate = True
                        if not _checkpointed_this_run:
                            _checkpointed_this_run = True
                            self._maybe_auto_checkpoint(user_message)
                    ran_results: list[tuple[dict, str, str, bool]] = []
                    if to_exec_tcs:
                        ran_results, _ = await self.dispatcher.execute_all(to_exec_tcs, on_event)
                    if intercepted_map:
                        _r_iter = iter(ran_results)
                        exec_results = [
                            intercepted_map[_idx] if _idx in intercepted_map else next(_r_iter)
                            for _idx in range(len(tool_calls))
                        ]
                    else:
                        exec_results = ran_results
                for _r_i, (_tc, _nm, _res, _err) in enumerate(exec_results):
                    if _nm in ("capture_canvas", "inspect_image", "read_image") and not _err:
                        _visual_checked = True
                    if _r_i not in intercepted_map and not _err:
                        _waiting_for_defect_fix_tool = False
                    if _r_i not in intercepted_map and not _err and (
                        _nm in self._STYLE_VISUAL_TOOLS
                        or (_nm not in READ_ONLY_TOOLS and _nm not in self._QUIET_NON_MILESTONE_TOOLS)
                    ):
                        _did_visual_mutation = True
                        _dirty_since_last_canvas_qa = True
                _cur_layer_snap = self._capture_compact_layers()
                _layers_changed = bool(
                    _cur_layer_snap
                    and _cur_layer_snap != "(unavailable)"
                    and _cur_layer_snap != _prev_layer_snap
                )
                if _layers_changed:
                    _did_visual_mutation = True
                    _dirty_since_last_canvas_qa = True
                if _cur_layer_snap and _cur_layer_snap != "(unavailable)":
                    _prev_layer_snap = _cur_layer_snap
                    self._last_layer_context = _cur_layer_snap
                with self._lock:
                    _turn_had_milestone_visual = False
                    _turn_last_visual_tool = ""
                    for r_idx, (tc, name, result, _had_err) in enumerate(exec_results):
                        if r_idx not in intercepted_map and not _had_err and (
                            _layers_changed
                            or (name not in READ_ONLY_TOOLS and name not in self._QUIET_NON_MILESTONE_TOOLS)
                        ):
                            _turn_had_milestone_visual = True
                            _turn_last_visual_tool = name
                        if _had_err and error_corrections < 3:
                            error_corrections += 1
                            if "\nHint:" not in result:
                                result = self._diagnose_error(result, name)
                            if on_event:
                                on_event({
                                    "type": "self_correction",
                                    "tool": name,
                                    "message": "Tool failed; inspecting the error and retrying with a corrected approach.",
                                })
                        _parsed_look = parse_render_look_payload(result)
                        if (
                            _layers_changed
                            and r_idx == len(exec_results) - 1
                            and isinstance(result, str)
                            and not result.startswith("data:image/")
                            and _parsed_look is None
                        ):
                            result = f"{result}\n\n[Updated layers:\n{_cur_layer_snap}]"
                        pair = self._client.format_message_pair(tc, result)
                        if self.auto_visual_qa and r_idx in intercepted_map and name == "multi_map_layout" and pre_layout_qa_uri:
                            _visual_checked = True
                            _dirty_since_last_canvas_qa = False
                            _pre_has_def = _qa_has_defects(pre_layout_qa_diag)
                            if _pre_has_def:
                                _pending_visual_defects = _extract_qa_defect_summaries(pre_layout_qa_diag)
                            else:
                                _pending_visual_defects.clear()
                            _pre_defect_prefix = (
                                "[VISUAL QA DEFECTS DETECTED — FIX BEFORE EXPORTING]\n"
                                if _pre_has_def else ""
                            )
                            _attach_visual_qa_to_pair(
                                pair,
                                f"\n\n{_pre_defect_prefix}[Pre-Layout Live Canvas Visual Inspection — "
                                "Inspect the map canvas above before exporting the PDF.]"
                                + _format_qa_diagnostics(pre_layout_qa_diag),
                                pre_layout_qa_uri,
                            )
                            if on_event:
                                on_event({
                                    "type": "visual_qa",
                                    "target": "canvas",
                                    "trigger": "pre_layout_check",
                                    "diagnostics": pre_layout_qa_diag,
                                    "b64_data": pre_layout_qa_uri,
                                    "message": "Visually inspecting canvas before print layout...",
                                })
                        elif self.auto_visual_qa and r_idx not in intercepted_map and not _had_err and isinstance(pair, list) and len(pair) >= 2:
                            if name == "multi_map_layout" and _layout_qa_count < 2:
                                _lname = ""
                                _out_pdf = ""
                                _lqa = None
                                try:
                                    import json as _json
                                    _parsed = _json.loads(str(result).split("\n\n[Updated layers:", 1)[0])
                                    if isinstance(_parsed, dict):
                                        _lname = str(_parsed.get("layout_name") or "").strip()
                                        _out_pdf = str(_parsed.get("output_path") or "").strip()
                                        _lqa = _parsed.get("layout_qa") if isinstance(_parsed.get("layout_qa"), dict) else None
                                except Exception:
                                    _lname = ""
                                    _out_pdf = ""
                                    _lqa = None
                                _raw_qa = None
                                if _out_pdf and os.path.isfile(_out_pdf):
                                    _raw_qa = self._capture_visual_qa_pdf(_out_pdf, layout_qa=_lqa)
                                if _raw_qa is None:
                                    _raw_qa = self._capture_visual_qa_layout(_lname)
                                qa_uri, qa_diag = _unpack_qa_capture(_raw_qa)
                                if qa_uri:
                                    _layout_qa_count += 1
                                    _visual_checked = True
                                    _dirty_since_last_canvas_qa = False
                                    _struct_warnings = self._capture_structural_audit()
                                    if _struct_warnings:
                                        qa_diag = {**qa_diag, "structural_warnings": _struct_warnings}
                                    _has_def = _qa_has_defects(qa_diag)
                                    if _has_def:
                                        _pending_visual_defects = _extract_qa_defect_summaries(qa_diag)
                                    else:
                                        _pending_visual_defects.clear()
                                    _defect_prefix = (
                                        "[VISUAL QA DEFECTS DETECTED — FIX BEFORE REPLYING]\n"
                                        if _has_def else ""
                                    )
                                    _attach_visual_qa_to_pair(
                                        pair,
                                        f"\n\n{_defect_prefix}[Automatic Visual QA — Inspect the rendered print layout image above before replying. "
                                        "Check for: (1) zoomed-out unclipped DEM/raster tiles or half-covered study areas, "
                                        "(2) missing/hidden GEE or analysis layers, (3) mis-framed inset panels, "
                                        "(4) opaque polygons covering points/lines, (5) legend/label clutter, "
                                        "(6) pitch-black unstyled grayscale DEM overlays. "
                                        "Fix any visual defects and re-export before finishing.]"
                                        + _format_qa_diagnostics(qa_diag),
                                        qa_uri,
                                    )
                                    self._persist_message({
                                        "role": "meta",
                                        "event": "visual_qa",
                                        "target": "layout",
                                        "layout_name": _lname,
                                        "diagnostics": qa_diag,
                                    })
                                    if on_event:
                                        on_event({
                                            "type": "visual_qa",
                                            "target": "layout",
                                            "layout_name": _lname,
                                            "diagnostics": qa_diag,
                                            "b64_data": qa_uri,
                                            "message": "Visually inspecting exported print layout...",
                                        })
                                else:
                                    logger.warning(
                                        f"visual QA layout capture produced no image for layout='{_lname}' pdf='{_out_pdf}'"
                                    )
                            elif (
                                r_idx == len(exec_results) - 1
                                and _turn_had_milestone_visual
                                and name != "multi_map_layout"
                                and _canvas_qa_count < 20
                            ):
                                qa_uri, qa_diag = _unpack_qa_capture(self._capture_visual_qa_canvas())
                                if qa_uri:
                                    _struct_warnings = self._capture_structural_audit()
                                    if _struct_warnings:
                                        qa_diag = {**qa_diag, "structural_warnings": _struct_warnings}
                                    _has_def = _qa_has_defects(qa_diag)
                                    if qa_diag.get("unchanged") and not _has_def:
                                        _dirty_since_last_canvas_qa = False
                                        _pending_visual_defects.clear()
                                    else:
                                        _canvas_qa_count += 1
                                        _visual_checked = True
                                        _dirty_since_last_canvas_qa = False
                                        if _has_def:
                                            _pending_visual_defects = _extract_qa_defect_summaries(qa_diag)
                                        else:
                                            _pending_visual_defects.clear()
                                        _defect_prefix = (
                                            "[VISUAL QA DEFECTS DETECTED — FIX BEFORE REPLYING]\n"
                                            if _has_def else ""
                                        )
                                        _attach_visual_qa_to_pair(
                                            pair,
                                            f"\n\n{_defect_prefix}[Automatic Visual QA after '{_turn_last_visual_tool}' — "
                                            "Inspect the live QGIS canvas above before continuing. "
                                            "Check for partial DEM/raster coverage, occlusion, hidden layers, "
                                            "color collisions, styling, and framing; fix any defects now.]"
                                            + _format_qa_diagnostics(qa_diag),
                                            qa_uri,
                                        )
                                        self._persist_message({
                                            "role": "meta",
                                            "event": "visual_qa",
                                            "target": "canvas",
                                            "trigger": _turn_last_visual_tool,
                                            "diagnostics": qa_diag,
                                        })
                                        if on_event:
                                            on_event({
                                                "type": "visual_qa",
                                                "target": "canvas",
                                                "trigger": _turn_last_visual_tool,
                                                "diagnostics": qa_diag,
                                                "b64_data": qa_uri,
                                                "message": f"Visually inspecting canvas after {_turn_last_visual_tool}...",
                                            })
                                else:
                                    logger.warning(f"visual QA canvas capture produced no image after {_turn_last_visual_tool}")
                        self._messages.extend(pair)
                        # Persist BOTH the assistant tool_calls message and the tool result,
                        # so session reload keeps the correct function-call ordering.
                        # Never persist raw base64 image payloads to session .jsonl.
                        import json as _json
                        _persisted_content = (
                            _json.dumps({"image": "[omitted]", "diagnostics": _parsed_look[1]}, ensure_ascii=False)
                            if _parsed_look is not None
                            else result[:8000]
                        )
                        self._persist_message(pair[0])
                        self._persist_message({
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "tool_name": name,
                            "content": _persisted_content,
                        })
                self._trim_messages()
                turn_prefix = ""  # already sent on turn 0
                continue

            if (
                self.auto_visual_qa
                and _pending_visual_defects
                and not _waiting_for_defect_fix_tool
                and _defect_fix_retries < 2
                and _turn < self.MAX_TURNS - 2
            ):
                _defect_fix_retries += 1
                _waiting_for_defect_fix_tool = True
                _defect_bullets = "\n".join(f"- {d}" for d in _pending_visual_defects[:8])
                with self._lock:
                    if full_text:
                        self._messages.append({"role": "assistant", "content": full_text})
                    self._messages.append({
                        "role": "user",
                        "content": (
                            "[UNRESOLVED VISUAL QA DEFECTS — DO NOT FINISH YET]\n"
                            f"Visual QA detected unresolved defect(s):\n{_defect_bullets}\n"
                            "Fix every defect above (e.g. adjust opacity/blend_mode, reorder layers, "
                            "fix framing/coverage, remove duplicates, and re-export the PDF if one was exported) "
                            "before replying."
                        ),
                    })
                if on_event:
                    on_event({
                        "type": "self_correction",
                        "tool": "visual_qa",
                        "message": f"Visual QA found {len(_pending_visual_defects)} unresolved defect(s); fixing before finishing...",
                    })
                self._trim_messages()
                turn_prefix = ""
                continue

            if (
                self.auto_visual_qa
                and _did_visual_mutation
                and (not _visual_checked or _dirty_since_last_canvas_qa)
                and not _final_canvas_qa_done
                and _turn < self.MAX_TURNS - 2
            ):
                qa_uri, qa_diag = _unpack_qa_capture(self._capture_visual_qa_canvas())
                _final_canvas_qa_done = True
                if qa_uri:
                    _visual_checked = True
                    _dirty_since_last_canvas_qa = False
                    _struct_warnings = self._capture_structural_audit()
                    if _struct_warnings:
                        qa_diag = {**qa_diag, "structural_warnings": _struct_warnings}
                    _has_def = _qa_has_defects(qa_diag)
                    if _has_def:
                        _pending_visual_defects = _extract_qa_defect_summaries(qa_diag)
                    else:
                        _pending_visual_defects.clear()
                    _defect_prefix = (
                        "[VISUAL QA DEFECTS DETECTED — FIX BEFORE REPLYING]\n"
                        if _has_def else ""
                    )
                    with self._lock:
                        if full_text:
                            self._messages.append({"role": "assistant", "content": full_text})
                        self._messages.append({
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        f"{_defect_prefix}[Automatic Visual QA Gate] Before finishing, inspect the live QGIS map canvas above. "
                                        "Check for half-covered study areas, unclipped raster/DEM tiles, hidden analysis/GEE layers, "
                                        "opaque polygons hiding points/lines, bad framing, or missing labels/legend items. "
                                        "Fix any visible defects now; otherwise briefly confirm the map looks clean and complete."
                                        + _format_qa_diagnostics(qa_diag)
                                    ),
                                },
                                {"type": "image_url", "image_url": {"url": qa_uri}},
                            ],
                        })
                    if on_event:
                        on_event({
                            "type": "visual_qa",
                            "target": "canvas",
                            "diagnostics": qa_diag,
                            "b64_data": qa_uri,
                            "message": "Visually inspecting canvas before finalizing...",
                        })
                    self._trim_messages()
                    turn_prefix = ""
                    continue

            if full_text:
                _low_ft = full_text.lower()
                _asks_approval = any(
                    tok in _low_ft for tok in ("approve", "\"go\"", "\"yes\"", "\"proceed\"", "please confirm")
                )
                _looks_like_plan = (
                    ("plan" in _low_ft or "phase" in _low_ft)
                    and ("1)" in full_text or "1." in full_text)
                    and (_asks_approval or len(self._messages) <= 4)
                )
                with self._lock:
                    self._messages.append({"role": "assistant", "content": full_text})
                    self._persist_message({"role": "assistant", "content": full_text})
                    if _looks_like_plan and not _did_mutate:
                        self._active_plan = full_text[:1800]
                        if on_event:
                            on_event({"type": "plan_proposed", "plan": self._active_plan})
                    elif _did_mutate and not _asks_approval:
                        self._active_plan = ""
                self._trim_messages()
            if _did_mutate:
                self._maybe_enforce_cartographic_hygiene()
                self._maybe_auto_persist_memory(on_event)
            _ungrounded = self._check_reply_ungrounded_numbers(full_text)
            if _ungrounded:
                _note = (
                    "\n\n> **Verification note:** The following figure(s) did not appear in this "
                    "session's tool outputs and should be verified before publishing: "
                    + ", ".join(_ungrounded)
                    + "."
                )
                full_text = full_text + _note
                if on_event:
                    on_event({"type": "text_chunk", "text": _note})
            if _did_mutate and on_event:
                try:
                    from aery_plugin.tool_project_ops import grade_run_outcome
                    _vr = self._capture_full_verify_run()
                    _outcome = grade_run_outcome(
                        _vr,
                        visual_defects=_pending_visual_defects,
                        ungrounded_numbers=_ungrounded,
                        tool_errors=error_corrections,
                        mutated=True,
                    )
                    on_event({"type": "run_outcome", "outcome": _outcome})
                except Exception as exc:
                    logger.debug(f"run outcome grading skipped: {exc}")
            return full_text

          if _did_mutate:
              self._maybe_enforce_cartographic_hygiene()
              self._maybe_auto_persist_memory(on_event)
          return "Agent reached maximum turns."
        finally:
            with self._lock:
                self._is_running = False
                self._steer_queue.clear()
