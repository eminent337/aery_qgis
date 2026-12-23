"""Tool definitions for the Aery QGIS agent.

Each tool is a dict with name, description, parameters (JSON Schema),
and an execute function that takes params and returns a result.
"""

import asyncio
import json
import os
import re
import uuid
from typing import Any, Callable, Optional
from aery_plugin.logger import logger
from aery_plugin.risk_rules import HIGH_RISK_CATEGORIES, classify_code_risks

# Default number of LLM turns a sub-agent may take per task before it is
# stopped with "Sub-agent reached maximum turns." Shared by the subagent and
# process_workflow tool schemas and their execute paths.
DEFAULT_SUBAGENT_MAX_TURNS = 6


# Tools that are always destructive regardless of their arguments; these
# always require approval in default mode.
ALWAYS_DESTRUCTIVE_TOOLS = frozenset({
    "remove_layer",
    "run_shell",
    "run_python_script",
    "pip_install",
})

# Full working QGIS + EO toolset (37 tools; legacy unsafe/meta bloat stays excluded).
CURATED_QGIS_TOOLS = frozenset({
    # Inspection (5)
    "get_project_context",
    "get_layer_schema",
    "capture_canvas",
    "inspect_image",
    "read_image",
    # Navigation (5)
    "zoom_to_layer",
    "zoom_to_place",
    "set_map_extent",
    "pan_to",
    "refresh_canvas",
    # Layers, Boundaries & Cartography (13)
    "load_basemap",
    "fetch_place_boundary",
    "load_layer",
    "remove_layer",
    "toggle_layer_visibility",
    "set_layer_style",
    "export_layer",
    "multi_map_layout",
    "save_map_theme",
    "load_map_theme",
    "list_map_themes",
    "export_webmap",
    "georeference_image",
    # Processing (ALL 300+ native/GDAL/GRASS/SAGA algorithms) & Code (6)
    "discover_qgis_algorithms",
    "get_algorithm_parameters",
    "validate_algorithm_run",
    "run_processing_algorithm",
    "chain_processing_algorithms",
    "run_qgis_code",
    # Earth Observation & Research (8)
    "search_sentinel1_live_scenes",
    "search_sentinel2_recent_scenes",
    "compute_satellite_swath_footprint",
    "convert_geodetic_height",
    "search_stac",
    "load_cog_layer",
    "web_search",
    "web_fetch",
})

# Tools that never mutate project data or execute code. In "plan" mode only
# these are permitted; every other tool (including dynamic/custom tools) is
# denied. Keep this list synced with registered read-only tools in tools.py.
READ_ONLY_TOOLS = frozenset({
    "get_project_context",
    "present_plan",
    "get_layer_schema",
    "capture_canvas",
    "read_image",
    "inspect_image",
    "web_search",
    "web_fetch",
    "search_stac",
    "search_sentinel1_live_scenes",
    "search_sentinel2_recent_scenes",
    "compute_satellite_swath_footprint",
    "convert_geodetic_height",
    "fetch_place_boundary",
    "discover_qgis_algorithms",
    "validate_algorithm_run",
    "get_algorithm_parameters",
    "resolve_algorithm_param",
    "summarize_processing_result",
    "query_provenance",
    "query_tool_chain",
    "query_graph",
    "query_spatial_relationships",
    "list_map_themes",
    "list_custom_tools",
    "zoom_to_layer",
    "set_map_extent",
    "pan_to",
    "zoom_to_place",
    "refresh_canvas",
})

# Scoped specialist sub-agents: each profile narrows the tool surface to its
# domain and supplies a focused system prompt. "general" keeps the full set.
SUBAGENT_SPECIALISTS = {
    "general": {
        "prompt": "",
        "tools": None,
    },
    "research": {
        "prompt": (
            "You are a read-only geospatial research specialist. Use project "
            "inspection, web search/fetch, STAC catalog search, and processing "
            "discovery tools to gather facts, data sources, CRS details, and "
            "candidate datasets. Do not execute code or mutate the project; "
            "report concise findings with source URLs and caveats."
        ),
        "tools": frozenset({
            "get_project_context", "get_layer_schema", "web_search", "web_fetch",
            "search_stac", "discover_qgis_algorithms", "get_algorithm_parameters",
            "resolve_algorithm_param", "validate_algorithm_run",
            "summarize_processing_result", "query_provenance", "query_tool_chain",
            "query_graph", "query_spatial_relationships", "list_map_themes",
            "list_custom_tools", "read_image", "inspect_image", "capture_canvas",
        }),
    },
    "processing": {
        "prompt": (
            "You are a QGIS Processing specialist. Discover algorithms, resolve "
            "or validate parameters before running, chain steps when needed, "
            "and verify every output layer (feature count, extent, validity). "
            "Report exact algorithm IDs, parameters, and output layer names."
        ),
        "tools": frozenset({
            "get_project_context", "get_layer_schema", "discover_qgis_algorithms",
            "get_algorithm_parameters", "resolve_algorithm_param",
            "validate_algorithm_run", "run_qgis_algorithms_by_id",
            "chain_processing_algorithms", "summarize_processing_result",
            "run_qgis_code", "capture_canvas", "load_layer", "export_layer",
            "set_layer_style", "remove_layer",
        }),
    },
    "eoi": {
        "prompt": (
            "You are an Earth-observation imagery specialist. Search STAC "
            "catalogs, load COGs, GEE tile layers, or local rasters, inspect "
            "bands and imagery, and compute indices or rasters when requested. "
            "State data source, collection, date range, and band assumptions; "
            "never claim synthetic or demo imagery is real acquisition data."
        ),
        "tools": frozenset({
            "get_project_context", "get_layer_schema", "search_stac",
            "load_gee_tile_layer", "load_cog_layer", "load_layer", "read_image",
            "inspect_image", "capture_canvas", "run_qgis_code",
            "run_qgis_algorithms_by_id", "export_layer", "set_layer_style",
        }),
    },
    "layout": {
        "prompt": (
            "You are a cartography and map-output specialist. Arrange the map "
            "view, basemaps, layer visibility and styling, layouts, and exports "
            "(images/PDF/GeoJSON/WebMap) or GeoServer publishing. Capture the "
            "canvas to verify visual output before reporting success."
        ),
        "tools": frozenset({
            "get_project_context", "multi_map_layout", "export_webmap",
            "export_layer", "publish_geoserver", "list_map_themes",
            "load_map_theme", "save_map_theme", "set_layer_style",
            "toggle_layer_visibility", "zoom_to_layer", "zoom_to_place",
            "set_map_extent", "pan_to", "refresh_canvas", "capture_canvas",
            "load_basemap", "load_layer",
        }),
    },
}

PERMISSION_MODES = {"default", "acceptEdits", "bypassPermissions", "plan", "dontAsk"}

# Curated XYZ tile basemaps the assistant can add by name (mirrors GeoLibre's
# NAMED_TILE_BASEMAPS registry). Undocumented/private endpoints (e.g. Google
# mt*.google.com) are intentionally excluded. Add by raw HTTPS XYZ URL is also
# supported through load_basemap.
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
    "carto-dark": {
        "label": "CARTO Dark Matter",
        "url": "https://a.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png",
        "attribution": "© CARTO, © OpenStreetMap contributors",
    },
}

# GeoLibre-style fuzzy matcher: exact id, exact label, substring, then token-subset.
def resolve_basemap(reference: str) -> dict | None:
    """Resolve a basemap name/id/url to a registry entry dict.

    Accepts a known name/id (e.g. 'osm', 'esri imagery'), or a raw
    HTTPS XYZ tile URL template. Returns None when nothing matches.
    """
    target = (reference or "").strip().lower()
    if not target:
        return None
    if target.startswith("https://"):
        return {
            "label": reference.strip().split("/")[-1] or "Basemap",
            "url": reference.strip(),
            "attribution": "",
        }
    # exact id
    if target in BASEMAP_REGISTRY:
        return BASEMAP_REGISTRY[target]
    # exact label
    for entry in BASEMAP_REGISTRY.values():
        if entry["label"].lower() == target:
            return entry
    # substring on label
    for entry in BASEMAP_REGISTRY.values():
        if target in entry["label"].lower():
            return entry
    # token-subset match
    query_tokens = [t for t in re.split(r"[^a-z0-9]+", target) if t]
    if query_tokens:
        for entry in BASEMAP_REGISTRY.values():
            haystack = re.split(r"[^a-z0-9]+", f"{entry['label']}".lower())
            if all(tok in haystack for tok in query_tokens):
                return entry
    return None


class HookRegistry:
    def __init__(self):
        self._hooks: dict[str, list[Callable]] = {
            "PreToolUse": [],
            "PostToolUse": [],
            "PostToolUseFailure": [],
        }

    def register(self, event: str, fn: Callable):
        self._hooks[event].append(fn)

    async def emit(self, event: str, **kwargs):
        for fn in self._hooks.get(event, []):
            await fn(**kwargs)


def _extract_chat_text(resp: dict) -> str:
    """Extract the assistant text from any provider's one-shot chat response.

    Handles the OpenAI-completions shape used by the Aery gateway
    (``choices[0].message.content``) as well as Anthropic
    (``content[0].text``) and Gemini (``candidates[0].content.parts[0].text``).
    """
    if not isinstance(resp, dict):
        return ""
    try:
        choices = resp.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                return content
        content = resp.get("content")
        if isinstance(content, list) and content:
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        return text
        candidates = resp.get("candidates")
        if isinstance(candidates, list) and candidates:
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            for part in parts:
                if isinstance(part, dict):
                    text = part.get("text")
                    if isinstance(text, str):
                        return text
        if isinstance(content, str):
            return content
    except Exception:
        return ""
    return ""


class ToolRegistry:
    """Registry of tools available to the agent."""

    def __init__(self, executor, iface=None, agent=None):
        self.executor = executor
        self.iface = iface
        self._agent = agent
        self._tools: dict[str, dict] = {}
        self._custom_tools: dict[str, dict] = {}
        self._project_context_cache: Optional[str] = None
        self._project_context_dirty = True
        self.hooks = HookRegistry()
        self._permission_mode = "default"
        # Pull the PermissionManager from the agent if provided so that
        # check_permission can read per-session flags (e.g. code_approved).
        self._permissions = getattr(agent, "permissions", None) if agent is not None else None
        # Policy engine reference for RBAC evaluation
        self._policy_name = getattr(agent, "_policy_name", None) if agent is not None else None
        self._register_core_tools()
        self._register_eo_stac_tools()
        self._register_default_hooks()
        # Keep only the curated 24-tool surface active (matches Aerynel's lean design).
        self._tools = {k: v for k, v in self._tools.items() if k in CURATED_QGIS_TOOLS}
        self._initialized = True
    def _register_default_hooks(self):
        async def pre_validate(**kwargs):
            tool_name = kwargs.get("tool_name", "")
            params = kwargs.get("params", {})
            code = kwargs.get("code")
            validation_error = self.validate_params(tool_name, params)
            if validation_error:
                raise ValueError(validation_error)

        async def pre_permission(**kwargs):
            tool_name = kwargs.get("tool_name", "")
            params = kwargs.get("params", {})
            code = kwargs.get("code")
            perm = self.check_permission(tool_name, params, code)
            if perm["behavior"] == "deny":
                raise PermissionError(perm.get("message", "Permission denied"))
            kwargs["permission"] = perm

        async def post_record(**kwargs):
            pass

        self.hooks.register("PreToolUse", pre_validate)
        self.hooks.register("PreToolUse", pre_permission)
        self.hooks.register("PostToolUse", post_record)

    def _register_core_tools(self):
        self.register({
            "name": "run_qgis_code",
            "description": "Execute Python code inside QGIS. Full access to qgis.core, processing, iface, PyQt6. Store result in `result` variable.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python code to execute"},
                    "timeout": {"type": "integer", "description": "Execution timeout in seconds (default 300). Large remote-raster operations can exceed the default — constrain the extent instead of raising this when possible.", "default": 300},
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
                "properties": {
                    "layer_name": {"type": "string", "description": "Name or ID of the layer"},
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_get_layer_schema,
        })

        self.register({
            "name": "capture_canvas",
            "description": "Capture the live QGIS map canvas rendering as a high-resolution base64 PNG image so you can visually inspect, perceive, and verify map layers, satellite imagery, building footprints, and styling.",
            "parameters": {"type": "object", "properties": {}},
            "execute": self._execute_capture_canvas,
        })

        self.register({
            "name": "load_layer",
            "description": "Load any local vector, raster, or georeferenced image file directly into the QGIS Layers Panel and Map Canvas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or relative file path to the layer (.gpkg, .shp, .geojson, .tif, .img, .png, .jpg)"},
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
                                "pixel_x": {"type": "number", "description": "Pixel X column coordinate in the source image"},
                                "pixel_y": {"type": "number", "description": "Pixel Y row coordinate in the source image"},
                                "map_x": {"type": "number", "description": "Destination ground X coordinate (longitude or easting)"},
                                "map_y": {"type": "number", "description": "Destination ground Y coordinate (latitude or northing)"},
                            },
                            "required": ["pixel_x", "pixel_y", "map_x", "map_y"],
                        },
                        "description": "List of at least 3 Ground Control Points (GCPs)",
                    },
                    "target_crs": {"type": "string", "description": "Target Coordinate Reference System", "default": "EPSG:4326"},
                    "output_path": {"type": "string", "description": "Optional output GeoTIFF file path"},
                },
                "required": ["input_image_path", "gcps"],
            },
            "execute": self._execute_georeference_image,
        })



        self.register({
            "name": "read_image",
            "description": "Read any local image or raster file from disk (PNG, JPG, JPEG, GeoTIFF, WebP) and return its high-resolution image data directly for visual inspection, object counting, georeferencing analysis, or visual QA.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or relative path to the image or raster file on disk"},
                },
                "required": ["path"],
            },
            "execute": self._execute_read_image,
        })

        self.register({
            "name": "inspect_image",
            "description": "Inspect any local image or raster file and return a text description of its visual content. Runs a separate one-shot vision-model completion with the image attached and returns a plain-text description (never base64). Use this when the user asks you to view/describe/analyze an image but you cannot see its pixels directly in your context. Also useful for visual QA of renderings and screenshots.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or relative path to the image or raster file on disk"},
                    "question": {"type": "string", "description": "Optional question about the image; defaults to a full detailed description"},
                },
                "required": ["path"],
            },
            "execute": self._execute_inspect_image,
        })


        self.register({
            "name": "web_search",
            "description": "Search the web for GIS documentation, data portals, and spatial datasets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                },
                "required": ["query"],
            },
            "execute": self._execute_web_search,
        })

        self.register({
            "name": "web_fetch",
            "description": "Fetch and parse content from a URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to fetch"},
                },
                "required": ["url"],
            },
            "execute": self._execute_web_fetch,
        })

        self.register({
            "name": "run_qgis_algorithms_by_id",
            "description": "Run a QGIS processing algorithm by its ID and parameters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "algorithm_id": {"type": "string", "description": "The QGIS algorithm ID, e.g. native:buffer"},
                    "parameters": {"type": "object", "description": "Parameters for the algorithm"},
                },
                "required": ["algorithm_id"],
            },
            "execute": self._execute_run_qgis_algorithms_by_id,
        })

        self.register({
            "name": "subagent",
            "description": "Spawn a sub-agent to handle a specific subtask.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["single", "chain", "parallel"],
                        "description": "Execution mode",
                    },
                    "task": {"type": "string", "description": "The task description for single mode"},
                    "chain": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "task": {"type": "string", "description": "Task description"},
                                "specialist": {"type": "string", "description": "Optional per-step specialist"},
                            },
                            "required": ["task"],
                        },
                        "description": "Sequence of tasks for chain mode",
                    },
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "task": {"type": "string", "description": "Task description"},
                                "specialist": {"type": "string", "description": "Optional per-task specialist"},
                            },
                            "required": ["task"],
                        },
                        "description": "Parallel tasks for parallel mode",
                    },
                    "specialist": {
                        "type": "string",
                        "enum": sorted(SUBAGENT_SPECIALISTS),
                        "default": "general",
                        "description": (
                            "Optional scoped specialist: research (read-only "
                            "research), processing (QGIS algorithms), eoi "
                            "(satellite/STAC/COG/EE imagery), layout "
                            "(maps/layouts/export/publish), or general (all tools)."
                        ),
                    },
                    "max_turns": {"type": "integer", "description": "Maximum turns", "default": DEFAULT_SUBAGENT_MAX_TURNS},
                },
                "required": ["mode"],
            },
            "execute": self._execute_subagent,
        })

        self.register({
            "name": "present_plan",
            "description": (
                "Present an ordered execution plan to the user and wait for "
                "approval before doing state-changing work. Use for complex "
                "multi-step or risky geospatial tasks; include concrete steps."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short plan title"},
                    "summary": {"type": "string", "description": "One-sentence goal and approach"},
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered, concrete execution steps",
                    },
                    "assumptions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Assumptions the plan relies on",
                    },
                    "risks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Data loss or side-effect risks to flag",
                    },
                },
                "required": ["title", "steps"],
            },
            "execute": self._execute_present_plan,
        })

        self.register({
            "name": "process_workflow",
            "description": "Execute a workflow of processing algorithms to solve a complex task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "The processing task description"},
                    "max_turns": {"type": "integer", "description": "Maximum turns", "default": DEFAULT_SUBAGENT_MAX_TURNS},
                },
                "required": ["task"],
            },
            "execute": self._execute_process_workflow,
        })

        # run_shell tool - execute shell commands
        self.register({
            "name": "run_shell",
            "description": "Execute a shell command and return stdout/stderr. Use for GDAL CLI, ogr2ogr, tippecanoe, etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"},
                    "cwd": {"type": "string", "description": "Working directory (default: project directory)"},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (default: 120)", "default": 120},
                },
                "required": ["command"],
            },
            "execute": self._execute_run_shell,
        })

        # run_python_script tool - execute Python script files
        self.register({
            "name": "run_python_script",
            "description": "Execute a Python script file and return output. Use for running external Python scripts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Path to the Python script file"},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "Command line arguments for the script"},
                    "cwd": {"type": "string", "description": "Working directory (default: project directory)"},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (default: 120)", "default": 120},
                },
                "required": ["filepath"],
            },
            "execute": self._execute_run_python_script,
        })

        # search_stac tool - search satellite imagery catalogs
        self.register({
            "name": "search_stac",
            "description": "Search STAC satellite imagery catalogs (Microsoft Planetary Computer or Earth Search) by collection, bounding box, and datetime.",
            "parameters": {
                "type": "object",
                "properties": {
                    "collection": {"type": "string", "description": "STAC collection ID (e.g. 'sentinel-2-l2a', 'landsat-c2-l2')", "default": "sentinel-2-l2a"},
                    "bbox": {"type": "array", "items": {"type": "number"}, "description": "Bounding box [minx, miny, maxx, maxy] in EPSG:4326"},
                    "time_range": {"type": "string", "description": "ISO 8601 datetime or range (e.g. '2023-01-01/2023-12-31')"},
                    "max_items": {"type": "integer", "description": "Max scenes to return (default: 5)", "default": 5},
                    "endpoint": {"type": "string", "description": "STAC API endpoint URL", "default": "https://planetarycomputer.microsoft.com/api/stac/v1"},
                },
                "required": [],
            },
            "execute": self._execute_search_stac,
        })

        # load_cog_layer tool - stream Cloud-Optimized GeoTIFF into QGIS
        self.register({
            "name": "load_cog_layer",
            "description": "Load a remote Cloud-Optimized GeoTIFF (COG) directly into the QGIS map canvas using /vsicurl/ streaming. Works with Azure blob, AWS S3 and similar object-store URLs: GDAL is pre-configured to skip directory listings and the URL is preflighted, so failures report the actual reason (expired SAS token, 404, network) instead of failing silently.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Direct HTTP(S) URL to the COG GeoTIFF file. For Azure blob, use the blob URL (with SAS token if the container is private)."},
                    "layer_name": {"type": "string", "description": "Display name for the layer in QGIS", "default": "Satellite COG"},
                    "probe": {"type": "boolean", "description": "Preflight the URL with a 1-byte ranged GET before loading (default true). Set false to skip.", "default": True},
                },
                "required": ["url"],
            },
            "execute": self._execute_load_cog_layer,
        })

        # load_gee_tile_layer tool - instant XYZ tile streaming from Google Earth Engine
        self.register({
            "name": "load_gee_tile_layer",
            "description": "Stream an Earth Engine map layer directly into the QGIS map canvas via XYZ tile URL without downloading GeoTIFF files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mapid": {"type": "string", "description": "GEE map ID or tile URL template"},
                    "token": {"type": "string", "description": "Optional GEE access token", "default": ""},
                    "layer_name": {"type": "string", "description": "Display name for the layer", "default": "Earth Engine Layer"},
                },
                "required": ["mapid"],
            },
            "execute": self._execute_load_gee_tile_layer,
        })


        # pip_install tool - safely install Python packages in background
        self.register({
            "name": "pip_install",
            "description": "Install Python packages (such as geoai-py, leafmap, geemap) into the QGIS Python environment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "package": {"type": "string", "description": "Package name to install (e.g. 'geoai-py', 'geemap')"},
                    "upgrade": {"type": "boolean", "description": "Whether to upgrade the package", "default": False},
                },
                "required": ["package"],
            },
            "execute": self._execute_pip_install,
        })


        # Register geospatial tools (export_webmap, publish_geoserver, set_layer_style,
        # multi_map_layout, save_map_theme, load_map_theme, list_map_themes, refresh_canvas)
        self._register_geospatial_tools()

        # Register self-extension tools (AERY can register its own tools)
        self._register_self_extension_tools()
        # Register GeoLibre-inspired dedicated view/layer tools
        self._register_dedicated_tools()
        # Register processing discovery tools
        self._register_processing_discovery()
    def register(self, tool: dict):
        """Register a tool definition. Core tools in _always_include cannot be
        overwritten by dynamically-discovered tools (e.g. processing algorithms)."""
        name = tool["name"]
        if getattr(self, "_initialized", False) and name in self._tools and name in self._always_include:
            logger.debug(f"[Aery ToolRegistry] refusing to overwrite core tool '{name}'")
            return
        self._tools[name] = tool
    _always_include = {
        "run_qgis_code", "get_project_context", "capture_canvas",
        "zoom_to_layer", "set_map_extent", "pan_to", "zoom_to_place", "refresh_canvas",
        "toggle_layer_visibility", "set_layer_style", "export_layer",
        "remove_layer", "run_processing_algorithm",
        "web_search", "web_fetch", "run_qgis_algorithms_by_id",
        "subagent", "process_workflow", "get_layer_schema",
        "load_basemap", "search_sentinel1_live_scenes", "search_sentinel2_recent_scenes",
        "compute_satellite_swath_footprint", "convert_geodetic_height",
        "fetch_place_boundary",
    }
    _context_invalidating_tools = {
        "run_qgis_code", "run_processing_algorithm", "load_basemap",
        "add_layer", "remove_layer", "toggle_layer_visibility", "set_layer_style",
        "run_qgis_algorithms_by_id", "search_sentinel1_live_scenes",
        "search_sentinel2_recent_scenes", "compute_satellite_swath_footprint",
        "fetch_place_boundary",
    }
    def invalidate_project_context(self) -> None:
        """Mark the cached project snapshot stale after a project mutation."""
        self._project_context_dirty = True
    def retrieve_tools(self, query: str = "", tool_allowlist: list[str] = None) -> list[dict]:
        """Return tools relevant to the query, optionally filtered by tool_allowlist."""
        tools = self.list_tools()
        if tool_allowlist and len(tool_allowlist) > 0:
            allowed = set(tool_allowlist)
            tools = [t for t in tools if t["function"]["name"] in allowed]
        return tools
    def list_tools(self) -> list[dict]:
        """Return all registered tools as OpenAI-format tool definitions."""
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

    def validate_params(self, name: str, params: dict) -> Optional[str]:
        """Validate tool parameters against the tool's JSON Schema.
        Returns:
            Error message if validation fails, None if valid.
        """
        tool = self._tools.get(name)
        if not tool:
            return f"Unknown tool: {name}"
        schema = tool.get("parameters", {})
        if not schema:
            return None
        errors = []
        # Check required fields
        required = schema.get("required", [])
        for field in required:
            if field not in params:
                errors.append(f"Missing required parameter: '{field}'")
        # Parse cached layer names if available and context is clean
        cached_layers = set()
        perform_layer_check = not self._project_context_dirty and self._project_context_cache is not None
        if perform_layer_check:
            try:
                ctx = json.loads(self._project_context_cache)
                for lyr in ctx.get("layers", []):
                    if "name" in lyr:
                        cached_layers.add(lyr["name"])
                    if "id" in lyr:
                        cached_layers.add(lyr["id"])
            except Exception:
                pass
        # Check property types
        properties = schema.get("properties", {})
        for key, value in list(params.items()):
            prop_schema = properties.get(key, {})
            expected_type = prop_schema.get("type")
            if expected_type and value is not None:
                # Type Coercion for object/array passed as string
                if expected_type in ("object", "array") and isinstance(value, str):
                    try:
                        parsed_val = json.loads(value)
                        params[key] = parsed_val
                        value = parsed_val
                    except Exception:
                        pass
                type_map = {
                    "string": str,
                    "integer": int,
                    "number": (int, float),
                    "boolean": bool,
                    "array": (list, tuple),
                    "object": dict,
                }
                python_type = type_map.get(expected_type)
                if python_type and not isinstance(value, python_type):
                    err_msg = f"Parameter '{key}' expected type '{expected_type}', got '{type(value).__name__}'"
                    if expected_type in ("object", "array"):
                        err_msg += "\nHint: if this is a JSON list/object, pass it as a native list/dict"
                    errors.append(err_msg)
                # Check enum constraint
                if "enum" in prop_schema:
                    if value not in prop_schema["enum"]:
                        errors.append(f"Parameter '{key}' value '{value}' is not in allowed values: {prop_schema['enum']}")
                # Check range constraints (minimum/maximum)
                if isinstance(value, (int, float)):
                    if "minimum" in prop_schema:
                        if value < prop_schema["minimum"]:
                            errors.append(f"Parameter '{key}' value {value} is below minimum {prop_schema['minimum']}")
                    if "maximum" in prop_schema:
                        if value > prop_schema["maximum"]:
                            errors.append(f"Parameter '{key}' value {value} is above maximum {prop_schema['maximum']}")
                # Check pattern constraint
                if "pattern" in prop_schema and isinstance(value, str):
                    if not re.match(prop_schema["pattern"], value):
                        errors.append(f"Parameter '{key}' value does not match pattern {prop_schema['pattern']}")
                # Check format constraint (format == "crs")
                if "format" in prop_schema and prop_schema["format"] == "crs" and isinstance(value, str):
                    if not re.match(r"^epsg:\d+$", value, re.IGNORECASE):
                        errors.append(f"Parameter '{key}' is not a valid CRS format: {value}")
            # Check layer existence if applicable
            if perform_layer_check and isinstance(value, str) and key in ("layer_name", "layer_id", "layer"):
                if value not in cached_layers:
                    errors.append(f"Layer '{value}' not found in current project.")
        return "; ".join(errors) if errors else None

    def set_permission_mode(self, mode: str):
        if mode in PERMISSION_MODES:
            self._permission_mode = mode

    def _permission_manager(self):
        """Resolve the live PermissionManager (agent may attach it after init)."""
        permissions = getattr(self, "_permissions", None)
        if permissions is None:
            permissions = getattr(getattr(self, "_agent", None), "permissions", None)
        return permissions

    def check_permission(self, tool_name: str, params: dict, code: str = None) -> dict:
        mode = getattr(self, "_permission_mode", "default")
        if mode == "bypassPermissions":
            return {"behavior": "allow"}
        if mode == "dontAsk":
            return {"behavior": "deny", "message": "Tool execution blocked in dontAsk mode"}
        if mode == "plan":
            if tool_name in READ_ONLY_TOOLS:
                return {"behavior": "allow"}
            return {
                "behavior": "deny",
                "message": (
                    f"Plan mode is read-only: '{tool_name}' could change the project "
                    "or execute code."
                ),
            }
        # Evaluate PolicyEngine RBAC if profile has a policy
        if getattr(self, "_policy_name", None):
            try:
                from aery_plugin.policy import get_policy_engine, Decision
                result = get_policy_engine().evaluate_tool_access(tool_name, self._policy_name)
                if result.decision == Decision.DENY:
                    return {"behavior": "deny", "message": result.reason}
                if result.decision == Decision.ASK_APPROVAL:
                    return {
                        "behavior": "ask",
                        "tool_name": tool_name,
                        "description": f"Policy requires approval: {result.reason}",
                        "risk_level": "high",
                    }
            except Exception:
                pass  # fall through to existing permission logic
        # A plan step may already have been approved by the agent's per-step
        # gate; honour that one-shot approval so the user isn't prompted twice.
        permissions = self._permission_manager()
        if permissions is not None and hasattr(permissions, "consume_tool_approval"):
            if permissions.consume_tool_approval(tool_name):
                return {"behavior": "allow"}
        # acceptEdits auto-approves safe edits but never destructive tools or
        # destructive code — it is not a blanket bypass.
        if mode == "acceptEdits":
            destructive_code = (
                tool_name == "run_qgis_code" and bool(classify_code_risks(code or ""))
            )
            if tool_name not in ALWAYS_DESTRUCTIVE_TOOLS and not destructive_code:
                return {"behavior": "allow"}
        # Persistent Always Allow granted for this specific tool. For
        # run_qgis_code, only host shell execution still re-prompts so normal
        # QGIS code (including layer edits/removals) runs without friction.
        if (
            permissions is not None
            and hasattr(permissions, "is_tool_always_allowed")
            and permissions.is_tool_always_allowed(tool_name)
        ):
            if tool_name != "run_qgis_code":
                return {"behavior": "allow"}
            risks = classify_code_risks(code or "")
            if not any(r.get("category") == "shell_execution" for r in risks):
                return {"behavior": "allow"}
        if tool_name == "run_qgis_code":
            risks = classify_code_risks(code or "")
            is_destructive = bool(risks)
            # Even non-destructive code requires permission on first use unless
            # the session-wide code_approved flag is set.
            if not is_destructive:
                code_approved = getattr(permissions, "code_approved", False)
                if code_approved:
                    return {"behavior": "allow"}
                return {
                    "behavior": "ask",
                    "tool_name": tool_name,
                    "description": "Execute Python code in QGIS (first use this session)",
                    "risk_level": "medium",
                }
            risk_level = (
                "high"
                if any(r["category"] in HIGH_RISK_CATEGORIES for r in risks)
                else "medium"
            )
            return {
                "behavior": "ask",
                "tool_name": tool_name,
                "description": self._describe_qgis_code_risk(code or ""),
                "risk_level": risk_level,
            }
        if tool_name in ALWAYS_DESTRUCTIVE_TOOLS:
            return {
                "behavior": "ask",
                "tool_name": tool_name,
                "description": f"Run {tool_name}",
                "risk_level": "high",
            }
        return {"behavior": "allow"}

    def _describe_qgis_code_risk(self, code: str) -> str:
        actions = {
            "destructive_project_change": "remove layers, features, or attributes",
            "filesystem_delete": "delete files or directories from disk",
            "shell_execution": "execute shell commands on the host",
            "dynamic_code_execution": "dynamically evaluate or execute code",
        }
        risks = classify_code_risks(code)
        if risks:
            return "This may " + "; ".join(
                actions.get(r["category"], r["message"]) for r in risks
            )
        return "Execute Python code in QGIS"

    async def execute(self, name: str, params: dict, on_progress=None) -> Any:
        """Execute a tool by name with the given parameters."""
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

    async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
        code = params["code"]
        if params.get("dry_run"):
            preview = self._build_dry_run_preview(code)
            return json.dumps(preview)
        code = self._normalize_qgis4_code(code)
        # Run sync executor in thread pool to avoid blocking the event loop.
        # Forward on_progress so processing progress reaches the UI/agent loop.
        timeout = int(params.get("timeout", 300))
        try:
            result = await asyncio.to_thread(self.executor.execute, code, timeout, on_progress)
        except TimeoutError:
            raise RuntimeError(
                f"QGIS execution timed out after {timeout}s. For large remote "
                "rasters, constrain the region first (pass a TARGET_EXTENT or "
                "clip to an extent) and retry; for heavy vector geoprocessing, "
                "split the input or add a spatial filter before the operation."
            )
        if result.get("success"):
            r = result.get("result")
            return json.dumps(r, indent=2) if isinstance(r, dict) else str(r)
        raise RuntimeError(result.get("error", "Execution failed"))

    @staticmethod
    def _normalize_qgis4_code(code: str) -> str:
        """Rewrite known QGIS 3.x patterns to QGIS 4.0-safe equivalents.

        Only handles the two removed APIs that still appear in model-generated
        run_qgis_code blocks. Dedicated tools (load_basemap, etc.) already
        emit correct QGIS 4.0 code and do NOT need normalization.
        """
        if not code:
            return code
        lines = code.splitlines()
        out = []
        for line in lines:
            stripped = line.strip()
            # QGIS 4.0+: QgsMapCanvas.instance() was removed
            if "QgsMapCanvas.instance()" in stripped:
                line = line.replace("QgsMapCanvas.instance()", "iface.mapCanvas()")
            # QGIS 4.0+: QgsProject.instance().triggerRepaint() was removed
            if stripped.startswith("QgsProject.instance().triggerRepaint()"):
                line = "iface.mapCanvas().refresh()"
            out.append(line)
        return "\n".join(out)

    def _build_dry_run_preview(self, code: str) -> dict:
        from aery_plugin.sandbox import check_ast
        lines = code.splitlines()
        line_count = len(lines)
        if line_count > 30:
            preview_str = "\n".join(lines[:30]) + "\n... [truncated]"
        else:
            preview_str = code
        risk_flags = []
        if any(d in code for d in ["removeMapLayer", "deleteFeatures", "os.remove", "shutil.rmtree"]):
            risk_flags.append("destructive")
        if "processing.run" in code:
            risk_flags.append("executes_algorithm")
        if any(c in code for c in ["mapCanvas", "refresh", "setExtent", "setCenter"]):
            risk_flags.append("modifies_canvas")
        try:
            sandbox_violations = check_ast(code)
        except Exception as e:
            sandbox_violations = [str(e)]
        if "destructive" in risk_flags or len(sandbox_violations) > 0:
            risk = "high"
        elif "executes_algorithm" in risk_flags:
            risk = "medium"
        else:
            risk = "low"
        return {
            "dry_run": True,
            "would_execute": False,
            "risk": risk,
            "risk_flags": risk_flags,
            "line_count": line_count,
            "preview": preview_str,
            "sandbox_violations": sandbox_violations,
        }
    def _build_processing_run_code(self, algorithm_id: str, parameters: dict) -> str:
        return f"""
import processing
from qgis.core import QgsProject
def layer_from_ref(name):
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    return name
alg_params = {repr(parameters)}
resolved = {{}}
for k, v in alg_params.items():
    if isinstance(v, str):
        resolved[k] = layer_from_ref(v)
    else:
        resolved[k] = v
res = processing.run({repr(algorithm_id)}, resolved)
out = {{}}
for k, v in res.items():
    if hasattr(v, 'id'):
        out[k] = v.id()
    else:
        out[k] = str(v)
result = f"Algorithm execution complete: {{out}}"
"""
    async def _execute_run_qgis_algorithms_by_id(self, params: dict) -> str:
        alg_id = params["algorithm_id"]
        alg_params = params.get("parameters", {})
        code = self._build_processing_run_code(alg_id, alg_params)
        return await self._execute_qgis_code({"code": code})
    async def _execute_subagent(self, params: dict) -> str:
        if not self._agent or not getattr(self._agent, "_client", None):
            return "Error: No active LLM client."
        mode = params.get("mode", "single")
        max_turns = params.get("max_turns", DEFAULT_SUBAGENT_MAX_TURNS)
        specialist = params.get("specialist", "general") or "general"
        if specialist not in SUBAGENT_SPECIALISTS:
            return f"Error: Unknown specialist '{specialist}'."
        if mode == "single":
            task = params.get("task", "")
            profile = SUBAGENT_SPECIALISTS[specialist]
            return await self._run_subagent_loop(
                task,
                max_turns,
                system_prompt=params.get("system") or (profile["prompt"] or None),
                specialist=specialist,
            )
        elif mode == "chain":
            chain = params.get("chain", [])
            previous = ""
            results = []
            for step in chain:
                task = step.get("task", "")
                if "{previous}" in task:
                    task = task.replace("{previous}", previous)
                step_specialist = step.get("specialist", specialist) or specialist
                if step_specialist not in SUBAGENT_SPECIALISTS:
                    return f"Error: Unknown specialist '{step_specialist}'."
                profile = SUBAGENT_SPECIALISTS[step_specialist]
                res = await self._run_subagent_loop(
                    task,
                    max_turns,
                    system_prompt=profile["prompt"] or None,
                    specialist=step_specialist,
                )
                previous = res
                results.append(res)
            return "\n".join(results)
        elif mode == "parallel":
            tasks = params.get("tasks", [])
            coros = []
            for t in tasks:
                task_specialist = t.get("specialist", specialist) or specialist
                if task_specialist not in SUBAGENT_SPECIALISTS:
                    return f"Error: Unknown specialist '{task_specialist}'."
                profile = SUBAGENT_SPECIALISTS[task_specialist]
                coros.append(self._run_subagent_loop(
                    t.get("task", ""),
                    max_turns,
                    system_prompt=profile["prompt"] or None,
                    specialist=task_specialist,
                ))
            results = await asyncio.gather(*coros)
            return "\n".join(results)
        else:
            return f"Error: Unknown mode '{mode}'"
    async def _execute_run_shell(self, params: dict) -> str:
        """Execute a shell command and return stdout/stderr."""
        import asyncio
        import shlex
        import os
        
        command = params.get("command", "")
        cwd = params.get("cwd", "")
        timeout = params.get("timeout", 120)
        
        if not command:
            return "Error: 'command' is required."
        
        if not cwd:
            # Use project directory if available
            if self._agent and self._agent._project_dir:
                cwd = self._agent._project_dir
            else:
                cwd = os.getcwd()
        
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            
            result = {
                "returncode": proc.returncode,
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"),
            }
            return json.dumps(result, indent=2)
        except asyncio.TimeoutError:
            return f"Error: Command timed out after {timeout} seconds"
        except Exception as e:
            return f"Error executing shell command: {e}"

    async def _execute_run_python_script(self, params: dict) -> str:
        """Execute a Python script file and return output."""
        import asyncio
        import os
        import sys
        
        filepath = params.get("filepath", "")
        args = params.get("args", [])
        cwd = params.get("cwd", "")
        timeout = params.get("timeout", 120)
        
        if not filepath:
            return "Error: 'filepath' is required."
        
        if not os.path.isabs(filepath):
            if self._agent and self._agent._project_dir:
                filepath = os.path.join(self._agent._project_dir, filepath)
            else:
                filepath = os.path.abspath(filepath)
        
        if not os.path.exists(filepath):
            return f"Error: Script file not found: {filepath}"
        
        if not cwd:
            cwd = os.path.dirname(filepath) or os.getcwd()
        
        # Build command
        cmd = [sys.executable, filepath] + args
        
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            
            result = {
                "returncode": proc.returncode,
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"),
            }
            return json.dumps(result, indent=2)
        except asyncio.TimeoutError:
            return f"Error: Script timed out after {timeout} seconds"
        except Exception as e:
            return f"Error executing Python script: {e}"

    async def _execute_present_plan(self, params: dict) -> str:
        title = str(params.get("title", "") or "").strip()
        summary = str(params.get("summary", "") or "").strip()
        raw_steps = params.get("steps") or []
        if isinstance(raw_steps, str):
            raw_steps = [raw_steps]
        steps = [str(s).strip() for s in raw_steps if str(s).strip()]
        if not title:
            return "Error: 'title' is required."
        if not steps:
            return "Error: 'steps' must contain at least one step."
        assumptions = params.get("assumptions") or []
        risks = params.get("risks") or []
        if isinstance(assumptions, str):
            assumptions = [assumptions]
        if isinstance(risks, str):
            risks = [risks]
        permissions = self._permission_manager()
        if permissions is None:
            return "Error: plan approval requires a permission manager."
        request_id = str(uuid.uuid4())
        permissions.register_plan_request(request_id)
        on_event = getattr(self, "_current_on_event", None)
        if on_event:
            try:
                on_event({
                    "type": "plan_proposed",
                    "request_id": request_id,
                    "title": title,
                    "summary": summary,
                    "steps": steps,
                    "assumptions": [str(a) for a in assumptions],
                    "risks": [str(r) for r in risks],
                })
            except Exception as e:
                logger.debug(f"plan event failed: {e}")
        from aery_plugin.agent_dispatcher import HEADLESS_PERMISSION_TIMEOUT
        decision = permissions.wait_for_plan(
            request_id,
            timeout=None if on_event else HEADLESS_PERMISSION_TIMEOUT,
        )
        if decision == "approve":
            message = "Plan approved by the user. Execute the steps in order."
        elif decision == "revise":
            message = (
                "The user requested changes to the plan. Ask what to revise or "
                "present an updated plan before executing."
            )
        else:
            message = "Plan denied or timed out. Do not execute the plan."
        return json.dumps({
            "decision": decision,
            "title": title,
            "steps": steps,
            "message": message,
        })

    async def _execute_process_workflow(self, params: dict) -> str:
        task = params.get("task", "")
        if not task:
            return "Error: 'task' is required."
        processing_prompt = (
            "You are a Processing Expert. Your job is to run QGIS processing algorithms.\n"
            "You can use tools like:\n"
            "- discover_qgis_algorithms\n"
            "- get_algorithm_parameters\n"
            "- resolve_algorithm_param\n"
            "- validate_algorithm_run\n"
            "- run_qgis_algorithms_by_id\n"
            "- chain_processing_algorithms\n"
            "- summarize_processing_result\n"
            "- run_qgis_code\n"
            "- capture_canvas\n"
            "\n"
            "Follow these WORKFLOW steps: Understand, Discover, Plan, Resolve, Execute, Verify, Report."
        )
        subagent_params = {
            "mode": "single",
            "task": task,
            "specialist": "processing",
            "system": processing_prompt,
            "max_turns": params.get("max_turns", DEFAULT_SUBAGENT_MAX_TURNS),
        }
        return await self._execute_subagent(subagent_params)
    _SUBAGENT_EXCLUDED_TOOLS = frozenset({
        "subagent", "execute_subagent", "run_spatial_subagent", "process_workflow",
        "present_plan",
    })

    async def _authorize_subagent_tool(
        self,
        tool_name: str,
        args: dict,
        code: Optional[str],
        on_event: Optional[Callable],
    ) -> Optional[str]:
        """Gate a sub-agent tool call through check_permission.

        Returns an error string when the call must be blocked, or None when it
        may proceed. Mirrors the dispatcher's approval flow (permission_request
        event + PermissionManager wait) so sub-agents can never bypass the UI
        approval gate.
        """
        perm = self.check_permission(tool_name, args, code)
        behavior = perm.get("behavior")
        if behavior == "deny":
            return f"Permission denied: {perm.get('message', 'blocked by policy')}"
        if behavior != "ask":
            return None
        permissions = self._permission_manager()
        if permissions is None:
            return (
                f"Permission denied — tool '{tool_name}' requires approval "
                "but no permission manager is available."
            )
        req_id = str(uuid.uuid4())
        permissions.register_request(req_id, tool_name=tool_name)
        if on_event:
            try:
                on_event({
                    "type": "permission_request",
                    "request_id": req_id,
                    "tool_name": tool_name,
                    "tool_use_id": "",
                    "input": args,
                    "description": perm.get("description", ""),
                    "risk_level": perm.get("risk_level", "medium"),
                    "uuid": str(uuid.uuid4()),
                    "session_id": getattr(self._agent, "_session_id", None),
                })
            except Exception as e:
                logger.debug(f"subagent permission event failed: {e}")
        from aery_plugin.agent_dispatcher import HEADLESS_PERMISSION_TIMEOUT
        approved = permissions.wait_for_approval(
            request_id=req_id,
            timeout=None if on_event else HEADLESS_PERMISSION_TIMEOUT,
        )
        if not approved:
            return f"Permission denied — tool '{tool_name}' not executed."
        if tool_name == "run_qgis_code":
            try:
                permissions.mark_code_approved()
            except Exception:
                pass
        return None

    async def _run_subagent_loop(
        self,
        task: str,
        max_turns: int,
        system_prompt: Optional[str] = None,
        specialist: str = "general",
    ) -> str:
        profile = SUBAGENT_SPECIALISTS.get(specialist, SUBAGENT_SPECIALISTS["general"])
        scope = profile["tools"]
        if system_prompt is None:
            system_prompt = (
                profile["prompt"]
                or "You are a helpful sub-agent assistant. Solve the user's task."
            )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": task},
        ]
        tools = []
        for t in self.list_tools():
            func = t.get("function", {})
            name = func.get("name", "")
            if name in self._SUBAGENT_EXCLUDED_TOOLS:
                continue
            if scope is not None and name not in scope:
                continue
            tools.append(t)
        # Sub-agent tool calls must surface approval prompts on the same event
        # channel as top-level calls (set by ToolDispatcher.execute_all).
        on_event = getattr(self, "_current_on_event", None)

        for turn in range(max_turns):
            # Yield to event loop to keep UI completely responsive
            try:
                from PyQt6.QtCore import QCoreApplication
                app = QCoreApplication.instance()
                if app:
                    app.processEvents()
            except Exception:
                pass
            await asyncio.sleep(0.01)

            response = await self._agent._client.chat(
                model=self._agent._model,
                messages=messages,
                tools=tools,
            )
            choices = response.get("choices", [])
            if not choices:
                return "Error: Empty LLM response."
            message = choices[0].get("message", {})
            messages.append(message)
            tool_calls = message.get("tool_calls", [])
            if not tool_calls:
                return message.get("content", "")

            for tool_call in tool_calls:
                func_data = tool_call.get("function", {})
                name = func_data.get("name", "")
                args_str = func_data.get("arguments", "{}")
                try:
                    args = json.loads(args_str) if isinstance(args_str, str) else args_str
                except Exception:
                    args = {}

                # Yield events to keep UI lively
                try:
                    from PyQt6.QtCore import QCoreApplication
                    app = QCoreApplication.instance()
                    if app:
                        app.processEvents()
                except Exception:
                    pass
                await asyncio.sleep(0.01)

                if on_event:
                    try:
                        on_event({
                            "type": "subagent_tool_start",
                            "tool": name,
                            "params": args,
                            "specialist": specialist,
                        })
                    except Exception:
                        pass
                denial: Optional[str] = None
                try:
                    code = args.get("code", "") if name == "run_qgis_code" else None
                    denial = await self._authorize_subagent_tool(name, args, code, on_event)
                    if denial:
                        result = denial
                    else:
                        result = await self.execute(name, args)
                except Exception as e:
                    result = f"Error: {e}"
                if on_event:
                    try:
                        on_event({
                            "type": "subagent_tool_done",
                            "tool": name,
                            "result": str(result)[:500],
                            "denied": bool(denial),
                            "specialist": specialist,
                        })
                    except Exception:
                        pass

                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.get("id", ""),
                    "content": result,
                })
        return "Sub-agent reached maximum turns."
    def _summarize_tool_result(self, tool_name: str, result: Any) -> str:
        """Generate a concise one-line human-readable summary of a tool execution (GeoLibre standard)."""
        if tool_name == "get_project_context":
            try:
                if isinstance(result, str):
                    data = json.loads(result)
                else:
                    data = result
                layers = data.get("layers", []) if isinstance(data, dict) else []
                crs = data.get("crs", "") if isinstance(data, dict) else ""
                return f"Project context loaded: {len(layers)} layer(s)" + (f" [{crs}]" if crs else "")
            except Exception:
                return "Project context loaded"
        if tool_name == "load_basemap":
            return f"Basemap loaded: {result}" if isinstance(result, str) and len(result) < 50 else "Basemap loaded"
        if tool_name in ("zoom_to_place", "zoom_to_layer", "pan_to", "set_map_extent"):
            return f"Map view updated: {tool_name}"
        if tool_name == "capture_canvas":
            return "Canvas captured and verified"
        if isinstance(result, str):
            if len(result) > 80:
                return f"{tool_name} completed"
            return result.strip()
        return f"{tool_name} completed"

    def _format_tool_error(self, tool_name: str, error: Exception) -> str:
        from aery_plugin.error_classifier import format_for_agent
        return format_for_agent(error)
    async def _execute_get_project_context(self, params: dict) -> str:
        if not self._project_context_dirty and self._project_context_cache is not None:
            return self._project_context_cache
        result = await asyncio.to_thread(self.executor.execute, "__get_project_context__", 30)
        if result.get("success"):
            from aery_plugin.context_utils import compact_project_context
            serialized = json.dumps(
                compact_project_context(result["result"]), indent=2
            )
            self._project_context_cache = serialized
            self._project_context_dirty = False
            return serialized
        raise RuntimeError(result.get("error", "Failed to get project context"))
    async def _execute_get_layer_schema(self, params: dict) -> str:
        layer_name = params["layer_name"]
        code = f"""
from aery_plugin.geospatial_tools import resolve_layer
from qgis.core import QgsVectorLayer
layer = resolve_layer({repr(layer_name)})
if layer is None:
    raise RuntimeError(f"Layer '{layer_name}' not found in project.")
fields = []
if isinstance(layer, QgsVectorLayer):
    for f in layer.fields():
        fields.append({{"name": f.name(), "type": f.typeName(), "alias": f.alias() or ""}})
    count = layer.featureCount()
else:
    count = None
ext = layer.extent()
result = {{"id": layer.id(), "name": layer.name(), "type": "vector" if isinstance(layer, QgsVectorLayer) else "raster", "crs": layer.crs().authid() if layer.crs() else "", "feature_count": count, "fields": fields, "extent": [ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()] if ext else []}}
"""
        res = await self._execute_qgis_code({"code": code})
        return res

    async def _execute_load_layer_tool(self, params: dict) -> str:
        path = params["path"].strip()
        layer_name = params.get("layer_name", "")
        code = f"""
import os
from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer
p = {repr(path)}
name = {repr(layer_name)} or os.path.splitext(os.path.basename(p))[0]
_, ext = os.path.splitext(p.lower())
if ext in ('.gpkg', '.shp', '.geojson', '.kml', '.tab', '.csv'):
    layer = QgsVectorLayer(p, name, 'ogr')
else:
    layer = QgsRasterLayer(p, name, 'gdal')
if not layer.isValid():
    raise RuntimeError(f"Failed to load layer from '{{p}}'")
QgsProject.instance().addMapLayer(layer)
iface.mapCanvas().refresh()
result = f"Successfully loaded '{{layer.name()}}' (type={{'vector' if isinstance(layer, QgsVectorLayer) else 'raster'}}, id={{layer.id()}}) into QGIS."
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
        result = await asyncio.to_thread(self.executor.execute, "__capture_canvas__", 30)
        if result.get("success"):
            return result["result"]
        raise RuntimeError(result.get("error", "Canvas capture failed"))

    async def _execute_read_image(self, params: dict) -> str:
        """Read any local image or raster file and return data:image/png;base64 for visual LLM perception."""
        img_path = params["path"].strip()
        return await self._read_image_to_data_url(img_path)

    async def _read_image_to_data_url(self, img_path: str) -> str:
        """Resolve a (possibly relative) image path and encode it as a data URI.

        Mirrors the main Aery agent's loadImageInput (image-loading.ts): standard
        raster formats are base64-encoded directly (PNG/JPG/WebP), while GeoTIFF
        and other rasters are rendered to a downsampled PNG via GDAL/PIL.
        """
        import base64, os
        if not os.path.isabs(img_path) and hasattr(self, "_get_project_dir"):
            proj_dir = self._get_project_dir()
            if proj_dir:
                img_path = os.path.join(proj_dir, img_path)

        if not os.path.exists(img_path):
            raise RuntimeError(f"Image file not found: {img_path}")

        _, ext = os.path.splitext(img_path.lower())
        # Handle standard PNG/JPG/WebP directly
        if ext in {".png", ".jpg", ".jpeg", ".webp"}:
            with open(img_path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("utf-8")
            mime = "image/png" if ext == ".png" else "image/jpeg" if ext in {".jpg", ".jpeg"} else "image/webp"
            return f"data:{mime};base64,{b64}"

        # Handle GeoTIFF / Raster format by rendering to PNG via QGIS/GDAL/PIL
        try:
            import rasterio
            from PIL import Image
            import io, numpy as np
            with rasterio.open(img_path) as src:
                # Read first 3 bands (or 1 band for greyscale)
                count = min(src.count, 3)
                arr = src.read(list(range(1, count + 1)))
                # Normalize to 0-255 uint8
                if arr.dtype != np.uint8:
                    arr_min, arr_max = arr.min(), arr.max()
                    if arr_max > arr_min:
                        arr = ((arr - arr_min) / (arr_max - arr_min) * 255).astype(np.uint8)
                    else:
                        arr = np.zeros_like(arr, dtype=np.uint8)
                if count == 1:
                    img = Image.fromarray(arr[0], mode="L")
                else:
                    img = Image.fromarray(np.transpose(arr, (1, 2, 0)), mode="RGB")
                # Downsample if overly huge for vision models (max 1600px)
                img.thumbnail((1600, 1600))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
                return f"data:image/png;base64,{b64}"
        except Exception as e:
            # Fallback to direct binary read
            with open(img_path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("utf-8")
            return f"data:image/png;base64,{b64}"

    async def _execute_inspect_image(self, params: dict) -> str:
        """Port of the main Aery agent's inspect_image (inspect-image.ts).

        Runs a SEPARATE one-shot vision completion against the configured model
        with the image embedded as an OpenAI ``image_url`` block, and returns the
        model's plain-TEXT description as the tool result. The main-conversation
        model therefore only ever sees a text description — which survives
        context trimming — never a raw base64 blob in the tool result.

        Mirrors main-agent behaviour:
          - content = [{type:"image", data, mimeType}, {type:"text", text:question}]
          - a fresh one-shot completion, not a continuation of the main loop
          - returns text only (never base64 back into the loop)
        """
        import os
        img_path = params.get("path", "").strip()
        question = (params.get("question") or
                    "Describe this image in detail, including colors, objects, "
                    "text, layout, and any notable features.")
        if not img_path:
            raise RuntimeError("inspect_image requires a 'path' parameter")
        data_url = await self._read_image_to_data_url(img_path)

        agent = getattr(self, "_agent", None)
        client = getattr(agent, "_client", None) if agent is not None else None
        if client is None:
            # No live client (e.g. tests or a detached registry): fall back to
            # the data URI so the caller can still surface the image itself.
            return data_url
        model = getattr(agent, "_model", "") or ""
        max_tokens = 2048
        try:
            tokens = getattr(agent, "_model_max_tokens", None)
            if tokens:
                max_tokens = int(tokens)
        except Exception:
            pass

        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }]
        try:
            resp = await client.chat(messages=messages, model=model, max_tokens=max_tokens)
            text = _extract_chat_text(resp)
        except Exception as e:
            return f"[inspect_image] vision request failed: {e}"
        if not text:
            return "[inspect_image] the vision model returned no description."
        return text


    async def _execute_web_search(self, params: dict) -> str:
        """Search the web with robust error handling and anti-bot detection."""
        import urllib.request
        import urllib.parse
        import urllib.error
        import re
        import ssl

        query = params["query"]

        # Try multiple search backends
        backends = [
            self._search_duckduckgo,
            self._search_lite_duckduckgo,
        ]

        for backend in backends:
            try:
                results = await backend(query)
                if results:
                    return json.dumps(results, indent=2)
            except Exception:
                continue

        return f"No search results found for '{query}'. Try a different query or use web_fetch with a specific URL."

    async def _search_duckduckgo(self, query: str) -> Optional[list]:
        """Search DuckDuckGo HTML with improved parsing."""
        import urllib.request
        import urllib.parse
        import urllib.error
        import re

        encoded = urllib.parse.quote(query)
        url = f"https://html.duckduckgo.com/html/?q={encoded}"

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
            },
        )

        with urllib.request.urlopen(req, timeout=15) as resp:
            from aery_plugin.web_caps import read_capped_text
            html = read_capped_text(resp)

        # Check for anti-bot detection (DuckDuckGo blocks automated requests)
        if "prove you are human" in html.lower() or "captcha" in html.lower():
            return None  # Trigger fallback

        # Improved regex that handles DuckDuckGo's actual HTML structure
        results = []
        # DuckDuckGo uses result__a links with snippets in result__snippet
        link_pattern = re.compile(
            r'<a[^>]*class="[^"]*result[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            re.DOTALL,
        )
        snippet_pattern = re.compile(
            r'<a[^>]*class="[^"]*result[^"]*"[^>]*>.*?</a>.*?'
            r'<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>',
            re.DOTALL,
        )

        links = link_pattern.findall(html)
        for href, title in links[:15]:
            # Skip DuckDuckGo internal links
            if "duckduckgo.com" in href and "/html/" not in href:
                continue
            # Clean title
            clean_title = re.sub(r"<[^>]+>", "", title).strip()
            if not clean_title:
                continue
            # Decode URL (DuckDuckGo uses uddg redirects)
            if "uddg=" in href:
                actual_url = urllib.parse.unquote(href.split("uddg=")[1].split("&")[0])
            else:
                actual_url = href
            results.append({"url": actual_url, "title": clean_title})
            if len(results) >= 10:
                break

        return results if results else None

    async def _search_lite_duckduckgo(self, query: str) -> Optional[list]:
        """Fallback: DuckDuckGo Lite (simpler HTML, less likely to trigger anti-bot)."""
        import urllib.request
        import urllib.parse
        import re

        encoded = urllib.parse.quote(query)
        url = f"https://lite.duckduckgo.com/lite/?q={encoded}"

        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
        )

        with urllib.request.urlopen(req, timeout=15) as resp:
            from aery_plugin.web_caps import read_capped_text
            html = read_capped_text(resp)

        results = []
        # Lite version uses simpler <a> tags
        for match in re.finditer(r'<a[^>]*rel="nofollow"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html):
            href, title = match.groups()
            clean_title = re.sub(r"<[^>]+>", "", title).strip()
            if clean_title and "duckduckgo" not in href.lower():
                results.append({"url": href, "title": clean_title})
                if len(results) >= 10:
                    break

        return results if results else None

    async def _execute_web_fetch(self, params: dict) -> str:
        """Fetch and parse content from a URL with SSRF protection and robust error handling."""
        import urllib.request
        import urllib.error
        import urllib.parse
        import re
        import ipaddress
        import socket

        url = params["url"]

        # Validate URL scheme — block file://, ftp://, etc.
        parsed = urllib.parse.urlparse(url)
        if not parsed.scheme:
            url = "https://" + url
            parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return f"Fetch failed: unsupported scheme '{parsed.scheme}'. Only http/https allowed."

        # Block private/reserved IP ranges (SSRF protection)
        hostname = parsed.hostname or ""
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            # It's a hostname — resolve and check
            try:
                resolved = socket.getaddrinfo(hostname, None)
                for family, _, _, _, sockaddr in resolved:
                    addr = sockaddr[0]
                    ip = ipaddress.ip_address(addr)
                    if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
                        return f"Fetch failed: '{hostname}' resolves to a private/reserved address ({addr}). Access denied."
            except socket.gaierror:
                return f"Fetch failed: cannot resolve '{hostname}'."
        else:
            # It was already an IP address
            if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
                return f"Fetch failed: access to private/reserved IP '{hostname}' is denied."

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                from aery_plugin.web_caps import read_capped_text
                raw = read_capped_text(resp)
        except urllib.error.HTTPError as e:
            return f"Fetch failed: HTTP {e.code} {e.reason}"
        except urllib.error.URLError as e:
            return f"Fetch failed: {e.reason}"
        except Exception as e:
            return f"Fetch failed: {e}"

        # Strip HTML tags for readable text
        text = re.sub(r"<script[^>]*>.*?</script>", "", raw, flags=re.DOTALL)
        text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()

        return text[:10000] if text else "No readable content found."

    def _register_geospatial_tools(self):
        """Register geospatial tools from geospatial_tools.py."""
        from aery_plugin.geospatial_tools import GEOSPATIAL_TOOLS
        for tool_def in GEOSPATIAL_TOOLS:
            fn = tool_def["execute"]
            self.register({
                "name": tool_def["name"],
                "description": tool_def["description"],
                "parameters": tool_def["parameters"],
                "execute": self._make_geospatial_executor(fn),
            })

    def _make_geospatial_executor(self, fn):
        """Create an async executor that injects iface into geospatial tool calls."""
        async def executor(params: dict) -> str:
            import inspect
            sig = inspect.signature(fn)
            if "iface" in sig.parameters:
                params["iface"] = self.iface
            result = await asyncio.to_thread(fn, **params)
            if isinstance(result, dict):
                return json.dumps(result, indent=2)
            return str(result)
        return executor

    def _register_graph_tools(self):
        """Register graph query tools for provenance, tool chains, and spatial relationships."""
        self.register({
            "name": "query_provenance",
            "description": (
                "Query the provenance chain of a layer: what produced it, what it was derived from. "
                "Use when the user asks 'where did this layer come from?' or 'what created this?'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Name of the layer to trace"},
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_query_provenance,
        })

        self.register({
            "name": "query_tool_chain",
            "description": (
                "Query what tools can follow a given tool in a processing pipeline. "
                "Use when the user asks 'what should I do after buffer?' or 'what comes next?'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {"type": "string", "description": "Name of the tool to query"},
                },
                "required": ["tool_name"],
            },
            "execute": self._execute_query_tool_chain,
        })

        self.register({
            "name": "query_graph",
            "description": (
                "Query the project knowledge graph for spatial relationships, layer lineage, "
                "and tool capability chains. Use when the user asks about relationships "
                "between layers or wants to understand the project structure."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language query about the graph"},
                },
                "required": ["query"],
            },
            "execute": self._execute_query_graph,
        })

        self.register({
            "name": "query_spatial_relationships",
            "description": (
                "Query spatial relationships between layers (overlaps, contains, within, touches). "
                "Use when the user asks 'which layers overlap?' or 'what layers are near roads?'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Layer to query relationships for (optional)"},
                },
            },
            "execute": self._execute_query_spatial,
        })

    async def _execute_query_provenance(self, params: dict) -> str:
        from aery_plugin.graph_engine import query_provenance
        project_dir = self._get_project_dir()
        if not project_dir:
            return "No project directory available."
        return query_provenance(project_dir, params["layer_name"])

    async def _execute_query_spatial(self, params: dict) -> str:
        from aery_plugin.graph_engine import query_spatial_relationships
        project_dir = self._get_project_dir()
        if not project_dir:
            return "No project directory available."
        return query_spatial_relationships(project_dir, params.get("layer_name", ""))

    async def _execute_query_tool_chain(self, params: dict) -> str:
        from aery_plugin.graph_engine import query_what_can_follow
        project_dir = self._get_project_dir()
        if not project_dir:
            return "No project directory available."
        followers = query_what_can_follow(project_dir, params["tool_name"])
        if not followers:
            return f"No tool chains found for '{params['tool_name']}'."
        return json.dumps({"tool": params["tool_name"], "can_follow": followers}, indent=2)

    async def _execute_query_graph(self, params: dict) -> str:
        from aery_plugin.graph_engine import get_context_for_prompt
        project_dir = self._get_project_dir()
        if not project_dir:
            return "No project directory available."
        return get_context_for_prompt(project_dir, params["query"])

    def _get_project_dir(self) -> str:
        """Get the current QGIS project directory."""
        try:
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            if proj.fileName():
                return os.path.dirname(proj.fileName())
        except Exception:
            pass
        return ""

    def _register_self_extension_tools(self):
        """Register tools that allow AERY to register and unregister its own tools."""
        self.register({
            "name": "register_tool",
            "description": (
                "Register a new custom tool that will be available for future use. "
                "The tool code runs inside QGIS with full access to qgis.core, processing, iface, PyQt6. "
                "Store the result in the `result` variable. "
                "Use this to create specialized tools for repetitive tasks, custom analyses, "
                "or workflows you'll use multiple times."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Tool name (snake_case, e.g. 'calculate_ndvi', 'batch_clip')",
                    },
                    "description": {
                        "type": "string",
                        "description": "What the tool does and when to use it",
                    },
                    "parameters_schema": {
                        "type": "string",
                        "description": (
                            "JSON Schema for the tool's parameters as a JSON string. "
                            "Example: {\"type\":\"object\",\"properties\":{\"layer\":{\"type\":\"string\"}},\"required\":[\"layer\"]}"
                        ),
                    },
                    "code": {
                        "type": "string",
                        "description": (
                            "Python code to execute. Available globals: iface, QgsProject, QgsVectorLayer, "
                            "QgsRasterLayer, processing, QgsGeometry, QgsFeature, QgsField, QgsPointXY, "
                            "QgsRectangle, QgsCoordinateReferenceSystem, QgsDistanceArea, QgsSpatialIndex, "
                            "and all standard library modules. Store the final result in `result`."
                        ),
                    },
                },
                "required": ["name", "description", "parameters_schema", "code"],
            },
            "execute": self._execute_register_tool,
        })

        self.register({
            "name": "unregister_tool",
            "description": (
                "Remove a previously registered custom tool. "
                "Cannot remove core tools (run_qgis_code, get_project_context, etc.)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the custom tool to remove",
                    },
                },
                "required": ["name"],
            },
            "execute": self._execute_unregister_tool,
        })

        self.register({
            "name": "list_custom_tools",
            "description": (
                "List all custom tools that AERY has registered. "
                "Shows name, description, and parameters for each."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
            "execute": self._execute_list_custom_tools,
        })
    def _register_processing_discovery(self):
        """Register processing discovery tools."""
        from aery_plugin.processing_discovery import PROCESSING_DISCOVERY_TOOLS
        for tool in PROCESSING_DISCOVERY_TOOLS:
            fn = tool["execute"]
            self.register({
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
                "execute": self._make_geospatial_executor(fn),
            })

    def _register_dedicated_tools(self):
        """GeoLibre-inspired narrow tools for common view and layer operations.
        These tools resolve existing project layers by name and refuse to
        fabricate data. They are the preferred path for view and layer
        actions; `run_qgis_code` remains available as the powerful fallback.
        """
        self.register({
            "name": "zoom_to_layer",
            "description": (
                "Zoom the map canvas to the extent of an EXISTING layer "
                "in the current project. Resolves the layer by name or ID. "
                "Do NOT use this to create, load, or fetch data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {
                        "type": "string",
                        "description": "Name or ID of an existing layer in the project",
                    },
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_zoom_to_layer,
            "examples": [
                '{"layer_name": "buildings"}',
                '{"layer_name": "roads"}',
            ],
        })
        self.register({
            "name": "set_map_extent",
            "description": (
                "Set the map canvas extent to a bounding box. "
                "Coordinates are transformed from the input CRS to the "
                "project CRS if needed. Does NOT create or modify any layer."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "xmin": {"type": "number", "description": "Minimum X coordinate"},
                    "ymin": {"type": "number", "description": "Minimum Y coordinate"},
                    "xmax": {"type": "number", "description": "Maximum X coordinate"},
                    "ymax": {"type": "number", "description": "Maximum Y coordinate"},
                    "crs": {
                        "type": "string",
                        "description": "CRS of the provided coordinates (e.g. 'EPSG:4326')",
                        "default": "EPSG:4326",
                    },
                },
                "required": ["xmin", "ymin", "xmax", "ymax"],
            },
            "execute": self._execute_set_map_extent,
            "examples": [
                '{"xmin": -74.1, "ymin": 40.6, "xmax": -73.9, "ymax": 40.8, "crs": "EPSG:4326"}',
            ],
        })
        self.register({
            "name": "pan_to",
            "description": (
                "Center the map canvas on a point. Coordinates are "
                "transformed from the input CRS to the project CRS if needed. "
                "Does NOT create or modify any layer."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "description": "X coordinate"},
                    "y": {"type": "number", "description": "Y coordinate"},
                    "crs": {
                        "type": "string",
                        "description": "CRS of the provided coordinates (e.g. 'EPSG:4326')",
                        "default": "EPSG:4326",
                    },
                },
                "required": ["x", "y"],
            },
            "execute": self._execute_pan_to,
            "examples": [
                '{"x": -74.0, "y": 40.7, "crs": "EPSG:4326"}',
            ],
        })
        self.register({
            "name": "zoom_to_place",
            "description": (
                "Zoom the map canvas to a named place (e.g. a country, city, or region) "
                "by geocoding its name. The agent should ALWAYS use this for requests like "
                "'zoom to Ghana' or 'center on Accra' instead of hand-writing PyQGIS or "
                "guessing bounding-box coordinates. Resolves the place name to a bounding "
                "box via Nominatim and zooms the canvas to it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "place": {
                        "type": "string",
                        "description": "Place name to zoom to (e.g. 'Ghana', 'Accra', 'Lake Victoria')",
                    },
                    "crs": {
                        "type": "string",
                        "description": "CRS to zoom in (defaults to the project CRS). Usually leave default.",
                        "default": "",
                    },
                },
                "required": ["place"],
            },
            "execute": self._execute_zoom_to_place,
            "examples": [
                '{"place": "Ghana"}',
                '{"place": "Accra, Ghana"}',
            ],
        })
        known = ", ".join(sorted(BASEMAP_REGISTRY.keys()))
        self.register({
            "name": "load_basemap",
            "description": (
                "Add a basemap (XYZ tile layer) to the project. Accepts a known "
                f"name ({known}) or a full HTTPS "
                "XYZ tile URL template containing {z}/{x}/{y}. Do NOT hand-write "
                "PyQGIS for basemaps — use this tool. After loading or modifying layers, "
                "call capture_canvas to inspect and verify visual output."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "basemap": {
                        "type": "string",
                        "description": (
                            "Known basemap name/id (e.g. 'osm', 'esri-imagery', "
                            "'carto-dark') or an HTTPS XYZ tile URL template with "
                            "{z}/{x}/{y} placeholders."
                        ),
                        "default": "osm",
                    },
                    "name": {
                        "type": "string",
                        "description": "Layer name (defaults to the basemap label).",
                        "default": "",
                    },
                },
                "required": [],
            },
            "execute": self._execute_load_basemap,
            "examples": [
                '{"basemap": "osm"}',
                '{"basemap": "esri-imagery"}',
                '{"basemap": "https://tile.openstreetmap.org/{z}/{x}/{y}.png"}',
            ],
        })
        self.register({
            "name": "refresh_canvas",
            "description": (
                "Refresh/redraw the QGIS map canvas. Use after toggling "
                "layer visibility or making style changes. Does NOT create "
                "or modify any layer."
            ),
            "parameters": {"type": "object", "properties": {}},
            "execute": self._execute_refresh_canvas,
            "examples": ["{}"],
        })
        self.register({
            "name": "toggle_layer_visibility",
            "description": (
                "Show or hide an EXISTING layer by name or ID. "
                "Does NOT create, load, or fetch data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Name or ID of an existing layer"},
                    "visible": {"type": "boolean", "description": "True to show, false to hide"},
                },
                "required": ["layer_name", "visible"],
            },
            "execute": self._execute_toggle_layer_visibility,
            "examples": [
                '{"layer_name": "buildings", "visible": false}',
            ],
        })
        self.register({
            "name": "set_layer_style",
            "description": (
                "Apply a simple single-symbol style to an EXISTING vector "
                "layer. For advanced styling, use run_qgis_code."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Name or ID of an existing vector layer"},
                    "color": {
                        "type": "string",
                        "description": "Hex color string, e.g. '#ff0000'",
                        "default": "#ff0000",
                    },
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_set_layer_style,
            "examples": [
                '{"layer_name": "roads", "color": "#3388ff"}',
            ],
        })
        self.register({
            "name": "export_layer",
            "description": (
                "Export an EXISTING layer to a geospatial file. "
                "Output path is relative to project_dir if not absolute."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Name or ID of an existing layer"},
                    "output_path": {"type": "string", "description": "Output file path (absolute or relative to project_dir)"},
                    "driver": {
                        "type": "string",
                        "description": "Driver name (e.g. 'GeoPackage', 'ESRI Shapefile', 'GeoJSON')",
                        "default": "GeoPackage",
                    },
                },
                "required": ["layer_name", "output_path"],
            },
            "execute": self._execute_export_layer,
            "examples": [
                '{"layer_name": "buildings", "output_path": "buildings.gpkg"}',
            ],
        })
        self.register({
            "name": "remove_layer",
            "description": (
                "Remove an EXISTING layer from the project. "
                "Always confirm with the user before removing data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "layer_name": {"type": "string", "description": "Name or ID of an existing layer"},
                },
                "required": ["layer_name"],
            },
            "execute": self._execute_remove_layer,
            "examples": [
                '{"layer_name": "temp_layer"}',
            ],
        })
        self.register({
            "name": "run_processing_algorithm",
            "description": (
                "Run a QGIS processing algorithm by id (e.g. 'native:buffer'). "
                "Parameters may reference layers by name or id. "
                "Prefer this over run_qgis_code for standard geoprocessing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "algorithm": {
                        "type": "string",
                        "description": "Algorithm id in '<provider>:<algorithm>' form",
                    },
                    "parameters": {
                        "type": "object",
                        "description": "Algorithm parameters keyed by parameter name",
                        "default": {},
                    },
                    "out_of_process": {
                        "type": "boolean",
                        "description": "Whether to run out-of-process to avoid freezing QGIS",
                        "default": False,
                    },
                },
                "required": ["algorithm"],
            },
            "execute": self._execute_run_processing_algorithm,
            "examples": [
                '{"algorithm": "native:buffer", "parameters": {"INPUT": "roads", "DISTANCE": 100.0, "OUTPUT": "TEMPORARY_OUTPUT"}, "out_of_process": true}',
            ],
        })
    async def _execute_register_tool(self, params: dict) -> str:
        """Register a new custom tool."""
        name = params["name"]
        description = params["description"]
        code = params["code"]

        try:
            schema = json.loads(params["parameters_schema"])
        except json.JSONDecodeError as e:
            return f"Invalid parameters_schema JSON: {e}"

        if not name.replace("_", "").isalnum():
            return f"Tool name must be alphanumeric with underscores only (got: '{name}')"

        if name in self._tools and name not in self._custom_tools:
            return f"Cannot override core tool: '{name}'"

        # Risk validation: reject code containing dangerous patterns
        _dangerous = re.compile(
            r'\b(os\.remove)\b|'
            r'\b(os\.unlink)\b|'
            r'\b(shutil\.rmtree)\b|'
            r'\b(subprocess\.)\b|'
            r'\b(eval\s*)\('
        )
        if _dangerous.search(code):
            return f"Refusing to register tool '{name}': code contains potentially dangerous operations"

        self._custom_tools[name] = {
            "name": name,
            "description": description,
            "parameters": schema,
            "code": code,
        }

        self._tools[name] = {
            "name": name,
            "description": description,
            "parameters": schema,
            "execute": self._make_custom_executor(name, code),
        }

        self._save_custom_tools()
        return f"Tool '{name}' registered successfully. It is now available for use."

    async def _execute_unregister_tool(self, params: dict) -> str:
        """Remove a custom tool."""
        name = params["name"]

        if name not in self._custom_tools:
            if name in self._tools:
                return f"Cannot remove core tool: '{name}'"
            return f"Tool '{name}' not found."

        del self._custom_tools[name]
        if name in self._tools:
            del self._tools[name]

        self._save_custom_tools()
        return f"Tool '{name}' removed successfully."

    async def _execute_list_custom_tools(self, params: dict) -> str:
        """List all registered custom tools."""
        if not self._custom_tools:
            return "No custom tools registered."

        tools_list = []
        for name, tool in self._custom_tools.items():
            tools_list.append({
                "name": name,
                "description": tool["description"],
                "parameters": tool["parameters"],
            })

        return json.dumps({"custom_tools": tools_list, "count": len(tools_list)}, indent=2)

    def _make_custom_executor(self, name: str, code: str):
        """Create an async executor for a custom tool that routes through the QGIS executor."""
        async def executor(params: dict) -> str:
            param_code = "\n".join(
                f"{k} = {json.dumps(v)}" for k, v in params.items()
            )
            full_code = f"{param_code}\n\n{code}"
            result = await asyncio.to_thread(self.executor.execute, full_code, 300)
            if result.get("success"):
                r = result.get("result")
                return json.dumps(r, indent=2) if isinstance(r, dict) else str(r)
            raise RuntimeError(result.get("error", "Execution failed"))
        return executor

    def _load_custom_tools(self):
        """Load custom tools from the project directory."""
        project_dir = self._get_project_dir()
        if not project_dir:
            return

        tools_path = os.path.join(project_dir, ".aery", "custom_tools.json")
        if not os.path.exists(tools_path):
            return

        try:
            with open(tools_path) as f:
                custom_tools = json.load(f)
        except (json.JSONDecodeError, IOError):
            return

        for tool_data in custom_tools:
            name = tool_data["name"]
            self._custom_tools[name] = tool_data
            self._tools[name] = {
                "name": name,
                "description": tool_data["description"],
                "parameters": tool_data["parameters"],
                "execute": self._make_custom_executor(name, tool_data["code"]),
            }

    def _save_custom_tools(self):
        """Persist custom tools to the project directory."""
        project_dir = self._get_project_dir()
        if not project_dir:
            return

        aery_dir = os.path.join(project_dir, ".aery")
        os.makedirs(aery_dir, exist_ok=True)

        tools_path = os.path.join(aery_dir, "custom_tools.json")
        tools_list = list(self._custom_tools.values())

        try:
            with open(tools_path, "w") as f:
                json.dump(tools_list, f, indent=2)
        except IOError as e:
            pass

    async def _execute_zoom_to_layer(self, params: dict) -> str:
        layer_name = params["layer_name"]
        code = f"""
def resolve_layer(name):
    from qgis.core import QgsProject
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    raise ValueError(f"Layer '{{name}}' not found.")

layer = resolve_layer({repr(layer_name)})
canvas = iface.mapCanvas()
canvas.setExtent(layer.extent())
canvas.refresh()
result = "Zoomed to layer"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_set_map_extent(self, params: dict) -> str:
        xmin = params["xmin"]
        ymin = params["ymin"]
        xmax = params["xmax"]
        ymax = params["ymax"]
        crs = params.get("crs", "EPSG:4326")
        code = f"""
from qgis.core import QgsRectangle, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
rect = QgsRectangle({xmin}, {ymin}, {xmax}, {ymax})
crs_str = {repr(crs)}
src_crs = QgsCoordinateReferenceSystem(crs_str)
dest_crs = QgsProject.instance().crs()
if src_crs.isValid() and src_crs != dest_crs:
    transform = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance())
    rect = transform.transformBoundingBox(rect)
canvas = iface.mapCanvas()
canvas.setExtent(rect)
canvas.refresh()
result = "Extent set"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_pan_to(self, params: dict) -> str:
        x = params["x"]
        y = params["y"]
        crs = params.get("crs", "EPSG:4326")
        code = f"""
from qgis.core import QgsPointXY, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
pt = QgsPointXY({x}, {y})
crs_str = {repr(crs)}
src_crs = QgsCoordinateReferenceSystem(crs_str)
dest_crs = QgsProject.instance().crs()
if src_crs.isValid() and src_crs != dest_crs:
    transform = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance())
    pt = transform.transform(pt)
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
from qgis.core import (
    QgsRectangle, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsProject, QgsGeometry, QgsPointXY,
)
from aery_plugin.geospatial_tools import get_city_bbox
place = {repr(place)}
target_crs_str = {repr(target_crs)}
_fast_bbox = get_city_bbox(place)
if _fast_bbox:
    # Fast-path: instant local lookup without network latency
    minx, miny, maxx, maxy = _fast_bbox
    rect = QgsRectangle(minx, miny, maxx, maxy)
    src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    dest_crs = QgsCoordinateReferenceSystem(target_crs_str) if target_crs_str else QgsProject.instance().crs()
    if src_crs.isValid() and dest_crs.isValid() and src_crs != dest_crs:
        transform = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance())
        rect = transform.transformBoundingBox(rect)
    canvas = iface.mapCanvas()
    canvas.setExtent(rect)
    canvas.refresh()
    result = f"Zoomed to '{{place}}' (cached bbox: {{minx}}, {{miny}}, {{maxx}}, {{maxy}})"
else:
    url = ("https://nominatim.openstreetmap.org/search?format=json"
           "&limit=1&q=" + urllib.parse.quote(place))
    req = urllib.request.Request(url, headers={{"User-Agent": "AeryQGISPlugin/1.0"}})
    with urllib.request.urlopen(req, timeout=20) as resp:
        _chunks, _total = [], 0
        while True:
            _c = resp.read(64 * 1024)
            if not _c:
                break
            _total += len(_c)
            if _total > 10 * 1024 * 1024:
                raise RuntimeError("Geocoding response exceeded 10 MB limit")
            _chunks.append(_c)
        data = json.loads(b"".join(_chunks).decode("utf-8"))
    if not data:
        raise RuntimeError(f"Geocoding returned no results for place: '{{place}}'")
    bb = data[0]["boundingbox"]
    # Nominatim returns [south_lat, north_lat, west_lon, east_lon]
    south, north, west, east = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
    # Build bounding rectangle in EPSG:4326: QgsRectangle(xmin, ymin, xmax, ymax) -> (west, south, east, north)
    src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    dest_crs = QgsProject.instance().crs()
    if not dest_crs.isValid() or dest_crs.authid() == "":
        dest_crs = QgsCoordinateReferenceSystem("EPSG:3857")
        QgsProject.instance().setCrs(dest_crs)
    rect = QgsRectangle(west, south, east, north)
    if src_crs != dest_crs:
        xform = QgsCoordinateTransform(src_crs, dest_crs, QgsProject.instance())
        rect = xform.transformBoundingBox(rect)
    # Critical: sync canvas destination CRS to project CRS before setting extent
    canvas = iface.mapCanvas()
    canvas.setDestinationCrs(dest_crs)
    canvas.setRenderFlag(True)
    canvas.setExtent(rect)
    canvas.refreshAllLayers()
    canvas.refresh()
    result = f"Zoomed to '{{place}}' ({{data[0].get('display_name', place)}})"
"""
        return await self._execute_qgis_code({"code": code})

    def _register_eo_stac_tools(self):
        """Register zero-key Sentinel-1 RTC & Sentinel-2 L2A STAC tools."""
        self.register({
            "name": "search_sentinel1_live_scenes",
            "description": (
                "Live & historical zero-key search of Microsoft Planetary Computer STAC "
                "(sentinel-1-rtc, 2014-present) for Sentinel-1 SAR acquisitions over a WGS84 "
                "bbox (defaults to the current QGIS map viewport). Mounts ALL returned scenes "
                "as toggleable TiTiler XYZ radar backscatter layers (newest ON, earlier dates "
                "preloaded OFF), adds acquisition footprints, and returns free SAS-signed "
                "VV/VH GeoTIFF download URLs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bbox": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Optional WGS84 bbox [west, south, east, north] (defaults to current map viewport).",
                    },
                    "days_back": {
                        "type": "integer",
                        "description": "Days back from today when year/start_date are omitted (default 45).",
                        "default": 45,
                    },
                    "year": {
                        "type": "integer",
                        "description": "Optional calendar year (2014-2030) for historical passes.",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Optional ISO start date (YYYY-MM-DD).",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Optional ISO end date (YYYY-MM-DD).",
                    },
                    "orbit_state": {
                        "type": "string",
                        "enum": ["ascending", "descending"],
                        "description": "Optional pass direction filter.",
                    },
                    "polarization": {
                        "type": "string",
                        "enum": ["vv", "vh"],
                        "description": "Radar polarization to render as live tiles (default 'vv').",
                        "default": "vv",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of scenes to return (default 5, max 20).",
                        "default": 5,
                    },
                    "add_radar_layer": {
                        "type": "boolean",
                        "description": "Mount all returned scenes as toggleable XYZ radar layers (newest ON).",
                        "default": True,
                    },
                    "add_footprints_to_map": {
                        "type": "boolean",
                        "description": "Add real acquisition footprint polygons as a GeoJSON layer.",
                        "default": True,
                    },
                    "include_download_urls": {
                        "type": "boolean",
                        "description": "Fetch a free keyless SAS token and attach signed VV/VH GeoTIFF URLs.",
                        "default": True,
                    },
                },
            },
            "execute": self._execute_search_sentinel1_live_scenes,
        })

        self.register({
            "name": "search_sentinel2_recent_scenes",
            "description": (
                "Fast zero-key live & historical search of Earth Search STAC v1 "
                "(sentinel-2-l2a, 2015-present) for cloud-filtered Sentinel-2 L2A COG scenes "
                "over a WGS84 bbox (defaults to the current QGIS map viewport). Returns scene "
                "IDs, timestamps, cloud %, EPSG, direct COG URLs (visual, SCL, red, green, "
                "blue, nir, swir16), adds footprint polygons, and can optionally load the "
                "newest visual COG."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bbox": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Optional WGS84 bbox [west, south, east, north] (defaults to current map viewport).",
                    },
                    "days_back": {
                        "type": "integer",
                        "description": "Days back from today when year/start_date are omitted (default 30).",
                        "default": 30,
                    },
                    "year": {
                        "type": "integer",
                        "description": "Optional calendar year (2015-2030) for historical scenes.",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Optional ISO start date (YYYY-MM-DD).",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Optional ISO end date (YYYY-MM-DD).",
                    },
                    "max_cloud_pct": {
                        "type": "number",
                        "description": "Maximum eo:cloud_cover percentage (default 35).",
                        "default": 35,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of scenes to return (default 5, max 20).",
                        "default": 5,
                    },
                    "add_footprints_to_map": {
                        "type": "boolean",
                        "description": "Add scene footprint polygons as a GeoJSON layer.",
                        "default": True,
                    },
                    "load_newest_visual": {
                        "type": "boolean",
                        "description": "Optionally load the newest visual COG via /vsicurl/.",
                        "default": False,
                    },
                },
            },
            "execute": self._execute_search_sentinel2_recent_scenes,
        })

        self.register({
            "name": "fetch_place_boundary",
            "description": (
                "Fetch a real OpenStreetMap polygon boundary for a place name (city, district, "
                "town, country, etc.) via Nominatim, save it as GeoJSON in the project folder, "
                "add it as a styled vector layer in QGIS, and zoom the map to it. Automatically "
                "falls back to the parent administrative boundary (e.g. municipal district) when "
                "OSM only stores a town as a point node, and clearly discloses geometry_source."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "place": {
                        "type": "string",
                        "description": "Place name to boundary-fetch, e.g. 'Gbawe, Ghana' or 'Accra, Ghana'.",
                    },
                    "layer_name": {
                        "type": "string",
                        "description": "Optional custom name for the added boundary layer.",
                    },
                    "color": {
                        "type": "string",
                        "description": "Optional hex outline/fill color (default '#19868f').",
                        "default": "#19868f",
                    },
                },
                "required": ["place"],
            },
            "execute": self._execute_fetch_place_boundary,
        })

        self.register({
            "name": "compute_satellite_swath_footprint",
            "description": (
                "Look up any of the 62 bundled Earth-Observation / SAR imaging satellites by "
                "name or NORAD ID (e.g. Sentinel-1 / 39634, Sentinel-2B, NISAR, Capella, "
                "WorldView), compute its cross-track swath bands and closed WGS84 GeoJSON "
                "footprint polygon over a target location (defaulting to the current QGIS "
                "map center), and optionally add it directly as a styled vector layer."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sensor_query": {
                        "type": "string",
                        "description": "Satellite name, ID, or constellation (e.g. 'Sentinel-1', 'SENTINEL-2B', 'NISAR').",
                    },
                    "norad_id": {
                        "type": "integer",
                        "description": "NORAD catalog ID (e.g. 39634 for Sentinel-1A).",
                    },
                    "lat": {
                        "type": "number",
                        "description": "Sub-satellite nadir latitude in degrees (defaults to current map center).",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Sub-satellite nadir longitude in degrees (defaults to current map center).",
                    },
                    "heading_deg": {
                        "type": "number",
                        "description": "Ground track heading clockwise from north (default 192 descending SSO).",
                        "default": 192,
                    },
                    "altitude_km": {
                        "type": "number",
                        "description": "Optional orbital altitude override in km.",
                    },
                    "add_to_map": {
                        "type": "boolean",
                        "description": "Add the swath footprint polygon directly into QGIS (default true).",
                        "default": True,
                    },
                    "layer_name": {
                        "type": "string",
                        "description": "Optional custom name for the added swath layer.",
                    },
                },
            },
            "execute": self._execute_compute_satellite_swath_footprint,
        })

        self.register({
            "name": "convert_geodetic_height",
            "description": (
                "Convert between orthometric height H (MSL) and WGS84 ellipsoidal height h "
                "using geoid undulation N (h = H + N, H = h - N), or sample live surface "
                "elevation from a loaded single-band DEM raster layer in QGIS."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["orthometric_to_ellipsoidal", "ellipsoidal_to_orthometric", "query_surface"],
                        "description": "Datum conversion direction or loaded DEM raster elevation sampling.",
                    },
                    "height_m": {
                        "type": "number",
                        "description": "Input height in metres (required for datum conversions).",
                    },
                    "geoid_undulation_m": {
                        "type": "number",
                        "description": "Geoid undulation N in metres (required for datum conversions).",
                    },
                    "lat": {
                        "type": "number",
                        "description": "Latitude in degrees for query_surface (defaults to map center).",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Longitude in degrees for query_surface (defaults to map center).",
                    },
                    "raster_layer": {
                        "type": "string",
                        "description": "Optional name of a loaded DEM raster layer for query_surface.",
                    },
                },
                "required": ["mode"],
            },
            "execute": self._execute_convert_geodetic_height,
        })

    async def _resolve_eo_center(self, lat_param: Any, lon_param: Any) -> dict[str, float]:
        if isinstance(lat_param, (int, float)) and isinstance(lon_param, (int, float)):
            return {"lat": float(lat_param), "lon": float(lon_param)}
        code = (
            "from aery_plugin.eo_sensors import get_canvas_wgs84_center\n"
            "result = {'center': get_canvas_wgs84_center(iface)}\n"
        )
        raw = await self._execute_qgis_code({"code": code})
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
        center = parsed.get("center")
        if isinstance(center, dict) and "lat" in center and "lon" in center:
            return {"lat": float(center["lat"]), "lon": float(center["lon"])}
        raise ValueError(
            "No coordinates available. Provide both lat and lon or zoom to an area on the map canvas first."
        )

    async def _execute_compute_satellite_swath_footprint(self, params: dict) -> str:
        from aery_plugin import eo_sensors

        idx = eo_sensors.load_sensor_index()
        sensor, suggestions = eo_sensors.resolve_sensor(
            sensor_query=params.get("sensor_query"),
            norad_id=params.get("norad_id"),
            index=idx,
        )
        if sensor is None:
            return json.dumps({
                "found": False,
                "catalog_size": len(idx["all"]),
                "suggestions": suggestions,
            }, indent=2)

        center = await self._resolve_eo_center(params.get("lat"), params.get("lon"))
        alt_km = float(params["altitude_km"]) if params.get("altitude_km") is not None else float(sensor.get("altitudeKm") or 693.0)
        heading_deg = float(params.get("heading_deg", 192.0))
        bands = eo_sensors.compute_swath_bands(sensor, alt_km)
        footprint = eo_sensors.compute_sensor_footprint(
            lat=center["lat"],
            lon=center["lon"],
            altitude_m=alt_km * 1000.0,
            heading_deg=heading_deg,
            sensor=sensor,
        )
        if footprint is None:
            return json.dumps({
                "found": True,
                "sensor": {
                    "id": sensor["id"],
                    "label": sensor["label"],
                    "imagingMode": sensor.get("imagingMode"),
                    "altitudeKm": alt_km,
                },
                "swath_bands": bands,
                "footprint_kind": None,
                "error": "Sensor does not yield a computable swath footprint at this altitude.",
            }, indent=2)

        feature = eo_sensors.sensor_footprint_to_geojson(footprint, {
            "sensorId": sensor["id"],
            "label": sensor["label"],
            "imagingMode": sensor.get("imagingMode"),
            "lookSide": sensor.get("usualLookSide") or sensor.get("lookSide"),
            "headingDeg": heading_deg,
            "altitudeKm": alt_km,
        })
        mount_info: dict[str, Any] = {}
        if params.get("add_to_map", True) and self.executor is not None:
            fc = {"type": "FeatureCollection", "features": [feature]}
            name = (str(params.get("layer_name") or "").strip()) or f"{sensor['label']} Swath ({alt_km:g} km)"
            is_sar = sensor.get("imagingMode") == "side_looking_sar"
            code = (
                "from aery_plugin.eo_sensors import mount_swath_footprint_in_qgis\n"
                f"result = mount_swath_footprint_in_qgis({fc!r}, layer_name={name!r}, is_sar={is_sar!r}, iface=iface)\n"
            )
            raw = await self._execute_qgis_code({"code": code})
            try:
                mount_info = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                mount_info = {}

        return json.dumps({
            "found": True,
            "sensor": {
                "id": sensor["id"],
                "label": sensor["label"],
                "operator": sensor.get("operator"),
                "imagingMode": sensor.get("imagingMode"),
                "lookSide": sensor.get("usualLookSide") or sensor.get("lookSide"),
                "altitudeKm": alt_km,
                "narrowestSwathKm": sensor.get("narrowestSwathKm"),
            },
            "nadir": center,
            "heading_deg": heading_deg,
            "swath_bands": bands,
            "footprint_kind": footprint["kind"],
            "corners": footprint["corners"],
            **mount_info,
        }, indent=2)

    async def _execute_convert_geodetic_height(self, params: dict) -> str:
        from aery_plugin import eo_sensors

        mode = str(params.get("mode") or "")
        if mode == "orthometric_to_ellipsoidal":
            h_m = params.get("height_m")
            n_m = params.get("geoid_undulation_m")
            if not isinstance(h_m, (int, float)) or not isinstance(n_m, (int, float)):
                raise ValueError("Both height_m and geoid_undulation_m are required for orthometric_to_ellipsoidal.")
            return json.dumps({
                "mode": mode,
                "orthometric_m": float(h_m),
                "geoid_undulation_m": float(n_m),
                "ellipsoidal_m": eo_sensors.ellipsoidal_from_orthometric(h_m, n_m),
                "formula": "h = H + N",
            }, indent=2)

        if mode == "ellipsoidal_to_orthometric":
            h_m = params.get("height_m")
            n_m = params.get("geoid_undulation_m")
            if not isinstance(h_m, (int, float)) or not isinstance(n_m, (int, float)):
                raise ValueError("Both height_m and geoid_undulation_m are required for ellipsoidal_to_orthometric.")
            return json.dumps({
                "mode": mode,
                "ellipsoidal_m": float(h_m),
                "geoid_undulation_m": float(n_m),
                "orthometric_m": eo_sensors.orthometric_from_ellipsoidal(h_m, n_m),
                "formula": "H = h - N",
            }, indent=2)

        if mode == "query_surface":
            center = await self._resolve_eo_center(params.get("lat"), params.get("lon"))
            rname = params.get("raster_layer")
            code = (
                "from aery_plugin.eo_sensors import sample_qgis_dem_elevation\n"
                f"result = sample_qgis_dem_elevation({center['lat']!r}, {center['lon']!r}, layer_name={rname!r})\n"
            )
            raw = await self._execute_qgis_code({"code": code})
            try:
                sample = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                sample = {"supported": False, "reason": str(raw)}
            return json.dumps({"mode": mode, **center, **sample}, indent=2)

        raise ValueError(f"Unsupported mode: {mode}")

    async def _execute_fetch_place_boundary(self, params: dict) -> str:
        from aery_plugin import eo_stac

        place = str(params.get("place") or "").strip()
        if not place:
            raise ValueError("place is required")
        layer_name = params.get("layer_name")
        color = str(params.get("color") or "#19868f")
        boundary_data = await asyncio.to_thread(eo_stac.fetch_place_boundary_geojson, place)

        if self.executor is None:
            return json.dumps({
                k: v for k, v in boundary_data.items() if k != "feature_collection"
            }, indent=2)

        code = (
            "from aery_plugin.eo_stac import mount_place_boundary_in_qgis\n"
            f"result = mount_place_boundary_in_qgis({boundary_data!r}, "
            f"layer_name={layer_name!r}, color_hex={color!r}, iface=iface)\n"
        )
        return await self._execute_qgis_code({"code": code})

    async def _resolve_eo_bbox(self, bbox_param: Any) -> list[float]:
        if isinstance(bbox_param, (list, tuple)) and len(bbox_param) == 4:
            return [float(v) for v in bbox_param]
        code = (
            "from aery_plugin.eo_stac import get_canvas_wgs84_bbox\n"
            "result = {'bbox': get_canvas_wgs84_bbox(iface)}\n"
        )
        raw = await self._execute_qgis_code({"code": code})
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
        bbox = parsed.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            return [float(v) for v in bbox]
        raise ValueError(
            "No bounding box available. Provide bbox [west, south, east, north] "
            "or zoom to an area on the map canvas first."
        )

    async def _execute_search_sentinel1_live_scenes(self, params: dict) -> str:
        from aery_plugin import eo_stac

        bbox = await self._resolve_eo_bbox(params.get("bbox"))
        pol = str(params.get("polarization") or "vv").lower()
        scenes = await asyncio.to_thread(
            eo_stac.search_sentinel1_rtc_scenes,
            bbox,
            days_back=int(params.get("days_back", 45)),
            year=params.get("year"),
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            orbit_state=params.get("orbit_state"),
            polarization=pol,
            limit=int(params.get("limit", 5)),
        )

        sas_token = None
        if params.get("include_download_urls", True) and scenes:
            try:
                tok = await asyncio.to_thread(eo_stac.fetch_sentinel1_sas_token)
                sas_token = tok.get("token")
            except Exception as exc:
                logger.debug("eo_stac: SAS token fetch failed: %s", exc)

        mount_info: dict[str, Any] = {}
        add_radar = bool(params.get("add_radar_layer", True))
        add_fp = bool(params.get("add_footprints_to_map", True))
        if scenes and (add_radar or add_fp) and self.executor is not None:
            code = (
                "from aery_plugin.eo_stac import mount_sentinel1_layers_in_qgis\n"
                f"result = mount_sentinel1_layers_in_qgis({scenes!r}, "
                f"polarization={pol!r}, add_radar_layer={add_radar!r}, "
                f"add_footprints_to_map={add_fp!r}, bbox={bbox!r}, iface=iface)\n"
            )
            raw = await self._execute_qgis_code({"code": code})
            try:
                mount_info = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                mount_info = {}

        out_scenes = []
        for s in scenes:
            assets = s.get("assets") or {}
            out_scenes.append({
                "id": s.get("id"),
                "datetime": s.get("datetime"),
                "platform": s.get("platform"),
                "orbitState": s.get("orbitState"),
                "relativeOrbit": s.get("relativeOrbit"),
                "polarizations": s.get("polarizations"),
                "bbox": s.get("bbox"),
                "tileUrl": s.get("tileUrl"),
                "downloadUrls": {
                    "vv": eo_stac.sign_sentinel1_asset_url(assets["vv"], sas_token) if assets.get("vv") and sas_token else None,
                    "vh": eo_stac.sign_sentinel1_asset_url(assets["vh"], sas_token) if assets.get("vh") and sas_token else None,
                },
            })

        return json.dumps({
            "bbox": bbox,
            "area_km": eo_stac.box_side_km(bbox),
            "count": len(out_scenes),
            "scenes": out_scenes,
            **mount_info,
        }, indent=2)

    async def _execute_search_sentinel2_recent_scenes(self, params: dict) -> str:
        from aery_plugin import eo_stac

        bbox = await self._resolve_eo_bbox(params.get("bbox"))
        scenes = await asyncio.to_thread(
            eo_stac.search_sentinel2_l2a_scenes,
            bbox,
            days_back=int(params.get("days_back", 30)),
            year=params.get("year"),
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            max_cloud_pct=float(params.get("max_cloud_pct", 35.0)),
            limit=int(params.get("limit", 5)),
        )

        mount_info: dict[str, Any] = {}
        add_fp = bool(params.get("add_footprints_to_map", True))
        load_vis = bool(params.get("load_newest_visual", False))
        if scenes and (add_fp or load_vis) and self.executor is not None:
            code = (
                "from aery_plugin.eo_stac import mount_sentinel2_layers_in_qgis\n"
                f"result = mount_sentinel2_layers_in_qgis({scenes!r}, "
                f"add_footprints_to_map={add_fp!r}, load_newest_visual={load_vis!r}, "
                f"bbox={bbox!r}, iface=iface)\n"
            )
            raw = await self._execute_qgis_code({"code": code})
            try:
                mount_info = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                mount_info = {}

        out_scenes = [
            {
                "id": s.get("id"),
                "datetime": s.get("datetime"),
                "cloudCover": s.get("cloudCover"),
                "epsg": s.get("epsg"),
                "bbox": s.get("bbox"),
                "assets": s.get("assets"),
            }
            for s in scenes
        ]
        return json.dumps({
            "bbox": bbox,
            "area_km": eo_stac.box_side_km(bbox),
            "count": len(out_scenes),
            "scenes": out_scenes,
            **mount_info,
        }, indent=2)

    async def _execute_search_stac(self, params: dict) -> str:
        from aery_plugin.geospatial_tools import search_stac
        collection = params.get("collection", "sentinel-2-l2a")
        bbox = params.get("bbox")
        time_range = params.get("time_range")
        max_items = int(params.get("max_items", 5))
        endpoint = params.get("endpoint", "https://planetarycomputer.microsoft.com/api/stac/v1")
        res = await asyncio.to_thread(search_stac, collection, bbox, time_range, max_items, endpoint)
        return json.dumps(res, indent=2)

    async def _execute_load_cog_layer(self, params: dict) -> str:
        url = params["url"]
        layer_name = params.get("layer_name", "Satellite COG")
        probe = params.get("probe", True)
        code = f"""
from aery_plugin.geospatial_tools import load_cog_layer
res = load_cog_layer({repr(url)}, {repr(layer_name)}, iface=iface, probe={repr(bool(probe))})
if res.get("success"):
    result = f"COG layer loaded: {{res.get('layer_name')}} (CRS: {{res.get('crs')}})"
else:
    result = f"Failed: {{res.get('error')}}"
if res.get("detail"):
    result += f" — {{res.get('detail')}}"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_load_gee_tile_layer(self, params: dict) -> str:
        mapid = params["mapid"]
        token = params.get("token", "")
        layer_name = params.get("layer_name", "Earth Engine Layer")
        code = f"""
from aery_plugin.geospatial_tools import load_gee_tile_layer
res = load_gee_tile_layer({{"mapid": {repr(mapid)}, "token": {repr(token)}}}, layer_name={repr(layer_name)}, iface=iface)
result = f"GEE Tile Layer loaded: {{res.get('layer_name')}}" if res.get("success") else f"Failed: {{res.get('error')}}"
"""
        return await self._execute_qgis_code({"code": code})



    async def _execute_pip_install(self, params: dict, on_progress: Optional[Callable] = None) -> str:
        import subprocess, sys
        package = params["package"].strip()
        upgrade = params.get("upgrade", False)
        cmd = [sys.executable, "-m", "pip", "install"]
        if upgrade:
            cmd.append("--upgrade")
        cmd.append(package)

        def run_install():
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            output_lines = []
            for line in proc.stdout:
                output_lines.append(line)
                if on_progress:
                    on_progress({"type": "progress", "message": line.strip()})
            proc.wait()
            return proc.returncode, "".join(output_lines)

        returncode, output = await asyncio.to_thread(run_install)
        if returncode == 0:
            return f"Successfully installed {package}:\n{output[-500:]}"
        else:
            raise RuntimeError(f"Failed to install {package} (exit code {returncode}):\n{output[-1000:]}")

    async def _execute_refresh_canvas(self, params: dict) -> str:
        code = """
iface.mapCanvas().refresh()
result = "Canvas refreshed"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_load_basemap(self, params: dict, on_progress: Optional[Callable] = None) -> str:
        # TRACE: confirms the Python method is entered at all.
        try:
            with open("/tmp/aery_basemap_py_trace.log", "a") as _ptf:
                import time as _pt
                _ptf.write(f"{_pt.time():.3f} ENTER _execute_load_basemap params={params}\n")
        except Exception:
            pass
        reference = params.get("basemap", "osm") or "osm"
        entry = resolve_basemap(reference)
        if entry is None:
            raise ValueError(
                f"Unknown basemap '{reference}'. Known: {', '.join(BASEMAP_REGISTRY.keys())} "
                "or pass an HTTPS XYZ tile URL with {z}/{x}/{y}."
            )
        url = entry["url"]
        name = (params.get("name") or "").strip() or entry["label"]
        # RESTORED to the checkpoint version that the user confirmed LOADS
        # (country names render). The GDAL-WMS rewrite broke loading entirely;
        # this wms/type=xyz path is the known-good baseline. Deep-zoom streaming
        code = f"""
from qgis.core import QgsRasterLayer, QgsProject, QgsCoordinateReferenceSystem, QgsRectangle
# 1. Clean up existing basemap layers with the same name or XYZ source to prevent duplication
_existing = [l for l in QgsProject.instance().mapLayers().values()
             if l.name() == {repr(name)} or "type=xyz" in l.publicSource()]
for _old in _existing:
    QgsProject.instance().removeMapLayer(_old)
# 2. Standard XYZ URI matching QGIS manual browser connection
uri = 'type=xyz&url={url}&zmax=19&zmin=0'
layer = QgsRasterLayer(uri, {repr(name)}, 'wms')
if not layer.isValid():
    raise RuntimeError(f"Basemap layer failed to load: {{layer.error().summary()}}")
# 3. Ensure Project CRS is EPSG:3857 (Web Mercator)
crs3857 = QgsCoordinateReferenceSystem('EPSG:3857')
QgsProject.instance().setCrs(crs3857)
# 4. Add layer normally to QgsProject (QGIS auto-bridges it to layer tree & canvas)
QgsProject.instance().addMapLayer(layer)
# 5. Ensure layer tree node is checked/visible (critical for basemap to render)
_node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
if _node:
    _node.setItemVisibilityChecked(True)
# 6. Canvas handling: sync destination CRS, set world extent, refresh
canvas = iface.mapCanvas()
canvas.setRenderFlag(True)
canvas.setDestinationCrs(crs3857)
# Always set world extent for basemap to ensure full world view
canvas.setExtent(QgsRectangle(-20037508.34, -20037508.34, 20037508.34, 20037508.34))
canvas.refreshAllLayers()
canvas.refresh()
result = f"Added basemap '{{layer.name()}}' (provider={{layer.providerType()}}, crs={{layer.crs().authid()}})"
"""
        return await self._execute_qgis_code({"code": code})
    async def _execute_toggle_layer_visibility(self, params: dict) -> str:
        layer_name = params["layer_name"]
        visible = params["visible"]
        code = f"""
def resolve_layer(name):
    from qgis.core import QgsProject
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    raise ValueError(f"Layer '{{name}}' not found.")

layer = resolve_layer({repr(layer_name)})
from qgis.core import QgsProject
node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
if node:
    node.setItemVisibilityChecked({repr(visible)})
iface.mapCanvas().refresh()
result = "Visibility toggled"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_set_layer_style(self, params: dict) -> str:
        layer_name = params["layer_name"]
        color = params.get("color", "#ff0000")
        code = f"""
def resolve_layer(name):
    from qgis.core import QgsProject
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    raise ValueError(f"Layer '{{name}}' not found.")

layer = resolve_layer({repr(layer_name)})
if layer.type() != 0:
    raise ValueError("Layer is not a vector layer")

from qgis.core import QgsSingleSymbolRenderer, QgsFillSymbol, QgsLineSymbol, QgsMarkerSymbol
from PyQt6.QtGui import QColor
geom_type = layer.geometryType()
color = QColor({repr(color)})
if geom_type == 0:
    symbol = QgsMarkerSymbol.createSimple({{"color": {repr(color)}}})
elif geom_type == 1:
    symbol = QgsLineSymbol.createSimple({{"color": {repr(color)}}})
else:
    symbol = QgsFillSymbol.createSimple({{"color": {repr(color)}}})

renderer = QgsSingleSymbolRenderer(symbol)
layer.setRenderer(renderer)
layer.triggerRepaint()
iface.mapCanvas().refresh()
result = "Style applied"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_export_layer(self, params: dict) -> str:
        layer_name = params["layer_name"]
        output_path = params["output_path"]
        driver = params.get("driver", "GeoPackage")
        code = f"""
def resolve_layer(name):
    from qgis.core import QgsProject
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    raise ValueError(f"Layer '{{name}}' not found.")

layer = resolve_layer({repr(layer_name)})
import os
out_path = {repr(output_path)}
if not os.path.isabs(out_path) and project_dir:
    out_path = os.path.abspath(os.path.join(project_dir, out_path))

import processing
params = {{
    'INPUT': layer,
    'OUTPUT': out_path,
    'LAYER_NAME': layer.name(),
    'DATASOURCE_OPTIONS': f'driver={driver}'
}}
res = processing.run("native:savefeatures", params)
result = f"Exported to {{out_path}}"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_remove_layer(self, params: dict) -> str:
        layer_name = params["layer_name"]
        code = f"""
def resolve_layer(name):
    from qgis.core import QgsProject
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    raise ValueError(f"Layer '{{name}}' not found.")

layer = resolve_layer({repr(layer_name)})
from qgis.core import QgsProject
QgsProject.instance().removeMapLayer(layer.id())
iface.mapCanvas().refresh()
result = "Layer removed"
"""
        return await self._execute_qgis_code({"code": code})

    async def _execute_run_processing_algorithm(self, params: dict) -> str:
        algorithm = params["algorithm"]
        alg_params = params.get("parameters", {})
        out_of_process = params.get("out_of_process", False)
        qgis_proc = None
        if out_of_process:
            # Try to find qgis_process
            import shutil
            qgis_proc = shutil.which("qgis_process")
            if not qgis_proc:
                import platform
                system = platform.system()
                if system == "Darwin":
                    p = "/Applications/QGIS.app/Contents/MacOS/bin/qgis_process"
                    if os.path.exists(p):
                        qgis_proc = p
                elif system == "Windows":
                    paths = [
                        r"C:\OSGeo4W\bin\qgis_process.bat",
                        r"C:\OSGeo4W64\bin\qgis_process.bat",
                        r"C:\Program Files\QGIS\bin\qgis_process.bat"
                    ]
                    for p in paths:
                        if os.path.exists(p):
                            qgis_proc = p
                            break
        if out_of_process and qgis_proc:
            # Query the main thread to resolve layer names/IDs to their file paths
            # and check if any is memory layer.
            resolve_code = f"""
from qgis.core import QgsProject
params = {repr(alg_params)}
resolved = {{}}
is_memory = False
for k, v in params.items():
    if isinstance(v, str):
        found = False
        for l in QgsProject.instance().mapLayers().values():
            if l.name() == v or l.id() == v:
                if l.providerType() == 'memory':
                    is_memory = True
                resolved[k] = l.source()
                found = True
                break
        if not found:
            resolved[k] = v
    else:
        resolved[k] = v
result = {{"resolved": resolved, "is_memory": is_memory}}
"""
            resolve_res = await self._execute_qgis_code({"code": resolve_code})
            try:
                resolve_data = json.loads(resolve_res)
                is_memory = resolve_data.get("is_memory", False)
                resolved_params = resolve_data.get("resolved", {})
            except Exception:
                is_memory = True
                resolved_params = alg_params
            if not is_memory:
                # We can run out-of-process!
                cmd = [qgis_proc, "run", algorithm]
                for k, v in resolved_params.items():
                    if v is not None:
                        cmd.append(f"--{k}={v}")
                # Execute subprocess asynchronously
                try:
                    import subprocess
                    process = await asyncio.to_thread(
                        subprocess.Popen,
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True
                    )
                    stdout, stderr = await asyncio.to_thread(process.communicate)
                    if process.returncode == 0:
                        return f"Out-of-process algorithm execution complete:\n{stdout}"
                    else:
                        raise RuntimeError(f"qgis_process failed with code {process.returncode}:\n{stderr}\n{stdout}")
                except Exception as e:
                    logger.warning(f"Out-of-process execution failed: {e}. Falling back to in-process.")
            else:
                logger.info("Memory layer detected. Falling back to in-process execution.")
        # Fallback to standard in-process run
        code = f"""
import processing
from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer
def layer_from_ref(name):
    for l in QgsProject.instance().mapLayers().values():
        if l.name() == name or l.id() == name:
            return l
    return name
alg_params = {repr(alg_params)}
resolved = {{}}
for k, v in alg_params.items():
    if isinstance(v, str):
        resolved[k] = layer_from_ref(v)
    else:
        resolved[k] = v
res = processing.run({repr(algorithm)}, resolved)
out = {{}}
added = []
for k, v in res.items():
    if hasattr(v, 'id'):
        lyr = v
        # Register the output in the project if it is a map layer and not
        # already present, so downstream lookups by ID / name succeed.
        try:
            is_raster = isinstance(lyr, QgsRasterLayer)
            is_vec = isinstance(lyr, QgsVectorLayer) or hasattr(lyr, 'dataProvider')
            if (is_vec or is_raster) and lyr.isValid():
                existing = QgsProject.instance().mapLayer(lyr.id())
                if existing is None:
                    QgsProject.instance().addMapLayer(lyr)
                    added.append(lyr.id())
        except Exception:
            pass
        out[k] = lyr.id()
    else:
        out[k] = str(v)
QgsProject.instance().refreshEmbeddedLayers()
result = f"Algorithm execution complete: {{out}}"
"""
        result = await self._execute_qgis_code({"code": code})
        # Consult the QGIS manual for this algorithm and append its help/helpURL
        # so the model learns the tool's documented contract at the call site.
        try:
            from aery_plugin.processing_discovery import get_algorithm_manual
        except Exception:
            get_algorithm_manual = None  # type: ignore[assignment]
        if get_algorithm_manual:
            try:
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
