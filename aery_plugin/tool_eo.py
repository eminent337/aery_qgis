"""Earth-Observation, STAC, satellite swath, geodetic, and place-boundary tools."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from aery_plugin.logger import logger


def register_eo_tools(registry: Any) -> None:
    """Register all 9 EO/STAC/boundary/geocoding/polygon tools on ``registry``."""

    async def _resolve_eo_bbox(bbox_param: Any, aoi_layer: Any = None) -> list[float]:
        aoi_name = str(aoi_layer or "").strip()
        if aoi_name:
            if registry.executor is not None:
                code = (
                    "from aery_plugin.eo_stac import get_layer_wgs84_bbox\n"
                    f"result = {{'bbox': get_layer_wgs84_bbox({aoi_name!r})}}\n"
                )
                raw = await registry._execute_qgis_code({"code": code})
                parsed = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
                bb = parsed.get("bbox")
            else:
                from aery_plugin import eo_stac
                bb = eo_stac.get_layer_wgs84_bbox(aoi_name)
            if isinstance(bb, list) and len(bb) == 4:
                return [float(v) for v in bb]
            raise ValueError(f"AOI layer '{aoi_name}' not found or has empty extent.")
        if isinstance(bbox_param, (list, tuple)) and len(bbox_param) == 4:
            from aery_plugin import eo_stac
            clean, _ = eo_stac.sanitize_wgs84_bbox(bbox_param)
            return clean
        code = (
            "from aery_plugin.eo_stac import get_canvas_wgs84_bbox\n"
            "result = {'bbox': get_canvas_wgs84_bbox(iface)}\n"
        )
        raw = await registry._execute_qgis_code({"code": code})
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
        bbox = parsed.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            return [float(v) for v in bbox]
        raise ValueError(
            "No bounding box available. Provide bbox [west, south, east, north] "
            "or zoom to an area on the map canvas first."
        )

    async def _resolve_eo_center(lat_param: Any, lon_param: Any) -> dict[str, float]:
        if isinstance(lat_param, (int, float)) and isinstance(lon_param, (int, float)):
            return {"lat": float(lat_param), "lon": float(lon_param)}
        code = (
            "from aery_plugin.eo_sensors import get_canvas_wgs84_center\n"
            "result = {'center': get_canvas_wgs84_center(iface)}\n"
        )
        raw = await registry._execute_qgis_code({"code": code})
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
        center = parsed.get("center")
        if isinstance(center, dict) and "lat" in center and "lon" in center:
            return {"lat": float(center["lat"]), "lon": float(center["lon"])}
        raise ValueError(
            "No coordinates available. Provide both lat and lon or zoom to an area on the map canvas first."
        )

    async def _search_sentinel1_live_scenes(params: dict) -> str:
        from aery_plugin import eo_stac

        bbox = await _resolve_eo_bbox(params.get("bbox"), params.get("aoi_layer"))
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
        if scenes and (add_radar or add_fp) and registry.executor is not None:
            code = (
                "from aery_plugin.eo_stac import mount_sentinel1_layers_in_qgis\n"
                f"result = mount_sentinel1_layers_in_qgis({scenes!r}, "
                f"polarization={pol!r}, add_radar_layer={add_radar!r}, "
                f"add_footprints_to_map={add_fp!r}, bbox={bbox!r}, iface=iface)\n"
            )
            raw = await registry._execute_qgis_code({"code": code})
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

        dates = sorted(str(s.get("datetime") or "")[:10] for s in out_scenes if s.get("datetime"))
        extra_meta: dict[str, Any] = {}
        if dates:
            extra_meta["date_range_returned"] = [dates[0], dates[-1]]
            if (
                int(params.get("days_back", 45)) >= 90
                and not params.get("start_date")
                and not params.get("end_date")
                and not params.get("year")
            ):
                extra_meta["season_warning"] = (
                    f"Results are newest-first ({dates[0]} to {dates[-1]}). "
                    "Pass explicit start_date/end_date to query a different season (e.g. wet season)."
                )

        return json.dumps({
            "bbox": bbox,
            "area_km": eo_stac.box_side_km(bbox),
            "count": len(out_scenes),
            "scenes": out_scenes,
            **extra_meta,
            **mount_info,
        }, indent=2)

    async def _search_sentinel2_recent_scenes(params: dict) -> str:
        from aery_plugin import eo_stac

        bbox = await _resolve_eo_bbox(params.get("bbox"), params.get("aoi_layer"))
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
        if scenes and (add_fp or load_vis) and registry.executor is not None:
            code = (
                "from aery_plugin.eo_stac import mount_sentinel2_layers_in_qgis\n"
                f"result = mount_sentinel2_layers_in_qgis({scenes!r}, "
                f"add_footprints_to_map={add_fp!r}, load_newest_visual={load_vis!r}, "
                f"bbox={bbox!r}, iface=iface)\n"
            )
            raw = await registry._execute_qgis_code({"code": code})
            try:
                mount_info = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                mount_info = {}

        out_scenes = [
            {
                "id": s.get("id"),
                "datetime": s.get("datetime"),
                "cloudCover": s.get("cloudCover"),
                "aoiCoveragePct": s.get("aoiCoveragePct"),
                "epsg": s.get("epsg"),
                "bbox": s.get("bbox"),
                "assets": s.get("assets"),
            }
            for s in scenes
        ]
        dates = sorted(str(s.get("datetime") or "")[:10] for s in out_scenes if s.get("datetime"))
        extra_meta: dict[str, Any] = {}
        if dates:
            extra_meta["date_range_returned"] = [dates[0], dates[-1]]
            if (
                int(params.get("days_back", 45)) >= 90
                and not params.get("start_date")
                and not params.get("end_date")
                and not params.get("year")
            ):
                extra_meta["season_warning"] = (
                    f"Results are newest-first ({dates[0]} to {dates[-1]}). "
                    "Pass explicit start_date/end_date to query a different season (e.g. wet season)."
                )

        if out_scenes and all((s.get("aoiCoveragePct") or 0) == 0 for s in out_scenes):
            extra_meta["bbox_warning"] = (
                "None of the returned scenes overlap the requested bbox (aoiCoveragePct=0). "
                "Pass aoi_layer='<study layer>' instead of manual coordinates."
            )
            if registry.executor is not None:
                try:
                    raw_sug = await registry._execute_qgis_code({
                        "code": (
                            "from aery_plugin.eo_stac import get_study_vector_wgs84_bbox\n"
                            "result = get_study_vector_wgs84_bbox() or {}\n"
                        )
                    })
                    sug = json.loads(raw_sug) if isinstance(raw_sug, str) and raw_sug.strip().startswith("{") else {}
                    if sug.get("layer_name") and sug.get("bbox"):
                        extra_meta["suggested_aoi_layer"] = sug["layer_name"]
                        extra_meta["suggested_bbox"] = sug["bbox"]
                except Exception:
                    pass

        return json.dumps({
            "bbox": bbox,
            "area_km": eo_stac.box_side_km(bbox),
            "count": len(out_scenes),
            "scenes": out_scenes,
            **extra_meta,
            **mount_info,
        }, indent=2)

    async def _fetch_place_boundary(params: dict) -> str:
        from aery_plugin import eo_stac

        place = str(params.get("place") or "").strip()
        if not place:
            raise ValueError("place is required")
        layer_name = params.get("layer_name")
        color = str(params.get("color") or "#19868f")
        allow_parent_fallback = bool(params.get("allow_parent_fallback", False))
        boundary_data = await asyncio.to_thread(
            eo_stac.fetch_place_boundary_geojson,
            place,
            allow_parent_fallback=allow_parent_fallback,
        )
        if not boundary_data.get("feature_collection"):
            return json.dumps({
                "found_exact_boundary": False,
                "is_exact_match": False,
                "place": boundary_data.get("place", place),
                "display_name": boundary_data.get("matched_name", place),
                "query_point": boundary_data.get("query_point"),
                "nominatim_bbox": boundary_data.get("nominatim_bbox"),
                "parent_admin_options": boundary_data.get("parent_admin_options", []),
                "geometry_source": "none",
                "guidance": (
                    "No exact OSM/Overpass polygon boundary exists for this place, so no layer was added. "
                    "To map it anyway: use geocode_place (with near_viewport=True or viewbox) + web_search/"
                    "web_fetch (or Overpass via run_qgis_code) to identify bordering towns, roads, junctions, "
                    "or published coordinates, then call draw_polygon_layer(dashed=True, "
                    "boundary_type='approximate_landmark_derived', source_note=...) and verify with capture_canvas. "
                    "Only re-call fetch_place_boundary(..., allow_parent_fallback=True) if the user wants the "
                    "broader parent administrative district."
                ),
            }, indent=2)

        if registry.executor is None:
            return json.dumps({k: v for k, v in boundary_data.items() if k != "feature_collection"}, indent=2)

        code = (
            "from aery_plugin.eo_stac import mount_place_boundary_in_qgis\n"
            f"result = mount_place_boundary_in_qgis({boundary_data!r}, "
            f"layer_name={layer_name!r}, color_hex={color!r}, iface=iface)\n"
        )
        raw = await registry._execute_qgis_code({"code": code})
        try:
            mounted = json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            return raw
        mounted.update({
            "found_exact_boundary": bool(boundary_data.get("found_exact_boundary", False)),
            "is_exact_match": bool(boundary_data.get("is_exact_match", False)),
            "query_point": boundary_data.get("query_point"),
            "parent_admin_options": boundary_data.get("parent_admin_options", []),
        })
        return json.dumps(mounted, indent=2)

    async def _geocode_place(params: dict) -> str:
        from aery_plugin import eo_stac

        layer_name = str(params.get("layer_name") or "").strip()
        address_field = str(params.get("address_field") or "").strip()
        if layer_name and address_field:
            payload = {
                "layer_name": layer_name,
                "address_field": address_field,
                "city_field": str(params.get("city_field") or "").strip(),
                "country": str(params.get("country") or "").strip(),
                "max_rows": int(params.get("max_rows", 500) or 500),
                "repair_encoding": bool(params.get("repair_encoding", True)),
            }
            if registry.executor is None:
                from aery_plugin.tool_wave3_gis import geocode_table_layer
                res = await asyncio.to_thread(geocode_table_layer, **payload)
                return json.dumps(res, indent=2)
            code = (
                "import json\n"
                "from aery_plugin.tool_wave3_gis import geocode_table_layer\n"
                f"_params = json.loads({json.dumps(json.dumps(payload))})\n"
                "result = geocode_table_layer(**_params, iface=iface)\n"
            )
            return await registry._execute_qgis_code({"code": code})

        query = str(params.get("query") or "").strip()
        if not query:
            raise ValueError("Provide 'query' for single place lookup or 'layer_name' + 'address_field' for batch table geocoding.")
        limit = int(params.get("limit", 5))
        viewbox = params.get("viewbox")
        if viewbox is None and bool(params.get("near_viewport", False)) and registry.executor is not None:
            try:
                viewbox = await _resolve_eo_bbox(None)
            except Exception:
                viewbox = None
        candidates = await asyncio.to_thread(
            eo_stac.geocode_place_candidates,
            query,
            limit=limit,
            viewbox=viewbox,
        )
        return json.dumps({
            "query": query,
            "count": len(candidates),
            "candidates": candidates,
        }, indent=2)

    async def _draw_polygon_layer(params: dict) -> str:
        from aery_plugin import eo_stac

        layer_name = str(params.get("layer_name") or "").strip()
        if not layer_name:
            raise ValueError("layer_name is required")
        coordinates = params.get("coordinates")
        crs = str(params.get("crs") or "EPSG:4326")
        color = str(params.get("color") or "#19868f")
        dashed = bool(params.get("dashed", False))
        source_note = str(params.get("source_note") or "")
        boundary_type = str(params.get("boundary_type") or "custom_aoi")
        replace_existing = bool(params.get("replace_existing", True))
        zoom_to_layer = bool(params.get("zoom_to_layer", True))

        polygon_data = eo_stac.build_custom_polygon_geojson(
            coordinates=coordinates,
            layer_name=layer_name,
            crs=crs,
            source_note=source_note,
            boundary_type=boundary_type,
        )
        if registry.executor is None:
            return json.dumps({k: v for k, v in polygon_data.items() if k != "feature_collection"}, indent=2)

        code = (
            "from aery_plugin.eo_stac import mount_custom_polygon_in_qgis\n"
            f"result = mount_custom_polygon_in_qgis({polygon_data!r}, "
            f"layer_name={layer_name!r}, color_hex={color!r}, "
            f"dashed={dashed!r}, replace_existing={replace_existing!r}, "
            f"zoom_to_layer={zoom_to_layer!r}, iface=iface)\n"
        )
        return await registry._execute_qgis_code({"code": code})

    async def _compute_satellite_swath_footprint(params: dict) -> str:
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

        center = await _resolve_eo_center(params.get("lat"), params.get("lon"))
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
        if params.get("add_to_map", True) and registry.executor is not None:
            fc = {"type": "FeatureCollection", "features": [feature]}
            name = (str(params.get("layer_name") or "").strip()) or f"{sensor['label']} Swath ({alt_km:g} km)"
            is_sar = sensor.get("imagingMode") == "side_looking_sar"
            zoom_to_layer = bool(params.get("zoom_to_layer", False))
            code = (
                "from aery_plugin.eo_sensors import mount_swath_footprint_in_qgis\n"
                f"result = mount_swath_footprint_in_qgis({fc!r}, layer_name={name!r}, is_sar={is_sar!r}, zoom_to_layer={zoom_to_layer!r}, iface=iface)\n"
            )
            raw = await registry._execute_qgis_code({"code": code})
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

    async def _convert_geodetic_height(params: dict) -> str:
        from aery_plugin import eo_sensors

        mode = str(params.get("mode") or "")
        if mode == "orthometric_to_ellipsoidal":
            h_m, n_m = params.get("height_m"), params.get("geoid_undulation_m")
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
            h_m, n_m = params.get("height_m"), params.get("geoid_undulation_m")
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
            center = await _resolve_eo_center(params.get("lat"), params.get("lon"))
            rname = params.get("raster_layer")
            code = (
                "from aery_plugin.eo_sensors import sample_qgis_dem_elevation\n"
                f"result = sample_qgis_dem_elevation({center['lat']!r}, {center['lon']!r}, layer_name={rname!r})\n"
            )
            raw = await registry._execute_qgis_code({"code": code})
            try:
                sample = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                sample = {"supported": False, "reason": str(raw)}
            return json.dumps({"mode": mode, **center, **sample}, indent=2)
        raise ValueError(f"Unsupported mode: {mode}")

    async def _search_stac(params: dict) -> str:
        from aery_plugin import eo_stac
        from aery_plugin.geospatial_tools import search_stac
        collection = params.get("collection", "sentinel-2-l2a")
        aoi_layer = params.get("aoi_layer")
        bbox = params.get("bbox")
        if aoi_layer:
            bbox = await _resolve_eo_bbox(bbox, aoi_layer)
        elif isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            bbox, _ = eo_stac.sanitize_wgs84_bbox(bbox)
        time_range = params.get("time_range")
        max_items = int(params.get("max_items", 5))
        endpoint = params.get("endpoint", "https://planetarycomputer.microsoft.com/api/stac/v1")
        max_cloud_cover = params.get("max_cloud_cover")
        res = await asyncio.to_thread(
            search_stac, collection, bbox, time_range, max_items, endpoint, max_cloud_cover
        )
        return json.dumps(res, indent=2)

    async def _load_cog_layer(params: dict) -> str:
        url = str(params.get("url") or "").strip()
        urls = params.get("urls")
        layer_name = params.get("layer_name", "Satellite COG")
        probe = params.get("probe", True)
        zoom_to_layer = params.get("zoom_to_layer", True)
        background = params.get("background", False)
        code = f"""
from aery_plugin.geospatial_tools import load_cog_layer
res = load_cog_layer({repr(url)}, {repr(layer_name)}, iface=iface, probe={repr(bool(probe))}, zoom_to_layer={repr(bool(zoom_to_layer))}, background={repr(bool(background))}, urls={repr(urls)})
if res.get("queued"):
    result = f"Queued background QgsTask to load COG '{{res.get('layer_name')}}'."
elif res.get("success"):
    result = f"COG layer loaded: {{res.get('layer_name')}} (CRS: {{res.get('crs')}}, zoomed: {{res.get('zoomed')}}, canvas_crs: {{res.get('canvas_crs')}})"
else:
    result = f"Failed: {{res.get('error')}}"
if res.get("detail"):
    result += f" — {{res.get('detail')}}"
if res.get("partial_coverage_warning"):
    result += f"\\nWARNING: {{res.get('partial_coverage_warning')}}"
"""
        return await registry._execute_qgis_code({"code": code})

    registry.register({
        "name": "search_stac",
        "description": (
            "Preferred QGIS-native source for downloadable Cloud-Optimized GeoTIFFs (DEMs and satellite imagery) "
            "that work directly with all QGIS/GDAL/GRASS/SAGA tools. Searches Microsoft Planetary Computer or "
            "Earth Search by collection (e.g. 'cop-dem-glo-30' for 30m Copernicus DEM, 'sentinel-2-l2a', "
            "'landsat-c2-l2', 'sentinel-1-rtc', 'naip'), bounding box, datetime, and optional max_cloud_cover. "
            "Optical collections are auto-ranked by bbox-center containment, overlap, cloud cover, and recency."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "collection": {"type": "string", "description": "STAC collection ID (e.g. 'cop-dem-glo-30', 'sentinel-2-l2a', 'landsat-c2-l2', 'sentinel-1-rtc', 'naip')", "default": "sentinel-2-l2a"},
                "aoi_layer": {"type": "string", "description": "Preferred over manual bbox: name of a loaded QGIS layer whose exact WGS84 extent is used for the search (avoids coordinate typos)."},
                "bbox": {"type": "array", "items": {"type": "number"}, "description": "Bounding box [minx, miny, maxx, maxy] in EPSG:4326"},
                "time_range": {"type": "string", "description": "ISO 8601 datetime or range (e.g. '2023-01-01/2023-12-31')"},
                "max_items": {"type": "integer", "description": "Max scenes to return (default: 5)", "default": 5},
                "endpoint": {"type": "string", "description": "STAC API endpoint URL", "default": "https://planetarycomputer.microsoft.com/api/stac/v1"},
                "max_cloud_cover": {"type": "number", "description": "Optional max cloud cover percentage (0-100) for optical imagery."},
            },
            "required": [],
        },
        "execute": _search_stac,
    })

    registry.register({
        "name": "load_cog_layer",
        "description": (
            "Load a remote Cloud-Optimized GeoTIFF (COG) directly into the QGIS map canvas using /vsicurl/ "
            "streaming. Loads real numeric/multi-band GDAL raster pixels (not RGB tiles) usable directly by "
            "native QGIS styling, terrain/slope/hillshade, hydrology, clipping, and export tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Direct HTTP(S) URL to a single COG GeoTIFF file."},
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of COG URLs when a study area spans multiple tiles (builds a seamless VRT mosaic covering 100% of the AOI).",
                },
                "layer_name": {"type": "string", "description": "Display name for the layer in QGIS", "default": "Satellite COG"},
                "probe": {"type": "boolean", "description": "Preflight the URL with a 1-byte ranged GET before loading (default true).", "default": True},
                "zoom_to_layer": {"type": "boolean", "description": "Zoom canvas to the loaded COG layer extent (default true).", "default": True},
                "background": {"type": "boolean", "description": "Validate and mount via a non-blocking QGIS QgsTask (default false; keep false when chaining immediate GDAL clip).", "default": False},
            },
            "required": [],
        },
        "execute": _load_cog_layer,
    })

    registry.register({
        "name": "search_sentinel1_live_scenes",
        "description": (
            "Live & historical zero-key search of Microsoft Planetary Computer STAC "
            "(sentinel-1-rtc, 2014-present) for Sentinel-1 SAR acquisitions over a WGS84 "
            "bbox (defaults to the current QGIS map viewport). Results are sorted newest-first: "
            "for seasonal queries (e.g. wet season May-Oct), ALWAYS pass explicit start_date and "
            "end_date rather than days_back=365 with a small limit. Mounts ALL returned scenes "
            "as toggleable TiTiler XYZ radar backscatter layers (newest ON, earlier dates "
            "preloaded OFF), adds acquisition footprints, and returns free SAS-signed "
            "VV/VH GeoTIFF download URLs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "Optional WGS84 bbox [west, south, east, north]."},
                "aoi_layer": {"type": "string", "description": "Preferred over manual bbox: name of a loaded QGIS layer whose exact WGS84 extent is used for the search (avoids coordinate typos)."},
                "days_back": {"type": "integer", "description": "Days back from today when year/start_date are omitted (newest-first only; default 45).", "default": 45},
                "year": {"type": "integer", "description": "Optional calendar year (2014-2030) for historical passes."},
                "start_date": {"type": "string", "description": "Optional ISO start date (YYYY-MM-DD); required for specific seasonal windows."},
                "end_date": {"type": "string", "description": "Optional ISO end date (YYYY-MM-DD); required for specific seasonal windows."},
                "orbit_state": {"type": "string", "enum": ["ascending", "descending"], "description": "Optional pass direction filter."},
                "polarization": {"type": "string", "enum": ["vv", "vh"], "description": "Radar polarization to render as live tiles (default 'vv').", "default": "vv"},
                "limit": {"type": "integer", "description": "Maximum number of scenes to return (default 5, max 20).", "default": 5},
                "add_radar_layer": {"type": "boolean", "description": "Mount all returned scenes as toggleable XYZ radar layers (newest ON).", "default": True},
                "add_footprints_to_map": {"type": "boolean", "description": "Add real acquisition footprint polygons as a GeoJSON layer.", "default": True},
                "include_download_urls": {"type": "boolean", "description": "Fetch a free keyless SAS token and attach signed VV/VH GeoTIFF URLs.", "default": True},
            },
        },
        "execute": _search_sentinel1_live_scenes,
    })

    registry.register({
        "name": "search_sentinel2_recent_scenes",
        "description": (
            "Fast zero-key live & historical search of Earth Search STAC v1 "
            "(sentinel-2-l2a, 2015-present) for cloud-filtered Sentinel-2 L2A COG scenes "
            "over a WGS84 bbox (defaults to the current QGIS map viewport). Returns scene "
            "IDs, timestamps, cloud %, EPSG, direct COG URLs, adds footprint polygons, "
            "and can optionally load the newest visual COG."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "Optional WGS84 bbox [west, south, east, north]."},
                "aoi_layer": {"type": "string", "description": "Preferred over manual bbox: name of a loaded QGIS layer whose exact WGS84 extent is used for the search (avoids coordinate typos)."},
                "days_back": {"type": "integer", "description": "Days back from today when year/start_date are omitted (default 30).", "default": 30},
                "year": {"type": "integer", "description": "Optional calendar year (2015-2030) for historical scenes."},
                "start_date": {"type": "string", "description": "Optional ISO start date (YYYY-MM-DD)."},
                "end_date": {"type": "string", "description": "Optional ISO end date (YYYY-MM-DD)."},
                "max_cloud_pct": {"type": "number", "description": "Maximum eo:cloud_cover percentage (default 35).", "default": 35},
                "limit": {"type": "integer", "description": "Maximum number of scenes to return (default 5, max 20).", "default": 5},
                "add_footprints_to_map": {"type": "boolean", "description": "Add scene footprint polygons as a GeoJSON layer.", "default": True},
                "load_newest_visual": {"type": "boolean", "description": "Optionally load the newest visual COG via /vsicurl/.", "default": False},
            },
        },
        "execute": _search_sentinel2_recent_scenes,
    })

    registry.register({
        "name": "fetch_place_boundary",
        "description": (
            "ONLY use when the user explicitly asks to draw, show, load, or get a place's "
            "boundary/polygon/outline/AOI — never for plain zoom/move/go-to navigation "
            "(use zoom_to_place instead). Searches Nominatim (rejecting unrelated POIs) and "
            "Overpass for an exact OSM polygon boundary, saves it as GeoJSON, styles, adds, "
            "and zooms to it. Defaults to allow_parent_fallback=false so it returns "
            "found_exact_boundary=false (with query_point & parent_admin_options) instead of "
            "silently adding a wrong parent district polygon."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "place": {"type": "string", "description": "Place name to boundary-fetch, e.g. 'Gbawe, Ghana'."},
                "layer_name": {"type": "string", "description": "Optional custom name for the added boundary layer."},
                "color": {"type": "string", "description": "Optional hex outline/fill color (default '#19868f').", "default": "#19868f"},
                "allow_parent_fallback": {
                    "type": "boolean",
                    "description": "Allow falling back to parent administrative district or bbox if no exact polygon exists (default false).",
                    "default": False,
                },
            },
            "required": ["place"],
        },
        "execute": _fetch_place_boundary,
    })

    registry.register({
        "name": "geocode_place",
        "description": (
            "Look up coordinates/bboxes for a place via Nominatim (single query) OR batch-geocode an "
            "attribute table/layer (`layer_name` + `address_field`) with mojibake repair, query "
            "relaxation, and `<layer> (Geocoded)` + `<layer> (Not Found)` output layers."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Place, landmark, road, or junction name to geocode.", "default": ""},
                "limit": {"type": "integer", "description": "Max candidates to return (1-10, default 5).", "default": 5},
                "near_viewport": {"type": "boolean", "description": "Bias results toward the current QGIS map viewport (default false).", "default": False},
                "viewbox": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Optional [west, south, east, north] WGS84 bbox to bias results.",
                },
                "layer_name": {"type": "string", "description": "Optional table/vector layer name for batch geocoding.", "default": ""},
                "address_field": {"type": "string", "description": "Address column name for batch geocoding.", "default": ""},
                "city_field": {"type": "string", "description": "Optional city column name for batch geocoding.", "default": ""},
                "country": {"type": "string", "description": "Optional country hint for batch geocoding.", "default": ""},
                "max_rows": {"type": "integer", "description": "Max rows to geocode (default 500).", "default": 500},
                "repair_encoding": {"type": "boolean", "description": "Auto-repair UTF-8/Latin1 mojibake (default true).", "default": True},
            },
        },
        "execute": _geocode_place,
    })

    registry.register({
        "name": "draw_polygon_layer",
        "description": (
            "Validate coordinates, auto-close rings, save GeoJSON, style (solid or dashed), "
            "compute geodesic area_km2 and perimeter_km, and add/replace a custom polygon or "
            "multipolygon layer in QGIS. Use for user-supplied survey coordinates, custom AOIs, "
            "or approximate landmark-derived boundaries when fetch_place_boundary has no exact polygon."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layer_name": {"type": "string", "description": "Name for the QGIS vector layer."},
                "coordinates": {
                    "type": "array",
                    "description": "Single ring [[lon, lat], ...], polygon rings [[[lon, lat], ...]], or MultiPolygon [[[[lon, lat], ...]]].",
                },
                "crs": {"type": "string", "description": "CRS of input coordinates (default 'EPSG:4326').", "default": "EPSG:4326"},
                "color": {"type": "string", "description": "Hex outline/fill color (default '#19868f').", "default": "#19868f"},
                "dashed": {"type": "boolean", "description": "Use dashed outline (set true for approximate/landmark-derived boundaries).", "default": False},
                "source_note": {"type": "string", "description": "Provenance note describing how coordinates were derived.", "default": ""},
                "boundary_type": {
                    "type": "string",
                    "enum": ["exact", "survey_coordinates", "approximate_landmark_derived", "custom_aoi"],
                    "description": "Boundary provenance classification.",
                    "default": "custom_aoi",
                },
                "replace_existing": {"type": "boolean", "description": "Replace any existing layer with the exact same name (default true).", "default": True},
                "zoom_to_layer": {"type": "boolean", "description": "Zoom canvas to the drawn polygon (default true).", "default": True},
            },
            "required": ["layer_name", "coordinates"],
        },
        "execute": _draw_polygon_layer,
    })

    registry.register({
        "name": "compute_satellite_swath_footprint",
        "description": (
            "Look up any of the 62 bundled EO/SAR satellites by name or NORAD ID, compute "
            "its cross-track swath bands and closed WGS84 GeoJSON footprint polygon over a "
            "location (defaulting to map center), and optionally add it as a styled QGIS layer."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "sensor_query": {"type": "string", "description": "Satellite name, ID, or constellation."},
                "norad_id": {"type": "integer", "description": "NORAD catalog ID (e.g. 39634 for Sentinel-1A)."},
                "lat": {"type": "number", "description": "Sub-satellite nadir latitude in degrees."},
                "lon": {"type": "number", "description": "Sub-satellite nadir longitude in degrees."},
                "heading_deg": {"type": "number", "description": "Ground track heading CW from north (default 192).", "default": 192},
                "altitude_km": {"type": "number", "description": "Optional orbital altitude override in km."},
                "add_to_map": {"type": "boolean", "description": "Add swath polygon into QGIS (default true).", "default": True},
                "zoom_to_layer": {"type": "boolean", "description": "Zoom canvas to the swath footprint (default false to preserve study-area zoom).", "default": False},
                "layer_name": {"type": "string", "description": "Optional custom name for the added swath layer."},
            },
        },
        "execute": _compute_satellite_swath_footprint,
    })

    registry.register({
        "name": "convert_geodetic_height",
        "description": (
            "Convert between orthometric height H (MSL) and WGS84 ellipsoidal height h "
            "using geoid undulation N (h = H + N, H = h - N), or sample live surface "
            "elevation from a loaded single-band DEM raster layer in QGIS."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["orthometric_to_ellipsoidal", "ellipsoidal_to_orthometric", "query_surface"], "description": "Datum conversion direction or loaded DEM sampling."},
                "height_m": {"type": "number", "description": "Input height in metres."},
                "geoid_undulation_m": {"type": "number", "description": "Geoid undulation N in metres."},
                "lat": {"type": "number", "description": "Latitude in degrees for query_surface."},
                "lon": {"type": "number", "description": "Longitude in degrees for query_surface."},
                "raster_layer": {"type": "string", "description": "Optional name of a loaded DEM raster layer."},
            },
            "required": ["mode"],
        },
        "execute": _convert_geodetic_height,
    })
