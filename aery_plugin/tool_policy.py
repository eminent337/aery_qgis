"""Tool allowlist, permission policy evaluation, and hook registry for AeryQGIS."""

from __future__ import annotations

from typing import Any, Callable, Optional

from aery_plugin.risk_rules import HIGH_RISK_CATEGORIES, classify_code_risks

# Tools that are always destructive regardless of their arguments; these
# always require approval in default mode.
ALWAYS_DESTRUCTIVE_TOOLS = frozenset({
    "remove_layer",
    "run_shell",
    "run_python_script",
    "pip_install",
})

# Full working QGIS + EO + GEE + SAR/InSAR toolset (62 tools; legacy unsafe/meta bloat stays excluded).
CURATED_QGIS_TOOLS = frozenset({
    # Inspection (5)
    "get_project_context",
    "get_layer_schema",
    "query_features",
    "capture_canvas",
    "inspect_image",
    "read_image",
    # Navigation (5)
    "zoom_to_layer",
    "zoom_to_place",
    "set_map_extent",
    "pan_to",
    "refresh_canvas",
    # Layers, Boundaries & Cartography (20)
    "load_basemap",
    "fetch_place_boundary",
    "fetch_osm_features",
    "draw_polygon_layer",
    "load_layer",
    "load_ogc_layer",
    "remove_layer",
    "reorder_layers",
    "toggle_layer_visibility",
    "set_layer_style",
    "create_hillshade_layer",
    "query_features",
    "open_3d_terrain_view",
    "export_processing_model",
    "build_processing_model",
    "run_processing_model",
    "run_sarlab_pipeline",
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
    # Earth Observation & Research (9)
    "search_sentinel1_live_scenes",
    "search_sentinel2_recent_scenes",
    "compute_satellite_swath_footprint",
    "convert_geodetic_height",
    "geocode_place",
    "search_stac",
    "load_cog_layer",
    "web_search",
    "web_fetch",
    # Google Earth Engine (6)
    "run_gee_script",
    "evaluate_gee_expression",
    "inspect_gee_pixel",
    "search_gee_catalog",
    "export_gee_to_drive",
    "manage_gee_tasks",
    # Wave 2 Consolidated GIS, Data, Analysis & Reporting Engines (7)
    "project_hygiene",
    "search_open_data",
    "analyze_hydrology",
    "analyze_network_access",
    "analyze_spatial_stats",
    "analyze_terrain_advanced",
    "create_report_artifact",
})

# Tools that never mutate project data or execute code. In "plan" mode only
# these are permitted; every other tool is denied.
READ_ONLY_TOOLS = frozenset({
    "get_project_context",
    "get_layer_schema",
    "query_features",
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
    "geocode_place",
    "fetch_place_boundary",
    "search_gee_catalog",
    "evaluate_gee_expression",
    "inspect_gee_pixel",
    "discover_qgis_algorithms",
    "validate_algorithm_run",
    "get_algorithm_parameters",
    "list_map_themes",
    "zoom_to_layer",
    "set_map_extent",
    "pan_to",
    "zoom_to_place",
    "refresh_canvas",
    "search_open_data",
})

PERMISSION_MODES = {"default", "acceptEdits", "bypassPermissions", "plan", "dontAsk"}


class HookRegistry:
    """Lightweight async PreToolUse / PostToolUse hook registry."""

    def __init__(self):
        self._hooks: dict[str, list[Callable]] = {
            "PreToolUse": [],
            "PostToolUse": [],
            "PostToolUseFailure": [],
        }

    def register(self, event: str, fn: Callable) -> None:
        self._hooks[event].append(fn)

    async def emit(self, event: str, **kwargs: Any) -> None:
        for fn in self._hooks.get(event, []):
            await fn(**kwargs)


def describe_qgis_code_risk(code: str) -> str:
    """Return a concise human-readable description of risky code categories."""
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


def _is_remove_layer_added_this_run(params: dict, permissions: Any) -> bool:
    """TerraLab parity: auto-allow removing layers created during the current run if unmodified."""
    if permissions is None or not hasattr(permissions, "is_layer_added_this_run"):
        return False
    target = str((params or {}).get("layer_name") or "").strip()
    if not target:
        return False
    try:
        from qgis.core import QgsProject, QgsVectorLayer

        all_layers = list(QgsProject.instance().mapLayers().values())
        matched = [lyr for lyr in all_layers if lyr.id() == target]
        if not matched:
            matched = [lyr for lyr in all_layers if lyr.name() == target]
        if not matched:
            tl = target.lower()
            matched = [lyr for lyr in all_layers if lyr.name().lower() == tl]
        if not matched:
            return False
        for lyr in matched:
            if isinstance(lyr, QgsVectorLayer) and lyr.isEditable() and lyr.isModified():
                return False
        return all(permissions.is_layer_added_this_run(lyr.id()) for lyr in matched)
    except Exception:
        return False


def evaluate_tool_permission(
    tool_name: str,
    params: dict,
    *,
    mode: str = "default",
    policy_name: Optional[str] = None,
    permissions: Any = None,
    code: Optional[str] = None,
) -> dict[str, Any]:
    """Evaluate allow/ask/deny for one tool invocation."""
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

    # Evaluate PolicyEngine RBAC if a policy is configured.
    if policy_name:
        try:
            from aery_plugin.policy import Decision, get_policy_engine
            result = get_policy_engine().evaluate_tool_access(tool_name, policy_name)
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
            pass

    # Honour any one-shot approval recorded by another gate.
    if permissions is not None and hasattr(permissions, "consume_tool_approval"):
        if permissions.consume_tool_approval(tool_name):
            return {"behavior": "allow"}

    # TerraLab parity: removing a layer created during the current run with no
    # unsaved edits is allowed without prompting the user.
    if tool_name == "remove_layer" and _is_remove_layer_added_this_run(params, permissions):
        return {"behavior": "allow"}

    # Session-scoped approval for a destructive tool (granted via "Allow for Session").
    if (
        tool_name in ALWAYS_DESTRUCTIVE_TOOLS
        and permissions is not None
        and hasattr(permissions, "is_destructive_tool_session_allowed")
        and permissions.is_destructive_tool_session_allowed(tool_name)
    ):
        return {"behavior": "allow"}

    is_sarlab_install = (
        tool_name == "run_sarlab_pipeline"
        and bool((params or {}).get("auto_install"))
    )

    # acceptEdits auto-approves safe edits but never destructive tools, code, or package installs.
    if mode == "acceptEdits":
        destructive_code = (
            tool_name == "run_qgis_code" and bool(classify_code_risks(code or ""))
        )
        if tool_name not in ALWAYS_DESTRUCTIVE_TOOLS and not destructive_code and not is_sarlab_install:
            return {"behavior": "allow"}

    # Persistent Always Allow granted for this specific tool. Never bypass
    # ALWAYS_DESTRUCTIVE_TOOLS, sarlab auto_install, or any HIGH_RISK_CATEGORIES
    # in run_qgis_code (destructive_project_change, filesystem_delete, shell_execution).
    if (
        permissions is not None
        and hasattr(permissions, "is_tool_always_allowed")
        and permissions.is_tool_always_allowed(tool_name)
    ):
        if tool_name != "run_qgis_code":
            if tool_name not in ALWAYS_DESTRUCTIVE_TOOLS and not is_sarlab_install:
                return {"behavior": "allow"}
        else:
            risks = classify_code_risks(code or "")
            if not any(r.get("category") in HIGH_RISK_CATEGORIES for r in risks):
                return {"behavior": "allow"}

    if tool_name == "run_qgis_code":
        risks = classify_code_risks(code or "")
        if not risks:
            if getattr(permissions, "code_approved", False):
                return {"behavior": "allow"}
            return {
                "behavior": "ask",
                "tool_name": tool_name,
                "description": "Execute Python code in QGIS (first use this session)",
                "risk_level": "medium",
            }
        cats = [r["category"] for r in risks if isinstance(r, dict) and r.get("category")]
        if (
            permissions is not None
            and hasattr(permissions, "is_risk_session_allowed")
            and permissions.is_risk_session_allowed("run_qgis_code", cats)
        ):
            return {"behavior": "allow"}
        risk_level = (
            "high"
            if any(r["category"] in HIGH_RISK_CATEGORIES for r in risks)
            else "medium"
        )
        return {
            "behavior": "ask",
            "tool_name": tool_name,
            "description": describe_qgis_code_risk(code or ""),
            "risk_level": risk_level,
            "risk_categories": cats,
            "risks": risks,
        }

    if is_sarlab_install:
        if (
            permissions is not None
            and hasattr(permissions, "is_risk_session_allowed")
            and permissions.is_risk_session_allowed("run_sarlab_pipeline", ["package_install"])
        ):
            return {"behavior": "allow"}
        return {
            "behavior": "ask",
            "tool_name": tool_name,
            "description": (
                "Install optional 'sarlab' package from PyPI into isolated plugin folder "
                "(~/.aery-qgis/packages)"
            ),
            "risk_level": "high",
            "risk_categories": ["package_install"],
        }

    if tool_name in ALWAYS_DESTRUCTIVE_TOOLS:
        desc = (
            f"Remove existing project layer '{params.get('layer_name', '')}' (does not delete file on disk)"
            if tool_name == "remove_layer"
            else f"Run {tool_name}"
        )
        return {
            "behavior": "ask",
            "tool_name": tool_name,
            "description": desc,
            "risk_level": "high",
            "risk_categories": ["destructive_tool"],
        }
    return {"behavior": "allow"}
