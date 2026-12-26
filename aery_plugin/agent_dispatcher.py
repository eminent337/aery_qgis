"""Sequential, schema-validated tool dispatcher for Aery QGIS v2.

Matches Aerynel's assistant guardrails:
  - Strictly sequential execution (QGIS is a C++ state machine).
  - Pre-dispatch JSON Schema argument validation (`[invalid_arguments]`).
  - Per-tool inline approval gate (Allow Once / Always Allow / Deny).
  - Normalized `[code]` error strings and capped UI output payloads.
  - On-demand `capture_canvas` only (never auto-captures blank frames).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Callable, Optional

from aery_plugin.artifacts import extract_artifacts
from aery_plugin.context_utils import (
    cap_tool_output,
    normalize_tool_error,
    validate_tool_args,
)
from aery_plugin.llm_client import parse_render_look_payload
from aery_plugin.logger import logger

YIELD_SLEEP_S = 0.02
YIELD_INTERVAL_S = 0.05
_last_yield_at = 0.0
HEADLESS_PERMISSION_TIMEOUT = 120


async def yield_if_due() -> None:
    """Cooperatively yield at most once per 50ms so Qt stays responsive."""
    global _last_yield_at
    now = time.monotonic()
    if now - _last_yield_at < YIELD_INTERVAL_S:
        return
    await asyncio.sleep(YIELD_SLEEP_S)
    _last_yield_at = time.monotonic()


def _is_image_payload(value: object) -> bool:
    if not isinstance(value, str):
        return False
    s = value.lstrip()
    return s.startswith("data:image/") or (len(s) > 80 and s.startswith("iVBORw0KGgo"))


class ToolDispatcher:
    """Executes model-requested tool calls safely on behalf of Agent."""

    def __init__(self, agent):
        self.agent = agent

    def _schema_for(self, tool_name: str) -> Optional[dict]:
        try:
            raw_tools = (
                self.agent.tools.list_tools()
                if hasattr(self.agent.tools, "list_tools")
                else []
            )
            for item in raw_tools:
                fn = item.get("function", item) if isinstance(item, dict) else {}
                if fn.get("name") == tool_name:
                    params = fn.get("parameters")
                    return params if isinstance(params, dict) else None
        except Exception:
            return None
        return None

    def _rationale_for(self, tool_name: str) -> str:
        """Return a compact, user-visible reason for this tool invocation."""
        try:
            tool = getattr(self.agent.tools, "_tools", {}).get(tool_name, {})
            description = str(tool.get("description", "")).strip()
            if description:
                first = description.split(".", 1)[0].strip()
                return first[:180]
        except Exception:
            pass
        return f"Run {tool_name.replace('_', ' ')}"

    async def execute_all(
        self,
        tool_calls: list[dict],
        on_event: Optional[Callable[[dict], None]] = None,
    ) -> tuple[list[tuple[dict, str, str, bool]], list[dict]]:
        exec_results: list[tuple[dict, str, str, bool]] = []
        turn_snapshots: list[dict] = []

        previous_event_sink = getattr(self.agent.tools, "_current_on_event", None)
        self.agent.tools._current_on_event = on_event
        try:
            for tc in tool_calls:
                await yield_if_due()
                exec_results.append(await self._execute_one(tc, on_event))
        finally:
            self.agent.tools._current_on_event = previous_event_sink

        return exec_results, turn_snapshots

    async def _execute_one(
        self,
        tc: dict,
        on_event: Optional[Callable[[dict], None]] = None,
    ) -> tuple[dict, str, str, bool]:
        fn = tc.get("function") or {}
        name = str(fn.get("name", "") or "")
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, dict):
            args = raw_args
        else:
            try:
                args = json.loads(raw_args or "{}")
            except (json.JSONDecodeError, TypeError):
                err = (
                    "[malformed] Tool arguments are not valid or complete JSON (possibly truncated). "
                    "Retry with valid compact JSON arguments; break large scripts or parameter dicts "
                    "into smaller sequential calls."
                )
                if on_event:
                    on_event({"type": "tool_error", "tool": name, "error": err})
                return tc, name, err, True

        if on_event:
            on_event({"type": "tool_start", "tool": name, "params": args, "rationale": self._rationale_for(name)})

        # Pre-dispatch schema check (matches Aerynel Zod guardrails)
        validation_err = validate_tool_args(self._schema_for(name), args)
        if validation_err is not None:
            if on_event:
                on_event({"type": "tool_error", "tool": name, "error": validation_err})
            return tc, name, validation_err, True

        try:
            code = args.get("code", "") if name == "run_qgis_code" else None
            perm = self.agent.tools.check_permission(name, args, code)
            behavior = perm.get("behavior", "allow") if isinstance(perm, dict) else "allow"

            if behavior == "deny":
                err = f"Permission denied: {perm.get('message', 'blocked by policy')}"
                if on_event:
                    on_event({"type": "tool_error", "tool": name, "error": err})
                return tc, name, err, True

            if behavior == "ask":
                req_id = str(uuid.uuid4())
                risk_cats = perm.get("risk_categories") or []
                self.agent.permissions.register_request(
                    req_id,
                    tool_name=name,
                    risk_categories=risk_cats,
                )
                if on_event:
                    on_event({
                        "type": "permission_request",
                        "request_id": req_id,
                        "tool_use_id": tc.get("id", req_id),
                        "tool_name": name,
                        "tool_input": args,
                        "message": (
                            perm.get("message")
                            or perm.get("description")
                            or f"Allow AeryQGIS to run '{name}'?"
                        ),
                        "risk_level": perm.get("risk_level", "medium"),
                        "risk_categories": risk_cats,
                        "risks": perm.get("risks", []),
                    })
                approved = self.agent.permissions.wait_for_approval(
                    request_id=req_id,
                    timeout=None if on_event else HEADLESS_PERMISSION_TIMEOUT,
                )
                if not approved:
                    msg = f"Permission denied — tool '{name}' not executed."
                    if on_event:
                        on_event({"type": "tool_error", "tool": name, "error": msg})
                    return tc, name, msg, True

            def _progress(chunk):
                if on_event and isinstance(chunk, dict):
                    on_event({
                        "type": "tool_progress_update",
                        "tool_name": name,
                        "progress": chunk.get("progress"),
                        "algorithm": chunk.get("algorithm"),
                    })

            result = await self.agent.tools.execute(name, args, on_progress=_progress)
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
            parsed_img = parse_render_look_payload(text)
            is_img = parsed_img is not None or _is_image_payload(result)

            if on_event:
                if parsed_img is not None:
                    data_uri, diag = parsed_img
                    ev = {
                        "type": "tool_done",
                        "tool": name,
                        "result": cap_tool_output(json.dumps(diag, ensure_ascii=False), max_chars=2000),
                        "image_b64": data_uri,
                    }
                    artifacts = extract_artifacts(name, args, result)
                    if artifacts:
                        ev["artifacts"] = artifacts
                    on_event(ev)
                    if name == "capture_canvas":
                        on_event({"type": "canvas_capture", "tool": name, "b64_data": data_uri})
                else:
                    ev = {
                        "type": "tool_done",
                        "tool": name,
                        "result": "[image payload]" if is_img else cap_tool_output(text, max_chars=2000),
                    }
                    if is_img:
                        ev["image_b64"] = result
                    artifacts = extract_artifacts(name, args, result)
                    if artifacts:
                        ev["artifacts"] = artifacts
                    on_event(ev)
                    if name == "capture_canvas" and is_img:
                        on_event({"type": "canvas_capture", "tool": name, "b64_data": result})

            return tc, name, text, False
        except Exception as e:
            norm = normalize_tool_error(e)
            logger.debug("dispatcher: tool %s failed: %s", name, norm)
            if on_event:
                on_event({"type": "tool_error", "tool": name, "error": norm})
            return tc, name, self.agent._diagnose_error(f"{norm}\n{e}", name), True
