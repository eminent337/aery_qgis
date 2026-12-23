"""Structured artifact extraction for tool results.

Derives typed artifacts (layer, file, report, url, image, job) from tool
results so the UI can render actionable chips without heuristically parsing
raw text. The model-facing text result is unchanged; artifacts travel on the
``tool_done`` event payload as a separate schema.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

MAX_ARTIFACTS = 8
MAX_LABEL_CHARS = 60

_FILE_EXTS = (
    "geojson", "gpkg", "shp", "kml", "csv", "xlsx", "xls", "parquet",
    "tif", "tiff", "img", "vrt", "nc", "gpkg", "zip",
    "pdf", "html", "htm", "md", "json", "xml", "txt",
    "png", "jpg", "jpeg", "webp", "svg",
)
_REPORT_EXTS = ("pdf", "html", "htm", "md", "doc", "docx")
_PATH_RE = re.compile(
    r"(?<![\w:/])((?:~|\.{1,2})?/[\w .\-/]+\.(?:" + "|".join(_FILE_EXTS) + r"))",
    re.IGNORECASE,
)

_LAYER_TOOLS = frozenset({
    "load_layer", "add_layer", "add_vector_layer", "add_raster_layer",
    "load_cog_layer", "load_gee_tile_layer", "load_basemap",
    "georeference_image", "run_processing_algorithm",
    "run_qgis_algorithms_by_id", "chain_processing_algorithms",
    "publish_geoserver", "set_layer_style", "run_qgis_code",
})
_FILE_SCAN_TOOLS = frozenset({
    "export_layer", "export_webmap", "multi_map_layout", "georeference_image",
    "run_qgis_code", "run_processing_algorithm", "run_qgis_algorithms_by_id",
    "chain_processing_algorithms",
})
_URL_KEYS = (
    "url", "download_url", "csv_url", "kml_url", "tile_url", "source_url",
    "geoserver_url", "wfs_url", "wms_url", "href", "link",
)
_FILE_KEYS = (
    "output_path", "output_file", "output_dir", "exported_path", "saved_path",
    "pdf_path", "html_path", "report_path", "file_path", "path",
)


def _truncate(text: str, limit: int = MAX_LABEL_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(
        ("http://", "https://")
    )


def _is_file_like(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    clean = value.strip()
    if not clean or _is_url(clean) or len(clean) > 500:
        return False
    if any(ch in clean for ch in ("\n", "\r", "\x00")):
        return False
    if any(ch.isspace() for ch in clean) and not clean.startswith(("/", "./", "../", "~")):
        return False
    lower = clean.lower()
    return any(lower.endswith("." + ext) for ext in _FILE_EXTS)


def _artifact_kind_for_path(path: str) -> str:
    lower = path.lower()
    return "report" if any(lower.endswith("." + ext) for ext in _REPORT_EXTS) else "file"


def _parse_json(result: Any) -> Any:
    if isinstance(result, (dict, list)):
        return result
    if isinstance(result, str):
        s = result.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                return None
    return None


def _add(artifacts: list[dict], artifact: Optional[dict]) -> None:
    if not artifact:
        return
    artifact = {k: v for k, v in artifact.items() if v not in (None, "")}
    if not artifact.get("label"):
        return
    artifact["label"] = _truncate(artifact["label"])
    primary = (
        artifact.get("layer_id") or artifact.get("name")
        or artifact.get("path") or artifact.get("url")
        or artifact.get("job_id") or artifact.get("label")
    )
    key = (artifact.get("type"), primary)
    for existing in artifacts:
        existing_primary = (
            existing.get("layer_id") or existing.get("name")
            or existing.get("path") or existing.get("url")
            or existing.get("job_id") or existing.get("label")
        )
        if (existing.get("type"), existing_primary) == key:
            return
    if len(artifacts) < MAX_ARTIFACTS:
        artifacts.append(artifact)


def _add_layer(
    artifacts: list[dict],
    name: Any = None,
    layer_id: Any = None,
    label: Optional[str] = None,
) -> None:
    name_s = str(name).strip() if isinstance(name, (str, int, float)) else ""
    id_s = str(layer_id).strip() if isinstance(layer_id, (str, int, float)) else ""
    if not name_s and not id_s:
        return
    _add(artifacts, {
        "type": "layer",
        "label": label or name_s or id_s,
        "name": name_s or id_s,
        "layer_id": id_s or None,
    })


def _add_file(artifacts: list[dict], path: Any, label: Optional[str] = None) -> None:
    if not _is_file_like(path):
        return
    path_s = str(path).strip()
    _add(artifacts, {
        "type": _artifact_kind_for_path(path_s),
        "label": label or os.path.basename(path_s) or path_s,
        "path": path_s,
    })


def _add_url(artifacts: list[dict], url: Any, label: Optional[str] = None) -> None:
    if not _is_url(url):
        return
    url_s = str(url).strip()
    _add(artifacts, {
        "type": "url",
        "label": label or _truncate(url_s, 48),
        "url": url_s,
    })


def _add_job(
    artifacts: list[dict],
    job_id: Any,
    status: Any = None,
    label: Optional[str] = None,
) -> None:
    if not isinstance(job_id, (str, int)) or not str(job_id).strip():
        return
    job_s = str(job_id).strip()
    _add(artifacts, {
        "type": "job",
        "label": label or f"Job {job_s}",
        "job_id": job_s,
        "status": str(status).strip() if isinstance(status, (str, int)) else None,
    })


def _scan_dict(
    data: dict,
    tool_name: str,
    artifacts: list[dict],
    output_dir: str = "",
) -> None:
    # Jobs (async tasks / background jobs)
    for key in ("job_id", "jobId", "task_id"):
        if key in data:
            _add_job(artifacts, data.get(key), status=data.get("status"))
            break

    # Layers: pair explicit output/added layer names with their ids so one
    # produced layer yields one artifact instead of two.
    output_name = (
        data.get("output_layer") or data.get("output_layer_name")
        or data.get("added_layer") or data.get("added_layer_name")
        or data.get("created_layer")
    )
    output_layer_id = data.get("output_layer_id") or data.get("added_layer_id")
    if isinstance(output_name, str) and output_name.strip():
        _add_layer(artifacts, name=output_name, layer_id=output_layer_id)
    elif isinstance(output_layer_id, (str, int)):
        _add_layer(artifacts, layer_id=output_layer_id)
    if isinstance(data.get("layer_name"), str) and data["layer_name"].strip():
        _add_layer(artifacts, name=data["layer_name"])
    if isinstance(data.get("styled"), str) and data["styled"].strip():
        _add_layer(artifacts, name=data["styled"])
    if tool_name in _LAYER_TOOLS or "published" in data:
        if isinstance(data.get("layer"), str) and data["layer"].strip():
            _add_layer(artifacts, name=data["layer"])

    # Processing output maps (e.g. {"output": {"OUTPUT": "layer_name"}})
    for key in ("output", "outputs"):
        val = data.get(key)
        if isinstance(val, dict):
            for out_key, out_val in val.items():
                if isinstance(out_val, str) and out_val.strip():
                    _add_layer(artifacts, name=out_val, label=str(out_key).upper())
        elif isinstance(val, str) and tool_name in _LAYER_TOOLS:
            _add_layer(artifacts, name=val)

    # Files and reports
    dir_prefix = data.get("output_dir") if isinstance(data.get("output_dir"), str) else output_dir
    for key in _FILE_KEYS:
        val = data.get(key)
        if key == "output_dir" and isinstance(val, str) and val.strip():
            if not data.get("files"):
                _add_file(artifacts, val)
            continue
        if isinstance(val, str):
            _add_file(artifacts, val)
    for list_key in ("files", "output_files", "created_files"):
        vals = data.get(list_key)
        if not isinstance(vals, list):
            continue
        for item in vals:
            if isinstance(item, str):
                _add_file(artifacts, item)
            elif isinstance(item, dict):
                raw = item.get("path") or item.get("file") or item.get("name")
                if isinstance(raw, str) and raw.strip():
                    path = raw
                    if dir_prefix and not os.path.isabs(path):
                        path = os.path.join(dir_prefix, path)
                    _add_file(artifacts, path, label=item.get("name") or None)

    # URLs
    for key in _URL_KEYS:
        if _is_url(data.get(key)):
            _add_url(artifacts, data[key])

    # Nested executor-style {"result": {...}} payloads (depth 1)
    if (
        not artifacts
        and isinstance(data.get("result"), dict)
    ):
        _scan_dict(data["result"], tool_name, artifacts, output_dir=dir_prefix)


def _scan_string(
    text: str,
    tool_name: str,
    params: dict,
    artifacts: list[dict],
) -> None:
    stripped = text.strip()
    if _is_url(stripped):
        _add_url(artifacts, stripped)
        return
    if _is_file_like(stripped):
        _add_file(artifacts, stripped)
        return
    if tool_name in _FILE_SCAN_TOOLS:
        for match in _PATH_RE.findall(stripped):
            _add_file(artifacts, match)
            if len(artifacts) >= MAX_ARTIFACTS:
                break


def extract_artifacts(
    tool_name: str,
    params: Optional[dict],
    result: Any,
) -> list[dict]:
    """Return typed artifact dicts for a tool result (empty list if none)."""
    if tool_name == "get_project_context":
        return []
    params = params or {}
    artifacts: list[dict] = []

    if tool_name == "capture_canvas":
        _add(artifacts, {"type": "image", "label": "Canvas capture"})
        return artifacts

    data = _parse_json(result)
    if isinstance(data, dict):
        _scan_dict(data, tool_name, artifacts)
    elif isinstance(data, list):
        for item in data[:MAX_ARTIFACTS]:
            if isinstance(item, dict):
                _scan_dict(item, tool_name, artifacts)
    elif isinstance(result, str):
        _scan_string(result, tool_name, params, artifacts)

    # Tool-specific fallbacks when the result text doesn't name the target.
    if not any(a["type"] == "layer" for a in artifacts):
        if tool_name == "load_basemap":
            label = params.get("name") or params.get("basemap") or ""
            if isinstance(label, str) and label.strip():
                _add_layer(artifacts, name=label)
        elif tool_name in ("load_cog_layer", "load_gee_tile_layer", "load_layer"):
            label = params.get("layer_name") or params.get("name") or ""
            if not label:
                source = params.get("path") or params.get("url") or ""
                if isinstance(source, str):
                    label = os.path.basename(source.split("?")[0])
            if isinstance(label, str) and label.strip():
                _add_layer(artifacts, name=label)

    if tool_name == "export_layer" and not artifacts:
        out_path = params.get("output_path") or params.get("output_file") or ""
        if isinstance(out_path, str) and out_path.strip():
            _add_file(artifacts, out_path)

    return artifacts[:MAX_ARTIFACTS]
