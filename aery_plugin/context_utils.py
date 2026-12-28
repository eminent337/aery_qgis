"""Pure helpers for prompt-context budgeting, guardrails, and canvas change detection."""

from __future__ import annotations

import hashlib
import re
import threading
from collections import deque
from typing import Any, Optional

_MAX_TOOL_ERROR_CHARS = 240
_DEFAULT_MAX_OUTPUT_CHARS = 6000

_QGIS_LOG_LOCK = threading.Lock()
_QGIS_LOG_BUFFER: deque[str] = deque(maxlen=20)
_QGIS_LOG_INSTALLED = False


def record_qgis_log_problem(message: str, tag: str = "", level: Any = None) -> None:
    """Capture non-Aery QGIS Warning/Critical message-log entries in a bounded ring buffer."""
    tag_s = str(tag or "").strip()
    if tag_s.lower() in ("aery", "aeryqgis"):
        return
    # Only record Warning / Critical levels (or unknown if explicitly passed None).
    if level is not None:
        lvl_name = getattr(level, "name", "") or ""
        try:
            lvl_int = int(level)
        except Exception:
            lvl_int = -1
        if lvl_name:
            if lvl_name.lower() not in ("warning", "critical"):
                return
        elif lvl_int not in (1, 2):
            return
    first = str(message or "").strip().splitlines()
    if not first:
        return
    line = first[0].strip()[:180]
    if not line:
        return
    entry = f"[{tag_s}] {line}" if tag_s else line
    with _QGIS_LOG_LOCK:
        if _QGIS_LOG_BUFFER and _QGIS_LOG_BUFFER[-1] == entry:
            return
        _QGIS_LOG_BUFFER.append(entry)


def install_qgis_log_watcher() -> bool:
    """Idempotently subscribe to QGIS's message log for Warning/Critical problems."""
    global _QGIS_LOG_INSTALLED
    if _QGIS_LOG_INSTALLED:
        return True
    try:
        from qgis.core import QgsApplication
        msg_log = QgsApplication.messageLog()
        if msg_log is None or not hasattr(msg_log, "messageReceived"):
            return False
        msg_log.messageReceived.connect(record_qgis_log_problem)
        _QGIS_LOG_INSTALLED = True
        return True
    except Exception:
        return False


def recent_qgis_log_problems(limit: int = 3) -> list[str]:
    """Return up to the last ``limit`` recorded QGIS Warning/Critical messages."""
    n = max(1, int(limit or 3))
    with _QGIS_LOG_LOCK:
        return list(_QGIS_LOG_BUFFER)[-n:]


def compute_layer_ground_metrics(lyr: Any, max_features: int = 2000) -> dict[str, Any]:
    """Compute true ellipsoidal area_km2 or length_km for a local QgsVectorLayer."""
    try:
        from qgis.core import Qgis, QgsDistanceArea, QgsProject, QgsVectorLayer

        if not isinstance(lyr, QgsVectorLayer) or not lyr.isValid():
            return {}
        prov = str(lyr.providerType() or "").lower()
        if prov in ("wfs", "oapif", "arcgisfeatureserver"):
            return {}
        cnt = int(lyr.featureCount())
        if cnt <= 0 or cnt > max_features:
            return {}

        proj = QgsProject.instance()
        crs = lyr.crs()
        out: dict[str, Any] = {
            "layer_name": lyr.name(),
            "feature_count": cnt,
            "crs": crs.authid() if crs is not None and crs.isValid() else "",
        }
        gt = lyr.geometryType()
        if gt not in (Qgis.GeometryType.Polygon, Qgis.GeometryType.Line):
            return out

        da = QgsDistanceArea()
        da.setSourceCrs(crs, proj.transformContext())
        ellip = str(proj.ellipsoid() or "").strip()
        da.setEllipsoid(ellip if ellip and ellip.upper() != "NONE" else "EPSG:7030")

        total = 0.0
        for feat in lyr.getFeatures():
            geom = feat.geometry()
            if geom is None or geom.isNull() or geom.isEmpty():
                continue
            try:
                if gt == Qgis.GeometryType.Polygon:
                    total += float(da.measureArea(geom))
                else:
                    total += float(da.measureLength(geom))
            except Exception:
                continue
        if total > 0.0:
            if gt == Qgis.GeometryType.Polygon:
                out["area_km2"] = round(total / 1e6, 2)
            else:
                out["length_km"] = round(total / 1e3, 2)
        return out
    except Exception:
        return {}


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


def _is_on_gui_thread() -> bool:
    """Return True when running on the Qt main GUI thread (or headless without Qt)."""
    try:
        from PyQt6.QtCore import QCoreApplication, QThread
        app = QCoreApplication.instance()
        if app is not None:
            return QThread.currentThread() == app.thread()
    except Exception:
        pass
    return True


def format_compact_viewport(iface: Any) -> Optional[str]:
    """Format a compact ~25-token live viewport summary in WGS84 degrees.

    Transforms projected canvas extents (e.g. EPSG:3857, UTM) into EPSG:4326 so
    the assistant always receives human- and STAC-ready lat/lon coordinates
    without wasting a screenshot. Returns None when no canvas is mounted.
    """
    if iface is None or not _is_on_gui_thread():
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

        import math as _math
        area_km2 = (
            111.32 * (north - south)
            * 111.32 * max(0.01, _math.cos(_math.radians(cy))) * (east - west)
        )
        area_str = f"{area_km2:.0f}km2" if area_km2 >= 100.0 else f"{area_km2:.1f}km2"
        parts = [
            f"center=[lat={cy:.4f}, lon={cx:.4f}]",
            f"wgs84_bbox=[{west:.4f}, {south:.4f}, {east:.4f}, {north:.4f}]",
            f"area={area_str}",
        ]
        if crs_auth == "EPSG:3857" and abs(cy) > 15.0:
            distort = 1.0 / max(0.01, _math.cos(_math.radians(cy)))
            parts.append(f"scale_distortion={distort:.2f}x")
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


def _compact_style_summary(lyr: Any) -> str:
    """Return a concise 1-token summary of a layer's renderer and labeling."""
    try:
        from qgis.core import (
            QgsCategorizedSymbolRenderer,
            QgsGraduatedSymbolRenderer,
            QgsPalettedRasterRenderer,
            QgsRasterLayer,
            QgsSingleBandGrayRenderer,
            QgsSingleBandPseudoColorRenderer,
            QgsVectorLayer,
        )
        if isinstance(lyr, QgsVectorLayer):
            ren = lyr.renderer()
            if isinstance(ren, QgsGraduatedSymbolRenderer):
                st = f"graduated:{ren.classAttribute()}({len(ren.ranges())})"
            elif isinstance(ren, QgsCategorizedSymbolRenderer):
                st = f"categorized:{ren.classAttribute()}({len(ren.categories())})"
            else:
                try:
                    from aery_plugin.gis_guards import layer_paints_fill
                    from qgis.core import Qgis
                    if lyr.geometryType() == Qgis.GeometryType.Polygon and not layer_paints_fill(lyr):
                        st = "outline"
                    else:
                        st = "single"
                except Exception:
                    st = "single"
            try:
                if lyr.labelsEnabled() and lyr.labeling() is not None:
                    fn = getattr(lyr.labeling().settings(), "fieldName", "") or ""
                    if fn:
                        st += f"+labels:{fn[:18]}"
            except Exception:
                pass
            return st
        if isinstance(lyr, QgsRasterLayer):
            ren = lyr.renderer()
            if isinstance(ren, QgsPalettedRasterRenderer):
                return f"paletted({len(ren.classes())})"
            if isinstance(ren, QgsSingleBandPseudoColorRenderer):
                return "pseudocolor"
            if isinstance(ren, QgsSingleBandGrayRenderer):
                return "gray"
    except Exception:
        pass
    return ""


def _view_offset_tag(lyr: Any, view_bbox_4326: Optional[tuple[float, float, float, float]]) -> str:
    """If ``lyr`` lies outside ``view_bbox_4326``, return ``', out <km>km <dir>'``."""
    if view_bbox_4326 is None:
        return ""
    try:
        import math as _math
        from aery_plugin.gis_guards import layer_extent_wgs84
        ext = layer_extent_wgs84(lyr)
        if ext is None:
            return ""
        vw, vs, ve, vn = view_bbox_4326
        if not (ext.xMaximum() < vw or ext.xMinimum() > ve or ext.yMaximum() < vs or ext.yMinimum() > vn):
            return ""
        lon1, lat1 = (vw + ve) / 2.0, (vs + vn) / 2.0
        lon2, lat2 = float(ext.center().x()), float(ext.center().y())
        if abs(lat1) > 90 or abs(lat2) > 90:
            return ""
        p1, p2, dlon = _math.radians(lat1), _math.radians(lat2), _math.radians(lon2 - lon1)
        a = _math.sin((p2 - p1) / 2.0) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dlon / 2.0) ** 2
        km = 2.0 * 6371.0088 * _math.asin(min(1.0, _math.sqrt(a)))
        bearing = _math.degrees(_math.atan2(
            _math.sin(dlon) * _math.cos(p2),
            _math.cos(p1) * _math.sin(p2) - _math.sin(p1) * _math.cos(p2) * _math.cos(dlon),
        ))
        octants = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
        compass = octants[int(((bearing % 360.0) + 22.5) // 45.0) % 8]
        km_str = f"{km:.1f}" if km < 10.0 else f"{km:.0f}"
        return f", out {km_str}km {compass}"
    except Exception:
        return ""


def _degree_in_projected_flag(lyr: Any) -> bool:
    """Return True if a projected CRS layer has tiny degree-like coordinates."""
    try:
        crs = lyr.crs()
        if crs is None or not crs.isValid() or crs.isGeographic():
            return False
        ext = lyr.extent()
        if ext is None or ext.isEmpty() or not ext.isFinite():
            return False
        xmin, ymin, xmax, ymax = ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()
        return (
            -180.5 <= xmin <= 180.5 and -180.5 <= xmax <= 180.5
            and -90.5 <= ymin <= 90.5 and -90.5 <= ymax <= 90.5
            and 0.0 < (xmax - xmin) < 10.0 and 0.0 < (ymax - ymin) < 10.0
            and (abs(xmax) > 1e-4 or abs(ymax) > 1e-4)
        )
    except Exception:
        return False


def _sample_active_attributes(lyr: Any) -> str:
    """Return a compact 1-feature attribute sample for the active local vector layer."""
    try:
        from qgis.core import QgsFeatureRequest, QgsVectorLayer
        if not isinstance(lyr, QgsVectorLayer):
            return ""
        if (lyr.providerType() or "").lower() in ("wfs", "oapif", "arcgisfeatureserver"):
            return ""
        req = QgsFeatureRequest().setLimit(1).setFlags(QgsFeatureRequest.Flag.NoGeometry)
        feat = next(lyr.getFeatures(req), None)
        if feat is None:
            return ""
        pairs = []
        for fn in lyr.fields().names():
            val = feat[fn]
            if val is None or str(val) == "NULL":
                continue
            sv = str(val)
            if len(sv) > 30:
                sv = sv[:29] + "…"
            pairs.append(f"{fn}={sv}")
            if len(pairs) >= 6:
                break
        return f", sample={{{', '.join(pairs)}}}" if pairs else ""
    except Exception:
        return ""


def _canvas_bbox_4326(iface: Any) -> Optional[tuple[float, float, float, float]]:
    if iface is None or not _is_on_gui_thread():
        return None
    try:
        canvas = iface.mapCanvas()
        if canvas is None:
            return None
        ext = canvas.extent()
        if ext is None or ext.isEmpty() or not ext.isFinite():
            return None
        src_crs = canvas.mapSettings().destinationCrs()
        if src_crs is not None and src_crs.isValid() and src_crs.authid() != "EPSG:4326":
            from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
            ct = QgsCoordinateTransform(src_crs, QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance())
            ext = ct.transformBoundingBox(ext)
        if ext.isEmpty() or not ext.isFinite():
            return None
        return (float(ext.xMinimum()), float(ext.yMinimum()), float(ext.xMaximum()), float(ext.yMaximum()))
    except Exception:
        return None


def _score_layer_relevance(lyr: Any, query_tokens: set[str], active_id: Optional[str], is_vis: bool) -> int:
    score = 0
    try:
        if active_id is not None and lyr.id() == active_id:
            score += 4
        if hasattr(lyr, "selectedFeatureCount") and int(lyr.selectedFeatureCount()) > 0:
            score += 3
        name_tokens = {t for t in re.split(r"[^a-z0-9]+", str(lyr.name() or "").lower()) if len(t) >= 3}
        if name_tokens & query_tokens:
            score += 3
        if hasattr(lyr, "fields") and callable(lyr.fields):
            field_tokens = {
                t for fn in lyr.fields().names()
                for t in re.split(r"[^a-z0-9]+", str(fn or "").lower())
                if len(t) >= 3
            }
            if field_tokens & query_tokens:
                score += 2
        if is_vis:
            score += 1
    except Exception:
        pass
    return score


def format_compact_layers(max_layers: int = 25, iface: Any = None, query_text: str = "") -> str:
    """Return a compact bullet list of QGIS project layers for diff-gated turns."""
    if not _is_on_gui_thread():
        return "(unavailable)"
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

        view_bbox = _canvas_bbox_4326(iface)
        root = project.layerTreeRoot()

        q_tokens = {
            t for t in re.split(r"[^a-z0-9]+", str(query_text or "").lower()) if len(t) >= 3
        }
        if q_tokens:
            scored = []
            for idx, lyr in enumerate(layers):
                try:
                    node = root.findLayer(lyr.id()) if root is not None else None
                    is_vis = (node is None or node.isVisible())
                except Exception:
                    is_vis = True
                scored.append((-_score_layer_relevance(lyr, q_tokens, active_id, is_vis), idx, lyr))
            scored.sort(key=lambda item: (item[0], item[1]))
            layers = [item[2] for item in scored]

        lines: list[str] = [header] if header else []
        for lyr in layers[:max_layers]:
            try:
                node = root.findLayer(lyr.id()) if root is not None else None
                is_vis = (node is None or node.isVisible())
                vis = "visible" if is_vis else "hidden"
                hidden_tag = ""
                if is_vis and root is not None:
                    try:
                        from aery_plugin.gis_guards import layer_cover_report
                        cov = layer_cover_report(lyr, root=root)
                        if cov.get("hidden_by"):
                            hidden_tag = f", HIDDEN BY {cov['hidden_by']}"
                    except Exception:
                        pass
                is_active = (active_id is not None and lyr.id() == active_id)
                active_tag = ", ACTIVE" if is_active else ""
                style_s = _compact_style_summary(lyr)
                # Omit default 'single'/'gray' to keep token budget lean and preserve compact format
                style_tag = f", style={style_s}" if (style_s and style_s not in ("single", "gray")) else ""
                view_tag = _view_offset_tag(lyr, view_bbox)
                deg_tag = ", DEGREE_IN_PROJ" if _degree_in_projected_flag(lyr) else ""
                sample_tag = _sample_active_attributes(lyr) if is_active else ""
                name = lyr.name()
                if isinstance(lyr, QgsVectorLayer):
                    geom = lyr.geometryType().name if hasattr(lyr.geometryType(), "name") else str(lyr.geometryType())
                    count = lyr.featureCount()
                    extra_tags: list[str] = []
                    lcrs = lyr.crs()
                    if lcrs is not None and lcrs.isValid() and lcrs.authid():
                        extra_tags.append(f"crs={lcrs.authid()}")
                    gm = compute_layer_ground_metrics(lyr)
                    if gm.get("area_km2", 0.0) > 0.0:
                        extra_tags.append(f"area={gm['area_km2']}km2")
                    elif gm.get("length_km", 0.0) > 0.0:
                        extra_tags.append(f"len={gm['length_km']}km")
                    try:
                        sel_cnt = int(lyr.selectedFeatureCount())
                        if sel_cnt > 0:
                            extra_tags.append(f"selected={sel_cnt}")
                    except Exception:
                        pass
                    try:
                        fnames = [fn for fn in lyr.fields().names() if fn and not fn.startswith("_")]
                        if fnames:
                            shown = fnames[:6]
                            more = f"+{len(fnames) - 6}" if len(fnames) > 6 else ""
                            extra_tags.append(f"fields=[{','.join(shown)}{more}]")
                    except Exception:
                        pass
                    extra_s = (", " + ", ".join(extra_tags)) if extra_tags else ""
                    lines.append(
                        f"- {name} (vector/{geom}, {count} features, {vis}"
                        f"{hidden_tag}{view_tag}{deg_tag}{extra_s}{style_tag}{active_tag}{sample_tag})"
                    )
                elif isinstance(lyr, QgsRasterLayer):
                    lines.append(
                        f"- {name} (raster, {lyr.width()}x{lyr.height()}, {vis}"
                        f"{hidden_tag}{view_tag}{deg_tag}{style_tag}{active_tag})"
                    )
                else:
                    lines.append(
                        f"- {name} (layer, {vis}{hidden_tag}{view_tag}{deg_tag}{active_tag})"
                    )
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


_FERMENT_TOOL_GROUPS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "Boundary & Basemap",
        (),
        ("fetch_place_boundary", "load_basemap", "draw_polygon_layer", "geocode_place"),
    ),
    (
        "DEM, Imagery & STAC",
        ("dem", "elevation", "terrain", "hillshade", "slope", "flood", "sentinel", "stac", "cog", "satellite", "imagery"),
        ("search_stac", "load_cog_layer", "search_sentinel1_live_scenes", "search_sentinel2_recent_scenes", "create_hillshade_layer"),
    ),
    (
        "Google Earth Engine (cloud)",
        ("gee", "earth engine", "worldcover", "dynamic world", "surface water", "jrc", "ndvi", "ndwi", "land cover", "landcover", "chirps", "era5", "hansen", "landsat"),
        ("run_gee_script", "search_gee_catalog", "evaluate_gee_expression", "inspect_gee_pixel", "export_gee_to_drive"),
    ),
    (
        "OSM, Open Data & OGC",
        ("osm", "road", "river", "settlement", "building", "hospital", "school", "amenity", "poi", "overture", "wms", "wfs", "wcs", "open data"),
        ("fetch_osm_features", "search_open_data", "load_ogc_layer", "load_layer"),
    ),
    (
        "Spatial Analysis & Processing",
        ("buffer", "clip", "intersect", "union", "dissolve", "reproject", "flood", "hydrolog", "watershed", "stream", "isochrone", "network", "route", "hotspot", "moran", "stat", "terrain", "query", "area", "length", "reclass", "model", "workflow", "pipeline", "model3", "modeler", "designer", "sar", "insar", "unwrap", "sarlab", "interferogram", "speckle"),
        ("run_processing_algorithm", "chain_processing_algorithms", "build_processing_model", "run_processing_model", "export_processing_model", "run_sarlab_pipeline", "analyze_hydrology", "analyze_network_access", "analyze_spatial_stats", "analyze_terrain_advanced", "query_features", "run_qgis_code"),
    ),
    (
        "Cartography, Visual QA & Deliverables",
        (),
        ("set_layer_style", "reorder_layers", "toggle_layer_visibility", "capture_canvas", "project_hygiene", "export_layer", "export_webmap", "multi_map_layout", "create_report_artifact"),
    ),
)


def build_ferment_scope_brief(
    user_message: str,
    available_tools: list[str] | set[str],
    layers_summary: str = "",
    gee_ready: bool = False,
    processing_providers: Optional[list[str]] = None,
) -> str:
    """Build a Ferment-style pre-planning scope brief from live tools and the request."""
    avail = set(available_tools or ())
    low = str(user_message or "").lower()

    scoped_lines: list[str] = []
    for group_name, keywords, candidates in _FERMENT_TOOL_GROUPS:
        if keywords and not any(kw in low for kw in keywords):
            continue
        present = [t for t in candidates if t in avail]
        if present:
            scoped_lines.append(f"- {group_name}: {', '.join(f'`{t}`' for t in present)}")

    strategy: list[str] = [
        "Use a metric projected CRS (e.g., local UTM zone) for all distance, buffer, and area calculations.",
    ]
    wants_gee = any(
        kw in low for kw in ("gee", "earth engine", "worldcover", "dynamic world", "jrc", "surface water", "land cover", "landcover")
    )
    wants_local_vec = any(
        kw in low for kw in ("gpkg", "geopackage", "polygon", "intersect", "osm", "road", "settlement", "clip", "qgis")
    )
    if wants_gee:
        gee_state = "ready" if gee_ready else "available (auto-initializes on first call)"
        strategy.append(
            f"GEE vs local split (GEE {gee_state}): run cloud composites, WorldCover, JRC Surface Water, "
            "and GEE area stats directly in `run_gee_script(..., clip_layer=...)` — do NOT call bare "
            "`ee.Initialize()`. Use local STAC/COG only when local GDAL/GPKG/vectorization or vector intersection is required."
        )
    if any(kw in low for kw in ("dem", "elevation", "hillshade", "flood", "terrain")):
        strategy.append(
            "DEM coverage: if `search_stac` returns `requires_mosaic=true`, pass ALL `mosaic_urls` "
            "together to `load_cog_layer(urls=[...])` in one call before clipping or running hillshade/analysis."
        )
    if wants_local_vec:
        strategy.append(
            "GPKG exports: use `export_layer(..., table_name=..., append=True)` so multiple tables never overwrite each other."
        )
    strategy.append(
        "Verification: check canvas coverage/styling via Visual QA at major milestones and before exporting PDFs/webmaps; "
        "compute every numeric claim from tools before putting it in layout notes or the final summary."
    )

    existing_block = ""
    ls = str(layers_summary or "").strip()
    if ls and ls not in ("(none)", "(unavailable)"):
        existing_block = f"\nExisting project layers to consider reusing:\n{ls[:700]}\n"

    providers_line = ""
    provs = [str(p).strip() for p in (processing_providers or []) if str(p).strip()]
    if provs:
        providers_line = f"Installed QGIS Processing providers: {', '.join(provs)}\n"

    tools_block = "\n".join(scoped_lines) if scoped_lines else "- (all registered tools available)"
    strat_block = "\n".join(f"- {s}" for s in strategy)

    return (
        "\n\n[Ferment Scoping & Planning Phase — Read-Only Discovery First]\n"
        f"{providers_line}"
        f"Scoped available tools:\n{tools_block}\n"
        f"Key procedure & CRS strategy:\n{strat_block}"
        f"{existing_block}\n"
        "Phase A (Scope — read-only tools ONLY, max 3 turns): Before drawing the plan, inspect what exists and what tools/processes are available:\n"
        "- Call `get_project_context` / `get_layer_schema` if existing layers need inspection.\n"
        "- Call `discover_qgis_algorithms` / `get_algorithm_parameters` to verify exact Processing algorithm IDs and parameters you intend to use.\n"
        "- Call `search_gee_catalog` (for GEE datasets) or `search_stac` (for DEM/imagery tile coverage) when relevant.\n"
        "- Mutating tools are BLOCKED during this phase (do not load, modify, or export anything yet).\n\n"
        "Phase B (Propose Plan): Once scoped, present a concise structured plan grounded in your discovered tools & processes:\n"
        "1. Scope & Strategy (existing layers to reuse, verified CRS, and GEE vs local QGIS split)\n"
        "2. Phased Procedure (numbered phases naming the exact verified tools/algorithm IDs and per-phase verification check)\n"
        "3. Deliverables Checklist (every layer, table, webmap, or PDF requested)\n"
        "Then ask the user to approve (\"go\", \"yes\", or \"proceed\") before executing."
    )
