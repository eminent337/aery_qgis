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
from aery_plugin.llm_client import APIError, create_client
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
    MAX_TURNS = 40

    def __init__(
        self,
        executor=None,
        iface=None,
        auto_checkpoint: bool = True,
        auto_persist_memory: bool = True,
    ):
        super().__init__()
        self.executor = executor
        self.iface = iface
        self.auto_checkpoint = bool(auto_checkpoint)
        self.auto_persist_memory = bool(auto_persist_memory)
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
        # Capture viewport & layer snapshot safely on the Qt main thread
        # before the background QThread starts.
        try:
            self._pending_turn_snapshot = (
                format_compact_viewport(self.iface),
                format_compact_layers(iface=self.iface),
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
        from aery_plugin.session import create_session
        with self._lock:
            self._project_dir = project_dir
            self._session_id = create_session(project_dir)
            self._last_viewport = None
            self._last_layer_context = None
            try:
                from qgis.core import QgsProject
                self._initial_layer_ids = set(QgsProject.instance().mapLayers().keys())
            except Exception:
                self._initial_layer_ids = set()
        return self._session_id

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
            self.permissions.reset_session()
            if self._project_dir:
                try:
                    from aery_plugin.session import create_session
                    self._session_id = create_session(self._project_dir)
                except Exception:
                    pass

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

    def _session_added_layers(self) -> str:
        """Return a compact, honest list of layers added after session start."""
        try:
            from qgis.core import QgsProject
            current = QgsProject.instance().mapLayers()
            names = [layer.name() for lid, layer in current.items() if lid not in self._initial_layer_ids]
            return ", ".join(names[:12]) + (" …" if len(names) > 12 else "")
        except Exception:
            return ""

    def _build_turn_context_prefix(self) -> str:
        sections: list[str] = []
        snap = self._pending_turn_snapshot
        self._pending_turn_snapshot = None
        if snap is not None:
            viewport, layers_ctx = snap
        else:
            viewport = format_compact_viewport(self.iface)
            layers_ctx = format_compact_layers(iface=self.iface)
        # State is compact and included every turn: correctness matters more
        # than saving a small number of prompt tokens.
        if viewport:
            sections.append(f"Current viewport: {viewport}")
            self._last_viewport = viewport
        if layers_ctx and layers_ctx != "(unavailable)":
            sections.append(f"Current layers:\n{layers_ctx}")
            self._last_layer_context = layers_ctx
        session_added = self._session_added_layers()
        if session_added:
            sections.append(f"Layers added since this session started: {session_added}")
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

    def _maybe_auto_checkpoint(self, user_message: str) -> Optional[dict]:
        """Save an automatic pre-run checkpoint when mutating a saved QGIS project."""
        if not self.auto_checkpoint:
            return None
        try:
            from qgis.core import QgsProject
            if not QgsProject.instance().fileName():
                return None
            from aery_plugin.tool_project_ops import _checkpoint_save
            label = f"auto: {str(user_message or '').strip()[:40]}"
            res = _checkpoint_save(label=label)
            if isinstance(res, dict) and res.get("id"):
                self._last_auto_checkpoint_id = str(res["id"])
            return res
        except Exception as exc:
            logger.warning(f"auto-checkpoint skipped: {exc}")
            return None

    def _maybe_auto_persist_memory(self, on_event: Optional[Callable[[dict], None]] = None) -> Optional[dict]:
        """Auto-persist in-memory vector layers into the saved project's GeoPackage."""
        if not self.auto_persist_memory:
            return None
        try:
            from qgis.core import QgsProject
            if not QgsProject.instance().fileName():
                return None
            from aery_plugin.tool_project_ops import _make_layers_permanent
            res = _make_layers_permanent()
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

    async def run(self, user_message: str, on_event: Optional[Callable[[dict], None]] = None) -> str:
        self._cancelled = False
        profile = classify_task_profile(user_message)
        if profile == "complex" and len(self._messages) < 2:
            # Only force a numbered plan on a fresh project request, not short
            # mid-project follow-ups or corrections.
            user_message = user_message + "\n\n[This is a complex multi-step request. Propose a numbered plan before executing.]"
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

        turn_prefix = self._build_turn_context_prefix()
        last_hash = ""
        loop_hits = 0
        error_corrections = 0
        _did_mutate = False
        _checkpointed_this_run = False
        _prev_layer_snap = self._last_layer_context or format_compact_layers(iface=self.iface)

        for _turn in range(self.MAX_TURNS):
            if self._cancelled:
                return "[cancelled by user]"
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

                if any(
                    str((t.get("function") or {}).get("name") or "") not in READ_ONLY_TOOLS
                    for t in tool_calls
                ):
                    _did_mutate = True
                    if not _checkpointed_this_run:
                        _checkpointed_this_run = True
                        self._maybe_auto_checkpoint(user_message)

                exec_results, _ = await self.dispatcher.execute_all(tool_calls, on_event)
                _cur_layer_snap = format_compact_layers(iface=self.iface)
                _layers_changed = (
                    _turn > 0
                    and _cur_layer_snap
                    and _cur_layer_snap != "(unavailable)"
                    and _cur_layer_snap != _prev_layer_snap
                )
                if _cur_layer_snap and _cur_layer_snap != "(unavailable)":
                    _prev_layer_snap = _cur_layer_snap
                    self._last_layer_context = _cur_layer_snap
                with self._lock:
                    for r_idx, (tc, name, result, _had_err) in enumerate(exec_results):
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
                        if _layers_changed and r_idx == len(exec_results) - 1 and isinstance(result, str) and not result.startswith("data:image/"):
                            result = f"{result}\n\n[Updated layers:\n{_cur_layer_snap}]"
                        pair = self._client.format_message_pair(tc, result)
                        self._messages.extend(pair)
                        # Persist BOTH the assistant tool_calls message and the tool result,
                        # so session reload keeps the correct function-call ordering.
                        self._persist_message(pair[0])
                        self._persist_message({
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "tool_name": name,
                            "content": result[:8000],
                        })
                self._trim_messages()
                turn_prefix = ""  # already sent on turn 0
                continue

            if full_text:
                with self._lock:
                    self._messages.append({"role": "assistant", "content": full_text})
                    self._persist_message({"role": "assistant", "content": full_text})
                self._trim_messages()
            if _did_mutate:
                try:
                    from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
                    enforce_cartographic_layer_hygiene(iface=self.iface)
                except Exception:
                    pass
                self._maybe_auto_persist_memory(on_event)
            return full_text

        if _did_mutate:
            try:
                from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
                enforce_cartographic_layer_hygiene(iface=self.iface)
            except Exception:
                pass
            self._maybe_auto_persist_memory(on_event)
        return "Agent reached maximum turns."
