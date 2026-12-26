"""Python Earth Engine execution runtime, ``Map`` shim, and live QGIS canvas mounter."""

from __future__ import annotations

import ast
import json
import math
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

from aery_plugin.gee.gee_auth import initialize_gee
from aery_plugin.gee.gee_recipes import preflight_validate_gee_python

DEFAULT_BOUNDS = [-0.35, 5.45, -0.05, 5.75]


def _timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


@contextmanager
def _guard_ee_initialize(ee_mod: Any, console: list[dict[str, str]]):
    """Prevent bare ee.Initialize() / ee.Authenticate() from wiping Aery's authenticated GCP project."""
    orig_init = getattr(ee_mod, "Initialize", None)
    orig_auth = getattr(ee_mod, "Authenticate", None)

    def _safe_init(*args: Any, **kwargs: Any):
        proj = kwargs.get("project")
        if isinstance(proj, str) and proj.strip() and callable(orig_init):
            return orig_init(*args, **kwargs)
        console.append({
            "level": "info",
            "text": "Skipped bare ee.Initialize() — Earth Engine is already initialized with Aery's configured project.",
            "time": _timestamp(),
        })
        return None

    def _safe_auth(*_args: Any, **_kwargs: Any):
        console.append({
            "level": "info",
            "text": "Skipped ee.Authenticate() — already authenticated in Aery.",
            "time": _timestamp(),
        })
        return None

    if callable(orig_init):
        ee_mod.Initialize = _safe_init
    if callable(orig_auth):
        ee_mod.Authenticate = _safe_auth
    try:
        yield
    finally:
        if callable(orig_init):
            ee_mod.Initialize = orig_init
        if callable(orig_auth):
            ee_mod.Authenticate = orig_auth


def _geojson_bbox(geojson: Any) -> Optional[list[float]]:
    """Compute ``[west, south, east, north]`` from any GeoJSON object."""
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")

    def _walk(node: Any) -> None:
        nonlocal min_x, min_y, max_x, max_y
        if isinstance(node, (list, tuple)):
            if len(node) >= 2 and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
                x, y = float(node[0]), float(node[1])
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
                return
            for child in node:
                _walk(child)

    if isinstance(geojson, dict):
        gtype = geojson.get("type")
        if gtype == "FeatureCollection":
            for feat in geojson.get("features") or []:
                if isinstance(feat, dict):
                    _walk((feat.get("geometry") or {}).get("coordinates"))
        elif gtype == "Feature":
            _walk((geojson.get("geometry") or {}).get("coordinates"))
        else:
            _walk(geojson.get("coordinates"))

    if not (math.isfinite(min_x) and math.isfinite(min_y) and max_x > min_x and max_y > min_y):
        return None
    return [min_x, min_y, max_x, max_y]


def _extract_tile_url(map_id_dict: Any) -> str:
    """Extract an XYZ tile URL template from ``ee.Image.getMapId(...)`` output."""
    if not isinstance(map_id_dict, dict):
        raise ValueError(f"getMapId() returned unexpected type: {type(map_id_dict).__name__}")
    fetcher = map_id_dict.get("tile_fetcher")
    if fetcher is not None and getattr(fetcher, "url_format", None):
        return str(fetcher.url_format)
    if map_id_dict.get("urlFormat"):
        return str(map_id_dict["urlFormat"])
    raise ValueError("getMapId() result did not contain a tile URL template.")


class _GeeMapShim:
    """Lightweight ``Map`` object mimicking Google Earth Engine Code Editor calls."""

    def __init__(self, bounds: Optional[list[float]] = None, ee_module: Any = None):
        self._bounds: list[float] = (
            [float(v) for v in bounds[:4]]
            if isinstance(bounds, (list, tuple)) and len(bounds) == 4
            else list(DEFAULT_BOUNDS)
        )
        self._ee_mod = ee_module
        self.layers: list[dict[str, Any]] = []
        self.raw_layers: dict[str, tuple[Any, dict[str, Any]]] = {}
        self.center_action: Optional[dict[str, Any]] = None
        self.inferred_bbox: Optional[list[float]] = None
        self.used_bounds: list[float] = list(self._bounds)

    def getBounds(self, as_geo_json: bool = False) -> Any:
        if as_geo_json and self._ee_mod is not None and hasattr(self._ee_mod, "Geometry"):
            geom_cls = self._ee_mod.Geometry
            if hasattr(geom_cls, "Rectangle"):
                return geom_cls.Rectangle(list(self._bounds))
        return list(self._bounds)

    def getCenter(self) -> list[float]:
        w, s, e, n = self._bounds
        return [round((w + e) / 2.0, 6), round((s + n) / 2.0, 6)]

    def setCenter(self, lon: float, lat: float, zoom: int = 10) -> None:
        self.center_action = {"lon": float(lon), "lat": float(lat), "zoom": int(zoom)}

    @staticmethod
    def _extract_bbox(ee_object: Any) -> Optional[list[float]]:
        try:
            geom = ee_object.geometry() if hasattr(ee_object, "geometry") else ee_object
            if not hasattr(geom, "bounds"):
                return None
            try:
                info = geom.bounds(1).getInfo()
            except Exception:
                info = geom.bounds().getInfo()
            if isinstance(info, dict) and info.get("coordinates"):
                ring = info["coordinates"][0]
                lons = [float(p[0]) for p in ring]
                lats = [float(p[1]) for p in ring]
                w, s, e, n = min(lons), min(lats), max(lons), max(lats)
                if e > w and n > s:
                    return [w, s, e, n]
        except Exception:
            pass
        return None

    def centerObject(self, ee_object: Any, zoom: Optional[int] = None) -> None:
        bbox = self._extract_bbox(ee_object)
        if bbox is not None:
            self.center_action = {"bbox": bbox}
            return
        if zoom is not None:
            cx, cy = self.getCenter()
            self.center_action = {"lon": cx, "lat": cy, "zoom": int(zoom)}

    def addLayer(
        self,
        ee_object: Any,
        vis_params: Optional[dict[str, Any]] = None,
        name: str = "GEE Layer",
        shown: bool = True,
        opacity: float = 1.0,
    ) -> None:
        obj = ee_object
        # Auto-mosaic ImageCollection when passed directly to Map.addLayer
        if hasattr(obj, "mosaic") and not hasattr(obj, "getMapId"):
            obj = obj.mosaic()
        vis = dict(vis_params or {})
        map_id = obj.getMapId(vis)
        tile_url = _extract_tile_url(map_id)
        if self.center_action is None and self.inferred_bbox is None:
            bbox = self._extract_bbox(obj)
            if bbox is not None:
                w, s, e, n = bbox
                if 0.0001 < (e - w) < 120.0 and 0.0001 < (n - s) < 120.0:
                    self.inferred_bbox = bbox
        layer_name = str(name or "GEE Layer").strip() or "GEE Layer"
        self.layers.append({
            "name": layer_name,
            "tile_url": tile_url,
            "vis_params": vis,
            "shown": bool(shown),
            "opacity": max(0.0, min(1.0, float(opacity))),
            "kind": "raster",
        })
        self.raw_layers[layer_name] = (obj, vis)


class GeeRuntime:
    """Executes Python Earth Engine scripts and tracks active layers for inspection."""

    def __init__(self, ee_module: Any = None):
        self._ee_override = ee_module
        self.active_layers: dict[str, tuple[Any, dict[str, Any]]] = {}

    def _get_ee(self) -> Any:
        if self._ee_override is not None:
            return self._ee_override
        import ee
        return ee

    def _ensure_ee_ready(
        self,
        *,
        project_id: Optional[str] = None,
        auto_init: bool = True,
    ) -> Optional[str]:
        if auto_init and self._ee_override is None:
            status = initialize_gee(project_id=project_id)
            if not status.get("initialized"):
                return str(status.get("error") or "Earth Engine initialization failed.")
        return None

    @staticmethod
    def _make_print_fn(console: list[dict[str, str]]):
        def _gee_print(*args: Any, sep: str = " ") -> None:
            parts: list[str] = []
            for arg in args:
                if hasattr(arg, "getInfo") and callable(arg.getInfo):
                    try:
                        val = arg.getInfo()
                        parts.append(json.dumps(val, indent=2) if isinstance(val, (dict, list)) else str(val))
                    except Exception as exc:
                        parts.append(f"<getInfo error: {exc}>")
                elif isinstance(arg, (dict, list)):
                    try:
                        parts.append(json.dumps(arg, indent=2))
                    except Exception:
                        parts.append(str(arg))
                else:
                    parts.append(str(arg))
            console.append({"level": "info", "text": sep.join(parts), "time": _timestamp()})
        return _gee_print

    def execute_script(
        self,
        code: str,
        *,
        bounds: Optional[list[float]] = None,
        roi_geojson: Optional[dict[str, Any]] = None,
        project_id: Optional[str] = None,
        auto_init: bool = True,
    ) -> dict[str, Any]:
        """Run a Python ``ee`` script and return layers, console logs, and center action."""
        started = time.monotonic()
        console: list[dict[str, str]] = []

        issues = preflight_validate_gee_python(code)
        syntax_errors = [i for i in issues if "syntax error" in i.lower() or i == "Script is empty."]
        if syntax_errors:
            return {
                "ok": False,
                "layers": [],
                "center_action": None,
                "console": [{"level": "error", "text": msg, "time": _timestamp()} for msg in issues],
                "error": "; ".join(issues),
                "elapsed_s": round(time.monotonic() - started, 3),
            }
        for warn in issues:
            console.append({"level": "warn", "text": warn, "time": _timestamp()})

        init_err = self._ensure_ee_ready(project_id=project_id, auto_init=auto_init)
        if init_err:
            console.append({"level": "error", "text": init_err, "time": _timestamp()})
            return {
                "ok": False,
                "layers": [],
                "center_action": None,
                "console": console,
                "error": init_err,
                "elapsed_s": round(time.monotonic() - started, 3),
            }

        ee_mod = self._get_ee()
        roi_bb = _geojson_bbox(roi_geojson) if roi_geojson else None
        effective_bounds = bounds if bounds is not None else roi_bb
        map_shim = _GeeMapShim(bounds=effective_bounds, ee_module=ee_mod)

        ns: dict[str, Any] = {
            "__builtins__": __builtins__,
            "ee": ee_mod,
            "Map": map_shim,
            "math": math,
            "json": json,
            "print": self._make_print_fn(console),
        }
        if roi_geojson:
            if roi_geojson.get("type") == "FeatureCollection":
                ns["roi"] = ee_mod.FeatureCollection(roi_geojson).geometry()
            else:
                ns["roi"] = ee_mod.Geometry(roi_geojson)

        try:
            with _guard_ee_initialize(ee_mod, console):
                exec(compile(code, "<aery-gee>", "exec"), ns, ns)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            console.append({"level": "error", "text": err, "time": _timestamp()})
            return {
                "ok": False,
                "layers": map_shim.layers,
                "center_action": map_shim.center_action,
                "inferred_bbox": map_shim.inferred_bbox,
                "used_bounds": map_shim.used_bounds,
                "console": console,
                "error": err,
                "elapsed_s": round(time.monotonic() - started, 3),
            }

        if map_shim.inferred_bbox is None and roi_bb is not None:
            if 0.0001 < (roi_bb[2] - roi_bb[0]) < 120.0 and 0.0001 < (roi_bb[3] - roi_bb[1]) < 120.0:
                map_shim.inferred_bbox = roi_bb

        for name, pair in map_shim.raw_layers.items():
            self.active_layers[name] = pair

        return {
            "ok": True,
            "layers": map_shim.layers,
            "center_action": map_shim.center_action,
            "inferred_bbox": map_shim.inferred_bbox,
            "used_bounds": map_shim.used_bounds,
            "console": console,
            "error": None,
            "elapsed_s": round(time.monotonic() - started, 3),
        }

    def evaluate_snippet(
        self,
        code: str,
        *,
        bounds: Optional[list[float]] = None,
        roi_geojson: Optional[dict[str, Any]] = None,
        project_id: Optional[str] = None,
        auto_init: bool = True,
    ) -> dict[str, Any]:
        """Evaluate a Python ``ee`` snippet returning a JSON-serializable value (no layers required)."""
        started = time.monotonic()
        console: list[dict[str, str]] = []

        issues = preflight_validate_gee_python(code)
        syntax_errors = [i for i in issues if "syntax error" in i.lower() or i == "Script is empty."]
        if syntax_errors:
            return {
                "ok": False,
                "value": None,
                "console": [{"level": "error", "text": msg, "time": _timestamp()} for msg in issues],
                "error": "; ".join(issues),
                "elapsed_s": round(time.monotonic() - started, 3),
            }
        for warn in issues:
            console.append({"level": "warn", "text": warn, "time": _timestamp()})

        init_err = self._ensure_ee_ready(project_id=project_id, auto_init=auto_init)
        if init_err:
            console.append({"level": "error", "text": init_err, "time": _timestamp()})
            return {
                "ok": False,
                "value": None,
                "console": console,
                "error": init_err,
                "elapsed_s": round(time.monotonic() - started, 3),
            }

        ee_mod = self._get_ee()
        roi_bb = _geojson_bbox(roi_geojson) if roi_geojson else None
        effective_bounds = bounds if bounds is not None else roi_bb
        map_shim = _GeeMapShim(bounds=effective_bounds, ee_module=ee_mod)
        ns: dict[str, Any] = {
            "__builtins__": __builtins__,
            "ee": ee_mod,
            "Map": map_shim,
            "math": math,
            "json": json,
            "print": self._make_print_fn(console),
        }
        if roi_geojson:
            if roi_geojson.get("type") == "FeatureCollection":
                ns["roi"] = ee_mod.FeatureCollection(roi_geojson).geometry()
            else:
                ns["roi"] = ee_mod.Geometry(roi_geojson)

        try:
            with _guard_ee_initialize(ee_mod, console):
                tree = ast.parse(code, "<aery-gee-eval>", "exec")
                value: Any = None
                if tree.body and isinstance(tree.body[-1], ast.Expr):
                    body_stmts = tree.body[:-1]
                    last_expr = ast.Expression(tree.body[-1].value)
                    ast.fix_missing_locations(last_expr)
                    if body_stmts:
                        mod = ast.Module(body=body_stmts, type_ignores=[])
                        exec(compile(mod, "<aery-gee-eval>", "exec"), ns, ns)
                    value = eval(compile(last_expr, "<aery-gee-eval>", "eval"), ns, ns)
                else:
                    exec(compile(tree, "<aery-gee-eval>", "exec"), ns, ns)
                    value = ns.get("result")

                if value is not None and hasattr(value, "getInfo") and callable(value.getInfo):
                    value = value.getInfo()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            console.append({"level": "error", "text": err, "time": _timestamp()})
            return {
                "ok": False,
                "value": None,
                "console": console,
                "error": err,
                "elapsed_s": round(time.monotonic() - started, 3),
            }

        return {
            "ok": True,
            "value": value,
            "console": console,
            "error": None,
            "elapsed_s": round(time.monotonic() - started, 3),
        }

    def start_drive_export(
        self,
        code: str,
        description: str,
        *,
        folder: Optional[str] = None,
        scale: int = 30,
        region: Optional[list[float]] = None,
        file_format: Optional[str] = None,
        kind: str = "image",
        bounds: Optional[list[float]] = None,
        project_id: Optional[str] = None,
        auto_init: bool = True,
    ) -> dict[str, Any]:
        """Execute ``code`` to obtain an Image/FeatureCollection and start a Drive batch export."""
        console: list[dict[str, str]] = []
        issues = preflight_validate_gee_python(code)
        syntax_errors = [i for i in issues if "syntax error" in i.lower() or i == "Script is empty."]
        if syntax_errors:
            return {"ok": False, "error": "; ".join(issues), "console": console}

        init_err = self._ensure_ee_ready(project_id=project_id, auto_init=auto_init)
        if init_err:
            return {"ok": False, "error": init_err, "console": console}

        ee_mod = self._get_ee()
        map_shim = _GeeMapShim(bounds=bounds, ee_module=ee_mod)
        ns: dict[str, Any] = {
            "__builtins__": __builtins__,
            "ee": ee_mod,
            "Map": map_shim,
            "math": math,
            "json": json,
            "print": self._make_print_fn(console),
        }

        try:
            tree = ast.parse(code, "<aery-gee-export>", "exec")
            last_val: Any = None
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                body_stmts = tree.body[:-1]
                last_expr = ast.Expression(tree.body[-1].value)
                ast.fix_missing_locations(last_expr)
                if body_stmts:
                    exec(compile(ast.Module(body=body_stmts, type_ignores=[]), "<aery-gee-export>", "exec"), ns, ns)
                last_val = eval(compile(last_expr, "<aery-gee-export>", "eval"), ns, ns)
            else:
                exec(compile(tree, "<aery-gee-export>", "exec"), ns, ns)

            obj = (
                ns.get("export_obj")
                or ns.get("image")
                or ns.get("fc")
                or ns.get("result")
                or last_val
            )
            if obj is None:
                return {
                    "ok": False,
                    "error": "Export script did not produce an image/collection (assign `image`, `fc`, `export_obj`, `result`, or end with an expression).",
                    "console": console,
                }

            clean_desc = str(description or "aery_gee_export").strip() or "aery_gee_export"
            drive_folder = str(folder or "AeryGEE").strip() or "AeryGEE"
            if str(kind or "image").lower() == "table":
                task = ee_mod.batch.Export.table.toDrive(
                    collection=obj,
                    description=clean_desc,
                    folder=drive_folder,
                    fileFormat=str(file_format or "CSV"),
                )
            else:
                export_bbox = region or bounds or DEFAULT_BOUNDS
                task = ee_mod.batch.Export.image.toDrive(
                    image=obj,
                    description=clean_desc,
                    folder=drive_folder,
                    scale=int(scale),
                    region=ee_mod.Geometry.Rectangle([float(v) for v in export_bbox[:4]]),
                    maxPixels=1e13,
                    fileFormat=str(file_format or "GeoTIFF"),
                )
            task.start()
            task_id = str(getattr(task, "id", None) or clean_desc)
            return {
                "ok": True,
                "task_id": task_id,
                "description": clean_desc,
                "folder": drive_folder,
                "kind": str(kind or "image").lower(),
                "status": "SUBMITTED",
                "console": console,
            }
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "console": console}

    def manage_batch_tasks(
        self,
        action: str,
        task_id: Optional[str] = None,
        *,
        project_id: Optional[str] = None,
        auto_init: bool = True,
    ) -> dict[str, Any]:
        """List recent Earth Engine batch export tasks or cancel a task by ID."""
        init_err = self._ensure_ee_ready(project_id=project_id, auto_init=auto_init)
        if init_err:
            return {"ok": False, "error": init_err}

        ee_mod = self._get_ee()
        act = str(action or "list").lower()
        try:
            raw_tasks = list(ee_mod.batch.Task.list() or [])
            if act == "cancel":
                target = str(task_id or "").strip()
                if not target:
                    return {"ok": False, "error": "task_id is required when action='cancel'."}
                for t in raw_tasks:
                    tid = str(getattr(t, "id", "") or "")
                    if tid == target:
                        t.cancel()
                        return {"ok": True, "message": f"Cancelled task {target}", "task_id": target}
                return {"ok": False, "error": f"Task '{target}' not found."}

            tasks_out: list[dict[str, Any]] = []
            for t in raw_tasks[:20]:
                cfg = getattr(t, "config", None) or {}
                if not isinstance(cfg, dict):
                    cfg = {}
                state_raw = getattr(t, "state", None)
                status_info = t.status() if (state_raw is None and hasattr(t, "status") and callable(t.status)) else {}
                tasks_out.append({
                    "id": str(getattr(t, "id", None) or status_info.get("id") or ""),
                    "description": str(cfg.get("description") or status_info.get("description") or getattr(t, "description", "") or ""),
                    "state": str(state_raw or status_info.get("state") or "UNKNOWN"),
                    "task_type": str(getattr(t, "task_type", None) or status_info.get("task_type") or cfg.get("task_type") or ""),
                })
            return {"ok": True, "tasks": tasks_out}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def inspect_point(self, lon: float, lat: float, scale: int = 30) -> dict[str, Any]:
        """Sample all active GEE layers at ``(lon, lat)`` via ``reduceRegion``."""
        if not self.active_layers:
            return {"lon": float(lon), "lat": float(lat), "layers": {}}
        ee_mod = self._get_ee()
        pt = ee_mod.Geometry.Point([float(lon), float(lat)])
        results: dict[str, Any] = {}
        for name, (obj, _vis) in self.active_layers.items():
            try:
                sampled = obj.reduceRegion(
                    reducer=ee_mod.Reducer.first(),
                    geometry=pt,
                    scale=int(scale),
                    maxPixels=1e6,
                ).getInfo()
                results[name] = sampled
            except Exception as exc:
                results[name] = {"error": str(exc)}
        return {"lon": float(lon), "lat": float(lat), "layers": results}


def mount_gee_results_in_qgis(run_result: dict[str, Any], iface: Any = None) -> dict[str, Any]:
    """Mount GEE XYZ tile layers and ensure canvas CRS, visibility, and extent are valid."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
    )

    proj = QgsProject.instance()
    was_empty = len(proj.mapLayers()) == 0
    mounted: list[str] = []
    mounted_objs: list[Any] = []
    replaced = 0
    errors: list[str] = []

    has_layers = bool(run_result.get("layers"))
    proj_crs = proj.crs()
    if not proj_crs.isValid() or not proj_crs.authid() or (proj_crs.authid() == "EPSG:4326" and (was_empty or has_layers)):
        proj_crs = QgsCoordinateReferenceSystem("EPSG:3857")
        proj.setCrs(proj_crs)

    canvas = iface.mapCanvas() if iface is not None and hasattr(iface, "mapCanvas") else None
    if canvas is not None:
        dst_crs = canvas.mapSettings().destinationCrs()
        if not dst_crs.isValid() or not dst_crs.authid() or (dst_crs.authid() == "EPSG:4326" and (was_empty or has_layers)):
            canvas.setDestinationCrs(proj_crs)
        canvas.setRenderFlag(True)

    root = proj.layerTreeRoot()
    for spec in run_result.get("layers") or []:
        name = str(spec.get("name") or "GEE Layer")
        raw_url = str(spec.get("tile_url") or "")
        shown = bool(spec.get("shown", True))
        opacity = max(0.0, min(1.0, float(spec.get("opacity", 1.0))))
        if not raw_url:
            errors.append(f"Layer '{name}' missing tile URL.")
            continue

        # Replace existing layer with identical name cleanly
        for existing in list(proj.mapLayers().values()):
            if existing.name() == name:
                proj.removeMapLayer(existing.id())
                replaced += 1

        encoded_url = raw_url.replace("&", "%26")
        uri = f"type=xyz&url={encoded_url}&zmin=0&zmax=22&crs=EPSG:3857"
        layer = QgsRasterLayer(uri, name, "wms")
        if not layer.isValid():
            errors.append(f"Failed to mount GEE layer '{name}': {layer.error().summary()}")
            continue

        if layer.renderer() is not None and hasattr(layer.renderer(), "setOpacity"):
            layer.renderer().setOpacity(opacity)
        # Insert at top of layer tree so basemaps never obscure GEE output
        proj.addMapLayer(layer, False)
        root.insertLayer(0, layer)
        node = root.findLayer(layer.id())
        if node is not None:
            node.setItemVisibilityChecked(shown)
        mounted.append(layer.name())
        mounted_objs.append(layer)

    if mounted_objs:
        try:
            from aery_plugin.geospatial_tools import auto_order_layers
            auto_order_layers(iface=None)
        except Exception:
            pass

    if canvas is not None:
        # Flush QgsLayerTreeMapCanvasBridge's deferred first-layer setCanvasLayers/auto-extent
        # before applying our target CRS and tight ROI extent.
        try:
            from PyQt6.QtCore import QCoreApplication
            app = QCoreApplication.instance()
            if app is not None:
                app.processEvents()
        except Exception:
            pass

        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        dst_crs = canvas.mapSettings().destinationCrs()
        if not dst_crs.isValid() or not dst_crs.authid() or (mounted_objs and dst_crs.authid() == "EPSG:4326"):
            dst_crs = QgsCoordinateReferenceSystem("EPSG:3857") if mounted_objs else (
                proj_crs if proj_crs.isValid() and proj_crs.authid() else QgsCoordinateReferenceSystem("EPSG:3857")
            )
            proj.setCrs(dst_crs)
            canvas.setDestinationCrs(dst_crs)
        elif mounted_objs and proj.crs().authid() == "EPSG:4326":
            proj.setCrs(dst_crs)
        tx = QgsCoordinateTransform(wgs84, dst_crs, proj) if wgs84 != dst_crs else None

        target_rect: Optional[QgsRectangle] = None
        center_action = run_result.get("center_action")
        inferred_bbox = run_result.get("inferred_bbox")
        used_bounds = run_result.get("used_bounds")

        if isinstance(center_action, dict):
            if "bbox" in center_action:
                w, s, e, n = (float(v) for v in center_action["bbox"][:4])
                target_rect = QgsRectangle(w, s, e, n)
            else:
                lon = float(center_action.get("lon", 0.0))
                lat = float(center_action.get("lat", 0.0))
                zoom = max(1, min(18, int(center_action.get("zoom", 10))))
                half_span = 180.0 / (2.0 ** zoom)
                target_rect = QgsRectangle(
                    max(-179.9, lon - half_span),
                    max(-85.0, lat - half_span * 0.7),
                    min(179.9, lon + half_span),
                    min(85.0, lat + half_span * 0.7),
                )
        elif isinstance(inferred_bbox, (list, tuple)) and len(inferred_bbox) == 4:
            w, s, e, n = (float(v) for v in inferred_bbox[:4])
            target_rect = QgsRectangle(w, s, e, n)
        else:
            cur_ext = canvas.extent()
            too_wide = False
            if cur_ext is None or cur_ext.isEmpty() or cur_ext.width() <= 0 or cur_ext.height() <= 0:
                too_wide = True
            elif dst_crs.authid() == "EPSG:4326" and cur_ext.width() > 160.0:
                too_wide = True
            elif dst_crs.authid() != "EPSG:4326" and cur_ext.width() > 20_000_000.0:
                too_wide = True
            if too_wide and isinstance(used_bounds, (list, tuple)) and len(used_bounds) == 4:
                w, s, e, n = (float(v) for v in used_bounds[:4])
                target_rect = QgsRectangle(w, s, e, n)

        if target_rect is not None:
            try:
                _roi_bbox_json = json.dumps([
                    target_rect.xMinimum(),
                    target_rect.yMinimum(),
                    target_rect.xMaximum(),
                    target_rect.yMaximum(),
                ])
                for _ml in mounted_objs:
                    _ml.setCustomProperty("aery/roi_bbox", _roi_bbox_json)
            except Exception:
                pass
            if tx is not None:
                target_rect = tx.transformBoundingBox(target_rect)
            canvas.setDestinationCrs(dst_crs)
            canvas.setExtent(target_rect)

        for layer in mounted_objs:
            try:
                layer.triggerRepaint()
            except Exception:
                pass
        canvas.setRenderFlag(True)
        canvas.refreshAllLayers()
        canvas.refresh()

        if target_rect is not None:
            # Guard against secondary queued QGIS Desktop bridge resets.
            saved_rect = QgsRectangle(target_rect)
            saved_crs = QgsCoordinateReferenceSystem(dst_crs)

            def _reapply() -> None:
                try:
                    canvas.setDestinationCrs(saved_crs)
                    canvas.setExtent(saved_rect)
                    canvas.refreshAllLayers()
                    canvas.refresh()
                except Exception:
                    pass

            try:
                from PyQt6.QtCore import QTimer
                QTimer.singleShot(0, _reapply)
            except Exception:
                pass

    return {
        "mounted_layers": mounted,
        "replaced_count": replaced,
        "errors": errors,
    }


try:
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
    from qgis.gui import QgsMapToolEmitPoint
    from PyQt6.QtCore import pyqtSignal

    class GeeCanvasInspectorTool(QgsMapToolEmitPoint):
        """Map tool that emits WGS84 ``(lon, lat)`` on canvas clicks."""

        point_picked = pyqtSignal(float, float)

        def __init__(self, canvas):
            super().__init__(canvas)
            self._canvas = canvas

        def canvasReleaseEvent(self, event) -> None:
            pt = self.toMapCoordinates(event.pos())
            dst = QgsCoordinateReferenceSystem("EPSG:4326")
            src = self._canvas.mapSettings().destinationCrs()
            if src.isValid() and src != dst:
                pt = QgsCoordinateTransform(src, dst, QgsProject.instance()).transform(pt)
            self.point_picked.emit(float(pt.x()), float(pt.y()))

except Exception:  # pragma: no cover - headless fallback when qgis.gui is absent
    GeeCanvasInspectorTool = None  # type: ignore[misc,assignment]
