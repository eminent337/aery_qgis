"""Tool registry for the AeryQGIS v2 agent.

Responsibilities are cleanly separated:
  - ``tool_policy.py``: allowlist, permissions policy, and hook registry.
  - ``tool_eo.py``: Sentinel-1/2 STAC, satellite swaths, geodetic heights, place boundaries.
  - ``tool_web.py``: web search/fetch and local image inspection.
  - ``geospatial_tools.py``: cartography/export/theme helper functions.
  - ``processing_discovery.py``: QGIS Processing algorithm discovery & validation.
  - ``tools.py`` (this file): basemap registry + core QGIS tools & ``ToolRegistry``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from typing import Any, Callable, Optional

from aery_plugin.logger import logger
from aery_plugin.tool_eo import register_eo_tools
from aery_plugin.tool_gee import register_gee_tools
from aery_plugin.tool_pro_gis import register_pro_gis_tools
from aery_plugin.tool_policy import (
    ALWAYS_DESTRUCTIVE_TOOLS,
    CURATED_QGIS_TOOLS,
    PERMISSION_MODES,
    READ_ONLY_TOOLS,
    HookRegistry,
    describe_qgis_code_risk,
    evaluate_tool_permission,
)
from aery_plugin.tool_web import register_web_and_image_tools

__all__ = [
    "ALWAYS_DESTRUCTIVE_TOOLS",
    "BASEMAP_REGISTRY",
    "CURATED_QGIS_TOOLS",
    "PERMISSION_MODES",
    "READ_ONLY_TOOLS",
    "HookRegistry",
    "ToolRegistry",
    "resolve_basemap",
]

# Curated XYZ tile basemaps the assistant can add by name.
BASEMAP_REGISTRY = {
    "osm": {
        "label": "OpenStreetMap",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "attribution": "© OpenStreetMap contributors",
    },
    "esri-imagery": {
        "label": "Esri World Imagery",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "attribution": "© Esri, Maxar, Earthstar Geographics",
    },
    "esri-topo": {
        "label": "Esri World Topo",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
        "attribution": "© Esri",
    },
    "opentopomap": {
        "label": "OpenTopoMap",
        "url": "https://a.tile.opentopomap.org/{z}/{x}/{y}.png",
        "attribution": "© OpenTopoMap (CC-BY-SA)",
    },
    "esri-dark": {
        "label": "Esri Dark Gray Canvas",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        "attribution": "© Esri, HERE, Garmin, © OpenStreetMap contributors",
    },
    "esri-light": {
        "label": "Esri Light Gray Canvas",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        "attribution": "© Esri, HERE, Garmin, © OpenStreetMap contributors",
    },
    "carto-dark": {
        "label": "Esri Dark Gray Canvas",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        "attribution": "© Esri, HERE, Garmin, © OpenStreetMap contributors",
    },
}


def resolve_basemap(reference: str) -> Optional[dict]:
    """Resolve a basemap name/id/label or HTTPS XYZ URL template (zero-key safe)."""
    target = (reference or "").strip().lower()
    if not target:
        return None
    if target.startswith("https://"):
        # Redirect keyless Carto/Stadia tile URLs (which now return 'API KEY REQUIRED' watermarks)
        # to zero-key Esri Dark/Light Gray Canvas.
        if (
            ("basemaps.cartocdn.com" in target or "tiles.stadiamaps.com" in target)
            and "api_key=" not in target
            and "apikey=" not in target
        ):
            if "dark" in target:
                return BASEMAP_REGISTRY["esri-dark"]
            return BASEMAP_REGISTRY["esri-light"]
        return {
            "label": reference.strip().split("/")[-1] or "Basemap",
            "url": reference.strip(),
            "attribution": "",
        }
    if target in ("dark", "carto-dark", "dark-matter", "dark_all", "dark gray", "esri-dark-gray"):
        return BASEMAP_REGISTRY["esri-dark"]
    if target in ("light", "carto-light", "positron", "light_all", "light gray", "esri-light-gray"):
        return BASEMAP_REGISTRY["esri-light"]
    if target in BASEMAP_REGISTRY:
        return BASEMAP_REGISTRY[target]
    for entry in BASEMAP_REGISTRY.values():
        if entry["label"].lower() == target:
            return entry
    for entry in BASEMAP_REGISTRY.values():
        if target in entry["label"].lower():
            return entry
    query_tokens = [t for t in re.split(r"[^a-z0-9]+", target) if t]
    if query_tokens:
        for entry in BASEMAP_REGISTRY.values():
            haystack = re.split(r"[^a-z0-9]+", entry["label"].lower())
            if all(tok in haystack for tok in query_tokens):
                return entry
    return None


class ToolRegistry:
    """Registry of active QGIS + Earth-Observation tools exposed to the agent."""

    _always_include = frozenset({
        "run_qgis_code", "get_project_context", "capture_canvas",
        "zoom_to_layer", "set_map_extent", "pan_to", "zoom_to_place", "refresh_canvas",
        "toggle_layer_visibility", "set_layer_style", "export_layer",
        "remove_layer", "run_processing_algorithm",
        "web_search", "web_fetch", "get_layer_schema", "load_basemap",
        "search_sentinel1_live_scenes", "search_sentinel2_recent_scenes",
        "compute_satellite_swath_footprint", "convert_geodetic_height",
        "fetch_place_boundary", "geocode_place", "draw_polygon_layer",
        "run_gee_script", "evaluate_gee_expression", "inspect_gee_pixel",
        "search_gee_catalog", "export_gee_to_drive", "manage_gee_tasks",
        "query_features", "open_3d_terrain_view", "export_processing_model", "load_ogc_layer",
        "create_hillshade_layer", "fetch_osm_features",
    })
    _context_invalidating_tools = frozenset({
        "run_qgis_code", "run_processing_algorithm", "load_basemap",
        "remove_layer", "reorder_layers", "toggle_layer_visibility", "set_layer_style",
        "create_hillshade_layer", "fetch_osm_features",
        "search_sentinel1_live_scenes", "search_sentinel2_recent_scenes",
        "compute_satellite_swath_footprint", "fetch_place_boundary",
        "draw_polygon_layer", "load_layer", "load_ogc_layer", "load_cog_layer", "georeference_image",
        "run_gee_script",
    })

    def __init__(self, executor, iface=None, agent=None):
        self.executor = executor
        self.iface = iface
        self._agent = agent
        self.gee_runtime: Optional[Any] = None
        self._gee_widget: Optional[Any] = None
        self._tools: dict[str, dict] = {}
        self._project_context_cache: Optional[str] = None
        self._project_context_dirty = True
        self.hooks = HookRegistry()
        self._permission_mode = "default"
        self._permissions = getattr(agent, "permissions", None) if agent is not None else None
        self._policy_name = getattr(agent, "_policy_name", None) if agent is not None else None

        self._register_core_tools()
        self._register_geospatial_tools()
        self._register_processing_discovery()
        self._register_dedicated_tools()
        register_eo_tools(self)
        register_gee_tools(self)
        register_pro_gis_tools(self)
        register_web_and_image_tools(self)
        from aery_plugin.tool_wave2 import register_wave2_tools
        register_wave2_tools(self)
        self._register_default_hooks()

        # Keep only the curated 59-tool surface active.
        self._tools = {k: v for k, v in self._tools.items() if k in CURATED_QGIS_TOOLS}
        self._initialized = True

    def attach_gee_widget(self, widget: Any) -> None:
        """Share ``GeeRuntime`` and enable live script syncing with the GEE IDE widget."""
        self._gee_widget = widget
        if widget is not None and getattr(widget, "runtime", None) is not None:
            self.gee_runtime = widget.runtime

    def _register_default_hooks(self) -> None:
        async def pre_validate(**kwargs):
            err = self.validate_params(kwargs.get("tool_name", ""), kwargs.get("params", {}))
            if err:
                raise ValueError(err)

        async def pre_permission(**kwargs):
            perm = self.check_permission(
                kwargs.get("tool_name", ""),
                kwargs.get("params", {}),
                kwargs.get("code"),
            )
            if perm["behavior"] == "deny":
                raise PermissionError(perm.get("message", "Permission denied"))
            kwargs["permission"] = perm

        self.hooks.register("PreToolUse", pre_validate)
        self.hooks.register("PreToolUse", pre_permission)

    def register(self, tool: dict) -> None:
        """Register a tool definition without overwriting core tools."""
        name = tool["name"]
        if getattr(self, "_initialized", False) and name in self._tools and name in self._always_include:
            logger.debug("[Aery ToolRegistry] refusing to overwrite core tool '%s'", name)
            return
        self._tools[name] = tool

    def invalidate_project_context(self) -> None:
        self._project_context_dirty = True

    def retrieve_tools(self, query: str = "", tool_allowlist: Optional[list[str]] = None) -> list[dict]:
        tools = self.list_tools()
        if tool_allowlist:
            allowed = set(tool_allowlist)
            tools = [t for t in tools if t["function"]["name"] in allowed]
        return tools

    def list_tools(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in self._tools.values()
        ]

    def set_permission_mode(self, mode: str) -> None:
        if mode in PERMISSION_MODES:
            self._permission_mode = mode

    def _permission_manager(self):
        permissions = getattr(self, "_permissions", None)
        if permissions is None:
            permissions = getattr(getattr(self, "_agent", None), "permissions", None)
        return permissions

    def check_permission(self, tool_name: str, params: dict, code: Optional[str] = None) -> dict:
        return evaluate_tool_permission(
            tool_name,
            params,
            mode=getattr(self, "_permission_mode", "default"),
            policy_name=getattr(self, "_policy_name", None),
            permissions=self._permission_manager(),
            code=code,
        )

    def _describe_qgis_code_risk(self, code: str) -> str:
        return describe_qgis_code_risk(code)

    def validate_params(self, name: str, params: dict) -> Optional[str]:
        tool = self._tools.get(name)
        if not tool:
            return f"Unknown tool: {name}"
        schema = tool.get("parameters", {})
        if not schema:
            return None
        errors: list[str] = []
        for field in schema.get("required", []):
            if field not in params:
                errors.append(f"Missing required parameter: '{field}'")

        cached_layers: set[str] = set()
        perform_layer_check = not self._project_context_dirty and self._project_context_cache is not None
        if perform_layer_check:
            try:
                ctx = json.loads(self._project_context_cache or "{}")
                for lyr in ctx.get("layers", []):
                    if "name" in lyr:
                        cached_layers.add(lyr["name"])
                    if "id" in lyr:
                        cached_layers.add(lyr["id"])
            except Exception:
                pass

        properties = schema.get("properties", {})
        type_map = {
            "string": str,
            "integer": int,
            "number": (int, float),
            "boolean": bool,
            "array": (list, tuple),
            "object": dict,
        }
        for key, value in list(params.items()):
            prop_schema = properties.get(key, {})
            expected_type = prop_schema.get("type")
            if expected_type and value is not None:
                if expected_type in ("object", "array") and isinstance(value, str):
                    try:
                        parsed_val = json.loads(value)
                        params[key] = parsed_val
                        value = parsed_val
                    except Exception:
                        pass
                python_type = type_map.get(expected_type)
                if python_type and not isinstance(value, python_type):
                    errors.append(f"Parameter '{key}' expected type '{expected_type}', got '{type(value).__name__}'")
                if "enum" in prop_schema and value not in prop_schema["enum"]:
                    errors.append(f"Parameter '{key}' value '{value}' is not in allowed values: {prop_schema['enum']}")
                if isinstance(value, (int, float)):
                    if "minimum" in prop_schema and value < prop_schema["minimum"]:
                        errors.append(f"Parameter '{key}' value {value} is below minimum {prop_schema['minimum']}")
                    if "maximum" in prop_schema and value > prop_schema["maximum"]:
                        errors.append(f"Parameter '{key}' value {value} is above maximum {prop_schema['maximum']}")
                if "pattern" in prop_schema and isinstance(value, str) and not re.match(prop_schema["pattern"], value):
                    errors.append(f"Parameter '{key}' value does not match pattern {prop_schema['pattern']}")
                if prop_schema.get("format") == "crs" and isinstance(value, str) and not re.match(r"^epsg:\d+$", value, re.IGNORECASE):
                    errors.append(f"Parameter '{key}' is not a valid CRS format: {value}")
            if perform_layer_check and isinstance(value, str) and key in ("layer_name", "layer_id", "layer"):
                if value not in cached_layers:
                    errors.append(f"Layer '{value}' not found in current project.")
        return "; ".join(errors) if errors else None

    async def execute(self, name: str, params: dict, on_progress=None) -> Any:
        tool = self._tools.get(name)
        if not tool:
            raise ValueError(f"Unknown tool: {name}")
        if name in self._context_invalidating_tools:
            self.invalidate_project_context()
        fn = tool.get("execute")
        if fn is None:
            raise ValueError(f"Tool '{name}' has no execute function")
        try:
            return await fn(params, on_progress=on_progress)
        except TypeError:
            return await fn(params)

    # ── Core Tool Registrations ────────────────────────────────────────────

    def _register_core_tools(self) -> None:
        self.register({
            "name": "run_qgis_code",
            "description": "Execute custom PyQGIS/Python code inside QGIS (only when no dedicated tool fits — use export_layer for GPKG/GeoJSON exports, set_layer_style for styling/marker_size/labels, and multi_map_layout for PDFs). Full access to qgis.core (all Qgs* pre-imported), processing, iface, PyQt6. Store output in `result`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python code to execute"},
                    "timeout": {"type": "integer", "description": "Execution timeout in seconds (default 300).", "default": 300},
                },
                "required": ["code"],
            },
            "execute": self._execute_qgis_code,
        })
        self.register({
            "name": "get_project_context",
            "description": "Get a lightweight summary of the current QGIS project (layers, CRS, visibility). For detailed field lists/attributes, use get_layer_schema.",
            "parameters": {"type": "object", "properties": {}},
            "execute": self._execute_get_project_context,
        })
        self.register({
            "name": "get_layer_schema",
            "description": "Get detailed schema information for a specific layer: fields, extent, feature count.",
            "parameters": {
                "type": "object",
                "properties": {"layer_name": {"type": "string", "description": "Name or ID of the layer"}},
                "required": ["layer_name"],
            },
            "execute": self._execute_get_layer_schema,
        })
        self.register({
            "name": "capture_canvas",
            "description": "Capture the live QGIS map canvas (or inspect a print layout / exported PDF/image with optional crop zoom) as a base64 PNG.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["canvas", "layout", "file"], "description": "Inspection target (default 'canvas')."},
                    "layout_name": {"type": "string", "description": "Print layout name when target='layout'."},
                    "file_path": {"type": "string", "description": "Image/PDF path when target='file'."},
                    "crop": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "Optional normalized [x, y, width, height] crop box in 0..1 with up to 8x zoom.",
                    },
                },
            },
            "execute": self._execute_capture_canvas,
        })
        self.register({
            "name": "load_layer",
            "description": "Load any local vector, raster, or georeferenced image file directly into the QGIS Layers Panel and Map Canvas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or relative file path (.gpkg, .shp, .geojson, .tif, .img, .png, .jpg)"},
                    "layer_name": {"type": "string", "description": "Optional custom display name for the layer"},
                },
                "required": ["path"],
            },
            "execute": self._execute_load_layer_tool,
        })
        self.register({
            "name": "georeference_image",
            "description": "Georeference an unreferenced image (PNG, JPG, TIFF) using Ground Control Points (GCPs) and warp it into a rectified GeoTIFF loaded on the map.",
            "parameters": {
                "type": "object",
                "properties": {
                    "input_image_path": {"type": "string", "description": "Path to the raw image file on disk"},
                    "gcps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "pixel_x": {"type": "number"},
                                "pixel_y": {"type": "number"},
                                "map_x": {"type": "number"},
                                "map_y": {"type": "number"},
                            },
                            "required": ["pixel_x", "pixel_y", "map_x", "map_y"],
                        },
                        "description": "List of at least 3 Ground Control Points (GCPs)",
                    },
                    "target_crs": {"type": "string", "default": "EPSG:4326"},
                    "output_path": {"type": "string", "description": "Optional output GeoTIFF file path"},
                },
                "required": ["input_image_path", "gcps"],
            },
            "execute": self._execute_georeference_image,
        })

    def _register_geospatial_tools(self) -> None:
        from aery_plugin.geospatial_tools import GEOSPATIAL_TOOLS
        for tool_def in GEOSPATIAL_TOOLS:
            self.register({
                "name": tool_def["name"],
                "description": tool_def["description"],
                "parameters": tool_def["parameters"],
                "execute": self._make_geospatial_executor(tool_def["execute"]),
            })

    def _register_processing_discovery(self) -> None:
        from aery_plugin.processing_discovery import PROCESSING_DISCOVERY_TOOLS
        for tool in PROCESSING_DISCOVERY_TOOLS:
            self.register({
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
                "execute": self._make_geospatial_executor(tool["execute"]),
            })

    def _make_geospatial_executor(self, fn: Callable):
        async def executor(params: dict) -> str:
            payload = dict(params or {})
            sig = inspect.signature(fn)
            has_iface = "iface" in sig.parameters
            # Route QGIS-touching geospatial/discovery helpers onto the main GUI thread
            # via QGISCodeExecutor whenever available (QgsProject/layouts/canvas are not thread-safe).
            if self.executor is not None:
                mod_name = fn.__module__
                fn_name = fn.__name__
                code = (
                    "import json\n"
                    f"from {mod_name} import {fn_name}\n"
                    f"_params = json.loads({json.dumps(json.dumps(payload, default=str))})\n"
                    + (
                        f"result = {fn_name}(**_params, iface=iface)\n"
                        if has_iface
                        else f"result = {fn_name}(**_params)\n"
                    )
                )
                return await self._execute_qgis_code({"code": code})
            if has_iface:
                payload["iface"] = self.iface
            result = await asyncio.to_thread(fn, **payload)
            return json.dumps(result, indent=2) if isinstance(result, dict) else str(result)
        return executor

    def _register_dedicated_tools(self) -> None:
        known = ", ".join(sorted(BASEMAP_REGISTRY.keys()))
        self.register({
            "name": "zoom_to_layer",
            "description": "Zoom the map canvas to the extent of an EXISTING layer in the current project.",
            "parameters": {
                "type": "object",
                "properties": {"layer_name": {"type": "string", "description": "Name or ID of an existing layer"}},
                "required": ["layer_name"],
            },
            "execute": self._execute_zoom_to_layer,
        })
        self.register({
            "name": "set_map_extent",
            "description": "Set the map canvas extent to a bounding box (transformed to project CRS if needed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "xmin": {"type": "number"},
                    "ymin": {"type": "number"},
                    "xmax": {"type": "number"},
                    "ymax": {"type": "number"},
                    "crs": {"type": "string", "default": "EPSG:4326"},
                },
                "required": ["xmin", "ymin", "xmax", "ymax"],
            },
            "execute": self._execute_set_map_extent,
        })
        self.register({
            "name": "pan_to",
            "description": "Center the map canvas on a point (transformed to project CRS if needed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "crs": {"type": "string", "default": "EPSG:4326"},
                },
                "required": ["x", "y"],
            },
            "execute": self._execute_pan_to,
        })
        self.register({
            "name": "zoom_to_place",
            "description": "Zoom or move the map canvas to a named place via Nominatim without adding any layer. Use this for plain 'zoom to / move to / go to / pan to <place>' navigation requests.",
            "parameters": {
                "type": "object",
                "properties": {
                    "place": {"type": "string", "description": "Place name (e.g. 'Ghana', 'Accra, Ghana')"},
                    "crs": {"type": "string", "default": ""},
                },
                "required": ["place"],
            },
            "execute": self._execute_zoom_to_place,
        })
        self.register({
            "name": "load_basemap",
            "description": f"Add an XYZ tile basemap ({known}) or full HTTPS XYZ tile URL template.",
            "parameters": {
                "type": "object",
                "properties": {
                    "basemap": {"type": "string", "default": "osm"},
                    "name": {"type": "string", "default": ""},
                },
            },
            "execute": self._execute_load_basemap,
        })
        self.register({
            "name": "refresh_canvas",
            "description": "Refresh/redraw the QGIS map canvas.",
            "parameters": {"type": "object", "properties": {}},
            "execute": self._execute_refresh_canvas,
        })
        self.register({
            "name": "toggle_layer_visibility",
            "description": "Show or hide an EXISTING layer by name or ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string"},
                    "visible": {"type": "boolean"},
                },
                "required": ["layer_name", "visible"],
            },
            "execute": self._execute_toggle_layer_visibility,
        })
        self.register({
            "name": "set_layer_style",
            "description": (
                "Style ANY vector or local raster layer cleanly without run_qgis_code. "
                "Rasters: pseudocolor ramps (terrain, viridis, turbo, rdylgn, blues, reds, spectral, magma, gray), "
                "auto min/max stats, opacity, blend_mode (normal/multiply/overlay/screen). "
                "Vectors: single fill, outline_only=True (hollow boundaries), graduated/categorized by field, "
                "opacity, and optional label_field. "
                "Passing only opacity/blend_mode (or mode='keep') preserves the existing renderer without replacing ramps/symbols."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Layer name or ID."},
                    "mode": {"type": "string", "enum": ["auto", "keep", "single", "pseudocolor", "gray", "graduated", "categorized"], "default": "auto"},
                    "color": {"type": "string", "default": "#19868f"},
                    "outline_only": {"type": "boolean", "default": False},
                    "outline_color": {"type": "string", "default": ""},
                    "outline_width": {"type": "number", "default": 0.8},
                    "colormap": {"type": "string", "enum": ["terrain", "viridis", "turbo", "rdylgn", "blues", "reds", "spectral", "magma", "gray"], "default": "terrain"},
                    "band": {"type": "integer", "default": 1},
                    "min_val": {"type": "number"},
                    "max_val": {"type": "number"},
                    "discrete": {"type": "boolean", "default": False},
                    "field": {"type": "string", "description": "Attribute field for graduated/categorized styling.", "default": ""},
                    "classes": {"type": "integer", "default": 5},
                    "method": {"type": "string", "enum": ["quantile", "equal"], "default": "quantile"},
                    "opacity": {"type": "number"},
                    "blend_mode": {"type": "string", "enum": ["normal", "multiply", "overlay", "screen"], "default": ""},
                    "label_field": {"type": "string", "default": ""},
                    "marker_size": {
                        "type": "number",
                        "description": "Point marker size in mm (works with mode='keep' to resize existing single/categorized/graduated points).",
                    },
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_set_layer_style,
        })
        self.register({
            "name": "export_layer",
            "description": "Export an EXISTING layer to a geospatial file (relative to project_dir if not absolute).",
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string"},
                    "output_path": {"type": "string"},
                    "driver": {"type": "string", "default": "GeoPackage"},
                    "append": {"type": "boolean", "default": False, "description": "Set true to add/update a layer inside an existing .gpkg without overwriting other tables."},
                    "table_name": {"type": "string", "description": "Optional GeoPackage table/layer name (defaults to layer_name)."},
                },
                "required": ["layer_name", "output_path"],
            },
            "execute": self._execute_export_layer,
        })
        self.register({
            "name": "remove_layer",
            "description": "Remove an EXISTING layer from the project.",
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string"},
                    "force": {"type": "boolean", "default": False, "description": "Set true only to discard unsaved edits when removing."},
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_remove_layer,
        })
        self.register({
            "name": "reorder_layers",
            "description": (
                "Reorder layers safely without removing/deleting them. Standard GIS order (top -> bottom): "
                "Points -> Lines/Contours -> Polygon Boundaries -> Clipped/Thematic Rasters -> Raw Rasters -> Basemaps. "
                "Pass direction='auto' to apply cartographic order automatically, pass order=[...] for an explicit "
                "top-to-bottom stack, or pass layer_name + direction ('up'/'down'/'top'/'bottom')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Required when direction is up/down/top/bottom."},
                    "direction": {"type": "string", "enum": ["auto", "up", "down", "top", "bottom"], "default": "auto"},
                    "order": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Top-to-bottom list (index 0 = topmost drawn layer: points/lines/polygons first, rasters/basemaps LAST).",
                    },
                },
                "required": [],
            },
            "execute": self._execute_reorder_layers,
        })
        self.register({
            "name": "run_processing_algorithm",
            "description": "Run a QGIS processing algorithm by id (e.g. 'native:buffer', 'gdal:cliprasterbymasklayer', 'native:clip'). Parameters may reference layers by name or id. Prefer this over run_qgis_code for standard raster/vector operations. Use processing help to confirm required parameters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "algorithm": {"type": "string"},
                    "parameters": {"type": "object", "default": {}},
                    "out_of_process": {"type": "boolean", "default": False},
                },
                "required": ["algorithm"],
            },
            "execute": self._execute_run_processing_algorithm,
        })

    # ── Core Execution Helpers ─────────────────────────────────────────────

    async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
        code = params["code"]
        if params.get("dry_run"):
            return json.dumps(self._build_dry_run_preview(code))
        code = self._normalize_qgis4_code(code)
        timeout = int(params.get("timeout", 300))
        try:
            result = await asyncio.to_thread(self.executor.execute, code, timeout, on_progress)
        except TimeoutError:
            raise RuntimeError(
                f"QGIS execution timed out after {timeout}s. Constrain the region "
                "or filter input features before retrying."
            )
        if result.get("success"):
            r = result.get("result")
            return json.dumps(r, indent=2) if isinstance(r, dict) else str(r)
        raise RuntimeError(result.get("error", "Execution failed"))

    _QGIS_3D_ONLY_SYMBOLS = frozenset({
        "Qgs3D", "Qgs3DMapCanvas", "Qgs3DMapSettings", "Qgs3DMapScene",
        "Qgs3DMapExportSettings", "Qgs3DMapTool", "Qgs3DTypes",
        "QgsDemTerrainSettings", "QgsFlatTerrainSettings",
        "QgsOnlineDemTerrainSettings", "QgsMeshTerrainSettings",
        "QgsQuantizedMeshTerrainSettings", "QgsAbstractTerrainSettings",
        "QgsCameraController", "QgsCameraPose", "QgsLayoutItem3DMap",
        "QgsPhongMaterialSettings", "QgsDirectionalLightSettings",
        "QgsPointLightSettings", "QgsSunLightSettings",
    })

    @staticmethod
    def _normalize_qgis4_code(code: str) -> str:
        import ast as _ast
        import re as _re
        if not code:
            return code
        _blend_re = _re.compile(r"\.setBlendMode\(\s*(Qgis\.BlendMode\.[A-Za-z0-9_]+)\s*\)")
        _qwkb_re = _re.compile(r"\bQWKB\b")
        lines = []
        for line in code.splitlines():
            stripped = line.strip()
            if "QgsMapCanvas.instance()" in stripped:
                line = line.replace("QgsMapCanvas.instance()", "iface.mapCanvas()")
            if stripped.startswith("QgsProject.instance().triggerRepaint()"):
                line = "iface.mapCanvas().refresh()"
            if "CompositionMode_Normal" in line:
                line = line.replace("CompositionMode_Normal", "CompositionMode_SourceOver")
            if line.lstrip().startswith("from qgs."):
                line = line.replace("from qgs.", "from qgis.", 1)
            elif line.lstrip().startswith("import qgs."):
                line = line.replace("import qgs.", "import qgis.", 1)
            if stripped == "from qgis import processing":
                indent = line[: len(line) - len(line.lstrip())]
                line = f"{indent}import processing"
            if ".setBlendMode(" in line and "Qgis.BlendMode." in line:
                line = _blend_re.sub(r".setBlendMode(QgsPainting.getCompositionMode(\1))", line)
            lines.append(line)
        text = "\n".join(lines)
        if _qwkb_re.search(text):
            text = _qwkb_re.sub("QgsWkbTypes", text)
        text = _re.sub(
            r"\bActionOnExistingFile\.CreateOrAppend(?:Layer)?\b",
            "ActionOnExistingFile.CreateOrOverwriteLayer",
            text,
        )
        text = _re.sub(
            r"\bQgsColorRampShader\.ColorrampItem\b",
            "QgsColorRampShader.ColorRampItem",
            text,
        )
        text = _re.sub(
            r"\bOrderedPositionAroundPoint\b",
            "OrderedPositionsAroundPoint",
            text,
        )
        text = _re.sub(
            r"\bQgsVectorLayerLabeling\b",
            "QgsVectorLayerSimpleLabeling",
            text,
        )
        text = _re.sub(r"\bQgsColor\(", "QColor(", text)

        try:
            tree = _ast.parse(text)
            src_lines = text.splitlines()
            import_nodes = [
                node for node in _ast.walk(tree)
                if isinstance(node, _ast.ImportFrom)
                and node.module in ("qgis.core", "qgis.gui")
                and node.end_lineno is not None
            ]
            for node in sorted(import_nodes, key=lambda n: n.lineno, reverse=True):
                mod_short = node.module.split(".")[-1]
                first_line = src_lines[node.lineno - 1]
                indent = first_line[: len(first_line) - len(first_line.lstrip())]
                kept: list[str] = []
                moved_3d: list[str] = []
                proc_imports: list[str] = []
                changed = False
                for alias in node.names:
                    orig = alias.name
                    as_name = alias.asname
                    fmt = f"{orig} as {as_name}" if as_name else orig
                    if orig in ToolRegistry._QGIS_3D_ONLY_SYMBOLS:
                        moved_3d.append(fmt)
                        changed = True
                    elif mod_short == "core" and orig in ("processing", "Processing"):
                        proc_imports.append(f"import processing as {as_name}" if as_name else "import processing")
                        changed = True
                    else:
                        kept.append(fmt)
                if not changed:
                    continue
                repl: list[str] = []
                if kept:
                    repl.append(f"{indent}from qgis.{mod_short} import {', '.join(kept)}")
                if moved_3d:
                    repl.append(f"{indent}from qgis._3d import {', '.join(moved_3d)}")
                for pi in proc_imports:
                    repl.append(f"{indent}{pi}")
                src_lines[node.lineno - 1 : node.end_lineno] = repl
            text = "\n".join(src_lines)
        except SyntaxError:
            # Fallback to single-line regex normalization if user code has a syntax error.
            out = []
            _imp_re = _re.compile(r"^(\s*)from\s+qgis\.(gui|core)\s+import\s+([^\(#]+)$")
            for line in text.splitlines():
                m = _imp_re.match(line)
                if m:
                    indent, mod, raw_items = m.groups()
                    items = [part.strip() for part in raw_items.split(",") if part.strip()]
                    moved = [it for it in items if it.split(" as ")[0].strip() in ToolRegistry._QGIS_3D_ONLY_SYMBOLS]
                    has_proc = mod == "core" and any(it.split(" as ")[0].strip() in ("processing", "Processing") for it in items)
                    if moved or has_proc:
                        kept = [
                            it for it in items
                            if it not in moved and not (mod == "core" and it.split(" as ")[0].strip() in ("processing", "Processing"))
                        ]
                        if kept:
                            out.append(f"{indent}from qgis.{mod} import {', '.join(kept)}")
                        if moved:
                            out.append(f"{indent}from qgis._3d import {', '.join(moved)}")
                        if has_proc:
                            out.append(f"{indent}import processing")
                        continue
                out.append(line)
            text = "\n".join(out)
        return text

    def _build_dry_run_preview(self, code: str) -> dict:
        from aery_plugin.sandbox import check_ast
        lines = code.splitlines()
        preview_str = "\n".join(lines[:30]) + "\n... [truncated]" if len(lines) > 30 else code
        risk_flags = []
        if any(d in code for d in ("removeMapLayer", "deleteFeatures", "os.remove", "shutil.rmtree")):
            risk_flags.append("destructive")
        if "processing.run" in code:
            risk_flags.append("executes_algorithm")
        if any(c in code for c in ("mapCanvas", "refresh", "setExtent", "setCenter")):
            risk_flags.append("modifies_canvas")
        try:
            sandbox_violations = check_ast(code)
        except Exception as e:
            sandbox_violations = [str(e)]
        risk = "high" if ("destructive" in risk_flags or sandbox_violations) else ("medium" if "executes_algorithm" in risk_flags else "low")
        return {
            "dry_run": True,
            "would_execute": False,
            "risk": risk,
            "risk_flags": risk_flags,
            "line_count": len(lines),
            "preview": preview_str,
            "sandbox_violations": sandbox_violations,
        }

    async def _execute_get_project_context(self, params: dict) -> str:
        if not self._project_context_dirty and self._project_context_cache is not None:
            return self._project_context_cache
        result = await asyncio.to_thread(self.executor.execute, "__get_project_context__", 30)
        if result.get("success"):
            from aery_plugin.context_utils import compact_project_context
            serialized = json.dumps(compact_project_context(result["result"]), indent=2)
            self._project_context_cache = serialized
            self._project_context_dirty = False
            return serialized
        raise RuntimeError(result.get("error", "Failed to get project context"))

    async def _execute_get_layer_schema(self, params: dict) -> str:
        layer_name = params["layer_name"]
        code = f"""
from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer
proj = QgsProject.instance()
layers = list(proj.mapLayers().values())
q = {repr(layer_name)}.strip()
layer = next((l for l in layers if l.name() == q or l.id() == q), None)
if layer is None:
    ql = q.lower()
    layer = next((l for l in layers if l.name().lower() == ql), None)
if layer is None:
    ql = q.lower()
    layer = next((l for l in layers if ql in l.name().lower()), None)
if layer is None:
    raise RuntimeError(f"Layer '{{q}}' not found. Available layers: {{[l.name() for l in layers]}}")
ext = layer.extent()
ext_list = [ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()] if (ext and not ext.isEmpty()) else []
crs_auth = layer.crs().authid() if (layer.crs() and layer.crs().isValid()) else ""
if isinstance(layer, QgsVectorLayer):
    fields = [{{"name": f.name(), "type": f.typeName(), "alias": f.alias() or ""}} for f in layer.fields()]
    gtype = layer.geometryType().name if hasattr(layer.geometryType(), "name") else str(layer.geometryType())
    result = {{
        "id": layer.id(), "name": layer.name(), "type": "vector",
        "geometry_type": gtype, "crs": crs_auth,
        "feature_count": layer.featureCount(), "fields": fields, "extent": ext_list,
    }}
elif isinstance(layer, QgsRasterLayer):
    prov = layer.dataProvider()
    prov_type = (layer.providerType() or "").lower()
    band_stats = None
    if prov_type != "wms" and prov is not None:
        _src_low = str(layer.source() or "").strip().lower()
        if _src_low.startswith(("http://", "https://", "/vsicurl/")):
            band_stats = {{
                "skipped": "remote_cog",
                "note": "Skipped full-raster HTTP stats on remote COG to avoid UI freeze; clip locally first.",
            }}
        else:
            try:
                st = prov.bandStatistics(1)
                nodata = prov.sourceNoDataValue(1) if prov.sourceHasNoDataValue(1) else None
                band_stats = {{
                    "min": float(st.minimumValue),
                    "max": float(st.maximumValue),
                    "mean": float(st.mean),
                    "std_dev": float(st.stdDev),
                    "nodata": float(nodata) if nodata is not None else None,
                }}
            except Exception:
                band_stats = None
    result = {{
        "id": layer.id(), "name": layer.name(), "type": "raster",
        "provider": prov_type, "crs": crs_auth,
        "width": layer.width(), "height": layer.height(),
        "band_count": layer.bandCount(),
        "pixel_size_x": float(layer.rasterUnitsPerPixelX()),
        "pixel_size_y": float(layer.rasterUnitsPerPixelY()),
        "band1_stats": band_stats,
        "extent": ext_list,
    }}
else:
    result = {{"id": layer.id(), "name": layer.name(), "type": type(layer).__name__, "crs": crs_auth, "extent": ext_list}}
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_load_layer_tool(self, params: dict) -> str:
        path = params["path"].strip()
        layer_name = params.get("layer_name", "")
        crs = params.get("crs", "")
        code = f"""
import os
from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer
from aery_plugin.data_hardening import load_any_layer
from aery_plugin.geospatial_tools import auto_order_layers, zoom_canvas_to_layer
p = {repr(path)}
name = {repr(layer_name)}
crs_arg = {repr(crs)}
loaded = load_any_layer(p, layer_name=name, crs=crs_arg)
layer = loaded["layer"]
ltype = loaded["type"]
lcrs = loaded["crs"]
crs_warnings = loaded.get("crs_warnings") or []
extra_notes = loaded.get("notes") or []
QgsProject.instance().addMapLayer(layer)
auto_order_layers(iface=None)
_warn_suffix = f" CRS warnings: {{crs_warnings}}" if crs_warnings else ""
_note_suffix = f" Notes: {{extra_notes}}" if extra_notes else ""
lext = layer.extent()
if lext and lext.isFinite() and lext.width() > 0 and lext.height() > 0:
    z = zoom_canvas_to_layer(layer, iface, padding=1.1, ensure_visible=True)
    if z.get("success"):
        result = f"Successfully loaded '{{layer.name()}}' (type={{ltype}}, id={{layer.id()}}, crs={{lcrs}}, canvas_crs={{z.get('canvas_crs')}}, extent={{z.get('extent')}}) into QGIS.{{_warn_suffix}}{{_note_suffix}}"
    else:
        iface.mapCanvas().refresh()
        result = f"Successfully loaded '{{layer.name()}}' (type={{ltype}}, id={{layer.id()}}, crs={{lcrs}}) into QGIS. Zoom warning: {{z.get('error')}}{{_warn_suffix}}{{_note_suffix}}"
else:
    iface.mapCanvas().refresh()
    result = f"Successfully loaded '{{layer.name()}}' (type={{ltype}}, id={{layer.id()}}, crs={{lcrs}}, extent=DEGENERATE) into QGIS. WARNING: extent is invalid (xmin==xmax or ymin==ymax). Clip to a known boundary before use.{{_warn_suffix}}{{_note_suffix}}"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_georeference_image(self, params: dict) -> str:
        img_path = params["input_image_path"].strip()
        gcps = params["gcps"]
        target_crs = params.get("target_crs", "EPSG:4326")
        output_path = params.get("output_path", "")
        code = f"""
from aery_plugin.geospatial_tools import georeference_image
res = georeference_image({repr(img_path)}, {json.dumps(gcps)}, output_path={repr(output_path) if output_path else 'None'}, target_crs={repr(target_crs)}, iface=iface)
result = f"Georeferenced successfully: '{{res.get('output_path')}}' ({{res.get('gcp_count')}} GCPs, CRS={{res.get('crs')}})" if res.get("success") else f"Georeferencing failed: {{res.get('error')}}"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_capture_canvas(self, params: dict) -> str:
        p = params or {}
        target = str(p.get("target") or "canvas").strip().lower()
        layout_name = str(p.get("layout_name") or "").strip()
        file_path = str(p.get("file_path") or "").strip()
        crop = p.get("crop")
        code = (
            "import json\n"
            "from aery_plugin.layout_engine import render_look\n"
            f"_res = render_look(iface=iface, target={repr(target)}, layout_name={repr(layout_name)}, "
            f"file_path={repr(file_path)}, crop={repr(crop)})\n"
            "result = json.dumps(_res)\n"
        )
        try:
            return await self._execute_qgis_code({"code": code})
        except Exception as exc:
            if target == "canvas" and not layout_name and not file_path and not crop:
                logger.debug("capture_canvas: render_look failed (%s); falling back to __capture_canvas__", exc)
                result = await asyncio.to_thread(self.executor.execute, "__capture_canvas__", 30)
                if result.get("success"):
                    return result["result"]
            raise

    async def _execute_zoom_to_layer(self, params: dict) -> str:
        layer_name = params["layer_name"]
        code = f"""
from qgis.core import QgsProject
from aery_plugin.geospatial_tools import zoom_canvas_to_layer
q = {repr(layer_name)}.strip()
layers = list(QgsProject.instance().mapLayers().values())
layer = next((l for l in layers if l.name() == q or l.id() == q), None)
if layer is None:
    ql = q.lower()
    layer = next((l for l in layers if l.name().lower() == ql), None)
if layer is None:
    ql = q.lower()
    layer = next((l for l in layers if ql and ql in l.name().lower()), None)
if layer is None:
    available = [l.name() for l in layers]
    raise ValueError(f"Layer '{{q}}' not found. Available layers: {{available}}")
z = zoom_canvas_to_layer(layer, iface, padding=1.1)
if not z.get("success"):
    raise RuntimeError(z.get("error", "Failed to zoom to layer."))
result = f"Zoomed to '{{layer.name()}}' (layer_crs={{z.get('layer_crs')}}, canvas_crs={{z.get('canvas_crs')}}, extent={{z.get('extent')}})"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_set_map_extent(self, params: dict) -> str:
        xmin, ymin, xmax, ymax = params["xmin"], params["ymin"], params["xmax"], params["ymax"]
        crs = params.get("crs", "EPSG:4326")
        code = f"""
from qgis.core import QgsRectangle, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
rect = QgsRectangle({xmin}, {ymin}, {xmax}, {ymax})
src_crs = QgsCoordinateReferenceSystem({repr(crs)})
proj = QgsProject.instance()
canvas = iface.mapCanvas()
dest_crs = canvas.mapSettings().destinationCrs()
if not dest_crs.isValid() or not dest_crs.authid():
    dest_crs = proj.crs()
if not dest_crs.isValid() or not dest_crs.authid():
    dest_crs = QgsCoordinateReferenceSystem("EPSG:3857")
    proj.setCrs(dest_crs)
if src_crs.isValid() and dest_crs.isValid() and src_crs != dest_crs:
    if src_crs.isGeographic() and dest_crs.authid() == "EPSG:3857":
        rect = QgsRectangle(rect.xMinimum(), max(-85.05, rect.yMinimum()), rect.xMaximum(), min(85.05, rect.yMaximum()))
    rect = QgsCoordinateTransform(src_crs, dest_crs, proj).transformBoundingBox(rect)
canvas.setDestinationCrs(dest_crs)
canvas.setRenderFlag(True)
canvas.setExtent(rect)
if hasattr(canvas, "refreshAllLayers"):
    canvas.refreshAllLayers()
canvas.refresh()
result = f"Extent set (crs={{dest_crs.authid()}}, extent=[{{rect.xMinimum()}}, {{rect.yMinimum()}}, {{rect.xMaximum()}}, {{rect.yMaximum()}}])"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_pan_to(self, params: dict) -> str:
        x, y = params["x"], params["y"]
        crs = params.get("crs", "EPSG:4326")
        code = f"""
from qgis.core import QgsPointXY, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
pt = QgsPointXY({x}, {y})
src_crs = QgsCoordinateReferenceSystem({repr(crs)})
dest_crs = QgsProject.instance().crs()
if src_crs.isValid() and src_crs != dest_crs:
    pt = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance()).transform(pt)
canvas = iface.mapCanvas()
canvas.setCenter(pt)
canvas.refresh()
result = "Canvas centered"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_zoom_to_place(self, params: dict) -> str:
        place = params["place"].strip()
        target_crs = params.get("crs", "") or ""
        code = f"""
import json, urllib.request, urllib.parse
from qgis.core import QgsRectangle, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
from aery_plugin.geospatial_tools import get_city_bbox
place = {repr(place)}
target_crs_str = {repr(target_crs)}
_fast_bbox = get_city_bbox(place)
if _fast_bbox:
    minx, miny, maxx, maxy = _fast_bbox
    rect = QgsRectangle(minx, miny, maxx, maxy)
    src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    dest_crs = QgsCoordinateReferenceSystem(target_crs_str) if target_crs_str else QgsProject.instance().crs()
    if not dest_crs.isValid() or not dest_crs.authid():
        dest_crs = QgsCoordinateReferenceSystem("EPSG:3857")
        QgsProject.instance().setCrs(dest_crs)
    if src_crs.isValid() and dest_crs.isValid() and src_crs != dest_crs:
        rect = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance()).transformBoundingBox(rect)
    canvas = iface.mapCanvas()
    canvas.setDestinationCrs(dest_crs)
    canvas.setRenderFlag(True)
    canvas.setExtent(rect)
    canvas.refreshAllLayers()
    canvas.refresh()
    result = f"Zoomed to '{{place}}' (cached bbox: {{minx}}, {{miny}}, {{maxx}}, {{maxy}})"
else:
    url = "https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" + urllib.parse.quote(place)
    req = urllib.request.Request(url, headers={{"User-Agent": "AeryQGIS/2.0 (desktop GIS assistant)"}})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    if not data:
        raise RuntimeError(f"Geocoding returned no results for place: '{{place}}'")
    south, north, west, east = (float(v) for v in data[0]["boundingbox"])
    src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    dest_crs = QgsProject.instance().crs()
    if not dest_crs.isValid() or not dest_crs.authid():
        dest_crs = QgsCoordinateReferenceSystem("EPSG:3857")
        QgsProject.instance().setCrs(dest_crs)
    rect = QgsRectangle(west, south, east, north)
    if src_crs != dest_crs:
        rect = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance()).transformBoundingBox(rect)
    canvas = iface.mapCanvas()
    canvas.setDestinationCrs(dest_crs)
    canvas.setRenderFlag(True)
    canvas.setExtent(rect)
    canvas.refreshAllLayers()
    canvas.refresh()
    result = f"Zoomed to '{{place}}' ({{data[0].get('display_name', place)}})"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_refresh_canvas(self, params: dict) -> str:
        return await self._execute_qgis_code({"code": "iface.mapCanvas().refresh()\nresult = 'Canvas refreshed'"})

    async def _execute_load_basemap(self, params: dict, on_progress: Optional[Callable] = None) -> str:
        reference = params.get("basemap", "osm") or "osm"
        entry = resolve_basemap(reference)
        if entry is None:
            raise ValueError(
                f"Unknown basemap '{reference}'. Known: {', '.join(BASEMAP_REGISTRY.keys())} "
                "or pass an HTTPS XYZ tile URL with {z}/{x}/{y}."
            )
        url = entry["url"]
        name = (params.get("name") or "").strip() or entry["label"]
        code = f"""
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
)
from aery_plugin.processing_hardening import suppress_datum_prompts
proj = QgsProject.instance()
canvas = iface.mapCanvas()
with suppress_datum_prompts():
    _prev_crs = canvas.mapSettings().destinationCrs() if canvas is not None else proj.crs()
    _prev_extent = QgsRectangle(canvas.extent()) if canvas is not None else QgsRectangle()
    _had_data_layers = any(
        "type=xyz" not in l.publicSource().lower()
        or "earthengine.googleapis.com" in l.publicSource().lower()
        for l in proj.mapLayers().values()
    )
    for _old in [
        l for l in list(proj.mapLayers().values())
        if (
            l.name() == {repr(name)}
            or (
                "type=xyz" in l.publicSource().lower()
                and "earthengine.googleapis.com" not in l.publicSource().lower()
            )
        )
    ]:
        proj.removeMapLayer(_old)
    uri = 'type=xyz&url={url}&zmax=19&zmin=0'
    layer = QgsRasterLayer(uri, {repr(name)}, 'wms')
    if not layer.isValid():
        raise RuntimeError(f"Basemap layer failed to load: {{layer.error().summary()}}")
    crs3857 = QgsCoordinateReferenceSystem('EPSG:3857')
    # _keep_existing_crs: never clobber an existing valid project CRS (e.g. UTM EPSG:32630)
    if proj.crs().isValid() and proj.crs().authid():
        _dest_crs = proj.crs()
    else:
        _dest_crs = crs3857
        proj.setCrs(_dest_crs)
    proj.addMapLayer(layer, False)
    proj.layerTreeRoot().insertLayer(-1, layer)
    _node = proj.layerTreeRoot().findLayer(layer.id())
    if _node:
        _node.setItemVisibilityChecked(True)
    try:
        from aery_plugin.geospatial_tools import auto_order_layers
        auto_order_layers(iface=None)
    except Exception:
        pass
    canvas.setRenderFlag(True)
    canvas.setDestinationCrs(_dest_crs)
    _keep_extent = None
    if (
        not _prev_extent.isEmpty()
        and _prev_extent.width() > 0
        and _prev_extent.height() > 0
        and _had_data_layers
    ):
        _keep_extent = _prev_extent
        if _prev_crs.isValid() and _prev_crs != _dest_crs:
            try:
                _keep_extent = QgsCoordinateTransform(_prev_crs, _dest_crs, proj).transformBoundingBox(_prev_extent)
            except Exception:
                _keep_extent = None
    if _keep_extent is not None and not _keep_extent.isEmpty():
        canvas.setExtent(_keep_extent)
    else:
        _world = QgsRectangle(-20037508.34, -20037508.34, 20037508.34, 20037508.34)
        if _dest_crs != crs3857:
            try:
                _world = QgsCoordinateTransform(crs3857, _dest_crs, proj).transformBoundingBox(
                    QgsRectangle(-180.0, -85.0, 180.0, 85.0)
                )
            except Exception:
                pass
        canvas.setExtent(_world)
    canvas.refreshAllLayers()
    canvas.refresh()
result = f"Added basemap '{{layer.name()}}' (provider={{layer.providerType()}}, crs={{layer.crs().authid()}}, project_crs={{proj.crs().authid()}})"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_toggle_layer_visibility(self, params: dict) -> str:
        layer_name, visible = params["layer_name"], params["visible"]
        code = f"""
from qgis.core import QgsProject
layer = next((l for l in QgsProject.instance().mapLayers().values() if l.name() == {repr(layer_name)} or l.id() == {repr(layer_name)}), None)
if layer is None:
    raise ValueError("Layer not found.")
node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
if node:
    node.setItemVisibilityChecked({repr(visible)})
iface.mapCanvas().refresh()
result = "Visibility toggled"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_set_layer_style(self, params: dict) -> str:
        payload = dict(params or {})
        _keep_triggers = ("opacity", "blend_mode", "label_field", "marker_size")
        _rebuild_keys = (
            "colormap", "min_val", "max_val", "discrete", "band",
            "color", "outline_only", "outline_color", "outline_width",
            "field", "classes", "method",
        )
        if (
            not str(payload.get("mode") or "").strip()
            and any(k in payload and payload[k] not in (None, "") for k in _keep_triggers)
            and not any(k in payload for k in _rebuild_keys)
        ):
            payload["mode"] = "keep"
        code = (
            "import json\n"
            "from aery_plugin.tool_pro_gis import apply_pro_layer_style\n"
            f"_params = json.loads({json.dumps(json.dumps(payload))})\n"
            "result = apply_pro_layer_style(**_params, iface=iface)\n"
        )
        return await self._execute_qgis_code({"code": code})

    async def _execute_export_layer(self, params: dict) -> str:
        layer_name, output_path = params["layer_name"], str(params["output_path"] or "")
        driver = params.get("driver", "GeoPackage")
        table_name = str(params.get("table_name") or "").strip()
        if "|layername=" in output_path:
            _parts = output_path.split("|layername=", 1)
            output_path = _parts[0].strip()
            if not table_name and _parts[1].strip():
                table_name = _parts[1].strip().split("|", 1)[0].strip()
        # Preserve existing GeoPackage tables when exporting named tables unless caller
        # explicitly asks to overwrite the whole file (append=False).
        if "append" in params and params["append"] is not None:
            append = bool(params["append"])
        else:
            append = bool(table_name)
        code = f"""
import os
from qgis.core import QgsProject, QgsVectorFileWriter, QgsVectorLayer
layer = next((l for l in QgsProject.instance().mapLayers().values() if l.name() == {repr(layer_name)} or l.id() == {repr(layer_name)}), None)
if layer is None:
    raise ValueError("Layer not found.")
out_path = {repr(output_path)}
if not os.path.isabs(out_path) and project_dir:
    out_path = os.path.abspath(os.path.join(project_dir, out_path))
os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
_drv_raw = str({repr(driver)} or "").strip()
_drv_low = _drv_raw.lower()
_ext_low = os.path.splitext(out_path)[1].lower()
if _drv_low in ("geopackage", "gpkg") or (not _drv_raw and _ext_low == ".gpkg") or _ext_low == ".gpkg":
    _ogr_driver = "GPKG"
elif _drv_low == "geojson" or _ext_low == ".geojson":
    _ogr_driver = "GeoJSON"
elif _drv_low in ("shapefile", "shp", "esri shapefile") or _ext_low == ".shp":
    _ogr_driver = "ESRI Shapefile"
else:
    _ogr_driver = _drv_raw or "GPKG"
if not isinstance(layer, QgsVectorLayer):
    raise ValueError(f"export_layer currently supports vector layers; got '{{type(layer).__name__}}'.")
opts = QgsVectorFileWriter.SaveVectorOptions()
opts.driverName = _ogr_driver
opts.fileEncoding = "UTF-8"
_tbl_name = str({repr(table_name)} or layer.name()).strip()
opts.layerName = _tbl_name
if _ogr_driver == "GPKG" and os.path.isfile(out_path) and os.path.getsize(out_path) == 0:
    try:
        os.remove(out_path)
    except OSError:
        pass
if _ogr_driver == "GPKG" and {repr(append)} and os.path.isfile(out_path):
    opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
else:
    opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
if _ogr_driver == "GPKG":
    _src_path = str(layer.source() or "").split("|", 1)[0].strip()
    if (
        _src_path
        and not _src_path.lower().startswith(("/vsi", "http://", "https://", "memory:"))
        and os.path.realpath(_src_path) == os.path.realpath(out_path)
    ):
        from qgis.core import QgsFeatureRequest
        layer = layer.materialize(QgsFeatureRequest())
    # Drop any pre-existing 'fid' column so OGR/SQLite assigns fresh unique primary keys
    # (avoids UNIQUE constraint failed after native:multiparttosingleparts).
    _keep_idx = [i for i, f in enumerate(layer.fields()) if f.name().lower() != "fid"]
    if len(_keep_idx) < len(layer.fields()):
        opts.attributes = _keep_idx
err, err_msg, new_file, new_layer = QgsVectorFileWriter.writeAsVectorFormatV3(
    layer, out_path, QgsProject.instance().transformContext(), opts
)
if err != QgsVectorFileWriter.WriterError.NoError:
    raise RuntimeError(f"Failed to export '{{layer.name()}}' to '{{out_path}}': {{err_msg or err}}")
result = f"Exported to {{new_file or out_path}} (layer='{{_tbl_name}}')"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_remove_layer(self, params: dict) -> str:
        layer_name = params["layer_name"]
        force = bool(params.get("force", False))
        code = f"""
from qgis.core import QgsProject
from aery_plugin.gis_guards import retire_layer_safely
_target = {repr(str(layer_name or "").strip())}
_proj = QgsProject.instance()
_layers = list(_proj.mapLayers().values())
layer = next((l for l in _layers if l.id() == _target), None)
if layer is None:
    layer = next((l for l in _layers if l.name() == _target), None)
if layer is None:
    _tl = _target.lower()
    layer = next((l for l in _layers if l.name().lower() == _tl), None)
if layer is None:
    raise ValueError(f"Layer not found: {{_target}}")
_removed_name = layer.name()
_removed_source = str(layer.source() or "")
_ok, _msg = retire_layer_safely(_proj, layer.id(), force={force!r})
if not _ok:
    raise ValueError(_msg)
if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
    iface.mapCanvas().refresh()
result = f"Removed layer '{{_removed_name}}' from project (source file on disk untouched: {{_removed_source}})."
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_reorder_layers(self, params: dict) -> str:
        layer_name = str(params.get("layer_name") or "").strip()
        direction = str(params.get("direction") or "auto").strip().lower()
        order = params.get("order") or []
        code = f"""
from qgis.core import QgsProject
from aery_plugin.geospatial_tools import _layer_cartographic_rank, _move_layer_tree_node, auto_order_layers
project = QgsProject.instance()
root = project.layerTreeRoot()
try:
    root.setHasCustomLayerOrder(False)
except Exception:
    pass
_order = {repr(list(order) if isinstance(order, (list, tuple)) else [])}
_layer_name = {repr(layer_name)}
_direction = {repr(direction)}
_inverted_note = ""
if _order:
    layers = list(project.mapLayers().values())
    resolved_hits = []
    seen_ids = set()
    for target in _order:
        t = str(target or '').strip()
        if not t:
            continue
        hit = next((l for l in layers if l.name() == t or l.id() == t), None)
        if hit is None:
            tl = t.lower()
            hit = next((l for l in layers if l.name().lower() == tl), None)
        if hit is None:
            tl = t.lower()
            hit = next((l for l in layers if tl in l.name().lower()), None)
        if hit is None or hit.id() in seen_ids:
            continue
        seen_ids.add(hit.id())
        resolved_hits.append(hit)
    if (
        len(resolved_hits) >= 2
        and _layer_cartographic_rank(resolved_hits[0]) >= 4
        and _layer_cartographic_rank(resolved_hits[-1]) <= 2
    ):
        resolved_hits.reverse()
        _inverted_note = " (auto-reversed bottom-to-top order so vectors stay above rasters)"
    # Lift any point/line layers listed below an opaque filled polygon so they remain visible
    from qgis.core import Qgis as _Qgis, QgsVectorLayer as _QgsVec
    from aery_plugin.gis_guards import layer_cover_report, layer_paints_fill
    def _is_opaque_polygon(_lyr):
        return layer_paints_fill(_lyr)
    def _is_point_or_line(_lyr):
        return isinstance(_lyr, _QgsVec) and _lyr.geometryType() in (_Qgis.GeometryType.Point, _Qgis.GeometryType.Line)
    _first_opq = next((idx for idx, l in enumerate(resolved_hits) if _is_opaque_polygon(l)), None)
    if _first_opq is not None:
        _buried_pl = [l for l in resolved_hits[_first_opq + 1:] if _is_point_or_line(l)]
        if _buried_pl:
            _buried_ids = {{l.id() for l in _buried_pl}}
            resolved_hits = (
                resolved_hits[:_first_opq]
                + _buried_pl
                + [l for l in resolved_hits[_first_opq:] if l.id() not in _buried_ids]
            )
            _inverted_note += " (lifted points/lines above opaque polygons so they stay visible)"
    pos = 0
    for hit in resolved_hits:
        node = root.findLayer(hit.id())
        if node is None:
            continue
        parent = node.parent()
        if parent is root:
            _move_layer_tree_node(root, node, pos)
            pos += 1
    # Never leave unlisted non-basemap layers buried underneath an opaque XYZ/WMS basemap
    def _is_basemap_node(n):
        lyr = n.layer() if hasattr(n, "layer") else None
        return lyr is not None and _layer_cartographic_rank(lyr) >= 5
    children_now = list(root.children())
    first_bm_idx = next((idx for idx, n in enumerate(children_now) if _is_basemap_node(n)), None)
    if first_bm_idx is not None:
        trapped = [n for n in children_now[first_bm_idx + 1:] if not _is_basemap_node(n)]
        for offset, tnode in enumerate(trapped):
            _move_layer_tree_node(root, tnode, first_bm_idx + offset)
elif _direction == 'auto' or not _layer_name:
    auto_order_layers(iface=None)
else:
    layers = list(project.mapLayers().values())
    layer = next((l for l in layers if l.name() == _layer_name or l.id() == _layer_name), None)
    if layer is None:
        ql = _layer_name.lower()
        layer = next((l for l in layers if l.name().lower() == ql), None)
    if layer is None:
        ql = _layer_name.lower()
        layer = next((l for l in layers if ql in l.name().lower()), None)
    if layer is None:
        raise ValueError(f"Layer '{{_layer_name}}' not found. Available: {{[l.name() for l in layers]}}")
    node = root.findLayer(layer.id())
    if node is None:
        raise ValueError("Layer node not found in tree.")
    parent = node.parent()
    idx = parent.children().index(node)
    if _direction == "up" and idx > 0:
        _move_layer_tree_node(parent, node, idx - 1)
    elif _direction == "down" and idx < len(parent.children()) - 1:
        _move_layer_tree_node(parent, node, idx + 1)
    elif _direction == "top":
        _move_layer_tree_node(parent, node, 0)
    elif _direction == "bottom":
        _move_layer_tree_node(parent, node, len(parent.children()) - 1)
    else:
        if _direction not in ("up", "down", "top", "bottom"):
            raise ValueError(f"Unknown direction: '{{_direction}}'")
if iface is not None and hasattr(iface, 'mapCanvas') and iface.mapCanvas() is not None:
    iface.mapCanvas().refresh()
final_names = [c.name() for c in root.children()]
_hidden_notes = []
try:
    from aery_plugin.gis_guards import layer_cover_report as _lcr
    for _cn in root.children():
        _cl = _cn.layer() if hasattr(_cn, "layer") else None
        if _cl is None or not _cn.isVisible():
            continue
        _rep = _lcr(_cl, root=root)
        if _rep.get("hidden_by"):
            _hidden_notes.append(f"{{_cl.name()}} (below {{_rep['hidden_by']}})")
except Exception:
    pass
_hidden_suffix = (
    f" | Overlapping opaque layers: {{', '.join(_hidden_notes)}} — fix with "
    "set_layer_style(opacity=0.45..0.65 or blend_mode='multiply'), do NOT turn off "
    "requested analysis/GEE/Hillshade layers."
) if _hidden_notes else ""
result = f"Layer order (top -> bottom): {{final_names}}{{_inverted_note}}{{_hidden_suffix}}"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_run_processing_algorithm(self, params: dict) -> str:
        algorithm = params["algorithm"]
        alg_params = params.get("parameters", {})
        out_of_process = params.get("out_of_process", False)
        qgis_proc = None
        if out_of_process:
            import platform
            import shutil
            qgis_proc = shutil.which("qgis_process")
            if not qgis_proc and platform.system() == "Darwin":
                p = "/Applications/QGIS.app/Contents/MacOS/bin/qgis_process"
                if os.path.exists(p):
                    qgis_proc = p
            elif not qgis_proc and platform.system() == "Windows":
                for p in (
                    r"C:\OSGeo4W\bin\qgis_process.bat",
                    r"C:\OSGeo4W64\bin\qgis_process.bat",
                    r"C:\Program Files\QGIS\bin\qgis_process.bat",
                ):
                    if os.path.exists(p):
                        qgis_proc = p
                        break

        if out_of_process and qgis_proc:
            resolve_code = f"""
from qgis.core import QgsProject
resolved, is_memory = {{}}, False
for k, v in {repr(alg_params)}.items():
    if isinstance(v, str):
        hit = next((l for l in QgsProject.instance().mapLayers().values() if l.name() == v or l.id() == v), None)
        if hit:
            if hit.providerType() == 'memory':
                is_memory = True
            resolved[k] = hit.source()
        else:
            resolved[k] = v
    else:
        resolved[k] = v
result = {{"resolved": resolved, "is_memory": is_memory}}
"""
            try:
                resolve_data = json.loads(await self._execute_qgis_code({"code": resolve_code}))
            except Exception:
                resolve_data = {"is_memory": True, "resolved": alg_params}
            if not resolve_data.get("is_memory", False):
                cmd = [qgis_proc, "run", algorithm] + [
                    f"--{k}={v}" for k, v in resolve_data.get("resolved", {}).items() if v is not None
                ]
                try:
                    import subprocess
                    proc = await asyncio.to_thread(
                        subprocess.Popen, cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                    )
                    stdout, stderr = await asyncio.to_thread(proc.communicate)
                    if proc.returncode == 0:
                        return f"Out-of-process algorithm execution complete:\n{stdout}"
                    raise RuntimeError(f"qgis_process failed ({proc.returncode}):\n{stderr}\n{stdout}")
                except Exception as e:
                    logger.warning("Out-of-process execution failed: %s; falling back to in-process.", e)

        code = f"""
import os, re, tempfile, time
import processing
from qgis.core import QgsApplication, QgsProcessingParameterRasterDestination, QgsProject, QgsVectorLayer, QgsRasterLayer
_alg_id = {repr(algorithm)}
resolved = {{}}
for k, v in {repr(alg_params)}.items():
    if isinstance(v, str):
        resolved[k] = next((l for l in QgsProject.instance().mapLayers().values() if l.name() == v or l.id() == v), v)
    else:
        resolved[k] = v

# 1) Guard: reject live XYZ/WMS tile streams (e.g. GEE layers) passed into gdal:* algorithms.
_inp = resolved.get('INPUT')
if _alg_id.startswith('gdal:') and isinstance(_inp, QgsRasterLayer) and _inp.providerType() == 'wms':
    raise RuntimeError(
        f"Layer '{{_inp.name()}}' is a live XYZ/WMS tile stream (provider='wms'), not a local GDAL raster. "
        "If it came from Google Earth Engine, clip it natively on GEE servers with "
        "run_gee_script(..., clip_layer=...) using image.clip(roi)."
    )

# 2) Guard: auto-reproject mismatched MASK vector CRS for gdal:cliprasterbymasklayer.
if _alg_id == 'gdal:cliprasterbymasklayer':
    _msk = resolved.get('MASK')
    if (
        isinstance(_inp, QgsRasterLayer)
        and isinstance(_msk, QgsVectorLayer)
        and _inp.crs().isValid()
        and _msk.crs().isValid()
        and _inp.crs() != _msk.crs()
    ):
        _reproj_out = os.path.join(tempfile.gettempdir(), f"aery_reproj_mask_{{int(time.time() * 1000)}}.gpkg")
        _reproj = processing.run(
            'native:reprojectlayer',
            {{'INPUT': _msk, 'TARGET_CRS': _inp.crs(), 'OUTPUT': _reproj_out}},
        )['OUTPUT']
        resolved['MASK'] = _reproj

# 3) Guard: GDAL raster destination algorithms require a real file path (.tif), not memory:/TEMPORARY_OUTPUT.
_is_gdal_raster_out = (_alg_id == 'gdal:cliprasterbymasklayer')
if _alg_id.startswith('gdal:') and not _is_gdal_raster_out:
    try:
        _alg_obj = QgsApplication.processingRegistry().algorithmById(_alg_id)
        if _alg_obj is not None:
            _out_def = _alg_obj.parameterDefinition('OUTPUT')
            if isinstance(_out_def, QgsProcessingParameterRasterDestination):
                _is_gdal_raster_out = True
    except Exception:
        pass

if _is_gdal_raster_out:
    _out_val = resolved.get('OUTPUT')
    _out_str = str(_out_val).strip() if _out_val is not None else ''
    _bad_out = (
        not _out_str
        or _out_str.upper() == 'TEMPORARY_OUTPUT'
        or _out_str.lower().startswith('memory:')
        or not _out_str.lower().endswith(('.tif', '.tiff', '.img', '.vrt', '.gpkg'))
    )
    if _bad_out:
        _proj_file = QgsProject.instance().fileName()
        _out_dir = os.path.join(os.path.dirname(_proj_file), 'outputs') if _proj_file else tempfile.gettempdir()
        os.makedirs(_out_dir, exist_ok=True)
        _slug = re.sub(r'[^a-zA-Z0-9_-]+', '_', _alg_id.split(':')[-1]).strip('_') or 'gdal_out'
        resolved['OUTPUT'] = os.path.join(_out_dir, f"{{_slug}}_{{int(time.time() * 1000)}}.tif")

_nodata_notes = []
try:
    from aery_plugin.processing_hardening import ensure_raster_nodata_sentinel
    resolved, _nodata_notes = ensure_raster_nodata_sentinel(_alg_id, resolved)
except Exception:
    _nodata_notes = []

from contextlib import nullcontext as _nullcontext
try:
    from aery_plugin.processing_hardening import skip_invalid_geometries as _skip_inv
except Exception:
    _skip_inv = _nullcontext

with _skip_inv():
    res = processing.run(_alg_id, resolved)
_alg_low = _alg_id.lower()
_inp_obj = resolved.get('INPUT')
_hs_src_name = _inp_obj.name() if hasattr(_inp_obj, 'name') and callable(_inp_obj.name) else str(_inp_obj or '')
_added_rasters = []
_added_vectors = []
out = {{}}
for k, v in res.items():
    if hasattr(v, 'id'):
        try:
            if (isinstance(v, (QgsVectorLayer, QgsRasterLayer)) or hasattr(v, 'dataProvider')) and v.isValid():
                if _alg_low in ('gdal:hillshade', 'native:hillshade') and isinstance(v, QgsRasterLayer):
                    v.setCustomProperty('aery/hillshade_of', _hs_src_name or 'DEM')
                if QgsProject.instance().mapLayer(v.id()) is None:
                    QgsProject.instance().addMapLayer(v)
                if isinstance(v, QgsRasterLayer):
                    _added_rasters.append(v)
                elif isinstance(v, QgsVectorLayer):
                    _added_vectors.append(v)
        except Exception:
            pass
        out[k] = v.id()
    elif isinstance(v, str) and os.path.isfile(v) and v.lower().endswith(('.tif', '.tiff', '.img', '.vrt')):
        _existing = next((l for l in QgsProject.instance().mapLayers().values() if l.source() == v), None)
        if _existing is not None:
            if _alg_low in ('gdal:hillshade', 'native:hillshade') and isinstance(_existing, QgsRasterLayer):
                _existing.setCustomProperty('aery/hillshade_of', _hs_src_name or 'DEM')
            out[k] = {{'path': v, 'layer_name': _existing.name(), 'layer_id': _existing.id()}}
        else:
            _lname = os.path.splitext(os.path.basename(v))[0]
            _rl = QgsRasterLayer(v, _lname, 'gdal')
            if _rl.isValid():
                if _alg_low in ('gdal:hillshade', 'native:hillshade'):
                    _rl.setCustomProperty('aery/hillshade_of', _hs_src_name or 'DEM')
                QgsProject.instance().addMapLayer(_rl)
                _added_rasters.append(_rl)
                out[k] = {{'path': v, 'layer_name': _rl.name(), 'layer_id': _rl.id()}}
            else:
                out[k] = v
    else:
        out[k] = str(v)
try:
    from aery_plugin.geospatial_tools import auto_order_layers
    auto_order_layers(iface=None)
except Exception:
    pass
_auto_outlined = []
try:
    from aery_plugin.gis_guards import outline_filled_polygons_over_raster
    for _rl_out in _added_rasters:
        _auto_outlined.extend(outline_filled_polygons_over_raster(_rl_out))
except Exception:
    pass
_post_checks = None
try:
    import json as _json
    from aery_plugin.gis_guards import verify_processing_postconditions
    from aery_plugin.context_utils import compute_layer_ground_metrics
    _post_checks = verify_processing_postconditions(_alg_id, resolved, res)
    if _auto_outlined:
        _post_checks = dict(_post_checks or {{}})
        _post_checks['auto_outlined_polygons'] = _auto_outlined
    if _nodata_notes:
        _post_checks = dict(_post_checks or {{}})
        _post_checks['nodata_guard_notes'] = _nodata_notes
    _v_metrics = []
    for _vl_out in _added_vectors[:4]:
        _gm = compute_layer_ground_metrics(_vl_out)
        if _gm.get('area_km2', 0.0) > 0.0 or _gm.get('length_km', 0.0) > 0.0:
            _v_metrics.append(_gm)
    if _v_metrics:
        _post_checks = dict(_post_checks or {{}})
        _post_checks['layer_metrics'] = _v_metrics
    if isinstance(_post_checks, dict):
        _fi = _post_checks.get('features_in')
        _fo = _post_checks.get('features_out')
        if ((_fi is not None and _fi > 0 and _fo == 0) or _post_checks.get('invalid_geometries')):
            _post_checks['status'] = 'ambiguous'
except Exception:
    _post_checks = None
try:
    if hasattr(QgsProject.instance(), 'refreshEmbeddedLayers'):
        QgsProject.instance().refreshEmbeddedLayers()
except Exception:
    pass
try:
    if iface is not None and hasattr(iface, 'mapCanvas') and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()
except Exception:
    pass
result = f"Algorithm execution complete: {{out}}"
if _post_checks:
    import json as _json
    result += f"\\nPost-run checks: {{_json.dumps(_post_checks)}}"
"""
        result = await self._execute_qgis_code({"code": code})
        try:
            from aery_plugin.processing_discovery import get_algorithm_manual
            manual = get_algorithm_manual(algorithm, max_chars=600)
            if manual:
                parts = [result]
                if manual.get("short_help"):
                    parts.append(f"Manual: {manual['short_help']}")
                if manual.get("help_url"):
                    parts.append(f"Manual docs URL: {manual['help_url']}")
                result = "\n".join(parts)
        except Exception:
            pass
        return result
