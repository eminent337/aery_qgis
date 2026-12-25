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
    """Format a compact ~25-token live viewport summary in WGS84 degrees.

    Transforms projected canvas extents (e.g. EPSG:3857, UTM) into EPSG:4326 so
    the assistant always receives human- and STAC-ready lat/lon coordinates
    without wasting a screenshot. Returns None when no canvas is mounted.
    """
    if iface is None:
        return None
    try:
        canvas = iface.mapCanvas()
        if canvas is None:
            return None
        extent = canvas.extent()
        if extent is None:
            return None
        if hasattr(extent, "isEmpty") and callable(extent.isEmpty):
            if extent.isEmpty() is True:
                return None

        crs_auth = ""
        try:
            src_crs = canvas.mapSettings().destinationCrs()
            crs_auth = src_crs.authid() if hasattr(src_crs, "authid") else ""
        except Exception:
            src_crs = None

        west = float(extent.xMinimum())
        south = float(extent.yMinimum())
        east = float(extent.xMaximum())
        north = float(extent.yMaximum())

        if src_crs is not None and crs_auth and crs_auth != "EPSG:4326":
            try:
                from qgis.core import (
                    QgsCoordinateReferenceSystem,
                    QgsCoordinateTransform,
                    QgsProject,
                )
                if isinstance(src_crs, QgsCoordinateReferenceSystem) and src_crs.isValid():
                    dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
                    transform = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
                    c1 = transform.transform(extent.xMinimum(), extent.yMinimum())
                    c2 = transform.transform(extent.xMaximum(), extent.yMinimum())
                    c3 = transform.transform(extent.xMaximum(), extent.yMaximum())
                    c4 = transform.transform(extent.xMinimum(), extent.yMaximum())
                    xs = [c.x() for c in (c1, c2, c3, c4)]
                    ys = [c.y() for c in (c1, c2, c3, c4)]
                    west = min(xs)
                    east = max(xs)
                    south = min(ys)
                    north = max(ys)
            except Exception:
                pass

        if east <= west or north <= south:
            return None
        if (east - west) < 1e-6 or (north - south) < 1e-6:
            return None

        # Clamp WGS84 bounds safely when transformed
        west = max(-180.0, min(180.0, west))
        east = max(-180.0, min(180.0, east))
        south = max(-85.0, min(85.0, south))
        north = max(-85.0, min(85.0, north))
        cx = (west + east) / 2.0
        cy = (south + north) / 2.0

        parts = [
            f"center=[lat={cy:.4f}, lon={cx:.4f}]",
            f"wgs84_bbox=[{west:.4f}, {south:.4f}, {east:.4f}, {north:.4f}]",
        ]
        try:
            scale = float(canvas.scale())
            if scale > 0:
                parts.append(f"scale=1:{int(round(scale))}")
        except Exception:
            pass
        if crs_auth:
            parts.append(f"crs={crs_auth}")
        return ", ".join(parts)
    except Exception:
        return None


def format_compact_layers(max_layers: int = 25, iface: Any = None) -> str:
    """Return a compact bullet list of QGIS project layers for diff-gated turns."""
    try:
        import os
        from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer
        project = QgsProject.instance()
        project_file = project.fileName()
        header = f"Project: {os.path.basename(project_file)}" if project_file else ""
        layers = list(project.mapLayers().values())
        if not layers:
            return f"{header}\n(none)" if header else "(none)"

        active_id = None
        if iface is not None and hasattr(iface, "activeLayer"):
            try:
                active = iface.activeLayer()
                if active is not None and hasattr(active, "id"):
                    active_id = active.id()
            except Exception:
                active_id = None

        root = project.layerTreeRoot()
        lines: list[str] = [header] if header else []
        for lyr in layers[:max_layers]:
            try:
                node = root.findLayer(lyr.id()) if root is not None else None
                vis = "visible" if (node is None or node.isVisible()) else "hidden"
                active_tag = ", ACTIVE" if (active_id is not None and lyr.id() == active_id) else ""
                name = lyr.name()
                if isinstance(lyr, QgsVectorLayer):
                    geom = lyr.geometryType().name if hasattr(lyr.geometryType(), "name") else str(lyr.geometryType())
                    count = lyr.featureCount()
                    lines.append(f"- {name} (vector/{geom}, {count} features, {vis}{active_tag})")
                elif isinstance(lyr, QgsRasterLayer):
                    lines.append(f"- {name} (raster, {lyr.width()}x{lyr.height()}, {vis}{active_tag})")
                else:
                    lines.append(f"- {name} (layer, {vis}{active_tag})")
            except Exception:
                continue
        if len(lines) == (1 if header else 0):
            return f"{header}\n(none)" if header else "(none)"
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

    Coerces common LLM serialization quirks (JSON-stringified arrays/objects,
    numeric/boolean strings) in place before checking types.
    Returns ``None`` when valid, or an ``[invalid_arguments] ...`` error string.
    """
    import json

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
        for key, value in list(args.items()):
            if value is None or key not in props:
                continue
            spec = props[key]
            if not isinstance(spec, dict):
                continue
            expected_type = spec.get("type")
            if isinstance(value, str) and isinstance(expected_type, str):
                s = value.strip()
                if expected_type in ("array", "object") and s.startswith(("[", "{")):
                    try:
                        parsed = json.loads(s)
                        if _JSON_TYPE_CHECKS[expected_type](parsed):
                            args[key] = parsed
                            value = parsed
                    except Exception:
                        pass
                elif expected_type == "integer" and re.fullmatch(r"[+-]?\d+", s):
                    try:
                        args[key] = int(s)
                        value = args[key]
                    except Exception:
                        pass
                elif expected_type == "number":
                    try:
                        args[key] = float(s)
                        value = args[key]
                    except Exception:
                        pass
                elif expected_type == "boolean" and s.lower() in ("true", "false"):
                    args[key] = s.lower() == "true"
                    value = args[key]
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
