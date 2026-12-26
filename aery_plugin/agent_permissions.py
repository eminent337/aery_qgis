import json
import os
import threading
from typing import Optional
from aery_plugin.logger import logger

DEFAULT_PERMISSIONS_PATH = os.path.expanduser("~/.local/share/aery_qgis/permissions.json")


class PermissionManager:
    """Manages the agent's permission state machine for destructive actions."""

    def __init__(self, persist_path: Optional[str] = None):
        # We now track requests in dictionaries by request_id
        self._requests: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.always: bool = False
        # Per-session flag: once the user explicitly approves a `run_qgis_code`
        # call (or ticks "always allow for this session"), subsequent non-
        # destructive code executions in the same session are auto-approved.
        # This keeps the safety net visible (the first code execution always
        # prompts) without making every tool call a click-through.
        self.code_approved: bool = False
        # One-shot approvals recorded when the plan-step gate already prompted
        # for a destructive tool, so the dispatcher does not ask a second time.
        self._one_shot_tool_approvals: set[str] = set()
        # Persistent "Always Allow" grants, keyed by tool name. Replaces
        # the old session-wide bypassPermissions switch so granting one tool
        # can never silently unlock every other tool.
        self._always_allowed_tools: set[str] = set()
        # Session-scoped approvals for high-risk code categories and destructive
        # tools so approving once for the session stops repeat nagging without
        # persisting dangerous grants to disk.
        self._session_allowed_risks: set[tuple[str, str]] = set()
        self._session_allowed_destructive_tools: set[str] = set()
        # Layer IDs present when the current agent run started (TerraLab parity:
        # layers created during the current run with no unsaved edits can be
        # removed without interrupting the user).
        self._run_initial_layer_ids: Optional[set[str]] = None
        self._persist_path: str = DEFAULT_PERMISSIONS_PATH if persist_path is None else persist_path
        # Pending plan-approval cards (present_plan tool). Separate from tool
        # permission requests so a plan can resolve to approve/revise/deny.
        self._plan_requests: dict[str, dict] = {}
        self._load_persistent()

    def _load_persistent(self) -> None:
        if not self._persist_path:
            return
        try:
            if not os.path.exists(self._persist_path):
                return
            with open(self._persist_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            tools = data.get("always_allowed_tools", []) if isinstance(data, dict) else []
            if isinstance(tools, list):
                self._always_allowed_tools.update(str(t) for t in tools if isinstance(t, str) and t)
        except Exception as e:
            logger.debug("agent_permissions: failed to load %s: %s", self._persist_path, e)

    def _save_persistent(self) -> None:
        """Persist ``_always_allowed_tools`` atomically. Caller must hold ``self._lock``."""
        if not self._persist_path:
            return
        try:
            parent = os.path.dirname(self._persist_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self._persist_path}.tmp"
            payload = {"always_allowed_tools": sorted(self._always_allowed_tools)}
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp_path, self._persist_path)
        except Exception as e:
            logger.debug("agent_permissions: failed to save %s: %s", self._persist_path, e)

    def mark_tool_approved(self, tool_name: str) -> None:
        """Record a one-shot approval for a tool already approved by another gate."""
        with self._lock:
            self._one_shot_tool_approvals.add(tool_name)

    def consume_tool_approval(self, tool_name: str) -> bool:
        """Return True and clear the one-shot approval for ``tool_name``."""
        with self._lock:
            if tool_name in self._one_shot_tool_approvals:
                self._one_shot_tool_approvals.discard(tool_name)
                return True
            return False

    def mark_tool_always_allowed(self, tool_name: str) -> None:
        """Grant a persistent Always Allow for a single tool."""
        if tool_name:
            with self._lock:
                self._always_allowed_tools.add(tool_name)
                if tool_name == "run_qgis_code":
                    self.code_approved = True
                self._save_persistent()

    def is_tool_always_allowed(self, tool_name: str) -> bool:
        """Return True if the user granted Always Allow for this tool."""
        with self._lock:
            return tool_name in self._always_allowed_tools

    def clear_always_allowed_tools(self) -> None:
        """Revoke all per-tool Always Allow grants."""
        with self._lock:
            self._always_allowed_tools.clear()
            self._save_persistent()

    def set_run_initial_layer_ids(self, layer_ids: Optional[set[str]]) -> None:
        """Record the layer IDs present at the start of an agent run."""
        with self._lock:
            self._run_initial_layer_ids = set(layer_ids) if layer_ids is not None else None

    def is_layer_added_this_run(self, layer_id: str) -> bool:
        """Return True iff ``layer_id`` did not exist when this run began."""
        with self._lock:
            return (
                self._run_initial_layer_ids is not None
                and bool(layer_id)
                and layer_id not in self._run_initial_layer_ids
            )

    def is_risk_session_allowed(self, tool_name: str, categories: list[str]) -> bool:
        """Return True iff every risk category in ``categories`` was allowed for this session."""
        with self._lock:
            return bool(categories) and all(
                (tool_name, c) in self._session_allowed_risks for c in categories
            )

    def is_destructive_tool_session_allowed(self, tool_name: str) -> bool:
        """Return True if a destructive tool was allowed for this session."""
        with self._lock:
            return tool_name in self._session_allowed_destructive_tools

    def _clear_requests(self) -> None:
        """Deny-and-drop every pending request.

        Sets each pending event (approved=False) before removing the request,
        so a blocked ``wait_for_approval`` can never strand the agent thread
        when requests are cleared without an explicit UI resolve.
        """
        for req in self._requests.values():
            req["approved"] = False
            req["event"].set()
        self._requests.clear()
        for req in self._plan_requests.values():
            if req.get("decision") == "pending":
                req["decision"] = "deny"
            req["event"].set()
        self._plan_requests.clear()

    def register_plan_request(self, request_id: str) -> None:
        """Register a pending plan awaiting approve/revise/deny from the UI."""
        with self._lock:
            self._plan_requests[request_id] = {
                "event": threading.Event(),
                "decision": "pending",
            }

    def resolve_plan(self, request_id: str, decision: str) -> None:
        """Resolve a pending plan card with approve, revise, or deny."""
        if decision not in ("approve", "revise", "deny"):
            decision = "deny"
        with self._lock:
            req = self._plan_requests.get(request_id)
            if not req:
                return
            if req.get("decision") == "pending":
                req["decision"] = decision
            req["event"].set()

    def wait_for_plan(self, request_id: str, timeout: Optional[float] = None) -> str:
        """Block until the UI resolves a plan; returns approve/revise/deny."""
        with self._lock:
            req = self._plan_requests.get(request_id)
            if not req:
                return "deny"
            event = req["event"]
        try:
            event.wait(timeout=timeout)
        except Exception as e:
            logger.debug("agent_permissions: wait_for_plan event wait failed: %s", e)
        with self._lock:
            req = self._plan_requests.get(request_id)
            if not req:
                return "deny"
            decision = req.get("decision", "deny")
            return decision if decision != "pending" else "deny"

    def reset(self) -> None:
        """Clear stale permission state — call at the start of each turn.
        We deliberately do NOT reset `self.always` here. When the user ticks
        "always allow for this session", that decision must survive across
        turns until the session is explicitly reset. Per-turn clearing was
        breaking the session-wide bypass after the first turn.
        """
        with self._lock:
            self._clear_requests()
            self._one_shot_tool_approvals.clear()
            # self.always and code_approved are session-scoped; keep them alive
            # across turns. They are cleared only by reset_session().

    def reset_session(self) -> None:
        """Clear transient session-scoped permission state.
        Call when starting a new session (new project, "Reset" button, etc.).
        Explicit per-tool Always Allow grants in ``_always_allowed_tools`` are
        preserved (use ``clear_always_allowed_tools()`` to revoke them).
        """
        with self._lock:
            self._clear_requests()
            self._one_shot_tool_approvals.clear()
            self._plan_requests.clear()
            self.always = False
            self.code_approved = False
            self._session_allowed_risks.clear()
            self._session_allowed_destructive_tools.clear()
            self._run_initial_layer_ids = None

    def register_request(
        self,
        request_id: str,
        tool_name: str = "",
        risk_categories: Optional[list[str]] = None,
    ) -> None:
        """Register a new permission request, remembering which tool and risk categories it gates."""
        with self._lock:
            self._requests[request_id] = {
                "event": threading.Event(),
                "approved": False,
                "always": False,
                "tool_name": tool_name or "",
                "risk_categories": [str(c) for c in (risk_categories or []) if c],
            }

    def resolve(self, request_id: str, approved: bool, always: bool = False) -> None:
        """Called from UI when user approves/denies pending request."""
        with self._lock:
            req = self._requests.get(request_id)
            if not req:
                return
            req["approved"] = approved
            req["always"] = always
            if approved and always:
                self.always = True
                tool_name = req.get("tool_name", "")
                risk_cats = req.get("risk_categories") or []
                if risk_cats:
                    for cat in risk_cats:
                        self._session_allowed_risks.add((tool_name, cat))
                    if tool_name and "destructive_tool" in risk_cats:
                        self._session_allowed_destructive_tools.add(tool_name)
                elif tool_name:
                    self._always_allowed_tools.add(tool_name)
                    if tool_name == "run_qgis_code":
                        self.code_approved = True
                    self._save_persistent()
            req["event"].set()

    def cancel(self, request_id: str) -> None:
        """Called from UI when user explicitly denies."""
        self.resolve(request_id, approved=False)

    def cancel_all(self) -> None:
        """Called when the user clicks the global Stop button to abort all tasks."""
        with self._lock:
            for req in self._requests.values():
                req["approved"] = False
                req["event"].set()
            for req in self._plan_requests.values():
                if req.get("decision") == "pending":
                    req["decision"] = "deny"
                req["event"].set()

    def wait_for_approval(self, request_id: str, timeout: Optional[float] = None) -> bool:
        """Block until UI resolves the permission request.

        ``timeout=None`` (the default) waits indefinitely: a permission
        request stays pending until the user approves/denies or the run is
        stopped (cancel_all). An explicit timeout — used only by headless or
        automation callers that have no UI to answer — returns False when it
        elapses so the agent never hangs forever without a human.
        """
        with self._lock:
            req = self._requests.get(request_id)
            if not req:
                return False
            event = req["event"]

        try:
            event.wait(timeout=timeout)
        except Exception as e:
            logger.debug("agent_permissions: wait_for_approval event wait failed: %s", e)

        with self._lock:
            req = self._requests.get(request_id)
            if not req:
                return False
            return req["approved"]

    def mark_code_approved(self) -> None:
        """Mark run_qgis_code as approved for the rest of this session.

        Called by the dispatcher when the user approves a non-destructive
        code execution (or destructive code, in which case `always` is also
        set). Subsequent non-destructive `run_qgis_code` calls will be
        auto-allowed without prompting.
        """
        with self._lock:
            self.code_approved = True
