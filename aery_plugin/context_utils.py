"""Pure helpers for prompt-context budgeting, guardrails, and canvas change detection."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

_MAX_TOOL_ERROR_CHARS = 240
_DEFAULT_MAX_OUTPUT_CHARS = 6000


def canvas_fingerprint(
    crs: Any,
    scale: Any,
    center_x: Any,
    center_y: Any,
    visible_layers: list[str] | tuple[str, ...] | None,
) -> str:
    """Cheap 12-hex change detector over camera + visible layer names.

    Deliberately excludes symbology-only edits; callers capture explicitly
    after styling. Symbology rarely changes without a layer name change.
    """
    try:
        scale_val = float(scale)
    except (TypeError, ValueError):
        scale_val = 0.0
    try:
        cx = float(center_x)
        cy = float(center_y)
    except (TypeError, ValueError):
        cx = cy = 0.0
    layers = ",".join(str(n) for n in (visible_layers or [])[:20])
    payload = f"{crs or ''}|{scale_val:.4f}|{cx:.4f}|{cy:.4f}|{layers}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def format_compact_viewport(iface: Any) -> Optional[str]:
    """Format a compact ~20-token live viewport summary from QGIS mapCanvas.

    Mirrors Aerynel's ``formatCompactViewport`` so the agent knows where the
    user is looking on every turn without wasting a screenshot. Returns None
    when no canvas is mounted (e.g. headless unit tests).
    """
    if iface is None:
        return None
    try:
        canvas = iface.mapCanvas()
        if canvas is None:
            return None
        extent = canvas.extent()
        xmin = float(extent.xMinimum())
        ymin = float(extent.yMinimum())
        xmax = float(extent.xMaximum())
        ymax = float(extent.yMaximum())
        cx = (xmin + xmax) / 2.0
        cy = (ymin + ymax) / 2.0
        parts = [f"center=[{cy:.4f}, {cx:.4f}]"]
        try:
            scale = float(canvas.scale())
            if scale > 0:
                parts.append(f"scale=1:{int(round(scale))}")
        except Exception:
            pass
        try:
            crs = canvas.mapSettings().destinationCrs().authid()
            if crs:
                parts.append(f"crs={crs}")
        except Exception:
            pass
        parts.append(f"bbox=[{xmin:.4f}, {ymin:.4f}, {xmax:.4f}, {ymax:.4f}]")
        return ", ".join(parts)
    except Exception:
        return None


def format_compact_layers(max_layers: int = 25) -> str:
    """Return a compact bullet list of QGIS project layers for diff-gated turns."""
    try:
        from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer
        project = QgsProject.instance()
        layers = list(project.mapLayers().values())
        if not layers:
            return "(none)"
        root = project.layerTreeRoot()
        lines: list[str] = []
        for lyr in layers[:max_layers]:
            try:
                node = root.findLayer(lyr.id()) if root is not None else None
                vis = "visible" if (node is None or node.isVisible()) else "hidden"
                name = lyr.name()
                if isinstance(lyr, QgsVectorLayer):
                    geom = lyr.geometryType().name if hasattr(lyr.geometryType(), "name") else str(lyr.geometryType())
                    count = lyr.featureCount()
                    lines.append(f"- {name} (vector/{geom}, {count} features, {vis})")
                elif isinstance(lyr, QgsRasterLayer):
                    lines.append(f"- {name} (raster, {lyr.width()}x{lyr.height()}, {vis})")
                else:
                    lines.append(f"- {name} (layer, {vis})")
            except Exception:
                continue
        if not lines:
            return "(none)"
        if len(layers) > max_layers:
            lines.append(f"(+{len(layers) - max_layers} more)")
        return "\n".join(lines)
    except Exception:
        return "(unavailable)"


def _classify_error_code(message: str) -> str:
    if re.search(r"\b429\b|rate[- ]?limit|cooling down|too many requests", message, re.IGNORECASE):
        return "retry_later"
    if re.search(r"timeout|timed out|aborted|connection refused|unavailable|\b50[0234]\b", message, re.IGNORECASE):
        return "unavailable"
    if re.search(r"invalid|required|must be|expected\b|missing argument", message, re.IGNORECASE):
        return "invalid_arguments"
    if re.search(r"json|malformed|unexpected token|decode error", message, re.IGNORECASE):
        return "malformed"
    return "tool_error"


def normalize_tool_error(error: Any, max_chars: int = _MAX_TOOL_ERROR_CHARS) -> str:
    """Normalize raw tool errors to a single bounded line prefixed with a code."""
    raw = str(error) if error is not None else "Unexpected tool failure"
    first_line = raw.splitlines()[0].strip() if raw.splitlines() else "Unexpected tool failure"
    if not first_line:
        first_line = "Unexpected tool failure"
    if len(first_line) > max_chars:
        first_line = first_line[: max_chars - 1] + "…"
    code = _classify_error_code(first_line)
    return f"[{code}] {first_line}"


def cap_tool_output(output: Any, max_chars: int = _DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """Bound oversized text tool outputs before streaming them to the Qt UI.

    Never truncates base64 image payloads so image rendering stays intact.
    """
    text = output if isinstance(output, str) else str(output)
    stripped = text.lstrip()
    if stripped.startswith("data:image/") or (len(stripped) > 80 and stripped.startswith("iVBORw0KGgo")):
        return text
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}… [truncated, {len(text)} chars total]"


_JSON_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def validate_tool_args(schema: Optional[dict], args: Any) -> Optional[str]:
    """Validate tool call arguments against its JSON Schema parameters.

    Returns ``None`` when valid, or an ``[invalid_arguments] ...`` error string.
    """
    if not isinstance(args, dict):
        return "[invalid_arguments] Tool arguments must be a JSON object."
    if not isinstance(schema, dict):
        return None
    required = schema.get("required") or []
    for key in required:
        if key not in args or args[key] is None:
            return f"[invalid_arguments] Missing required parameter '{key}'."
    props = schema.get("properties")
    if isinstance(props, dict):
        for key, value in args.items():
            if value is None or key not in props:
                continue
            spec = props[key]
            if not isinstance(spec, dict):
                continue
            expected_type = spec.get("type")
            if isinstance(expected_type, str) and expected_type in _JSON_TYPE_CHECKS:
                if not _JSON_TYPE_CHECKS[expected_type](value):
                    return (
                        f"[invalid_arguments] Parameter '{key}' expected {expected_type}, "
                        f"got {type(value).__name__}."
                    )
            elif isinstance(expected_type, list):
                known = [t for t in expected_type if t in _JSON_TYPE_CHECKS or t == "null"]
                if known:
                    ok = any(
                        (value is None if t == "null" else _JSON_TYPE_CHECKS[t](value))
                        for t in known
                    )
                    if not ok:
                        return (
                            f"[invalid_arguments] Parameter '{key}' expected one of {known}, "
                            f"got {type(value).__name__}."
                        )
    return None


def compact_project_context(
    result: Any,
    *,
    max_layers: int = 50,
    max_fields: int = 40,
    max_providers: int = 25,
) -> Any:
    """Bound get_project_context output so large projects cannot flood context.

    Truncation is explicit (``*_truncated`` / ``*_omitted`` keys) so the model
    knows detail was elided rather than silently missing. Never mutates input.
    """
    if not isinstance(result, dict):
        return result
    out = dict(result)

    layers = result.get("layers")
    if isinstance(layers, list):
        compact_layers: list[Any] = []
        for layer in layers[:max_layers]:
            if not isinstance(layer, dict):
                compact_layers.append(layer)
                continue
            entry = dict(layer)
            fields = entry.get("fields")
            if isinstance(fields, list) and len(fields) > max_fields:
                entry["fields"] = fields[:max_fields]
                entry["fields_total"] = len(fields)
                entry["fields_truncated"] = True
            compact_layers.append(entry)
        if len(layers) > max_layers:
            out["layers_omitted"] = len(layers) - max_layers
            out["layers_truncated"] = True
        out["layers"] = compact_layers

    providers = result.get("processing_providers")
    if isinstance(providers, list) and len(providers) > max_providers:
        out["processing_providers"] = providers[:max_providers]
        out["processing_providers_total"] = len(providers)
        out["processing_providers_truncated"] = True

    return out
