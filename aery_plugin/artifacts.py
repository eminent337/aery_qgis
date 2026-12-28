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
import urllib.parse
from typing import Any, Optional

MAX_ARTIFACTS = 16
MAX_LABEL_CHARS = 60

_FILE_EXTS = (
    "geojson", "gpkg", "shp", "kml", "csv", "xlsx", "xls", "parquet",
    "tif", "tiff", "img", "vrt", "nc", "zip", "model3",
    "pdf", "html", "htm", "md", "docx", "doc", "json", "xml", "txt",
    "png", "jpg", "jpeg", "webp", "svg",
)
_REPORT_EXTS = ("pdf", "html", "htm", "md", "doc", "docx")
_PATH_RE = re.compile(
    r"(?<![\w:/])((?:~|\.{1,2})?/[\w .\-/]+\.(?:" + "|".join(_FILE_EXTS) + r"))",
    re.IGNORECASE,
)

_LAYER_TOOLS = frozenset({
    "load_layer", "add_layer", "add_vector_layer", "add_raster_layer",
    "load_cog_layer", "load_gee_tile_layer", "load_basemap", "load_ogc_layer",
    "georeference_image", "run_processing_algorithm",
    "run_qgis_algorithms_by_id", "chain_processing_algorithms",
    "publish_geoserver", "set_layer_style", "run_qgis_code",
    "fetch_osm_features", "geocode_place", "analyze_hydrology",
    "analyze_network_access", "analyze_terrain_advanced", "create_hillshade_layer",
    "draw_polygon_layer", "fetch_place_boundary", "run_processing_model",
})
_LAYER_ONLY_FILE_TOOLS = frozenset({
    "fetch_place_boundary", "fetch_osm_features", "load_layer",
    "load_cog_layer", "load_ogc_layer", "draw_polygon_layer", "geocode_place",
})
_FILE_SCAN_TOOLS = frozenset({
    "export_layer", "export_webmap", "multi_map_layout", "georeference_image",
    "create_report_artifact", "export_processing_model", "build_processing_model",
    "run_processing_model", "run_sarlab_pipeline", "project_hygiene",
    "analyze_hydrology", "analyze_network_access", "analyze_terrain_advanced",
    "run_qgis_code", "run_processing_algorithm", "run_qgis_algorithms_by_id",
    "chain_processing_algorithms",
})
_URL_KEYS = (
    "url", "download_url", "csv_url", "kml_url", "tile_url", "source_url",
    "geoserver_url", "wfs_url", "wms_url", "href", "link",
)
_FILE_KEYS = (
    "output_path", "output_file", "output_dir", "exported_path", "saved_path",
    "pdf_path", "html_path", "index_html", "report_path", "file_path", "path",
    "gpkg", "pdf", "docx", "html",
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
        artifact.get("layout_name") or artifact.get("layer_id") or artifact.get("name")
        or artifact.get("path") or artifact.get("host") or artifact.get("url")
        or artifact.get("job_id") or artifact.get("label")
    )
    key = (artifact.get("type"), str(primary).lower())
    for existing in artifacts:
        existing_primary = (
            existing.get("layout_name") or existing.get("layer_id") or existing.get("name")
            or existing.get("path") or existing.get("host") or existing.get("url")
            or existing.get("job_id") or existing.get("label")
        )
        if (existing.get("type"), str(existing_primary).lower()) == key:
            return
    if len(artifacts) < MAX_ARTIFACTS:
        artifacts.append(artifact)


def _add_layout(artifacts: list[dict], layout_name: Any) -> None:
    name_s = str(layout_name).strip() if isinstance(layout_name, str) else ""
    if not name_s:
        return
    _add(artifacts, {
        "type": "layout",
        "label": name_s,
        "layout_name": name_s,
    })


def _host_of(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc
        if host.lower().startswith("www."):
            host = host[4:]
        return host or url
    except Exception:
        return url


def _add_source(
    artifacts: list[dict],
    label: str,
    url: str = "",
    host: str = "",
    category: str = "",
    detail: str = "",
    path: str = "",
) -> None:
    h = host or (_host_of(url) if url else "")
    _add(artifacts, {
        "type": "source",
        "label": label or h,
        "host": h or label,
        "url": url or None,
        "category": category or None,
        "detail": detail or None,
        "path": path or None,
    })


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

    # Print layouts (e.g. multi_map_layout)
    if isinstance(data.get("layout_name"), str) and data["layout_name"].strip():
        _add_layout(artifacts, data["layout_name"])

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
    for lkey in ("geocoded_layer", "not_found_layer"):
        if isinstance(data.get(lkey), str) and data[lkey].strip():
            _add_layer(artifacts, name=data[lkey])
    if isinstance(data.get("mounted_layers"), list):
        for mn in data["mounted_layers"]:
            if isinstance(mn, str) and mn.strip():
                _add_layer(artifacts, name=mn)
    if isinstance(data.get("layers"), list):
        for litem in data["layers"]:
            if isinstance(litem, dict):
                lname = litem.get("layer_name") or litem.get("name")
                lid = litem.get("layer_id") or litem.get("id")
                if lname or lid:
                    _add_layer(artifacts, name=lname, layer_id=lid)
    if tool_name in _LAYER_TOOLS or "published" in data:
        if isinstance(data.get("layer"), str) and data["layer"].strip():
            _add_layer(artifacts, name=data["layer"])

    # Terrain/hydrology products dict mapping product -> output file path
    if isinstance(data.get("products"), dict):
        for _pk, pv in data["products"].items():
            if isinstance(pv, str):
                _add_file(artifacts, pv)

    # Processing output maps (e.g. {"output": {"OUTPUT": "layer_name"}})
    for key in ("output", "outputs"):
        val = data.get(key)
        if isinstance(val, dict):
            for out_key, out_val in val.items():
                if isinstance(out_val, str) and out_val.strip():
                    _add_layer(artifacts, name=out_val, label=str(out_key).upper())
        elif isinstance(val, str) and tool_name in _LAYER_TOOLS:
            _add_layer(artifacts, name=val)

    # Files and reports (skip backing GIS files for layer-loading tools that already emitted a layer artifact)
    dir_prefix = data.get("output_dir") if isinstance(data.get("output_dir"), str) else output_dir
    if tool_name in _LAYER_ONLY_FILE_TOOLS and any(a.get("type") == "layer" for a in artifacts):
        pass
    else:
        for key in _FILE_KEYS:
            val = data.get(key)
            if key == "output_dir" and isinstance(val, str) and val.strip():
                if not data.get("files"):
                    _add_file(artifacts, val)
                continue
            if isinstance(val, str):
                _add_file(artifacts, val)
        for list_key in ("files", "output_files", "created_files"):
            if tool_name == "export_webmap" and list_key == "files":
                continue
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


_BASEMAP_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("openfreemap", "OpenFreeMap", "https://openfreemap.org"),
    ("positron", "OpenFreeMap Positron", "https://openfreemap.org"),
    ("carto", "CARTO Basemaps", "https://carto.com/basemaps/"),
    ("arcgisonline", "Esri World Imagery", "https://www.arcgis.com"),
    ("esri", "Esri World Imagery", "https://www.arcgis.com"),
    ("opentopomap", "OpenTopoMap", "https://opentopomap.org"),
    ("mt0.google", "Google Satellite", "https://maps.google.com"),
    ("mt1.google", "Google Satellite", "https://maps.google.com"),
    ("openstreetmap", "OpenStreetMap", "https://www.openstreetmap.org"),
    ("osm", "OpenStreetMap", "https://www.openstreetmap.org"),
)


def extract_sources(
    tool_name: str,
    params: Optional[dict],
    result: Any,
) -> list[dict]:
    """Derive attributed data source dicts for a tool call."""
    params = params or {}
    data = _parse_json(result)
    d = data if isinstance(data, dict) else {}
    sources: list[dict] = []

    if tool_name == "fetch_osm_features":
        src = str(d.get("source") or params.get("source") or "osm").strip().lower()
        cat = str(d.get("category") or params.get("category") or "vector features").strip()
        if src == "overture":
            _add_source(sources, "Overture Maps", "https://overturemaps.org", "overturemaps.org", cat)
        elif src == "microsoft":
            _add_source(
                sources,
                "Microsoft Global ML Buildings",
                "https://github.com/microsoft/GlobalMLBuildingFootprints",
                "microsoft.com",
                "buildings",
            )
        elif src == "google":
            _add_source(
                sources,
                "Google Open Buildings",
                "https://sites.research.google/open-buildings/",
                "research.google",
                "buildings",
            )
        else:
            _add_source(sources, "OpenStreetMap", "https://www.openstreetmap.org", "openstreetmap.org", cat)
    elif tool_name in ("fetch_place_boundary", "geocode_place"):
        _add_source(
            sources,
            "OpenStreetMap Nominatim",
            "https://nominatim.openstreetmap.org",
            "nominatim.openstreetmap.org",
            "geocoding",
        )
    elif tool_name == "load_basemap":
        hint = " ".join(
            str(x or "")
            for x in (params.get("basemap"), params.get("name"), params.get("url"), d.get("url"))
        ).lower()
        matched = False
        for token, label, url in _BASEMAP_SOURCES:
            if token in hint:
                _add_source(sources, label, url, _host_of(url), "basemap")
                matched = True
                break
        if not matched:
            _add_source(sources, "OpenStreetMap", "https://www.openstreetmap.org", "openstreetmap.org", "basemap")
    elif tool_name in ("search_stac", "search_sentinel1_live_scenes", "search_sentinel2_recent_scenes", "load_cog_layer"):
        url = str(d.get("url") or params.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            _add_source(sources, _host_of(url), url, _host_of(url), "STAC / EO")
        else:
            _add_source(
                sources,
                "Microsoft Planetary Computer",
                "https://planetarycomputer.microsoft.com",
                "planetarycomputer.microsoft.com",
                "STAC / EO",
            )
    elif tool_name in ("run_gee_script", "search_gee_catalog", "evaluate_gee_expression", "inspect_gee_pixel"):
        _add_source(
            sources,
            "Google Earth Engine",
            "https://earthengine.google.com",
            "earthengine.google.com",
            "cloud EO",
        )
    elif tool_name == "search_open_data":
        portal = str(d.get("portal") or params.get("portal") or "open data").strip()
        items = d.get("results") or d.get("datasets") or []
        if isinstance(items, list):
            for it in items[:4]:
                if isinstance(it, dict):
                    u = str(it.get("url") or it.get("page_url") or it.get("download_url") or "").strip()
                    p_name = str(it.get("portal") or portal)
                    if u.startswith(("http://", "https://")):
                        _add_source(sources, f"{p_name}", u, _host_of(u), "open data")
        if not sources:
            _add_source(sources, f"Open Data ({portal})", "", portal.lower(), "open data")
    elif tool_name == "load_ogc_layer":
        u = str(params.get("url") or d.get("url") or "").strip()
        svc = str(params.get("service_type") or d.get("service_type") or "OGC").upper()
        if u.startswith(("http://", "https://")):
            _add_source(sources, f"{_host_of(u)} ({svc})", u, _host_of(u), svc)
    elif tool_name in ("web_search", "web_fetch"):
        u = str(params.get("url") or d.get("url") or "").strip()
        if u.startswith(("http://", "https://")):
            _add_source(sources, _host_of(u), u, _host_of(u), "web")
        items = d.get("results") or []
        if isinstance(items, list):
            for it in items[:4]:
                if isinstance(it, dict):
                    iu = str(it.get("url") or it.get("href") or "").strip()
                    if iu.startswith(("http://", "https://")):
                        _add_source(sources, str(it.get("title") or _host_of(iu))[:32], iu, _host_of(iu), "web")
    elif tool_name == "load_layer":
        p = str(params.get("path") or params.get("url") or d.get("path") or "").strip()
        if p.startswith(("http://", "https://")):
            _add_source(sources, _host_of(p), p, _host_of(p), "remote layer")
        elif p:
            _add_source(sources, os.path.basename(p) or p, host="local", category="local file", path=p)
    elif tool_name == "analyze_network_access" and str(params.get("mode") or d.get("mode") or "").lower() == "route":
        _add_source(sources, "OSRM Routing", "https://project-osrm.org", "project-osrm.org", "routing")

    return sources


def extract_artifacts(
    tool_name: str,
    params: Optional[dict],
    result: Any,
) -> list[dict]:
    """Return typed artifact dicts (incl. layouts & sources) for a tool result."""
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

    for src in extract_sources(tool_name, params, result):
        _add(artifacts, src)

    return artifacts[:MAX_ARTIFACTS]
