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
import re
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


def sanitize_wgs84_bbox(bbox: list[float] | tuple[float, ...]) -> tuple[list[float], bool]:
    """Clamp WGS84 ``[w, s, e, n]`` and swap inverted bounds (preserving Pacific antimeridian)."""
    w, s, e, n = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    swapped = False
    if s > n:
        s, n = n, s
        swapped = True
    if w > e and not (w > 120.0 and e < -120.0):
        w, e = e, w
        swapped = True
    w = max(-180.0, min(180.0, w))
    e = max(-180.0, min(180.0, e))
    s = max(-90.0, min(90.0, s))
    n = max(-90.0, min(90.0, n))
    return [w, s, e, n], swapped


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
    clean_bbox, _ = sanitize_wgs84_bbox(bbox)
    payload: dict[str, Any] = {
        "collections": ["sentinel-1-rtc"],
        "bbox": clean_bbox,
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
    clean_bbox, _ = sanitize_wgs84_bbox(bbox)
    cloud = max(0.0, min(100.0, float(max_cloud_pct)))
    return {
        "collections": ["sentinel-2-l2a"],
        "bbox": clean_bbox,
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


def _rect_intersection(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> Optional[list[float]]:
    w = max(float(a[0]), float(b[0]))
    s = max(float(a[1]), float(b[1]))
    e = min(float(a[2]), float(b[2]))
    n = min(float(a[3]), float(b[3]))
    return [w, s, e, n] if e > w and n > s else None


def _rect_area(r: Optional[list[float]]) -> float:
    if not r:
        return 0.0
    return max(0.0, float(r[2]) - float(r[0])) * max(0.0, float(r[3]) - float(r[1]))


def _bbox_overlap_pct(aoi_bbox: Optional[list[float] | tuple[float, ...]], scene_bbox: Optional[list[float] | tuple[float, ...]]) -> float:
    """Percent of ``aoi_bbox`` covered by ``scene_bbox`` (0.0..100.0)."""
    if not aoi_bbox or len(aoi_bbox) != 4 or not scene_bbox or len(scene_bbox) != 4:
        return 0.0
    aoi_area = _rect_area([float(v) for v in aoi_bbox])
    if aoi_area <= 0.0:
        return 0.0
    inter = _rect_intersection(aoi_bbox, scene_bbox)
    return max(0.0, min(100.0, 100.0 * _rect_area(inter) / aoi_area))


def _scene_ts(scene: dict[str, Any]) -> float:
    raw = str(scene.get("datetime") or "").strip()
    if not raw:
        return 0.0
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _select_best_covering_s2_scenes(
    scenes: list[dict[str, Any]],
    bbox: Optional[list[float] | tuple[float, ...]],
    max_tiles: int = 2,
) -> tuple[list[dict[str, Any]], float]:
    """Select the cleanest Sentinel-2 scene covering the AOI, plus a neighbor tile if split on a seam."""
    visual_scenes = [
        s for s in scenes
        if isinstance((s.get("assets") or {}).get("visual"), str)
        and str((s.get("assets") or {}).get("visual")).startswith("http")
    ]
    if not visual_scenes:
        return [], 0.0

    def _cov(s: dict[str, Any]) -> float:
        if bbox and len(bbox) == 4 and s.get("bbox"):
            return _bbox_overlap_pct(bbox, s["bbox"])
        if isinstance(s.get("aoiCoveragePct"), (int, float)):
            return float(s["aoiCoveragePct"])
        return 100.0

    def _cloud(s: dict[str, Any]) -> float:
        c = s.get("cloudCover")
        return float(c) if isinstance(c, (int, float)) else 99.0

    # Refuse 0%-overlap off-target tiles when an explicit AOI bbox is provided
    if bbox and len(bbox) == 4:
        visual_scenes = [s for s in visual_scenes if _cov(s) > 0.0]
        if not visual_scenes:
            return [], 0.0

    ranked = sorted(
        visual_scenes,
        key=lambda s: (-(1 if _cov(s) >= 85.0 else 0), -round(_cov(s), 1), _cloud(s), -_scene_ts(s)),
    )
    primary = ranked[0]
    selected = [primary]
    primary_cov = _cov(primary)

    if bbox and len(bbox) == 4 and primary_cov < 85.0 and max_tiles >= 2:
        aoi_list = [float(v) for v in bbox]
        aoi_area = _rect_area(aoi_list)
        r1 = _rect_intersection(aoi_list, primary["bbox"]) if primary.get("bbox") else None
        area1 = _rect_area(r1)
        best_comp = None
        best_key = None
        best_union_cov = primary_cov
        for cand in ranked[1:]:
            if not cand.get("bbox") or aoi_area <= 0.0:
                continue
            r2 = _rect_intersection(aoi_list, cand["bbox"])
            if not r2:
                continue
            r12 = _rect_intersection(r1, r2) if r1 else None
            union_area = area1 + _rect_area(r2) - _rect_area(r12)
            added_pct = 100.0 * (union_area - area1) / aoi_area
            if added_pct < 15.0:
                continue
            key = (-round(added_pct, 1), _cloud(cand), -_scene_ts(cand))
            if best_key is None or key < best_key:
                best_key = key
                best_comp = cand
                best_union_cov = max(0.0, min(100.0, 100.0 * union_area / aoi_area))
        if best_comp is not None:
            selected.append(best_comp)
            return selected, round(best_union_cov, 1)

    return selected, round(primary_cov, 1)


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
    """Query Earth Search STAC v1 for cloud-filtered Sentinel-2 L2A COG scenes, ranked by AOI coverage & cloud %."""
    stac_limit = min(20, max(int(limit), 10))
    payload = build_sentinel2_stac_query(
        bbox,
        days_back=days_back,
        year=year,
        start_date=start_date,
        end_date=end_date,
        max_cloud_pct=max_cloud_pct,
        limit=stac_limit,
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
        cov_pct = round(_bbox_overlap_pct(bbox, norm_bbox), 1)
        scenes.append({
            "id": str(f.get("id") or ""),
            "datetime": str(props.get("datetime") or ""),
            "cloudCover": props.get("eo:cloud_cover") if isinstance(props.get("eo:cloud_cover"), (int, float)) else None,
            "aoiCoveragePct": cov_pct,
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
    # Rank by AOI coverage first, then lowest cloud %, then newest date
    scenes.sort(key=lambda s: (
        -(1 if float(s.get("aoiCoveragePct") or 0.0) >= 85.0 else 0),
        -float(s.get("aoiCoveragePct") or 0.0),
        float(s["cloudCover"]) if isinstance(s.get("cloudCover"), (int, float)) else 99.0,
        -_scene_ts(s),
    ))
    best_pair, _ = _select_best_covering_s2_scenes(scenes, bbox, max_tiles=2)
    ordered = list(best_pair)
    seen_ids = {s.get("id") for s in ordered}
    for s in scenes:
        if s.get("id") not in seen_ids:
            ordered.append(s)
            seen_ids.add(s.get("id"))
    return ordered[: max(1, int(limit))]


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


def get_layer_wgs84_bbox(layer_name: str) -> Optional[list[float]]:
    """Return a loaded QGIS layer's extent transformed to WGS84 ``[w, s, e, n]``."""
    target = str(layer_name or "").strip()
    if not target:
        return None
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
    )
    proj = QgsProject.instance()
    layers = [l for l in proj.mapLayers().values() if l is not None and l.isValid()]
    lyr = next((l for l in layers if l.name() == target or l.id() == target), None)
    if lyr is None:
        tl = target.lower()
        lyr = next((l for l in layers if l.name().lower() == tl), None)
    if lyr is None:
        tl = target.lower()
        lyr = next((l for l in layers if tl in l.name().lower()), None)
    if lyr is None:
        return None
    ext = lyr.extent()
    if ext is None or ext.isEmpty() or ext.isNull() or ext.width() <= 0 or ext.height() <= 0:
        return None
    src_crs = lyr.crs()
    dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    if src_crs.isValid() and src_crs != dst_crs:
        ext = QgsCoordinateTransform(src_crs, dst_crs, proj).transformBoundingBox(ext)
    west = max(-180.0, min(180.0, float(ext.xMinimum())))
    south = max(-90.0, min(90.0, float(ext.yMinimum())))
    east = max(-180.0, min(180.0, float(ext.xMaximum())))
    north = max(-90.0, min(90.0, float(ext.yMaximum())))
    if east <= west or north <= south:
        return None
    return [round(west, 6), round(south, 6), round(east, 6), round(north, 6)]


def get_study_vector_wgs84_bbox() -> Optional[dict[str, Any]]:
    """Return ``{'layer_name', 'bbox'}`` for the topmost visible non-footprint study vector layer."""
    from qgis.core import QgsProject, QgsVectorLayer

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    ordered = [l for l in root.layerOrder() if l is not None and l.isValid()]
    if not ordered:
        ordered = [l for l in proj.mapLayers().values() if l is not None and l.isValid()]
    for lyr in ordered:
        if not isinstance(lyr, QgsVectorLayer):
            continue
        node = root.findLayer(lyr.id())
        if node is not None and not node.isVisible():
            continue
        nm_low = lyr.name().lower()
        if any(k in nm_low for k in ("footprint", "swath")):
            continue
        bb = get_layer_wgs84_bbox(lyr.name())
        if bb is not None:
            return {"layer_name": lyr.name(), "bbox": bb}
    return None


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
    # Hollow dashed outline so overlapping footprints never obscure study layers
    symbol = QgsFillSymbol.createSimple({
        "color": "0,0,0,0",
        "outline_color": color_hex,
        "outline_width": "0.65",
        "outline_style": "dash",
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

    try:
        from aery_plugin.geospatial_tools import auto_order_layers
        auto_order_layers(iface=None)
    except Exception:
        pass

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

    visual_layer_ids: list[str] = []
    visual_cov_pct = 0.0
    skipped_off_target = False
    if load_newest_visual and scenes:
        chosen, visual_cov_pct = _select_best_covering_s2_scenes(scenes, bbox, max_tiles=2)
        if not chosen and bbox and len(bbox) == 4:
            skipped_off_target = True
        for sc in chosen:
            vis = (sc.get("assets") or {}).get("visual")
            if isinstance(vis, str) and vis.startswith("http"):
                date_tag = str(sc.get("datetime") or "")[:10]
                name = f"Sentinel-2 L2A Visual ({date_tag or sc.get('id', 'scene')})"
                rl = QgsRasterLayer(f"/vsicurl/{vis}", name, "gdal")
                if rl.isValid():
                    QgsProject.instance().addMapLayer(rl)
                    visual_layer_ids.append(rl.id())
    visual_layer_id = visual_layer_ids[0] if visual_layer_ids else None

    try:
        from aery_plugin.geospatial_tools import auto_order_layers
        auto_order_layers(iface=None)
    except Exception:
        pass

    if iface is not None and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()

    out = {
        "footprint_layer_id": footprint_layer_id,
        "visual_layer_id": visual_layer_id,
        "visual_layer_ids": visual_layer_ids,
        "visual_aoi_coverage_pct": visual_cov_pct,
    }
    if skipped_off_target:
        out["skipped_off_target_visual"] = True
    return out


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


_PREFERRED_BOUNDARY_CATEGORIES = frozenset({
    "boundary", "place", "landuse", "natural", "leisure", "waterway",
})
_PREFERRED_BOUNDARY_TYPES = frozenset({
    "administrative", "city", "town", "village", "suburb", "neighbourhood",
    "quarter", "borough", "municipality", "district", "county", "state",
    "region", "country", "residential", "industrial", "commercial", "quarry",
    "university", "college", "park", "island", "national_park",
    "protected_area", "forest", "lake", "reservoir",
})
_DISFAVORED_POI_CATEGORIES = frozenset({
    "building", "amenity", "shop", "tourism", "office", "highway",
})


def _nominatim_geocode(
    query: str,
    limit: int = 5,
    viewbox: Optional[list[float]] = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fast Nominatim GeoJSON search without polygon geometry payloads."""
    q_params: dict[str, str] = {
        "format": "geojson",
        "addressdetails": "1",
        "limit": str(max(1, min(int(limit), 10))),
        "q": query,
    }
    if isinstance(viewbox, (list, tuple)) and len(viewbox) == 4:
        w, s, e, n = (float(v) for v in viewbox)
        q_params["viewbox"] = f"{w},{n},{e},{s}"
    url = f"{NOMINATIM_SEARCH_URL}?{urllib.parse.urlencode(q_params)}"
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


def geocode_place_candidates(
    query: str,
    limit: int = 5,
    viewbox: Optional[list[float]] = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Return compact geocoded place candidates via Nominatim."""
    clean = (query or "").strip()
    if not clean:
        raise ValueError("query must be a non-empty string")
    feats = _nominatim_geocode(clean, limit=limit, viewbox=viewbox, timeout=timeout)
    out: list[dict[str, Any]] = []
    addr_keys = ("town", "suburb", "neighbourhood", "city", "municipality", "county", "state", "country")
    for f in feats:
        if not isinstance(f, dict):
            continue
        props = f.get("properties") if isinstance(f.get("properties"), dict) else {}
        geom = f.get("geometry") if isinstance(f.get("geometry"), dict) else {}
        coords = geom.get("coordinates") if isinstance(geom.get("coordinates"), list) else []
        lon = float(coords[0]) if len(coords) >= 2 and isinstance(coords[0], (int, float)) else None
        lat = float(coords[1]) if len(coords) >= 2 and isinstance(coords[1], (int, float)) else None
        raw_bbox = f.get("bbox")
        bbox = [round(float(v), 6) for v in raw_bbox[:4]] if isinstance(raw_bbox, list) and len(raw_bbox) == 4 else None
        if (lon is None or lat is None) and bbox is not None:
            lon = round((bbox[0] + bbox[2]) / 2.0, 6)
            lat = round((bbox[1] + bbox[3]) / 2.0, 6)
        raw_addr = props.get("address") if isinstance(props.get("address"), dict) else {}
        compact_addr = {k: str(raw_addr[k]) for k in addr_keys if raw_addr.get(k)}
        display_name = str(props.get("display_name") or clean)
        out.append({
            "name": str(props.get("name") or display_name.split(",")[0].strip()),
            "display_name": display_name,
            "lat": round(lat, 6) if lat is not None else None,
            "lon": round(lon, 6) if lon is not None else None,
            "bbox": bbox,
            "category": str(props.get("category") or props.get("class") or ""),
            "type": str(props.get("type") or ""),
            "osm_type": str(props.get("osm_type") or ""),
            "address": compact_addr,
        })
    return out


def _score_nominatim_polygon_candidate(place: str, feature: dict[str, Any]) -> int:
    """Score a Nominatim GeoJSON polygon candidate to reject unrelated POIs."""
    geom = feature.get("geometry") if isinstance(feature, dict) else None
    if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
        return -1000
    props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
    cat = str(props.get("category") or props.get("class") or "").strip().lower()
    ftype = str(props.get("type") or "").strip().lower()

    if cat in _DISFAVORED_POI_CATEGORIES and ftype not in _PREFERRED_BOUNDARY_TYPES:
        return -100
    if cat not in _PREFERRED_BOUNDARY_CATEGORIES and ftype not in _PREFERRED_BOUNDARY_TYPES:
        return -50

    score = 0
    if cat == "boundary":
        score += 30
    elif cat == "place":
        score += 25
    elif cat in _PREFERRED_BOUNDARY_CATEGORIES:
        score += 18
    if ftype in _PREFERRED_BOUNDARY_TYPES:
        score += 15

    display_name = str(props.get("display_name") or "").strip().lower()
    primary_name = str(props.get("name") or display_name.split(",")[0]).strip().lower()
    parts = [p.strip().lower() for p in (place or "").split(",") if p.strip()]
    query_primary = parts[0] if parts else ""
    context_parts = parts[1:]

    if query_primary and primary_name == query_primary:
        score += 20
    elif query_primary and query_primary in primary_name:
        score += 10
    query_tokens = [t for t in re.split(r"[^a-z0-9]+", query_primary) if len(t) >= 2]
    name_tokens = set(re.split(r"[^a-z0-9]+", primary_name))
    score += 4 * sum(1 for tok in query_tokens if tok in name_tokens)

    for ctx in context_parts:
        if ctx in display_name:
            score += 6

    return score


def _extract_query_point(feature: dict[str, Any]) -> Optional[dict[str, float]]:
    geom = feature.get("geometry") if isinstance(feature, dict) else None
    if isinstance(geom, dict) and geom.get("type") == "Point":
        coords = geom.get("coordinates")
        if isinstance(coords, list) and len(coords) >= 2:
            try:
                return {"lon": round(float(coords[0]), 6), "lat": round(float(coords[1]), 6)}
            except Exception:
                pass
    raw_bbox = feature.get("bbox") if isinstance(feature, dict) else None
    if isinstance(raw_bbox, list) and len(raw_bbox) == 4:
        try:
            w, s, e, n = (float(v) for v in raw_bbox[:4])
            return {"lon": round((w + e) / 2.0, 6), "lat": round((s + n) / 2.0, 6)}
        except Exception:
            pass
    return None


def _extract_parent_admin_options(feature: dict[str, Any]) -> list[str]:
    props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
    addr = props.get("address") if isinstance(props.get("address"), dict) else {}
    country = str(addr.get("country") or "").strip()
    options: list[str] = []
    seen: set[str] = set()
    for key in _BOUNDARY_ADMIN_KEYS:
        parent_name = str(addr.get(key) or "").strip()
        if not parent_name or parent_name.lower() in seen:
            continue
        seen.add(parent_name.lower())
        q = f"{parent_name}, {country}" if country and country.lower() not in parent_name.lower() else parent_name
        options.append(q)
    return options


def _stitch_overpass_rings(segments: list[list[list[float]]]) -> list[list[list[float]]]:
    """Stitch contiguous coordinate segments into closed GeoJSON linear rings."""
    remaining = [seg for seg in segments if len(seg) >= 2]
    rings: list[list[list[float]]] = []
    while remaining:
        current = list(remaining.pop(0))
        changed = True
        while changed and current[0] != current[-1]:
            changed = False
            for idx, seg in enumerate(remaining):
                if seg[0] == current[-1]:
                    current.extend(seg[1:])
                    remaining.pop(idx)
                    changed = True
                    break
                if seg[-1] == current[-1]:
                    current.extend(reversed(seg[:-1]))
                    remaining.pop(idx)
                    changed = True
                    break
                if seg[-1] == current[0]:
                    current = list(seg[:-1]) + current
                    remaining.pop(idx)
                    changed = True
                    break
                if seg[0] == current[0]:
                    current = list(reversed(seg[1:])) + current
                    remaining.pop(idx)
                    changed = True
                    break
        if current[0] == current[-1] and len(current) >= 4:
            rings.append(current)
    return rings


def _overpass_query_place_polygon(
    place_name: str,
    lat: float,
    lon: float,
    timeout: float = 8.0,
) -> Optional[dict[str, Any]]:
    """Attempt Pass 1.5 named-area polygon lookup via Overpass around ``(lat, lon)``."""
    base_name = (place_name or "").split(",")[0].strip()
    if not base_name:
        return None
    escaped_re = re.escape(base_name).replace("\\", "\\\\").replace('"', '\\"')
    around = f"(around:12000,{float(lat):.6f},{float(lon):.6f})"
    tags = ("place", "landuse", "boundary", "leisure", "natural")
    clauses = []
    for osm_type in ("way", "relation"):
        for tag in tags:
            clauses.append(f'{osm_type}["name"~"^{escaped_re}$",i]["{tag}"]{around}')
    ql = f"[out:json][timeout:{max(4, int(timeout))}];\n(" + ";\n".join(clauses) + ");\nout geom;"
    try:
        from aery_plugin.geospatial_tools import query_overpass
        data = query_overpass(ql, timeout=max(4, int(timeout)))
    except Exception:
        return None

    elements = (data or {}).get("elements") if isinstance(data, dict) else None
    if not isinstance(elements, list) or not elements:
        return None

    best_feat: Optional[dict[str, Any]] = None
    best_score = -1
    for el in elements:
        if not isinstance(el, dict):
            continue
        el_type = el.get("type")
        osm_tags = el.get("tags") if isinstance(el.get("tags"), dict) else {}
        geom: Optional[dict[str, Any]] = None

        if el_type == "way":
            pts = el.get("geometry") or []
            try:
                coords = [[float(p["lon"]), float(p["lat"])] for p in pts]
            except Exception:
                continue
            if len(coords) >= 4 and coords[0] == coords[-1]:
                geom = {"type": "Polygon", "coordinates": [coords]}
        elif el_type == "relation":
            outer_segs: list[list[list[float]]] = []
            for m in el.get("members") or []:
                if not isinstance(m, dict) or m.get("type") != "way":
                    continue
                if m.get("role", "") not in ("outer", ""):
                    continue
                pts = m.get("geometry") or []
                try:
                    coords = [[float(p["lon"]), float(p["lat"])] for p in pts]
                except Exception:
                    continue
                if len(coords) >= 2:
                    outer_segs.append(coords)
            rings = _stitch_overpass_rings(outer_segs)
            if len(rings) == 1:
                geom = {"type": "Polygon", "coordinates": [rings[0]]}
            elif len(rings) > 1:
                geom = {"type": "MultiPolygon", "coordinates": [[r] for r in rings]}

        if geom is None:
            continue
        rank = (3 if el_type == "relation" else 1) + (2 if "boundary" in osm_tags else 0) + (1 if "place" in osm_tags else 0)
        if rank > best_score:
            best_score = rank
            cat = next((t for t in tags if t in osm_tags), "")
            best_feat = {
                "properties": {
                    "display_name": str(osm_tags.get("name") or base_name),
                    "category": cat,
                    "type": str(osm_tags.get(cat) or ""),
                },
                "geometry": geom,
            }

    if best_feat is None:
        return None
    return _build_boundary_result(place_name, best_feat, "overpass_area_boundary")


def fetch_place_boundary_geojson(
    place: str,
    timeout: float = 15.0,
    allow_parent_fallback: bool = True,
    try_overpass: bool = True,
) -> dict[str, Any]:
    """Resolve an OSM polygon boundary for ``place`` via Nominatim + Overpass.

    Pass 1: ranked Nominatim ``Polygon`` / ``MultiPolygon`` (rejecting unrelated POIs).
    Pass 1.5: Overpass named-area lookup around the Nominatim point when ``try_overpass=True``.
    Pass 2 (only when ``allow_parent_fallback=True``): parent administrative boundary.
    Pass 3 (only when ``allow_parent_fallback=True``): closed WGS84 bbox fallback.
    """
    clean_place = (place or "").strip()
    if not clean_place:
        raise ValueError("place must be a non-empty string")

    feats = _nominatim_query_geojson(clean_place, limit=5, timeout=timeout)
    if not feats:
        raise RuntimeError(f"No OpenStreetMap place found for '{clean_place}'.")

    # Pick primary reference feature: prefer the first non-POI place/boundary feature
    # so a rejected hotel/building polygon at index 0 does not mask the town's Point/address.
    best = next(
        (
            f for f in feats
            if isinstance(f, dict)
            and str((f.get("properties") or {}).get("category") or (f.get("properties") or {}).get("class") or "").strip().lower()
            not in _DISFAVORED_POI_CATEGORIES
        ),
        feats[0],
    )
    props = best.get("properties") if isinstance(best.get("properties"), dict) else {}
    query_point = _extract_query_point(best)
    if query_point is None:
        for f in feats:
            pt = _extract_query_point(f)
            if pt is not None:
                query_point = pt
                break
    parent_admin_options = _extract_parent_admin_options(best)
    if not parent_admin_options:
        for f in feats:
            opts = _extract_parent_admin_options(f)
            if opts:
                parent_admin_options = opts
                break

    # Pass 1: highest-scoring valid area/place Polygon / MultiPolygon
    best_poly_feat: Optional[dict[str, Any]] = None
    best_poly_score = -1000
    for f in feats:
        score = _score_nominatim_polygon_candidate(clean_place, f)
        if score > best_poly_score:
            best_poly_score = score
            best_poly_feat = f
    if best_poly_feat is not None and best_poly_score >= 10:
        res = _build_boundary_result(clean_place, best_poly_feat, "exact_osm_boundary")
        res.update({
            "found_exact_boundary": True,
            "is_exact_match": True,
            "query_point": query_point,
            "parent_admin_options": parent_admin_options,
        })
        return res

    # Pass 1.5: Overpass named-area polygon lookup around Nominatim point
    if try_overpass and query_point is not None:
        ov_res = _overpass_query_place_polygon(
            clean_place,
            query_point["lat"],
            query_point["lon"],
            timeout=min(timeout, 8.0),
        )
        if ov_res is not None:
            ov_res.update({
                "found_exact_boundary": True,
                "is_exact_match": True,
                "query_point": query_point,
                "parent_admin_options": parent_admin_options,
            })
            return ov_res

    raw_bbox = best.get("bbox")
    norm_bbox: Optional[list[float]] = None
    if isinstance(raw_bbox, list) and len(raw_bbox) == 4:
        w, s, e, n = float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3])
        if e > w and n > s:
            norm_bbox = [w, s, e, n]

    if not allow_parent_fallback:
        return {
            "found_exact_boundary": False,
            "is_exact_match": False,
            "place": clean_place,
            "matched_name": str(props.get("display_name") or clean_place),
            "query_point": query_point,
            "nominatim_bbox": norm_bbox,
            "parent_admin_options": parent_admin_options,
            "geometry_source": "none",
            "feature_collection": None,
        }

    # Pass 2: parent administrative boundary fallback
    for q in parent_admin_options:
        try:
            parent_feats = _nominatim_query_geojson(q, limit=5, timeout=timeout)
        except Exception:
            continue
        for pf in parent_feats:
            pgeom = pf.get("geometry") if isinstance(pf, dict) else None
            if isinstance(pgeom, dict) and pgeom.get("type") in ("Polygon", "MultiPolygon"):
                res = _build_boundary_result(clean_place, pf, "parent_admin_boundary")
                res.update({
                    "found_exact_boundary": False,
                    "is_exact_match": False,
                    "query_point": query_point,
                    "parent_admin_options": parent_admin_options,
                })
                return res

    # Pass 3: Nominatim bbox polygon fallback
    if norm_bbox is not None:
        w, s, e, n = norm_bbox
        fallback_feat = {
            "properties": props,
            "bbox": [w, s, e, n],
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]],
            },
        }
        res = _build_boundary_result(clean_place, fallback_feat, "nominatim_bbox_fallback", [w, s, e, n])
        res.update({
            "found_exact_boundary": False,
            "is_exact_match": False,
            "query_point": query_point,
            "parent_admin_options": parent_admin_options,
        })
        return res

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


def _normalize_ring(raw_ring: Any, *, is_wgs84: bool, ring_label: str) -> list[list[float]]:
    if not isinstance(raw_ring, (list, tuple)) or len(raw_ring) < 3:
        raise ValueError(f"{ring_label} must contain at least 3 [x, y] coordinate pairs.")
    ring: list[list[float]] = []
    for pt in raw_ring:
        if (
            not isinstance(pt, (list, tuple))
            or len(pt) < 2
            or isinstance(pt[0], bool)
            or isinstance(pt[1], bool)
            or not isinstance(pt[0], (int, float))
            or not isinstance(pt[1], (int, float))
        ):
            raise ValueError(f"Invalid coordinate in {ring_label}: {pt!r}. Expected [x, y] numbers.")
        x, y = float(pt[0]), float(pt[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Non-finite coordinate in {ring_label}: [{x}, {y}].")
        if is_wgs84 and not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
            raise ValueError(
                f"Coordinate [{x}, {y}] in {ring_label} is out of WGS84 range. "
                "Use [lon, lat] order (lon in [-180, 180], lat in [-90, 90])."
            )
        ring.append([x, y])
    distinct = {(p[0], p[1]) for p in ring}
    if len(distinct) < 3:
        raise ValueError(f"{ring_label} must contain at least 3 distinct vertices.")
    if ring[0] != ring[-1]:
        ring.append([ring[0][0], ring[0][1]])
    return ring


def _coord_depth(obj: Any) -> int:
    depth = 0
    cur = obj
    while isinstance(cur, (list, tuple)) and cur:
        depth += 1
        cur = cur[0]
    return depth


def build_custom_polygon_geojson(
    coordinates: Any,
    layer_name: str,
    crs: str = "EPSG:4326",
    source_note: str = "",
    boundary_type: str = "custom_aoi",
    properties: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Validate and normalize coordinate rings into a GeoJSON FeatureCollection."""
    clean_name = (layer_name or "").strip()
    if not clean_name:
        raise ValueError("layer_name must be a non-empty string.")
    clean_crs = (crs or "EPSG:4326").strip() or "EPSG:4326"
    is_wgs84 = clean_crs.upper() in ("EPSG:4326", "CRS84", "OGC:CRS84")

    depth = _coord_depth(coordinates)
    if depth == 2:
        rings = [_normalize_ring(coordinates, is_wgs84=is_wgs84, ring_label="outer ring")]
        geom: dict[str, Any] = {"type": "Polygon", "coordinates": rings}
        vertex_count = len(rings[0]) - 1
    elif depth == 3:
        rings = [
            _normalize_ring(r, is_wgs84=is_wgs84, ring_label=f"ring[{i}]")
            for i, r in enumerate(coordinates)
        ]
        geom = {"type": "Polygon", "coordinates": rings}
        vertex_count = sum(len(r) - 1 for r in rings)
    elif depth == 4:
        polys = []
        vertex_count = 0
        for pi, poly in enumerate(coordinates):
            if not isinstance(poly, (list, tuple)) or not poly:
                raise ValueError(f"polygon[{pi}] must be a non-empty list of rings.")
            rings = [
                _normalize_ring(r, is_wgs84=is_wgs84, ring_label=f"polygon[{pi}].ring[{ri}]")
                for ri, r in enumerate(poly)
            ]
            polys.append(rings)
            vertex_count += sum(len(r) - 1 for r in rings)
        geom = {"type": "MultiPolygon", "coordinates": polys}
    else:
        raise ValueError(
            "coordinates must be a ring [[x, y], ...], polygon rings [[[x, y], ...]], "
            "or MultiPolygon coordinates [[[[x, y], ...]]]."
        )

    bbox = _bbox_from_geometry(geom)
    feat_props: dict[str, Any] = {
        "name": clean_name,
        "boundary_type": str(boundary_type or "custom_aoi"),
        "source_note": str(source_note or ""),
        "source_crs": clean_crs,
        "vertex_count": vertex_count,
    }
    if isinstance(properties, dict):
        feat_props.update(properties)

    fc = {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": feat_props, "geometry": geom}],
    }
    return {
        "feature_collection": fc,
        "geometry_type": geom["type"],
        "vertex_count": vertex_count,
        "bbox": bbox,
        "crs": clean_crs,
    }


def mount_custom_polygon_in_qgis(
    polygon_data: dict[str, Any],
    layer_name: str,
    color_hex: str = "#19868f",
    fill_opacity: float = 0.15,
    outline_width: float = 0.9,
    dashed: bool = False,
    replace_existing: bool = True,
    zoom_to_layer: bool = True,
    iface: Any = None,
) -> dict[str, Any]:
    """Save a custom GeoJSON polygon layer, style it, compute geodesic metrics, and add to QGIS."""
    import copy
    import os
    import tempfile
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsDistanceArea,
        QgsFillSymbol,
        QgsPointXY,
        QgsProject,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )

    fc = polygon_data.get("feature_collection")
    if not isinstance(fc, dict) or not fc.get("features"):
        raise ValueError("polygon_data contains no GeoJSON features.")

    proj = QgsProject.instance()
    src_crs_str = str(polygon_data.get("crs") or "EPSG:4326").strip() or "EPSG:4326"
    fc_to_save = copy.deepcopy(fc)
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    if src_crs_str.upper() not in ("EPSG:4326", "CRS84", "OGC:CRS84"):
        src_crs = QgsCoordinateReferenceSystem(src_crs_str)
        if not src_crs.isValid():
            raise ValueError(f"Invalid CRS: '{src_crs_str}'")
        tx = QgsCoordinateTransform(src_crs, wgs84, proj)

        def _tx_node(node: Any) -> Any:
            if (
                isinstance(node, list)
                and len(node) >= 2
                and isinstance(node[0], (int, float))
                and isinstance(node[1], (int, float))
            ):
                p = tx.transform(QgsPointXY(float(node[0]), float(node[1])))
                return [round(p.x(), 8), round(p.y(), 8)]
            if isinstance(node, list):
                return [_tx_node(child) for child in node]
            return node

        for feat in fc_to_save["features"]:
            if isinstance(feat.get("geometry"), dict) and "coordinates" in feat["geometry"]:
                feat["geometry"]["coordinates"] = _tx_node(feat["geometry"]["coordinates"])

    clean_name = (layer_name or "").strip() or "Custom Polygon"
    slug = re.sub(r"[^a-z0-9]+", "_", clean_name.lower()).strip("_") or "custom_polygon"
    proj_file = proj.fileName()
    if proj_file:
        out_dir = os.path.dirname(proj_file)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{slug}.geojson")
    else:
        fd, path = tempfile.mkstemp(prefix=f"aery_{slug}_", suffix=".geojson")
        os.close(fd)

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(fc_to_save, fh, indent=2)

    replaced_previous = 0
    if replace_existing:
        existing = [lyr for lyr in list(proj.mapLayers().values()) if lyr.name() == clean_name]
        for lyr in existing:
            proj.removeMapLayer(lyr.id())
            replaced_previous += 1

    layer = QgsVectorLayer(path, clean_name, "ogr")
    if not layer.isValid():
        raise RuntimeError(f"Failed to load custom polygon GeoJSON into QGIS: {path}")

    c = (color_hex or "#19868f").strip()
    if not re.match(r"^#[0-9a-fA-F]{6}$", c):
        c = "#19868f"
    r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    alpha = max(0, min(255, int(round(max(0.0, min(1.0, float(fill_opacity))) * 255))))
    symbol = QgsFillSymbol.createSimple({
        "color": f"{r},{g},{b},{alpha}",
        "outline_color": c,
        "outline_width": str(float(outline_width)),
        "outline_style": "dash" if dashed else "solid",
    })
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    proj.addMapLayer(layer)

    da = QgsDistanceArea()
    da.setEllipsoid("WGS84")
    da.setSourceCrs(layer.crs(), proj.transformContext())
    area_m2 = 0.0
    perim_m = 0.0
    for feat in layer.getFeatures():
        geom = feat.geometry()
        if geom is not None and not geom.isEmpty():
            area_m2 += abs(float(da.measureArea(geom)))
            perim_m += abs(float(da.measurePerimeter(geom)))

    if zoom_to_layer and iface is not None and iface.mapCanvas() is not None:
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

    saved_geom = fc_to_save["features"][0].get("geometry") or {}
    return {
        "layer_id": layer.id(),
        "layer_name": layer.name(),
        "path": path,
        "crs": layer.crs().authid() or "EPSG:4326",
        "geometry_type": str(saved_geom.get("type") or polygon_data.get("geometry_type") or ""),
        "vertex_count": int(polygon_data.get("vertex_count") or 0),
        "area_km2": round(area_m2 / 1_000_000.0, 4),
        "perimeter_km": round(perim_m / 1_000.0, 4),
        "bbox": _bbox_from_geometry(saved_geom),
        "dashed": bool(dashed),
        "replaced_previous": replaced_previous,
    }
