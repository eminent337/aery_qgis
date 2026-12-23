"""Zero-key Sentinel-1 RTC & Sentinel-2 L2A STAC engine for Aery QGIS v2.

Ports Aerynel Desktop's ``sentinel1-rtc.ts`` and ``sentinel2-cog.ts`` using
only Python's standard library (zero extra pip dependencies).

Endpoints:
  - Microsoft Planetary Computer STAC v1 (``sentinel-1-rtc``, 2014–present)
  - Planetary Computer TiTiler XYZ raster tiles (live VV/VH backscatter)
  - Planetary Computer keyless SAS token endpoint (signed GeoTIFF downloads)
  - Element84 Earth Search STAC v1 (``sentinel-2-l2a``, 2015–present)
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

PLANETARY_COMPUTER_STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
PLANETARY_COMPUTER_TITILER_URL = (
    "https://planetarycomputer.microsoft.com/api/data/v1/item/tiles/WebMercatorQuad/{z}/{x}/{y}@1x.png"
)
PLANETARY_COMPUTER_SAS_URL = (
    "https://planetarycomputer.microsoft.com/api/sas/v1/token/sentinel-1-rtc"
)
EARTH_SEARCH_STAC_URL = "https://earth-search.aws.element84.com/v1/search"

MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def box_side_km(bbox: list[float] | tuple[float, ...]) -> dict[str, float]:
    """Approximate width and height of a WGS84 bbox ``[west, south, east, north]`` in km."""
    west, south, east, north = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    span_lon = (east - west) if west <= east else (east - west + 360.0)
    span_lat = max(0.0, north - south)
    mid_lat_rad = ((north + south) / 2.0) * (math.pi / 180.0)
    km_per_deg_lat = 111.32
    return {
        "width": round(max(0.0, span_lon * km_per_deg_lat * max(0.01, math.cos(mid_lat_rad))), 2),
        "height": round(span_lat * km_per_deg_lat, 2),
    }


def _normalize_iso_bound(raw: str, bound: str) -> str:
    trimmed = str(raw).strip()
    if len(trimmed) == 10 and trimmed[4] == "-" and trimmed[7] == "-":
        return f"{trimmed}T00:00:00Z" if bound == "start" else f"{trimmed}T23:59:59Z"
    return trimmed


def resolve_date_bounds(
    year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Expand an optional calendar ``year`` into ``YYYY-01-01``..``YYYY-12-31``."""
    if year is not None and not start_date and not end_date:
        y = int(year)
        return f"{y}-01-01", f"{y}-12-31"
    return start_date, end_date


def _format_datetime_range(
    *,
    earliest_iso: str,
    days_back: int,
    year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> str:
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    s_date, e_date = resolve_date_bounds(year=year, start_date=start_date, end_date=end_date)
    if s_date or e_date:
        s_iso = _normalize_iso_bound(s_date, "start") if s_date else earliest_iso
        e_iso = _normalize_iso_bound(e_date, "end") if e_date else now_iso
        return f"{s_iso}/{e_iso}"
    clamped = max(1, min(365, int(days_back)))
    start_iso = (now_dt - timedelta(days=clamped)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"{start_iso}/{now_iso}"


def build_sentinel1_tile_url(
    item_id: str,
    polarization: str = "vv",
    rescale: Optional[str] = None,
    colormap: str = "gray",
) -> str:
    """Build a live Planetary Computer TiTiler XYZ tile URL for Sentinel-1 RTC."""
    pol = (polarization or "vv").lower()
    if pol not in ("vv", "vh"):
        pol = "vv"
    rs = rescale or ("0,0.12" if pol == "vh" else "0,0.4")
    return (
        f"{PLANETARY_COMPUTER_TITILER_URL}"
        f"?collection=sentinel-1-rtc"
        f"&item={urllib.parse.quote(str(item_id), safe='')}"
        f"&assets={urllib.parse.quote(pol, safe='')}"
        f"&rescale={urllib.parse.quote(rs, safe='')}"
        f"&colormap_name={urllib.parse.quote(colormap, safe='')}"
    )


def build_qgis_xyz_uri(tile_url: str, zmin: int = 0, zmax: int = 18) -> str:
    """Wrap an HTTPS XYZ tile URL into a QGIS ``wms`` data-source URI.

    Ampersands inside the tile URL are encoded as ``%26`` so QGIS's ``wms``
    provider does not split TiTiler query parameters (``collection``, ``item``,
    ``assets``, ``rescale``, ``colormap_name``) as top-level provider keys.
    """
    encoded = tile_url.replace("&", "%26")
    return f"type=xyz&url={encoded}&zmin={int(zmin)}&zmax={int(zmax)}"


def sign_sentinel1_asset_url(href: str, token: str) -> str:
    """Append a keyless Planetary Computer SAS token to a GeoTIFF href."""
    clean = (token or "").strip().lstrip("?")
    if not clean or not href:
        return href
    sep = "&" if "?" in href else "?"
    return f"{href}{sep}{clean}"


def build_sentinel1_stac_query(
    bbox: list[float] | tuple[float, ...],
    days_back: int = 45,
    year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    orbit_state: Optional[str] = None,
    limit: int = 5,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Build a Planetary Computer STAC v1 POST payload for ``sentinel-1-rtc``."""
    payload: dict[str, Any] = {
        "collections": ["sentinel-1-rtc"],
        "bbox": [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])],
        "datetime": _format_datetime_range(
            earliest_iso="2014-01-01T00:00:00Z",
            days_back=days_back,
            year=year,
            start_date=start_date,
            end_date=end_date,
            now=now,
        ),
        "limit": max(1, min(20, int(limit))),
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
    }
    if orbit_state in ("ascending", "descending"):
        payload["query"] = {"sat:orbit_state": {"eq": orbit_state}}
    return payload


def build_sentinel2_stac_query(
    bbox: list[float] | tuple[float, ...],
    days_back: int = 30,
    year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    max_cloud_pct: float = 35.0,
    limit: int = 5,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Build an Earth Search STAC v1 POST payload for ``sentinel-2-l2a``."""
    cloud = max(0.0, min(100.0, float(max_cloud_pct)))
    return {
        "collections": ["sentinel-2-l2a"],
        "bbox": [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])],
        "datetime": _format_datetime_range(
            earliest_iso="2015-06-23T00:00:00Z",
            days_back=days_back,
            year=year,
            start_date=start_date,
            end_date=end_date,
            now=now,
        ),
        "limit": max(1, min(20, int(limit))),
        "query": {"eo:cloud_cover": {"lte": cloud}},
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
    }


def _http_json(url: str, *, payload: Optional[dict[str, Any]] = None, timeout: float = 15.0) -> dict[str, Any]:
    headers = {"Accept": "application/geo+json, application/json", "User-Agent": "Aery-QGIS/2.0"}
    data = None
    method = "GET"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"Response from {url} exceeded {MAX_RESPONSE_BYTES} bytes")
    return json.loads(raw.decode("utf-8"))


def fetch_sentinel1_sas_token(timeout: float = 10.0) -> dict[str, Optional[str]]:
    """Fetch a free keyless short-lived SAS token for ``sentinel-1-rtc`` GeoTIFFs."""
    parsed = _http_json(PLANETARY_COMPUTER_SAS_URL, timeout=timeout)
    token = parsed.get("token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("Planetary Computer SAS response did not include a token")
    expiry = parsed.get("msft:expiry")
    return {"token": token, "expiry": expiry if isinstance(expiry, str) else None}


def _parse_geometry(raw: Any) -> Optional[dict[str, Any]]:
    if isinstance(raw, dict) and raw.get("type") in ("Polygon", "MultiPolygon") and isinstance(raw.get("coordinates"), list):
        return raw
    return None


def search_sentinel1_rtc_scenes(
    bbox: list[float] | tuple[float, ...],
    days_back: int = 45,
    year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    orbit_state: Optional[str] = None,
    polarization: str = "vv",
    limit: int = 5,
    timeout: float = 15.0,
    endpoint: str = PLANETARY_COMPUTER_STAC_URL,
) -> list[dict[str, Any]]:
    """Query Planetary Computer STAC for live/historical Sentinel-1 RTC scenes."""
    pol = (polarization or "vv").lower()
    if pol not in ("vv", "vh"):
        pol = "vv"
    payload = build_sentinel1_stac_query(
        bbox,
        days_back=days_back,
        year=year,
        start_date=start_date,
        end_date=end_date,
        orbit_state=orbit_state,
        limit=limit,
    )
    parsed = _http_json(endpoint, payload=payload, timeout=timeout)
    features = parsed.get("features") if isinstance(parsed.get("features"), list) else []
    scenes: list[dict[str, Any]] = []
    for f in features:
        if not isinstance(f, dict):
            continue
        item_id = str(f.get("id") or "")
        props = f.get("properties") if isinstance(f.get("properties"), dict) else {}
        assets = f.get("assets") if isinstance(f.get("assets"), dict) else {}
        vv_href = assets.get("vv", {}).get("href") if isinstance(assets.get("vv"), dict) else None
        vh_href = assets.get("vh", {}).get("href") if isinstance(assets.get("vh"), dict) else None
        f_bbox = f.get("bbox")
        norm_bbox = [float(v) for v in f_bbox[:4]] if isinstance(f_bbox, list) and len(f_bbox) == 4 else None
        scenes.append({
            "id": item_id,
            "datetime": str(props.get("datetime") or ""),
            "platform": props.get("platform") if isinstance(props.get("platform"), str) else None,
            "orbitState": props.get("sat:orbit_state") if isinstance(props.get("sat:orbit_state"), str) else None,
            "relativeOrbit": props.get("sat:relative_orbit") if isinstance(props.get("sat:relative_orbit"), (int, float)) else None,
            "instrumentMode": props.get("sar:instrument_mode") if isinstance(props.get("sar:instrument_mode"), str) else None,
            "polarizations": [str(x) for x in props.get("sar:polarizations", [])] if isinstance(props.get("sar:polarizations"), list) else [],
            "bbox": norm_bbox,
            "geometry": _parse_geometry(f.get("geometry")),
            "tileUrl": build_sentinel1_tile_url(item_id, polarization=pol),
            "assets": {
                "vv": vv_href if isinstance(vv_href, str) else None,
                "vh": vh_href if isinstance(vh_href, str) else None,
            },
        })
    return scenes


def search_sentinel2_l2a_scenes(
    bbox: list[float] | tuple[float, ...],
    days_back: int = 30,
    year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    max_cloud_pct: float = 35.0,
    limit: int = 5,
    timeout: float = 15.0,
    endpoint: str = EARTH_SEARCH_STAC_URL,
) -> list[dict[str, Any]]:
    """Query Earth Search STAC v1 for cloud-filtered Sentinel-2 L2A COG scenes."""
    payload = build_sentinel2_stac_query(
        bbox,
        days_back=days_back,
        year=year,
        start_date=start_date,
        end_date=end_date,
        max_cloud_pct=max_cloud_pct,
        limit=limit,
    )
    parsed = _http_json(endpoint, payload=payload, timeout=timeout)
    features = parsed.get("features") if isinstance(parsed.get("features"), list) else []
    scenes: list[dict[str, Any]] = []
    for f in features:
        if not isinstance(f, dict):
            continue
        props = f.get("properties") if isinstance(f.get("properties"), dict) else {}
        assets = f.get("assets") if isinstance(f.get("assets"), dict) else {}

        def _href(key: str) -> Optional[str]:
            a = assets.get(key)
            return a.get("href") if isinstance(a, dict) and isinstance(a.get("href"), str) else None

        f_bbox = f.get("bbox")
        norm_bbox = [float(v) for v in f_bbox[:4]] if isinstance(f_bbox, list) and len(f_bbox) == 4 else None
        scenes.append({
            "id": str(f.get("id") or ""),
            "datetime": str(props.get("datetime") or ""),
            "cloudCover": props.get("eo:cloud_cover") if isinstance(props.get("eo:cloud_cover"), (int, float)) else None,
            "epsg": props.get("proj:epsg") if isinstance(props.get("proj:epsg"), int) else None,
            "bbox": norm_bbox,
            "geometry": _parse_geometry(f.get("geometry")),
            "assets": {
                "visual": _href("visual"),
                "red": _href("red"),
                "green": _href("green"),
                "blue": _href("blue"),
                "nir": _href("nir"),
                "swir16": _href("swir16"),
                "scl": _href("scl"),
            },
        })
    return scenes


def scenes_to_geojson_fc(scenes: list[dict[str, Any]], kind: str = "sentinel-1") -> dict[str, Any]:
    """Convert Sentinel-1 or Sentinel-2 scene dicts into a WGS84 GeoJSON FeatureCollection."""
    features: list[dict[str, Any]] = []
    for s in scenes:
        geom = _parse_geometry(s.get("geometry"))
        if geom is None:
            bbox = s.get("bbox")
            if isinstance(bbox, list) and len(bbox) == 4:
                w, so, e, n = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
                geom = {
                    "type": "Polygon",
                    "coordinates": [[[w, so], [e, so], [e, n], [w, n], [w, so]]],
                }
        if geom is None:
            continue
        if kind == "sentinel-2":
            assets = s.get("assets") or {}
            props = {
                "scene_id": s.get("id", ""),
                "datetime": s.get("datetime", ""),
                "cloud_cover": s.get("cloudCover"),
                "epsg": s.get("epsg"),
                "visual_url": assets.get("visual"),
                "nir_url": assets.get("nir"),
                "scl_url": assets.get("scl"),
            }
        else:
            pols = s.get("polarizations") or []
            props = {
                "scene_id": s.get("id", ""),
                "datetime": s.get("datetime", ""),
                "platform": s.get("platform"),
                "orbit_state": s.get("orbitState"),
                "relative_orbit": s.get("relativeOrbit"),
                "polarizations": ",".join(str(p) for p in pols),
                "tile_url": s.get("tileUrl", ""),
            }
        features.append({"type": "Feature", "properties": props, "geometry": geom})
    return {"type": "FeatureCollection", "features": features}


# ── QGIS Main-Thread Helpers (safe when invoked via _execute_qgis_code) ────

def _orbit_label(orbit_state: Optional[str]) -> str:
    if not orbit_state:
        return ""
    low = str(orbit_state).lower()
    if low.startswith("asc"):
        return "Asc"
    if low.startswith("desc"):
        return "Desc"
    return str(orbit_state)


def get_canvas_wgs84_bbox(iface: Any) -> Optional[list[float]]:
    """Return current QGIS map canvas extent transformed to WGS84 ``[w, s, e, n]``."""
    if iface is None:
        return None
    canvas = iface.mapCanvas()
    if canvas is None:
        return None
    ext = canvas.extent()
    if ext is None or ext.isEmpty() or ext.width() <= 0 or ext.height() <= 0:
        return None
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
    )
    src_crs = canvas.mapSettings().destinationCrs()
    dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    if src_crs.isValid() and src_crs != dst_crs:
        xform = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
        ext = xform.transformBoundingBox(ext)
    west = max(-180.0, min(180.0, float(ext.xMinimum())))
    south = max(-85.0, min(85.0, float(ext.yMinimum())))
    east = max(-180.0, min(180.0, float(ext.xMaximum())))
    north = max(-85.0, min(85.0, float(ext.yMaximum())))
    if east <= west or north <= south:
        return None
    return [round(west, 6), round(south, 6), round(east, 6), round(north, 6)]


def _add_footprint_layer(fc: dict[str, Any], name: str, color_hex: str) -> Optional[str]:
    """Create a styled EPSG:4326 GeoJSON footprint layer in the active QGIS project."""
    import os
    import tempfile
    from qgis.core import (
        QgsFillSymbol,
        QgsProject,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )

    features = fc.get("features") or []
    if not features:
        return None
    fd, path = tempfile.mkstemp(prefix="aery_stac_", suffix=".geojson")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(fc, fh)
    layer = QgsVectorLayer(path, name, "ogr")
    if not layer.isValid():
        return None
    # Translucent fill with crisp border matching Aerynel's footprint overlay
    r, g, b = int(color_hex[1:3], 16), int(color_hex[3:5], 16), int(color_hex[5:7], 16)
    symbol = QgsFillSymbol.createSimple({
        "color": f"{r},{g},{b},42",
        "outline_color": color_hex,
        "outline_width": "0.6",
    })
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    QgsProject.instance().addMapLayer(layer)
    return layer.id()


def mount_sentinel1_layers_in_qgis(
    scenes: list[dict[str, Any]],
    polarization: str = "vv",
    add_radar_layer: bool = True,
    add_footprints_to_map: bool = True,
    bbox: Optional[list[float]] = None,
    iface: Any = None,
) -> dict[str, Any]:
    """Mount Sentinel-1 RTC TiTiler XYZ layers (newest ON, older OFF) + footprints."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
    )

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    pol_tag = (polarization or "vv").upper()
    radar_layer_ids: list[str] = [None] * len(scenes)  # type: ignore[list-item]
    valid_count = 0

    if add_radar_layer and scenes:
        # Insert oldest -> newest so the newest visible pass sits on top.
        for idx in range(len(scenes) - 1, -1, -1):
            sc = scenes[idx]
            date_tag = str(sc.get("datetime") or "")[:10] or f"scene-{idx + 1}"
            orb = _orbit_label(sc.get("orbitState"))
            name = f"Sentinel-1 RTC {pol_tag} ({date_tag}{' · ' + orb if orb else ''})"
            uri = build_qgis_xyz_uri(str(sc["tileUrl"]))
            layer = QgsRasterLayer(uri, name, "wms")
            if layer.isValid():
                layer.setOpacity(0.92)
                proj.addMapLayer(layer)
                node = root.findLayer(layer.id())
                if node is not None:
                    node.setItemVisibilityChecked(idx == 0)
                radar_layer_ids[idx] = layer.id()
                valid_count += 1

    footprint_layer_id = None
    if add_footprints_to_map and scenes:
        fc = scenes_to_geojson_fc(scenes, kind="sentinel-1")
        if fc["features"]:
            footprint_layer_id = _add_footprint_layer(
                fc, f"Sentinel-1 Live Footprints ({len(fc['features'])})", "#06b6d4"
            )

    if iface is not None and bbox and len(bbox) == 4:
        canvas = iface.mapCanvas()
        if canvas is not None:
            rect = QgsRectangle(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
            src = QgsCoordinateReferenceSystem("EPSG:4326")
            dst = canvas.mapSettings().destinationCrs()
            if dst.isValid() and dst != src:
                rect = QgsCoordinateTransform(src, dst, proj).transformBoundingBox(rect)
            canvas.setExtent(rect)
            canvas.refresh()

    return {
        "radar_layer_ids": [lid for lid in radar_layer_ids if lid],
        "radar_layer_id": radar_layer_ids[0] if radar_layer_ids else None,
        "valid_radar_layers": valid_count,
        "footprint_layer_id": footprint_layer_id,
    }


def mount_sentinel2_layers_in_qgis(
    scenes: list[dict[str, Any]],
    add_footprints_to_map: bool = True,
    load_newest_visual: bool = False,
    bbox: Optional[list[float]] = None,
    iface: Any = None,
) -> dict[str, Any]:
    """Mount Sentinel-2 L2A footprint polygons and optionally the newest visual COG."""
    from qgis.core import QgsProject, QgsRasterLayer

    footprint_layer_id = None
    if add_footprints_to_map and scenes:
        fc = scenes_to_geojson_fc(scenes, kind="sentinel-2")
        if fc["features"]:
            footprint_layer_id = _add_footprint_layer(
                fc, f"Sentinel-2 STAC Footprints ({len(fc['features'])})", "#3b82f6"
            )

    visual_layer_id = None
    if load_newest_visual and scenes:
        vis = (scenes[0].get("assets") or {}).get("visual")
        if isinstance(vis, str) and vis.startswith("http"):
            date_tag = str(scenes[0].get("datetime") or "")[:10]
            name = f"Sentinel-2 L2A Visual ({date_tag or scenes[0].get('id', 'scene')})"
            rl = QgsRasterLayer(f"/vsicurl/{vis}", name, "gdal")
            if rl.isValid():
                QgsProject.instance().addMapLayer(rl)
                visual_layer_id = rl.id()

    if iface is not None and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()

    return {
        "footprint_layer_id": footprint_layer_id,
        "visual_layer_id": visual_layer_id,
    }


# ── Place Boundary Lookup (Nominatim polygon + parent admin fallback) ──────

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
_BOUNDARY_ADMIN_KEYS = (
    "municipality",
    "county",
    "city_district",
    "district",
    "suburb",
    "city",
    "state_district",
)


def _nominatim_query_geojson(query: str, limit: int = 5, timeout: float = 15.0) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({
        "format": "geojson",
        "polygon_geojson": "1",
        "addressdetails": "1",
        "limit": str(limit),
        "q": query,
    })
    url = f"{NOMINATIM_SEARCH_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/geo+json, application/json",
            "User-Agent": "AeryQGIS/2.0 (desktop GIS assistant)",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"Nominatim response exceeded {MAX_RESPONSE_BYTES} bytes")
    parsed = json.loads(raw.decode("utf-8"))
    feats = parsed.get("features") if isinstance(parsed, dict) else None
    return feats if isinstance(feats, list) else []


def _bbox_from_geometry(geom: dict[str, Any]) -> Optional[list[float]]:
    coords: list[tuple[float, float]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, (list, tuple)) and len(node) >= 2 and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
            coords.append((float(node[0]), float(node[1])))
        elif isinstance(node, (list, tuple)):
            for child in node:
                _walk(child)

    _walk(geom.get("coordinates"))
    if not coords:
        return None
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return [round(min(lons), 6), round(min(lats), 6), round(max(lons), 6), round(max(lats), 6)]


def _build_boundary_result(
    place: str,
    feature: dict[str, Any],
    geometry_source: str,
    bbox_override: Optional[list[float]] = None,
) -> dict[str, Any]:
    props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
    geom = feature.get("geometry") if isinstance(feature.get("geometry"), dict) else {}
    matched_name = str(props.get("display_name") or place)
    bbox = bbox_override or feature.get("bbox") or _bbox_from_geometry(geom)
    norm_bbox = [float(v) for v in bbox[:4]] if isinstance(bbox, list) and len(bbox) == 4 else None
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "query_place": place,
                    "matched_name": matched_name,
                    "geometry_source": geometry_source,
                    "category": props.get("category") or props.get("class") or "",
                    "type": props.get("type") or "",
                },
                "geometry": geom,
            }
        ],
    }
    return {
        "place": place,
        "matched_name": matched_name,
        "geometry_source": geometry_source,
        "geometry_type": str(geom.get("type") or ""),
        "bbox": norm_bbox,
        "feature_collection": fc,
    }


def fetch_place_boundary_geojson(place: str, timeout: float = 15.0) -> dict[str, Any]:
    """Resolve an OSM polygon boundary for ``place`` via Nominatim.

    Pass 1: exact ``Polygon`` / ``MultiPolygon`` for ``place``.
    Pass 2: parent administrative boundary (e.g. ``county`` / ``municipality``)
            when OSM only has a ``Point`` node for the town/neighborhood.
    Pass 3: closed WGS84 bounding-box polygon fallback (explicitly tagged).
    """
    clean_place = (place or "").strip()
    if not clean_place:
        raise ValueError("place must be a non-empty string")

    feats = _nominatim_query_geojson(clean_place, limit=5, timeout=timeout)
    if not feats:
        raise RuntimeError(f"No OpenStreetMap place found for '{clean_place}'.")

    # Pass 1: exact Polygon / MultiPolygon
    for f in feats:
        geom = f.get("geometry") if isinstance(f, dict) else None
        if isinstance(geom, dict) and geom.get("type") in ("Polygon", "MultiPolygon"):
            return _build_boundary_result(clean_place, f, "exact_osm_boundary")

    # Pass 2: parent administrative boundary fallback
    best = feats[0]
    props = best.get("properties") if isinstance(best.get("properties"), dict) else {}
    addr = props.get("address") if isinstance(props.get("address"), dict) else {}
    country = str(addr.get("country") or "").strip()
    tried: set[str] = set()
    for key in _BOUNDARY_ADMIN_KEYS:
        parent_name = str(addr.get(key) or "").strip()
        if not parent_name or parent_name.lower() in tried:
            continue
        tried.add(parent_name.lower())
        q = f"{parent_name}, {country}" if country and country.lower() not in parent_name.lower() else parent_name
        try:
            parent_feats = _nominatim_query_geojson(q, limit=5, timeout=timeout)
        except Exception:
            continue
        for pf in parent_feats:
            pgeom = pf.get("geometry") if isinstance(pf, dict) else None
            if isinstance(pgeom, dict) and pgeom.get("type") in ("Polygon", "MultiPolygon"):
                return _build_boundary_result(clean_place, pf, "parent_admin_boundary")

    # Pass 3: Nominatim bbox polygon fallback
    raw_bbox = best.get("bbox")
    if isinstance(raw_bbox, list) and len(raw_bbox) == 4:
        w, s, e, n = float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3])
        if e > w and n > s:
            fallback_feat = {
                "properties": props,
                "bbox": [w, s, e, n],
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]],
                },
            }
            return _build_boundary_result(clean_place, fallback_feat, "nominatim_bbox_fallback", [w, s, e, n])

    raise RuntimeError(f"OSM returned only a point with no polygon or bbox for '{clean_place}'.")


def mount_place_boundary_in_qgis(
    boundary_data: dict[str, Any],
    layer_name: Optional[str] = None,
    color_hex: str = "#19868f",
    iface: Any = None,
) -> dict[str, Any]:
    """Save a resolved place boundary GeoJSON, style it, add it, and zoom to it."""
    import os
    import re
    import tempfile
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFillSymbol,
        QgsProject,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )

    fc = boundary_data.get("feature_collection")
    if not isinstance(fc, dict) or not fc.get("features"):
        raise ValueError("boundary_data contains no GeoJSON features")

    place = str(boundary_data.get("place") or "place")
    slug = re.sub(r"[^a-z0-9]+", "_", place.lower()).strip("_") or "place"
    proj = QgsProject.instance()
    proj_file = proj.fileName()
    if proj_file:
        out_dir = os.path.dirname(proj_file)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{slug}_boundary.geojson")
    else:
        fd, path = tempfile.mkstemp(prefix=f"aery_{slug}_", suffix=".geojson")
        os.close(fd)

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(fc, fh, indent=2)

    if layer_name and str(layer_name).strip():
        name = str(layer_name).strip()
    elif boundary_data.get("geometry_source") == "parent_admin_boundary":
        matched = str(boundary_data.get("matched_name") or place).split(",")[0].strip()
        name = f"{place} ({matched} boundary)"
    else:
        name = f"{place} boundary"

    layer = QgsVectorLayer(path, name, "ogr")
    if not layer.isValid():
        raise RuntimeError(f"Failed to load boundary GeoJSON into QGIS: {path}")

    c = (color_hex or "#19868f").strip()
    if not re.match(r"^#[0-9a-fA-F]{6}$", c):
        c = "#19868f"
    r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    symbol = QgsFillSymbol.createSimple({
        "color": f"{r},{g},{b},38",
        "outline_color": c,
        "outline_width": "0.9",
    })
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    proj.addMapLayer(layer)

    if iface is not None and iface.mapCanvas() is not None:
        canvas = iface.mapCanvas()
        ext = layer.extent()
        if ext is not None and not ext.isEmpty():
            src_crs = layer.crs()
            dst_crs = canvas.mapSettings().destinationCrs()
            if src_crs.isValid() and dst_crs.isValid() and src_crs != dst_crs:
                ext = QgsCoordinateTransform(src_crs, dst_crs, proj).transformBoundingBox(ext)
            ext.scale(1.15)
            canvas.setExtent(ext)
        canvas.refresh()

    return {
        "layer_id": layer.id(),
        "layer_name": layer.name(),
        "path": path,
        "crs": layer.crs().authid(),
        "geometry_type": str(boundary_data.get("geometry_type") or ""),
        "matched_name": str(boundary_data.get("matched_name") or ""),
        "geometry_source": str(boundary_data.get("geometry_source") or ""),
        "bbox": boundary_data.get("bbox"),
    }
