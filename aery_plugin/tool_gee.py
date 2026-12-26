"""Direct Google Earth Engine tools for the main AeryQGIS agent.

Shares ``GeeRuntime`` with the GEE IDE widget and automatically syncs any script
Aery executes straight into the GEE IDE editor so the user can inspect, tweak,
or save it anytime.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional


def _gee_self_heal_hint(error_text: str) -> str:
    err_low = str(error_text or "").lower()
    if "is not an image" in err_low or "esa/worldcover" in err_low:
        return (
            "Asset is an ImageCollection, not a single Image — use "
            "ee.ImageCollection('ESA/WorldCover/v200').first() or "
            "ee.ImageCollection('GOOGLE/DYNAMICWORLD/V1') (band 'label' == 4 is crops). "
            "Never drop a requested layer; call search_gee_catalog to confirm exact asset IDs."
        )
    if "invalid syntax" in err_low or "javascript" in err_low or ".and(" in err_low:
        return (
            "Python 3 Earth Engine requires .And() / .Or() / .Not() (capitalized) "
            "and def fn(img): (never JS .and() or function())."
        )
    if "dictionary does not contain key" in err_low:
        return (
            "ee.Image.pixelArea() outputs band name 'area' (NOT 'Map' or the input band name). "
            "Use stats.get('area') or inspect stats.getInfo() keys directly instead of stats.get('Map')."
        )
    if "imagecollection.fromimages" in err_low or "list<imagecollection>" in err_low:
        return (
            "Each item returned by years.map(...) must be an ee.Image (call .median() / .mosaic() / .sum() "
            "on the inner collection before returning), not an ee.ImageCollection."
        )
    return (
        "Fix the Python 3 ee error (check band names, .And()/.Or()/.Not(), "
        "maxError on geometry ops like roi.centroid(1), date range, or verified dataset IDs "
        "via search_gee_catalog) and retry."
    )


def register_gee_tools(registry: Any) -> None:
    """Register the 6 direct Google Earth Engine tools on ``registry``."""

    def _get_runtime():
        rt = getattr(registry, "gee_runtime", None)
        if rt is None:
            from aery_plugin.gee.gee_runtime import GeeRuntime
            rt = GeeRuntime()
            registry.gee_runtime = rt
        return rt

    async def _resolve_bounds() -> Optional[list[float]]:
        if registry.executor is not None:
            code = (
                "from qgis.core import QgsProject\n"
                "from aery_plugin.eo_stac import get_canvas_wgs84_bbox\n"
                "bb = get_canvas_wgs84_bbox(iface)\n"
                "n_layers = len(QgsProject.instance().mapLayers())\n"
                "result = {'bbox': bb, 'n_layers': n_layers}\n"
            )
            try:
                raw = await registry._execute_qgis_code({"code": code})
                data = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
                bb = data.get("bbox")
                n_layers = int(data.get("n_layers", 0))
                if isinstance(bb, list) and len(bb) == 4:
                    w, s, e, n = (float(v) for v in bb)
                    if (e - w) > 300.0:
                        return None
                    if (
                        n_layers == 0
                        and abs(w + e) < 0.08
                        and abs(s + n) < 0.08
                        and -2.5 <= w <= -0.5
                        and 0.5 <= e <= 2.5
                        and -2.0 <= s <= -0.5
                        and 0.5 <= n <= 2.0
                    ):
                        return None
                    return [w, s, e, n]
            except Exception:
                return None
        if registry.iface is not None:
            try:
                from aery_plugin.eo_stac import get_canvas_wgs84_bbox
                bb = get_canvas_wgs84_bbox(registry.iface)
                if isinstance(bb, list) and len(bb) == 4 and (bb[2] - bb[0]) <= 300.0:
                    return [float(v) for v in bb]
            except Exception:
                return None
        return None

    async def _extract_clip_layer(layer_name: str) -> tuple[dict[str, Any], list[float], str]:
        """Extract a loaded QGIS vector layer reprojected to WGS84 as ``(geojson, bbox, name)``."""
        target = str(layer_name or "").strip()
        if not target:
            raise ValueError("clip_layer cannot be empty.")

        extract_code = f"""
import json
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsProject,
    QgsVectorLayer,
)
proj = QgsProject.instance()
target = {target!r}
vlayers = [l for l in proj.mapLayers().values() if isinstance(l, QgsVectorLayer)]
match = next((l for l in vlayers if l.name().lower() == target.lower() or l.id() == target), None)
if match is None:
    match = next((l for l in vlayers if target.lower() in l.name().lower()), None)
if match is None:
    raise ValueError(f"Vector layer '{{target}}' not found. Available: {{[l.name() for l in vlayers]}}")
wgs84 = QgsCoordinateReferenceSystem('EPSG:4326')
src_crs = match.crs()
tx = QgsCoordinateTransform(src_crs, wgs84, proj) if src_crs.isValid() and src_crs != wgs84 else None
geoms = []
for feat in match.getFeatures():
    g = QgsGeometry(feat.geometry())
    if g.isNull() or g.isEmpty():
        continue
    if tx is not None:
        g.transform(tx)
    geoms.append(g)
if not geoms:
    raise ValueError(f"Vector layer '{{match.name()}}' has no valid geometries.")
union_g = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]
if union_g.isNull() or union_g.isEmpty():
    ext = match.extent()
    if tx is not None:
        ext = tx.transformBoundingBox(ext)
    union_g = QgsGeometry.fromRect(ext)
if len(list(union_g.vertices())) > 1500:
    union_g = union_g.simplify(0.0001)
bb = union_g.boundingBox()
bbox = [round(bb.xMinimum(), 6), round(bb.yMinimum(), 6), round(bb.xMaximum(), 6), round(bb.yMaximum(), 6)]
result = {{'name': match.name(), 'bbox': bbox, 'geojson': json.loads(union_g.asJson())}}
"""
        if registry.executor is not None:
            raw = await registry._execute_qgis_code({"code": extract_code})
            payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
        else:
            ns: dict[str, Any] = {}
            exec(extract_code, ns, ns)
            payload = ns["result"]
        return payload["geojson"], [float(v) for v in payload["bbox"]], str(payload["name"])

    async def _run_gee_script(params: dict) -> str:
        from aery_plugin.gee.gee_runtime import mount_gee_results_in_qgis

        code = str(params.get("code") or "")
        title = str(params.get("title") or "").strip()
        clip_layer_arg = str(params.get("clip_layer") or "").strip()
        roi_geojson: Optional[dict[str, Any]] = None
        matched_clip_name: Optional[str] = None
        if clip_layer_arg:
            roi_geojson, bounds, matched_clip_name = await _extract_clip_layer(clip_layer_arg)
        else:
            bounds = await _resolve_bounds()
        rt = _get_runtime()
        res = await asyncio.to_thread(
            rt.execute_script,
            code,
            bounds=bounds,
            roi_geojson=roi_geojson,
            auto_init=True,
        )

        widget = getattr(registry, "_gee_widget", None)
        if widget is not None and hasattr(widget, "sync_script_from_agent"):
            try:
                widget.sync_script_from_agent(code, title)
            except Exception:
                pass

        console_lines = [
            e.get("text", "") for e in (res.get("console") or []) if e.get("text")
        ][-12:]

        if not res.get("ok"):
            err_msg = str(res.get("error") or "Earth Engine execution failed.")
            return json.dumps({
                "ok": False,
                "error": err_msg,
                "console": console_lines,
                "elapsed_s": res.get("elapsed_s", 0),
                "self_heal_hint": _gee_self_heal_hint(err_msg),
            }, indent=2)

        mount_info: dict[str, Any] = {"mounted_layers": [], "replaced_count": 0, "errors": []}
        if res.get("layers") or res.get("center_action"):
            mount_payload = {
                "layers": res.get("layers") or [],
                "center_action": res.get("center_action"),
                "inferred_bbox": res.get("inferred_bbox"),
                "used_bounds": res.get("used_bounds"),
            }
            if registry.executor is not None:
                mount_code = (
                    "from aery_plugin.gee.gee_runtime import mount_gee_results_in_qgis\n"
                    f"result = mount_gee_results_in_qgis({mount_payload!r}, iface=iface)\n"
                )
                raw_mount = await registry._execute_qgis_code({"code": mount_code})
                try:
                    mount_info = json.loads(raw_mount) if isinstance(raw_mount, str) else {}
                except Exception:
                    mount_info = {"mounted_layers": [], "replaced_count": 0, "errors": [str(raw_mount)]}
            elif registry.iface is not None:
                mount_info = mount_gee_results_in_qgis(mount_payload, iface=registry.iface)

        has_unevaluated_ee = any(
            "<ee." in ln or "ComputedObject object at 0x" in ln
            for ln in console_lines
        )
        out_payload: dict[str, Any] = {
            "ok": True,
            "mounted_layers": mount_info.get("mounted_layers") or [],
            "replaced_count": mount_info.get("replaced_count", 0),
            "mount_errors": mount_info.get("errors") or [],
            "console": console_lines,
            "elapsed_s": res.get("elapsed_s", 0),
            "synced_to_gee_ide": widget is not None,
            **({"clip_layer": matched_clip_name} if matched_clip_name else {}),
        }
        if has_unevaluated_ee:
            out_payload["unevaluated_ee_objects"] = True
            out_payload["warning"] = (
                "Console output contains unevaluated Earth Engine ComputedObject instances instead of numeric values."
            )
            out_payload["self_heal_hint"] = (
                "Call .getInfo() on ee.Number / ee.Dictionary / ee.FeatureCollection values before printing "
                "(e.g., print(stats.getInfo())) so real km² numbers appear in console output."
            )
        return json.dumps(out_payload, indent=2)

    async def _evaluate_gee_expression(params: dict) -> str:
        code = str(params.get("code") or "")
        clip_layer_arg = str(params.get("clip_layer") or "").strip()
        roi_geojson: Optional[dict[str, Any]] = None
        matched_clip_name: Optional[str] = None
        if clip_layer_arg:
            roi_geojson, bounds, matched_clip_name = await _extract_clip_layer(clip_layer_arg)
        else:
            bounds = await _resolve_bounds()
        rt = _get_runtime()
        res = await asyncio.to_thread(
            rt.evaluate_snippet,
            code,
            bounds=bounds,
            roi_geojson=roi_geojson,
            auto_init=True,
        )
        console_lines = [
            e.get("text", "") for e in (res.get("console") or []) if e.get("text")
        ][-12:]
        if not res.get("ok"):
            err_msg = str(res.get("error") or "Earth Engine evaluation failed.")
            return json.dumps({
                "ok": False,
                "error": err_msg,
                "console": console_lines,
                "self_heal_hint": _gee_self_heal_hint(err_msg),
            }, indent=2)
        return json.dumps({
            "ok": True,
            "value": res.get("value"),
            "console": console_lines,
            "elapsed_s": res.get("elapsed_s", 0),
            **({"clip_layer": matched_clip_name} if matched_clip_name else {}),
        }, indent=2, default=str)

    async def _inspect_gee_pixel(params: dict) -> str:
        lon = params.get("lon")
        lat = params.get("lat")
        if lon is None or lat is None:
            bounds = await _resolve_bounds()
            if not bounds:
                raise ValueError("No coordinates provided and no active QGIS canvas viewport available.")
            lon = (bounds[0] + bounds[2]) / 2.0
            lat = (bounds[1] + bounds[3]) / 2.0
        scale = max(1, int(params.get("scale") or 30))
        rt = _get_runtime()
        res = await asyncio.to_thread(rt.inspect_point, float(lon), float(lat), scale=scale)
        return json.dumps(res, indent=2, default=str)

    async def _search_gee_catalog(params: dict) -> str:
        from aery_plugin.gee.gee_recipes import search_gee_catalog

        query = str(params.get("query") or "")
        limit = max(1, min(20, int(params.get("limit") or 8)))
        hits = search_gee_catalog(query)[:limit]
        return json.dumps({"query": query, "count": len(hits), "datasets": hits}, indent=2)

    async def _export_gee_to_drive(params: dict) -> str:
        bounds = await _resolve_bounds()
        rt = _get_runtime()
        res = await asyncio.to_thread(
            rt.start_drive_export,
            code=str(params.get("code") or ""),
            description=str(params.get("description") or "aery_gee_export"),
            folder=params.get("folder"),
            scale=int(params.get("scale") or 30),
            region=params.get("region"),
            file_format=params.get("file_format"),
            kind=str(params.get("kind") or "image"),
            bounds=bounds,
            auto_init=True,
        )
        return json.dumps(res, indent=2, default=str)

    async def _manage_gee_tasks(params: dict) -> str:
        rt = _get_runtime()
        res = await asyncio.to_thread(
            rt.manage_batch_tasks,
            action=str(params.get("action") or "list"),
            task_id=params.get("task_id"),
            auto_init=True,
        )
        return json.dumps(res, indent=2, default=str)

    registry.register({
        "name": "run_gee_script",
        "description": (
            "USE ONLY when the user specifies Google Earth Engine/GEE OR when GEE gives a genuinely better "
            "cloud-only result (multi-year cloud-free composites, Dynamic World/WorldCover LULC, Hansen forest "
            "loss, CHIRPS/ERA5 climate, multi-year time-series). Do NOT use for local QGIS processing, "
            "downloading DEMs/GeoTIFFs, or single-scene raster work (GEE mounts 8-bit RGB display tiles, "
            "not local GDAL pixels — use native QGIS/GDAL/STAC tools instead). "
            "Execute a Python 3 Google Earth Engine script (`ee` and `Map` pre-initialized; "
            "NO ee.Initialize(), NO qgis imports, NO JavaScript), mount all Map.addLayer outputs "
            "live onto the QGIS canvas, and sync the script into the GEE IDE editor. "
            "For post-2022 Sentinel-2 composites, use matching seasonal date windows and mask clouds "
            "with SCL (classes 3/8/9/10) or GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED (not QA60), use "
            "ee.ImageCollection('GOOGLE/DYNAMICWORLD/V1') (band 'label' == 4) for Dynamic World cropland, "
            "print(img.reduceRegion(ee.Reducer.mean(), roi, scale).getInfo()) whenever numeric stats are "
            "requested (e.g. mean annual rainfall mm/yr), and keep auxiliary comparison layers shown=False."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Runnable Python 3 ee script."},
                "title": {"type": "string", "description": "Optional short script title for the GEE IDE."},
                "clip_layer": {"type": "string", "description": "Optional loaded QGIS vector layer name (ONLY pass when the user asks to clip; never silently clip unrequested). Reprojected to WGS84 and pre-injected as `roi` (`ee.Geometry`) for `image.clip(roi)`."},
            },
            "required": ["code"],
        },
        "execute": _run_gee_script,
    })
    registry.register({
        "name": "evaluate_gee_expression",
        "description": (
            "Evaluate a Python 3 Google Earth Engine snippet on GEE cloud datasets only (NOT local QGIS layers "
            "— use get_layer_schema, query_features, or QGIS processing for loaded layers), returning zonal "
            "stats, counts, band names, or JSON without adding map layers."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python 3 ee snippet ending in an expression or assigning `result`."},
                "clip_layer": {"type": "string", "description": "Optional loaded QGIS vector layer name (ONLY pass when the user asks to clip; never silently clip unrequested). Reprojected to WGS84 and pre-injected as `roi` (`ee.Geometry`) for `image.clip(roi)`."},
            },
            "required": ["code"],
        },
        "execute": _evaluate_gee_expression,
    })
    registry.register({
        "name": "inspect_gee_pixel",
        "description": (
            "Sample live band values from active mounted Google Earth Engine layers at WGS84 "
            "(lon, lat). Defaults to the current QGIS map canvas center."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "description": "WGS84 longitude."},
                "lat": {"type": "number", "description": "WGS84 latitude."},
                "scale": {"type": "integer", "description": "Sampling scale in meters (default 30)."},
            },
        },
        "execute": _inspect_gee_pixel,
    })
    registry.register({
        "name": "search_gee_catalog",
        "description": (
            "Search verified Google Earth Engine dataset IDs, bands, types, and default "
            "visualization parameters before writing GEE scripts. Only use for GEE workflows "
            "(not for downloading DEMs or local rasters — use search_stac/load_cog_layer instead)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Dataset keyword (e.g. 'lulc', 'dynamic world', 'chirps', 'era5', 'hansen', 'sentinel')."},
                "limit": {"type": "integer", "description": "Max results (default 8)."},
            },
            "required": ["query"],
        },
        "execute": _search_gee_catalog,
    })
    registry.register({
        "name": "export_gee_to_drive",
        "description": (
            "Start a Google Earth Engine batch export (GeoTIFF image or CSV/GeoJSON table) "
            "to Google Drive."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python 3 ee script assigning `image`, `fc`, `export_obj`, or `result`, or ending with the ee object."},
                "description": {"type": "string", "description": "Export task name / file prefix."},
                "folder": {"type": "string", "description": "Google Drive folder name (default 'AeryGEE')."},
                "scale": {"type": "integer", "description": "Pixel scale in meters (default 30)."},
                "region": {"type": "array", "items": {"type": "number"}, "description": "Optional [west, south, east, north] bbox."},
                "file_format": {"type": "string", "description": "GeoTIFF, CSV, or GeoJSON."},
                "kind": {"type": "string", "enum": ["image", "table"], "description": "Export kind (default 'image')."},
            },
            "required": ["code", "description"],
        },
        "execute": _export_gee_to_drive,
    })
    registry.register({
        "name": "manage_gee_tasks",
        "description": "List recent Google Earth Engine batch export tasks or cancel a task by ID.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "cancel"]},
                "task_id": {"type": "string", "description": "Task ID when action='cancel'."},
            },
            "required": ["action"],
        },
        "execute": _manage_gee_tasks,
    })
