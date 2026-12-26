"""Overture Maps, Microsoft Global ML, and Google Open Buildings footprint loaders.

Supports Wave 3 Item 2 (wired into `fetch_osm_features` via `source=`):
- `source='overture'`: Overture Maps STAC catalog + GeoParquet via GDAL `/vsicurl/`
- `source='microsoft'`: Microsoft Global ML Building Footprints via quadkey `.csv.gz`
- `source='google'`: Overture Maps buildings filtered by Google Open Buildings source
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
import os
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Any, Iterable, Optional

_USER_AGENT = "AeryQGIS/2.0 (desktop geospatial assistant)"
_MS_LINKS_URL = (
    "https://minedbuildings.z5.web.core.windows.net/global-buildings/dataset-links.csv"
)
_OVERTURE_STAC_URL = "https://stac.overturemaps.org/catalog.json"


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def latlon_to_quadkey(lat: float, lon: float, level: int = 9) -> str:
    """Convert WGS84 ``(lat, lon)`` to a Bing/Microsoft quadkey at ``level``."""
    lvl = max(1, min(23, int(level)))
    lat_c = _clamp(float(lat), -85.05112878, 85.05112878)
    lon_c = _clamp(float(lon), -180.0, 180.0)
    sin_lat = math.sin(math.radians(lat_c))
    n = 1 << lvl
    tile_x = int(_clamp(((lon_c + 180.0) / 360.0) * n, 0, n - 1))
    y_norm = 0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)
    tile_y = int(_clamp(y_norm * n, 0, n - 1))

    chars: list[str] = []
    for i in range(lvl, 0, -1):
        digit = 0
        mask = 1 << (i - 1)
        if tile_x & mask:
            digit += 1
        if tile_y & mask:
            digit += 2
        chars.append(str(digit))
    return "".join(chars)


def _latlon_to_tile(lat: float, lon: float, level: int) -> tuple[int, int]:
    lat_c = _clamp(float(lat), -85.05112878, 85.05112878)
    lon_c = _clamp(float(lon), -180.0, 180.0)
    sin_lat = math.sin(math.radians(lat_c))
    n = 1 << level
    tx = int(_clamp(((lon_c + 180.0) / 360.0) * n, 0, n - 1))
    y_norm = 0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)
    ty = int(_clamp(y_norm * n, 0, n - 1))
    return tx, ty


def _tile_to_quadkey(tx: int, ty: int, level: int) -> str:
    chars: list[str] = []
    for i in range(level, 0, -1):
        digit = 0
        mask = 1 << (i - 1)
        if tx & mask:
            digit += 1
        if ty & mask:
            digit += 2
        chars.append(str(digit))
    return "".join(chars)


def bbox_to_quadkeys(
    west: float,
    south: float,
    east: float,
    north: float,
    level: int = 9,
    max_keys: int = 16,
) -> list[str]:
    """Return unique quadkeys covering ``[west, south, east, north]`` (capped at ``max_keys``)."""
    lvl = max(1, min(23, int(level)))
    tx0, ty0 = _latlon_to_tile(north, west, lvl)
    tx1, ty1 = _latlon_to_tile(south, east, lvl)
    if tx1 < tx0:
        tx0, tx1 = tx1, tx0
    if ty1 < ty0:
        ty0, ty1 = ty1, ty0

    keys: list[str] = []
    cap = max(1, int(max_keys))
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            qk = _tile_to_quadkey(tx, ty, lvl)
            if qk not in keys:
                keys.append(qk)
                if len(keys) >= cap:
                    return keys
    return keys


def _iter_coords(geom_coords: Any) -> Iterable[tuple[float, float]]:
    if not isinstance(geom_coords, (list, tuple)):
        return
    if (
        len(geom_coords) >= 2
        and isinstance(geom_coords[0], (int, float))
        and isinstance(geom_coords[1], (int, float))
    ):
        yield float(geom_coords[0]), float(geom_coords[1])
        return
    for item in geom_coords:
        yield from _iter_coords(item)


def _geom_intersects_bbox(geom: dict[str, Any], bbox: list[float]) -> bool:
    west, south, east, north = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    xs: list[float] = []
    ys: list[float] = []
    for x, y in _iter_coords(geom.get("coordinates")):
        xs.append(x)
        ys.append(y)
    if not xs:
        return False
    return not (max(xs) < west or min(xs) > east or max(ys) < south or min(ys) > north)


def parse_ms_buildings_ndjson(
    lines: Iterable[str | bytes],
    bbox: Optional[list[float]] = None,
    max_features: int = 10000,
) -> list[dict[str, Any]]:
    """Parse Microsoft Global ML newline-delimited GeoJSON building footprints."""
    features: list[dict[str, Any]] = []
    cap = max(1, int(max_features or 10000))
    for raw in lines:
        if len(features) >= cap:
            break
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        text = text.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        geom = obj.get("geometry")
        if not isinstance(geom, dict) or not geom.get("type"):
            continue
        if bbox is not None and len(bbox) == 4 and not _geom_intersects_bbox(geom, bbox):
            continue
        props = obj.get("properties") if isinstance(obj.get("properties"), dict) else {}
        features.append({
            "type": "Feature",
            "geometry": geom,
            "properties": dict(props),
        })
    return features


def _download_ms_links_csv(cache_path: str, timeout: int = 45, ttl_s: int = 86400) -> str:
    if os.path.isfile(cache_path) and (time.time() - os.path.getmtime(cache_path)) < ttl_s:
        if os.path.getsize(cache_path) > 0:
            return cache_path
    req = urllib.request.Request(_MS_LINKS_URL, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    with open(cache_path, "wb") as fh:
        fh.write(data)
    return cache_path


def fetch_microsoft_buildings(
    bbox: list[float],
    max_features: int = 10000,
    timeout: int = 45,
) -> dict[str, Any]:
    """Fetch Microsoft Global ML Building Footprints overlapping ``bbox``."""
    if not bbox or len(bbox) != 4:
        raise ValueError("bbox=[west, south, east, north] is required.")
    west, south, east, north = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    quadkeys = bbox_to_quadkeys(west, south, east, north, level=9, max_keys=16)
    qk_set = set(quadkeys)

    cache_path = os.path.join(tempfile.gettempdir(), "aery_ms_buildings_links.csv")
    _download_ms_links_csv(cache_path, timeout=timeout)

    matched_urls: list[tuple[str, str]] = []
    with open(cache_path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            qk = str(row.get("QuadKey") or row.get("quadkey") or "").strip()
            url = str(row.get("Url") or row.get("url") or "").strip()
            if qk in qk_set and url:
                matched_urls.append((qk, url))

    features: list[dict[str, Any]] = []
    cap = max(1, int(max_features or 10000))
    for _qk, url in matched_urls:
        remaining = cap - len(features)
        if remaining <= 0:
            break
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            with gzip.GzipFile(fileobj=io.BytesIO(resp.read())) as gz:
                features.extend(parse_ms_buildings_ndjson(gz, bbox=bbox, max_features=remaining))

    return {
        "source": "microsoft",
        "theme": "buildings",
        "quadkeys": quadkeys,
        "files_matched": len(matched_urls),
        "features": features,
    }


def parse_overture_stac_catalog(catalog_json: dict[str, Any] | str) -> list[dict[str, Any]]:
    """Extract release/theme/asset entries from an Overture Maps STAC catalog JSON."""
    data = json.loads(catalog_json) if isinstance(catalog_json, str) else catalog_json
    if not isinstance(data, dict):
        return []
    entries: list[dict[str, Any]] = []

    for link in data.get("links") or []:
        if not isinstance(link, dict):
            continue
        rel = str(link.get("rel") or "").lower()
        href = str(link.get("href") or "").strip()
        if rel in ("child", "item") and href:
            entries.append({
                "rel": rel,
                "title": str(link.get("title") or "").strip(),
                "href": href,
                "type": str(link.get("type") or "").strip(),
            })

    assets = data.get("assets") or {}
    if isinstance(assets, dict):
        for name, meta in assets.items():
            if not isinstance(meta, dict):
                continue
            href = str(meta.get("href") or "").strip()
            if href:
                entries.append({
                    "rel": "asset",
                    "title": str(name),
                    "href": href,
                    "type": str(meta.get("type") or "").strip(),
                })
    return entries


def _resolve_overture_parquet_urls(
    theme: str,
    feature_type: str = "",
    timeout: int = 45,
) -> list[str]:
    """Discover GeoParquet HTTPS/S3 URLs for an Overture theme via STAC."""
    req = urllib.request.Request(_OVERTURE_STAC_URL, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        root_cat = json.loads(resp.read().decode("utf-8", errors="replace"))
    children = parse_overture_stac_catalog(root_cat)
    theme_l = str(theme or "buildings").strip().lower()
    ftype_l = str(feature_type or "").strip().lower()

    # Follow latest release child if present
    release_href = ""
    for ch in children:
        if ch["rel"] == "child" and (theme_l in ch["title"].lower() or theme_l in ch["href"].lower()):
            release_href = ch["href"]
            break
    if not release_href:
        child_rels = [c for c in children if c["rel"] == "child"]
        if child_rels:
            release_href = child_rels[-1]["href"]

    if not release_href:
        return []
    if not release_href.startswith(("http://", "https://")):
        release_href = urllib.parse.urljoin(_OVERTURE_STAC_URL, release_href)

    urls: list[str] = []
    if release_href.endswith(".parquet"):
        return [release_href]

    try:
        req2 = urllib.request.Request(release_href, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req2, timeout=timeout) as resp2:
            sub_cat = json.loads(resp2.read().decode("utf-8", errors="replace"))
        for entry in parse_overture_stac_catalog(sub_cat):
            href = entry["href"]
            if href.endswith(".parquet") or "parquet" in entry.get("type", "").lower():
                if not ftype_l or ftype_l in href.lower() or ftype_l in entry["title"].lower():
                    urls.append(href)
    except Exception:
        pass
    return urls


def fetch_overture_features(
    theme: str = "buildings",
    bbox: Optional[list[float]] = None,
    feature_type: str = "",
    source_filter: str = "",
    max_features: int = 10000,
    timeout: int = 45,
) -> dict[str, Any]:
    """Read Overture Maps GeoParquet features clipped to ``bbox`` via GDAL ``/vsicurl/``."""
    if not bbox or len(bbox) != 4:
        raise ValueError("bbox=[west, south, east, north] is required.")
    from osgeo import gdal, ogr

    west, south, east, north = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    urls = _resolve_overture_parquet_urls(theme, feature_type=feature_type, timeout=timeout)
    if not urls:
        raise RuntimeError(
            f"Could not discover Overture Maps GeoParquet URLs for theme='{theme}'."
        )

    gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    gdal.SetConfigOption("GDAL_HTTP_TIMEOUT", str(int(timeout)))
    src_filt = str(source_filter or "").strip().lower()
    cap = max(1, int(max_features or 10000))
    features: list[dict[str, Any]] = []

    for raw_url in urls:
        if len(features) >= cap:
            break
        vsi_path = raw_url if raw_url.startswith("/vsi") else f"/vsicurl/{raw_url}"
        ds = ogr.Open(vsi_path, 0)
        if ds is None:
            continue
        try:
            lyr = ds.GetLayer(0)
            if lyr is None:
                continue
            lyr.SetSpatialFilterRect(west, south, east, north)
            for feat in lyr:
                if len(features) >= cap:
                    break
                if src_filt:
                    try:
                        sval = feat.GetField("sources")
                        if src_filt not in json.dumps(sval, default=str).lower():
                            continue
                    except Exception:
                        continue
                g = feat.GetGeometryRef()
                if g is None:
                    continue
                geom_json = json.loads(g.ExportToJson())
                props: dict[str, Any] = {}
                defn = lyr.GetLayerDefn()
                for i in range(defn.GetFieldCount()):
                    fn = defn.GetFieldDefn(i).GetName()
                    val = feat.GetField(i)
                    if val is None or isinstance(val, (str, int, float, bool)):
                        props[fn] = val
                    else:
                        props[fn] = str(val)
                features.append({
                    "type": "Feature",
                    "geometry": geom_json,
                    "properties": props,
                })
        finally:
            ds = None

    return {
        "source": "google" if src_filt == "google" else "overture",
        "theme": theme,
        "source_filter": source_filter or None,
        "parquet_files_checked": len(urls),
        "features": features,
    }


def _resolve_bbox_and_boundary(boundary_layer: str, bbox: Optional[list[float]], iface=None):
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsProject,
    )

    proj = QgsProject.instance()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    boundary_geom = None
    if boundary_layer:
        bl = next(
            (l for l in proj.mapLayers().values() if l.name().lower() == boundary_layer.lower() or l.id() == boundary_layer),
            None,
        )
        if bl is None:
            raise ValueError(f"Boundary layer '{boundary_layer}' not found.")
        xf = (
            QgsCoordinateTransform(bl.crs(), wgs84, proj.transformContext())
            if bl.crs().isValid() and bl.crs() != wgs84
            else None
        )
        geoms = []
        for f in bl.getFeatures():
            g = QgsGeometry(f.geometry())
            if g.isNull() or g.isEmpty():
                continue
            if xf is not None:
                g.transform(xf)
            geoms.append(g)
        if not geoms:
            raise ValueError(f"Boundary layer '{bl.name()}' has no valid geometries.")
        boundary_geom = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]
        r = boundary_geom.boundingBox()
        return [r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum()], boundary_geom
    if bbox and len(bbox) == 4:
        return [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])], None
    if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        canvas = iface.mapCanvas()
        ext = canvas.extent()
        c_crs = canvas.mapSettings().destinationCrs()
        if c_crs.isValid() and c_crs != wgs84:
            ext = QgsCoordinateTransform(c_crs, wgs84, proj.transformContext()).transformBoundingBox(ext)
        return [ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()], None
    raise ValueError("Provide boundary_layer, bbox=[west, south, east, north], or an active map canvas.")


def fetch_buildings_or_overture(
    source: str = "overture",
    theme: str = "buildings",
    boundary_layer: str = "",
    bbox: Optional[list[float]] = None,
    layer_name: str = "",
    clip_to_boundary: bool = True,
    target_crs: str = "",
    max_features: int = 10000,
    timeout: int = 45,
    iface=None,
) -> dict[str, Any]:
    """Fetch Overture, Microsoft ML, or Google Open Buildings footprints and mount in QGIS."""
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsProject,
        QgsVectorLayer,
    )
    from aery_plugin.geospatial_tools import auto_order_layers

    src = str(source or "overture").strip().lower()
    if src not in ("overture", "microsoft", "google"):
        raise ValueError(f"Unsupported building/feature source '{source}'. Use overture, microsoft, or google.")

    eff_bbox, boundary_geom = _resolve_bbox_and_boundary(boundary_layer, bbox, iface=iface)
    if src == "microsoft":
        payload = fetch_microsoft_buildings(eff_bbox, max_features=max_features, timeout=timeout)
    elif src == "google":
        payload = fetch_overture_features(
            theme=theme or "buildings",
            bbox=eff_bbox,
            source_filter="Google",
            max_features=max_features,
            timeout=timeout,
        )
    else:
        payload = fetch_overture_features(
            theme=theme or "buildings",
            bbox=eff_bbox,
            max_features=max_features,
            timeout=timeout,
        )

    raw_feats = payload.get("features") or []
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    out_crs = QgsCoordinateReferenceSystem(target_crs) if target_crs else wgs84
    if not out_crs.isValid():
        raise ValueError(f"Invalid target_crs '{target_crs}'.")
    proj = QgsProject.instance()
    xf_out = (
        QgsCoordinateTransform(wgs84, out_crs, proj.transformContext())
        if out_crs != wgs84
        else None
    )

    tmp_geojson = os.path.join(tempfile.gettempdir(), f"aery_{src}_{int(time.time() * 1000)}.geojson")
    with open(tmp_geojson, "w", encoding="utf-8") as fh:
        json.dump({"type": "FeatureCollection", "features": raw_feats}, fh)

    src_vl = QgsVectorLayer(tmp_geojson, "tmp_src", "ogr")
    geom_type = "Polygon"
    if src_vl.isValid() and src_vl.featureCount() > 0:
        from qgis.core import Qgis
        gt = src_vl.geometryType()
        if gt == Qgis.GeometryType.Point:
            geom_type = "Point"
        elif gt == Qgis.GeometryType.Line:
            geom_type = "LineString"

    title = str(layer_name or "").strip() or f"{src.title()} {theme.title()}"
    out_vl = QgsVectorLayer(f"{geom_type}?crs={out_crs.authid()}", title, "memory")
    prov = out_vl.dataProvider()
    prov.addAttributes([
        QgsField("source", QMetaType.Type.QString),
        QgsField("height", QMetaType.Type.Double),
        QgsField("confidence", QMetaType.Type.Double),
        QgsField("properties_json", QMetaType.Type.QString),
    ])
    out_vl.updateFields()

    out_feats: list[QgsFeature] = []
    if src_vl.isValid():
        for feat in src_vl.getFeatures():
            g = QgsGeometry(feat.geometry())
            if g.isNull() or g.isEmpty():
                continue
            if clip_to_boundary and boundary_geom is not None:
                if not g.intersects(boundary_geom):
                    continue
                g = g.intersection(boundary_geom)
                if g.isNull() or g.isEmpty():
                    continue
            if xf_out is not None:
                g.transform(xf_out)
            raw_p = {}
            for fn in feat.fields().names():
                raw_p[fn] = feat[fn]
            h_val = raw_p.get("height")
            c_val = raw_p.get("confidence")
            try:
                h_num = float(h_val) if h_val is not None else None
            except (TypeError, ValueError):
                h_num = None
            try:
                c_num = float(c_val) if c_val is not None else None
            except (TypeError, ValueError):
                c_num = None
            nf = QgsFeature(out_vl.fields())
            nf.setGeometry(g)
            nf.setAttributes([src, h_num, c_num, json.dumps(raw_p, default=str)[:1000]])
            out_feats.append(nf)

    try:
        os.remove(tmp_geojson)
    except OSError:
        pass

    if out_feats:
        prov.addFeatures(out_feats)
        out_vl.updateExtents()
    proj.addMapLayer(out_vl)
    try:
        auto_order_layers(iface=None)
    except Exception:
        pass
    if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()

    return {
        "success": True,
        "source": src,
        "theme": theme,
        "layer_name": out_vl.name(),
        "layer_id": out_vl.id(),
        "feature_count": out_vl.featureCount(),
        "raw_features": len(raw_feats),
        "clipped_to_boundary": bool(clip_to_boundary and boundary_geom is not None),
        "crs": out_crs.authid(),
    }
