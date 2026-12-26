"""Earth-Observation Imaging Sensor Pack, Swath Footprint Engine & Geodetic Heights.

Stdlib-only Python port of Aerynel Desktop's ``satellite-sensors.ts`` and
``convert_geodetic_height`` (adapted conceptually from
``bilawalsidhu/gods-eye-view``, MIT License), with native QGIS helpers for
mounting swath polygons and sampling loaded DEM rasters.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from typing import Any, Optional

ORBITAL_MIN_ALTITUDE_M = 30_000.0
MAX_SCENE_HALF_KM = 100.0
EARTH_RADIUS_KM = 6371.0088
DEG2RAD = math.pi / 180.0
RAD2DEG = 180.0 / math.pi
SCENE_EDGE_STEPS = 8
NADIR_SEGMENTS = 64

_IMAGING_MODES = frozenset({
    "continuous_pushbroom",
    "tasked_agile",
    "side_looking_sar",
    "geostationary",
})
_LOOK_SIDES = frozenset({"right", "left", "both"})
_USUAL_LOOK_SIDES = frozenset({"right", "left"})

_SENSOR_INDEX_CACHE: Optional[dict[str, Any]] = None


def _default_pack_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "imaging-sensors.json")


def _off_nadir_deg(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value < 90:
        return float(value)
    return None


def incidence_range(value: Any) -> Optional[tuple[float, float]]:
    """Validate a ``[near, far]`` incidence angle pair in degrees (0 <= near < far < 90)."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    near, far = value[0], value[1]
    if not isinstance(near, (int, float)) or not isinstance(far, (int, float)):
        return None
    if not math.isfinite(near) or not math.isfinite(far):
        return None
    if near < 0 or far >= 90 or near >= far:
        return None
    return (float(near), float(far))


def index_imaging_sensors(pack: dict[str, Any]) -> dict[str, Any]:
    """Index a raw sensor pack JSON by NORAD ID, sensor ID, and regex name pattern."""
    by_norad: dict[int, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    patterns: list[tuple[re.Pattern[str], dict[str, Any]]] = []
    all_sensors: list[dict[str, Any]] = []

    entries = pack.get("entries") if isinstance(pack, dict) else []
    for entry in (entries if isinstance(entries, list) else []):
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        raw_modes = entry.get("modes") if isinstance(entry.get("modes"), list) else []
        modes: list[dict[str, Any]] = []
        for m in raw_modes:
            if not isinstance(m, dict):
                continue
            inc = incidence_range(m.get("incidenceDeg"))
            mode_spec: dict[str, Any] = {
                "name": str(m.get("name") or "Standard"),
                "swathKm": float(m["swathKm"]) if isinstance(m.get("swathKm"), (int, float)) and math.isfinite(m["swathKm"]) else None,
                "gsdM": float(m["gsdM"]) if isinstance(m.get("gsdM"), (int, float)) and math.isfinite(m["gsdM"]) else None,
            }
            if inc is not None:
                mode_spec["incidenceDeg"] = inc
            modes.append(mode_spec)

        std_raw = entry.get("standardMode")
        std_idx = std_raw if isinstance(std_raw, int) and not isinstance(std_raw, bool) and 0 <= std_raw < len(modes) else None

        sensor: dict[str, Any] = {
            "id": str(entry["id"]),
            "label": str(entry.get("label") or entry["id"]),
            "operator": entry.get("operator") if isinstance(entry.get("operator"), str) else None,
            "sensor": str(entry.get("sensor") or ""),
            "type": str(entry.get("type") or ""),
            "altitudeKm": float(entry["altitudeKm"]) if isinstance(entry.get("altitudeKm"), (int, float)) and math.isfinite(entry["altitudeKm"]) else None,
            "modes": modes,
            "narrowestSwathKm": float(entry["narrowestSwathKm"]) if isinstance(entry.get("narrowestSwathKm"), (int, float)) and math.isfinite(entry["narrowestSwathKm"]) else None,
            "swathConfirmed": entry.get("swathConfirmed") is True,
            "imagingMode": entry.get("imagingMode") if entry.get("imagingMode") in _IMAGING_MODES else None,
            "maxOffNadirDeg": _off_nadir_deg(entry.get("maxOffNadirDeg")),
            "lookSide": entry.get("lookSide") if entry.get("lookSide") in _LOOK_SIDES else None,
            "usualLookSide": entry.get("usualLookSide") if entry.get("usualLookSide") in _USUAL_LOOK_SIDES else None,
            "incidenceDeg": incidence_range(entry.get("incidenceDeg")),
            "standardMode": std_idx,
            "usualOffNadirDeg": _off_nadir_deg(entry.get("usualOffNadirDeg")),
            "usualIncidenceDeg": incidence_range(entry.get("usualIncidenceDeg")),
            "tasked": entry.get("tasked") if isinstance(entry.get("tasked"), bool) else None,
            "needsDaylight": entry.get("needsDaylight") if isinstance(entry.get("needsDaylight"), bool) else None,
            "constellation": entry.get("constellation") if isinstance(entry.get("constellation"), str) else None,
            "sources": list(entry["sources"]) if isinstance(entry.get("sources"), list) else [],
            "unverified": list(entry["unverified"]) if isinstance(entry.get("unverified"), list) else [],
        }
        all_sensors.append(sensor)
        by_id[sensor["id"]] = sensor
        match_cfg = entry.get("match") if isinstance(entry.get("match"), dict) else {}
        for norad in (match_cfg.get("norad") if isinstance(match_cfg.get("norad"), list) else []):
            if isinstance(norad, int) and not isinstance(norad, bool):
                by_norad[norad] = sensor
        name_regex = match_cfg.get("nameRegex")
        if isinstance(name_regex, str) and name_regex:
            try:
                patterns.append((re.compile(name_regex, re.IGNORECASE), sensor))
            except re.error:
                pass

    return {"byNorad": by_norad, "byId": by_id, "patterns": patterns, "all": all_sensors}


def load_sensor_index(path: Optional[str] = None) -> dict[str, Any]:
    """Lazily load and cache the bundled 62-satellite EO/SAR sensor pack."""
    global _SENSOR_INDEX_CACHE
    if path is None and _SENSOR_INDEX_CACHE is not None:
        return _SENSOR_INDEX_CACHE
    target = path or _default_pack_path()
    with open(target, "r", encoding="utf-8") as fh:
        pack = json.load(fh)
    idx = index_imaging_sensors(pack)
    if path is None:
        _SENSOR_INDEX_CACHE = idx
    return idx


def match_imaging_sensor(
    *,
    sensor_id: Optional[str] = None,
    norad_id: Optional[int] = None,
    name: Optional[str] = None,
    index: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    idx = index or load_sensor_index()
    if sensor_id and sensor_id in idx["byId"]:
        return idx["byId"][sensor_id]
    if isinstance(norad_id, int) and not isinstance(norad_id, bool) and norad_id in idx["byNorad"]:
        return idx["byNorad"][norad_id]
    if name:
        trimmed = name.strip()
        for pat, sensor in idx["patterns"]:
            if pat.search(trimmed):
                return sensor
    return None


def resolve_sensor(
    sensor_query: Optional[str] = None,
    norad_id: Optional[int] = None,
    index: Optional[dict[str, Any]] = None,
) -> tuple[Optional[dict[str, Any]], list[str]]:
    """Resolve a sensor by ID, NORAD ID, regex, or substring fallback."""
    idx = index or load_sensor_index()
    direct = match_imaging_sensor(sensor_id=sensor_query, norad_id=norad_id, name=sensor_query, index=idx)
    if direct is not None:
        return direct, []
    q = (sensor_query or "").strip().lower()
    if not q:
        return None, [s["label"] for s in idx["all"][:8]]
    matches = [
        s for s in idx["all"]
        if q in " ".join([s["id"], s["label"], s["sensor"], s["constellation"] or ""]).lower()
    ]
    if matches:
        return matches[0], [s["label"] for s in matches[1:6]]
    return None, [s["label"] for s in idx["all"][:8]]


def _ground_range_km_from_incidence(incidence_deg: float, altitude_km: float) -> float:
    theta = incidence_deg * DEG2RAD
    sin_alpha = (EARTH_RADIUS_KM / (EARTH_RADIUS_KM + altitude_km)) * math.sin(theta)
    alpha = math.asin(max(-1.0, min(1.0, sin_alpha)))
    gamma = max(0.0, theta - alpha)
    return EARTH_RADIUS_KM * gamma


def compute_swath_bands(sensor: dict[str, Any], altitude_km: Optional[float] = None) -> list[dict[str, Any]]:
    """Compute cross-track ground swath band(s) for SAR or optical EO sensors."""
    alt = float(altitude_km) if isinstance(altitude_km, (int, float)) and math.isfinite(altitude_km) and altitude_km > 0 else sensor.get("altitudeKm")
    if not alt or alt <= 0:
        return []
    modes = sensor.get("modes") or []
    std_idx = sensor.get("standardMode")
    std_mode = modes[std_idx] if isinstance(std_idx, int) and 0 <= std_idx < len(modes) else (modes[0] if modes else None)
    imode = sensor.get("imagingMode")

    if imode == "side_looking_sar":
        inc = (std_mode.get("incidenceDeg") if std_mode else None) or sensor.get("usualIncidenceDeg") or sensor.get("incidenceDeg")
        if not inc:
            return []
        near_km = _ground_range_km_from_incidence(inc[0], alt)
        far_km = _ground_range_km_from_incidence(inc[1], alt)
        if far_km <= near_km:
            return []
        side = sensor.get("usualLookSide") or ("left" if sensor.get("lookSide") == "left" else "right")
        signed_from = -far_km if side == "left" else near_km
        signed_to = -near_km if side == "left" else far_km
        return [{
            "fromKm": round(signed_from, 3),
            "toKm": round(signed_to, 3),
            "modeName": (std_mode.get("name") if std_mode else None) or sensor.get("sensor") or "",
            "lookSide": side,
            "incidenceDeg": [inc[0], inc[1]],
        }]

    if imode in ("continuous_pushbroom", "tasked_agile"):
        swath_km = (std_mode.get("swathKm") if std_mode else None) or sensor.get("narrowestSwathKm")
        if not swath_km or swath_km <= 0:
            return []
        half = swath_km / 2.0
        return [{
            "fromKm": round(-half, 3),
            "toKm": round(half, 3),
            "modeName": (std_mode.get("name") if std_mode else None) or sensor.get("sensor") or "",
            "lookSide": "center",
            "incidenceDeg": None,
        }]

    return []


def _wrap_lon(lon: float) -> float:
    return ((((lon + 180.0) % 360.0) + 360.0) % 360.0) - 180.0


def _orbital_destination(lat_deg: float, lon_deg: float, bearing_deg: float, distance_m: float) -> dict[str, float]:
    ang = distance_m / (EARTH_RADIUS_KM * 1000.0)
    phi1 = lat_deg * DEG2RAD
    lam1 = lon_deg * DEG2RAD
    brng = bearing_deg * DEG2RAD
    sin_phi2 = math.sin(phi1) * math.cos(ang) + math.cos(phi1) * math.sin(ang) * math.cos(brng)
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    lam2 = lam1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(phi1),
        math.cos(ang) - math.sin(phi1) * math.sin(phi2),
    )
    return {"lat": phi2 * RAD2DEG, "lon": _wrap_lon(lam2 * RAD2DEG)}


def _initial_bearing_deg(a: dict[str, float], b: dict[str, float]) -> float:
    phi1 = a["lat"] * DEG2RAD
    phi2 = b["lat"] * DEG2RAD
    d_lam = (b["lon"] - a["lon"]) * DEG2RAD
    y = math.sin(d_lam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lam)
    return (math.atan2(y, x) * RAD2DEG + 360.0) % 360.0


def _scene_point(centre: dict[str, float], heading_deg: float, along_km: float, across_km: float) -> dict[str, float]:
    start = centre
    local_heading = heading_deg
    if along_km != 0.0:
        start = _orbital_destination(
            centre["lat"],
            centre["lon"],
            heading_deg if along_km > 0 else heading_deg + 180.0,
            abs(along_km) * 1000.0,
        )
        back = _initial_bearing_deg(start, centre)
        local_heading = back + 180.0 if along_km > 0 else back
    return _orbital_destination(
        start["lat"],
        start["lon"],
        local_heading + (90.0 if across_km >= 0 else -90.0),
        abs(across_km) * 1000.0,
    )


def compute_sensor_footprint(
    *,
    lat: float,
    lon: float,
    altitude_m: float,
    heading_deg: Optional[float] = 192.0,
    sensor: Optional[dict[str, Any]] = None,
    radius_km: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Compute a satellite's WGS84 ground swath polygon or nadir cone circle."""
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    if not math.isfinite(altitude_m) or altitude_m < ORBITAL_MIN_ALTITUDE_M:
        return None

    band = None
    if sensor is not None and isinstance(heading_deg, (int, float)) and math.isfinite(heading_deg):
        bands = compute_swath_bands(sensor, altitude_m / 1000.0)
        band = bands[0] if bands else None

    if band and isinstance(heading_deg, (int, float)) and band["toKm"] > band["fromKm"]:
        centre = {"lat": float(lat), "lon": float(lon)}
        hdg = float(heading_deg)
        width_km = band["toKm"] - band["fromKm"]
        half_len_km = min(MAX_SCENE_HALF_KM, max(5.0, width_km / 2.0))
        ring: list[dict[str, float]] = []

        for i in range(SCENE_EDGE_STEPS):
            f = i / SCENE_EDGE_STEPS
            ring.append(_scene_point(centre, hdg, -half_len_km + 2.0 * half_len_km * f, band["fromKm"]))
        for i in range(SCENE_EDGE_STEPS):
            f = i / SCENE_EDGE_STEPS
            ring.append(_scene_point(centre, hdg, half_len_km, band["fromKm"] + width_km * f))
        for i in range(SCENE_EDGE_STEPS):
            f = i / SCENE_EDGE_STEPS
            ring.append(_scene_point(centre, hdg, half_len_km - 2.0 * half_len_km * f, band["toKm"]))
        for i in range(SCENE_EDGE_STEPS):
            f = i / SCENE_EDGE_STEPS
            ring.append(_scene_point(centre, hdg, -half_len_km, band["toKm"] - width_km * f))

        corners = [
            _scene_point(centre, hdg, -half_len_km, band["fromKm"]),
            _scene_point(centre, hdg, half_len_km, band["fromKm"]),
            _scene_point(centre, hdg, half_len_km, band["toKm"]),
            _scene_point(centre, hdg, -half_len_km, band["toKm"]),
        ]
        return {
            "kind": "swath",
            "ring": ring,
            "corners": corners,
            "band": {"fromKm": band["fromKm"], "toKm": band["toKm"]},
            "halfLengthKm": round(half_len_km, 3),
        }

    if isinstance(radius_km, (int, float)) and math.isfinite(radius_km) and radius_km > 0:
        ring = [
            _orbital_destination(float(lat), float(lon), (i / NADIR_SEGMENTS) * 360.0, float(radius_km) * 1000.0)
            for i in range(NADIR_SEGMENTS)
        ]
        return {"kind": "nadir", "ring": ring, "corners": [], "radiusKm": float(radius_km)}

    return None


def sensor_footprint_to_geojson(footprint: dict[str, Any], properties: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Convert a SensorFootprint dict into a closed GeoJSON Polygon Feature."""
    coords = [[round(p["lon"], 6), round(p["lat"], 6)] for p in footprint.get("ring", [])]
    if coords:
        coords.append(list(coords[0]))
    props: dict[str, Any] = {"kind": footprint.get("kind")}
    if footprint.get("band"):
        props["bandFromKm"] = footprint["band"]["fromKm"]
        props["bandToKm"] = footprint["band"]["toKm"]
    if "halfLengthKm" in footprint:
        props["halfLengthKm"] = footprint["halfLengthKm"]
    if "radiusKm" in footprint:
        props["radiusKm"] = footprint["radiusKm"]
    if properties:
        props.update(properties)
    return {
        "type": "Feature",
        "properties": props,
        "geometry": {"type": "Polygon", "coordinates": [coords]},
    }


# ── Geodetic Height Conversions ────────────────────────────────────────────

def ellipsoidal_from_orthometric(orthometric_m: float, geoid_undulation_m: float) -> float:
    """Compute WGS84 ellipsoidal height ``h = H + N``."""
    return round(float(orthometric_m) + float(geoid_undulation_m), 4)


def orthometric_from_ellipsoidal(ellipsoidal_m: float, geoid_undulation_m: float) -> float:
    """Compute orthometric height (MSL) ``H = h - N``."""
    return round(float(ellipsoidal_m) - float(geoid_undulation_m), 4)


# ── QGIS Main-Thread Helpers (safe inside _execute_qgis_code) ──────────────

def get_canvas_wgs84_center(iface: Any) -> Optional[dict[str, float]]:
    """Return current QGIS map canvas center transformed to WGS84 ``{lat, lon}``."""
    if iface is None or iface.mapCanvas() is None:
        return None
    canvas = iface.mapCanvas()
    ext = canvas.extent()
    if ext is None or ext.isEmpty():
        return None
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
    pt = ext.center()
    src_crs = canvas.mapSettings().destinationCrs()
    dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    if src_crs.isValid() and src_crs != dst_crs:
        pt = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance()).transform(pt)
    if not (math.isfinite(pt.x()) and math.isfinite(pt.y())):
        return None
    return {"lat": round(float(pt.y()), 6), "lon": round(float(pt.x()), 6)}


def mount_swath_footprint_in_qgis(
    fc: dict[str, Any],
    layer_name: str,
    is_sar: bool = True,
    zoom_to_layer: bool = False,
    iface: Any = None,
) -> dict[str, Any]:
    """Save a swath GeoJSON FeatureCollection, style it hollow/dashed, and load into QGIS."""
    from qgis.core import (
        QgsCoordinateTransform,
        QgsFillSymbol,
        QgsProject,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )

    slug = re.sub(r"[^a-z0-9]+", "_", layer_name.lower()).strip("_") or "swath"
    proj = QgsProject.instance()
    proj_file = proj.fileName()
    if proj_file:
        out_dir = os.path.dirname(proj_file)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{slug}.geojson")
    else:
        fd, path = tempfile.mkstemp(prefix=f"aery_{slug}_", suffix=".geojson")
        os.close(fd)

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(fc, fh, indent=2)

    layer = QgsVectorLayer(path, layer_name, "ogr")
    if not layer.isValid():
        raise RuntimeError(f"Failed to load swath GeoJSON into QGIS: {path}")

    color_hex = "#06b6d4" if is_sar else "#10b981"
    symbol = QgsFillSymbol.createSimple({
        "color": "0,0,0,0",
        "outline_color": color_hex,
        "outline_width": "0.8",
        "outline_style": "dash",
    })
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    proj.addMapLayer(layer)
    try:
        from aery_plugin.geospatial_tools import auto_order_layers
        auto_order_layers(iface=None)
    except Exception:
        pass

    if iface is not None and iface.mapCanvas() is not None:
        canvas = iface.mapCanvas()
        if zoom_to_layer:
            ext = layer.extent()
            if ext is not None and not ext.isEmpty():
                src_crs = layer.crs()
                dst_crs = canvas.mapSettings().destinationCrs()
                if src_crs.isValid() and dst_crs.isValid() and src_crs != dst_crs:
                    ext = QgsCoordinateTransform(src_crs, dst_crs, proj).transformBoundingBox(ext)
                ext.scale(1.15)
                canvas.setExtent(ext)
        canvas.refresh()

    return {"layer_id": layer.id(), "layer_name": layer.name(), "path": path, "crs": layer.crs().authid()}


def sample_qgis_dem_elevation(lat: float, lon: float, layer_name: Optional[str] = None) -> dict[str, Any]:
    """Sample surface elevation at WGS84 (lon, lat) from a loaded QGIS DEM raster."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsPointXY,
        QgsProject,
        QgsRasterLayer,
    )

    proj = QgsProject.instance()
    target_layer = None
    if layer_name:
        matches = proj.mapLayersByName(str(layer_name))
        for m in matches:
            if isinstance(m, QgsRasterLayer) and m.isValid():
                target_layer = m
                break
        if target_layer is None:
            return {"supported": False, "reason": f"Raster layer '{layer_name}' not found."}
    else:
        for lyr in proj.mapLayers().values():
            if isinstance(lyr, QgsRasterLayer) and lyr.isValid() and lyr.providerType() == "gdal" and lyr.bandCount() == 1:
                target_layer = lyr
                break

    if target_layer is None:
        return {"supported": False, "reason": "No single-band DEM raster layer is currently loaded in QGIS."}

    pt = QgsPointXY(float(lon), float(lat))
    src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    dst_crs = target_layer.crs()
    if dst_crs.isValid() and dst_crs != src_crs:
        pt = QgsCoordinateTransform(src_crs, dst_crs, proj).transform(pt)

    val, ok = target_layer.dataProvider().sample(pt, 1)
    if not ok or not math.isfinite(val):
        return {
            "supported": True,
            "layer_name": target_layer.name(),
            "elevation_m": None,
            "reason": "Coordinate falls outside raster extent or nodata.",
        }
    return {
        "supported": True,
        "layer_name": target_layer.name(),
        "elevation_m": round(float(val), 3),
    }
