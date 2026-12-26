"""ToolRegistry registration for all 7 Wave 2 consolidated GIS engines."""

from __future__ import annotations

import asyncio
import json


def register_wave2_tools(registry) -> None:
    """Register the 7 Wave 2 consolidated tools on ``ToolRegistry``."""

    def _make_qgis_exec(mod_name: str, fn_name: str):
        async def _exec(params: dict) -> str:
            payload = dict(params or {})
            code = (
                "import json\n"
                f"from {mod_name} import {fn_name}\n"
                f"_params = json.loads({json.dumps(json.dumps(payload))})\n"
                f"result = json.dumps({fn_name}(**_params, iface=iface), default=str)\n"
            )
            return await registry._execute_qgis_code({"code": code})
        return _exec

    async def _exec_search_open_data(params: dict) -> str:
        from aery_plugin.tool_project_ops import search_open_data
        res = await asyncio.to_thread(
            search_open_data,
            query=params.get("query", ""),
            portal=params.get("portal", "auto"),
            portal_url=params.get("portal_url", ""),
            limit=int(params.get("limit", 10) or 10),
        )
        return json.dumps(res, ensure_ascii=False)

    registry.register({
        "name": "project_hygiene",
        "description": "Audit, persist, snapshot, package, repair, or inspect plugins in the QGIS project.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "verify_run", "diagnose", "make_layers_permanent",
                        "checkpoint_save", "checkpoint_undo", "package_project",
                        "repair_paths", "list_plugins", "trigger_plugin_action",
                    ],
                },
                "output_path": {"type": "string"},
                "output_gpkg": {"type": "string"},
                "layer_names": {"type": "array", "items": {"type": "string"}},
                "label": {"type": "string"},
                "checkpoint_id": {"type": "string"},
                "format": {"type": "string", "enum": ["gpkg", "zip"]},
                "search_dir": {"type": "string"},
                "plugin_name": {"type": "string"},
                "action_text": {"type": "string"},
            },
            "required": ["action"],
        },
        "execute": _make_qgis_exec("aery_plugin.tool_project_ops", "project_hygiene"),
    })

    registry.register({
        "name": "search_open_data",
        "description": "Search zero-account public open-data portals (HDX, OpenDataSoft, CKAN, Socrata, ArcGIS Hub) for geospatial datasets.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "portal": {"type": "string", "enum": ["auto", "hdx", "opendatasoft", "ckan", "socrata", "arcgis_hub"]},
                "portal_url": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
        "execute": _exec_search_open_data,
    })

    registry.register({
        "name": "analyze_hydrology",
        "description": "Pure-Python DEM hydrology (zero GRASS dependency): Priority-Flood fill, D8 flow acc, TWI, watershed delineation, Strahler streams.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["fill_and_flow", "delineate_watershed", "extract_streams"]},
                "dem_layer": {"type": "string"},
                "pour_lon": {"type": "number"},
                "pour_lat": {"type": "number"},
                "pour_layer": {"type": "string"},
                "snap_cells": {"type": "integer"},
                "min_cells": {"type": "integer"},
                "min_area_km2": {"type": "number"},
                "output_dir": {"type": "string"},
            },
            "required": ["action", "dem_layer"],
        },
        "execute": _make_qgis_exec("aery_plugin.tool_hydrology", "analyze_hydrology"),
    })

    registry.register({
        "name": "analyze_network_access",
        "description": "Road-network Dijkstra isochrones (auto-UTM), OSRM routing, and bilinear DEM elevation profile charts.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["isochrone", "route", "elevation_profile"]},
                "roads_layer": {"type": "string"},
                "origins_layer": {"type": "string"},
                "origin_lon": {"type": "number"},
                "origin_lat": {"type": "number"},
                "dest_lon": {"type": "number"},
                "dest_lat": {"type": "number"},
                "intervals_min": {"type": "array", "items": {"type": "number"}},
                "distances_m": {"type": "array", "items": {"type": "number"}},
                "travel_mode": {"type": "string", "enum": ["driving", "walking", "cycling"]},
                "snap_m": {"type": "number"},
                "dem_layer": {"type": "string"},
                "line_layer": {"type": "string"},
                "coords": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                "samples": {"type": "integer"},
                "output_png": {"type": "string"},
            },
            "required": ["action"],
        },
        "execute": _make_qgis_exec("aery_plugin.tool_network", "analyze_network_access"),
    })

    registry.register({
        "name": "analyze_spatial_stats",
        "description": "Spatial statistics (Getis-Ord Gi* + FDR, Global/Local Moran's I LISA, Standard Deviational Ellipses) and 6-rule vector topology QA.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["hotspots", "moran", "sde", "topology_check"]},
                "layer_name": {"type": "string"},
                "field": {"type": "string"},
                "weights_mode": {"type": "string", "enum": ["queen", "rook", "k_nearest", "distance_band"]},
                "k": {"type": "integer"},
                "dist_m": {"type": "number"},
                "fdr": {"type": "boolean"},
                "permutations": {"type": "integer"},
                "seed": {"type": "integer"},
                "weight_field": {"type": "string"},
                "group_field": {"type": "string"},
                "n_std": {"type": "number"},
                "rules": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action", "layer_name"],
        },
        "execute": _make_qgis_exec("aery_plugin.tool_spatial_stats", "analyze_spatial_stats"),
    })

    registry.register({
        "name": "analyze_terrain_advanced",
        "description": "Terrain relief (LRM, SVF, openness, multi-dir hillshade), anomaly detection, DGGS grids (geohash/olc), and equal-area parcel splitting.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["relief_suite", "detect_anomalies", "create_grid", "split_parcel"]},
                "dem_layer": {"type": "string"},
                "products": {"type": "array", "items": {"type": "string"}},
                "radius_px": {"type": "integer"},
                "z_thresh": {"type": "number"},
                "min_area_m2": {"type": "number"},
                "grid_type": {"type": "string", "enum": ["geohash", "olc", "square", "hex"]},
                "bbox": {"type": "array", "items": {"type": "number"}},
                "aoi_layer": {"type": "string"},
                "precision": {"type": "integer"},
                "layer_name": {"type": "string"},
                "parts": {"type": "integer"},
                "lot_area_m2": {"type": "number"},
                "azimuth": {"type": "number"},
                "output_dir": {"type": "string"},
            },
            "required": ["action"],
        },
        "execute": _make_qgis_exec("aery_plugin.tool_terrain_adv", "analyze_terrain_advanced"),
    })

    registry.register({
        "name": "create_report_artifact",
        "description": "Create antialiased Qt charts (PNG), zero-dependency Word (.docx) reports, or self-contained base64 HTML reports.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["chart", "docx_report", "html_report"]},
                "output_path": {"type": "string"},
                "title": {"type": "string"},
                "subtitle": {"type": "string"},
                "layer_name": {"type": "string"},
                "x_field": {"type": "string"},
                "y_field": {"type": "string"},
                "chart_type": {"type": "string", "enum": ["histogram", "bar", "scatter", "line"]},
                "color_by_renderer": {"type": "boolean"},
                "sections": {"type": "array", "items": {"type": "object"}},
                "kpis": {"type": "array", "items": {"type": "object"}},
                "include_layers": {"type": "boolean"},
            },
            "required": ["action"],
        },
        "execute": _make_qgis_exec("aery_plugin.tool_reports", "create_report_artifact"),
    })
