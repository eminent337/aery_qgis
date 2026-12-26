"""Wave 3 GIS reliability & interoperability helpers (0 new tools).

Wired into existing curated tools:
- Batch Table Geocoder (`geocode_place`)
- Hardened OGC Materialization: WFS hits + GPKG, WCS 2.0.1/1.0.0 GeoTIFF,
  OAPIF GPKG, Mapbox GL Vector Tiles (`load_ogc_layer`)
- SpatiaLite SQL w/ Cartesian-join guard & multi-layer identify incl.
  WMS `GetFeatureInfo` (`query_features`)
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable, Optional

_USER_AGENT = "AeryQGIS/2.0 (desktop geospatial assistant)"
_MOJIBAKE_RE = re.compile(r"[\u00c2\u00c3\u00e2][\u0080-\u00bf]")
_UNIT_TOKEN_RE = re.compile(
    r"\b(?:apt|apartment|suite|ste|unit|fl|floor|rm|room|bldg|building)\b\.?\s*#?[A-Za-z0-9-]*",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# 1. Batch Table Geocoder (mojibake repair + query relaxation + Not Found)
# ---------------------------------------------------------------------------

def repair_mojibake(text: str) -> str:
    """Repair common UTF-8-decoded-as-Latin1/CP1252 mojibake strings."""
    s = str(text or "")
    if not s or not _MOJIBAKE_RE.search(s):
        return s
    for enc in ("latin-1", "cp1252"):
        try:
            fixed = s.encode(enc).decode("utf-8")
            if fixed and fixed != s and "\ufffd" not in fixed:
                return fixed
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return s


def relax_address_query(address: str, city: str = "", country: str = "") -> list[str]:
    """Return progressively relaxed geocoding queries from most- to least-specific."""
    addr = re.sub(r"\s+", " ", str(address or "").strip().strip(","))
    city_s = str(city or "").strip()
    ctry_s = str(country or "").strip()

    def _join(*parts: str) -> str:
        out: list[str] = []
        for p in parts:
            ps = p.strip().strip(",")
            if ps and ps.lower() not in [x.lower() for x in out]:
                out.append(ps)
        return ", ".join(out)

    cands: list[str] = []

    def _add(q: str) -> None:
        qn = re.sub(r"\s+", " ", q.strip().strip(","))
        if qn and qn.lower() not in [c.lower() for c in cands]:
            cands.append(qn)

    if addr:
        _add(_join(addr, city_s, ctry_s))
        no_unit = _UNIT_TOKEN_RE.sub("", addr)
        no_unit = re.sub(r"\s*,\s*,+", ", ", no_unit)
        no_unit = re.sub(r"\s+", " ", no_unit).strip(" ,")
        _add(_join(no_unit, city_s, ctry_s))
        no_num = re.sub(r"^\d+[A-Za-z]?(?:-\d+)?\s+", "", no_unit).strip(" ,")
        _add(_join(no_num, city_s, ctry_s))
        segs = [s.strip() for s in no_unit.split(",") if s.strip()]
        while len(segs) > 1:
            segs = segs[1:]
            _add(_join(", ".join(segs), city_s, ctry_s))
    if city_s or ctry_s:
        _add(_join(city_s, ctry_s))
    return cands


def _geocode_single_photon_or_nominatim(query: str, timeout: int = 10) -> Optional[dict[str, Any]]:
    """Query Photon first, falling back to Nominatim via `eo_stac`."""
    try:
        url = f"https://photon.komoot.io/api/?q={urllib.parse.quote(query)}&limit=1"
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        feats = payload.get("features") or []
        if feats:
            coords = (feats[0].get("geometry") or {}).get("coordinates") or []
            props = feats[0].get("properties") or {}
            if len(coords) >= 2:
                label = ", ".join(
                    str(props[k])
                    for k in ("name", "street", "city", "state", "country")
                    if props.get(k)
                )
                return {
                    "lon": float(coords[0]),
                    "lat": float(coords[1]),
                    "display_name": label or query,
                    "source": "photon",
                }
    except Exception:
        pass

    try:
        from aery_plugin import eo_stac
        cands = eo_stac.geocode_place_candidates(query, limit=1)
        if cands:
            c = cands[0]
            return {
                "lon": float(c["lon"]),
                "lat": float(c["lat"]),
                "display_name": str(c.get("display_name") or query),
                "source": "nominatim",
            }
    except Exception:
        pass
    return None


def geocode_table_layer(
    layer_name: str,
    address_field: str,
    city_field: str = "",
    country: str = "",
    max_rows: int = 500,
    repair_encoding: bool = True,
    geocode_fn: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    iface=None,
) -> dict[str, Any]:
    """Batch-geocode rows of a vector/table layer into ``(Geocoded)`` + ``(Not Found)`` layers."""
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
        QgsVectorLayer,
    )

    proj = QgsProject.instance()
    src = next(
        (l for l in proj.mapLayers().values() if l.name().lower() == layer_name.lower() or l.id() == layer_name),
        None,
    )
    if src is None or not isinstance(src, QgsVectorLayer):
        raise ValueError(f"Vector/table layer '{layer_name}' not found.")
    field_names = src.fields().names()
    if address_field not in field_names:
        raise ValueError(f"Field '{address_field}' not found in '{src.name()}'. Available: {field_names}")
    if city_field and city_field not in field_names:
        raise ValueError(f"Field '{city_field}' not found in '{src.name()}'. Available: {field_names}")

    fn = geocode_fn or _geocode_single_photon_or_nominatim
    cap = max(1, int(max_rows or 500))

    geo_vl = QgsVectorLayer("Point?crs=EPSG:4326", f"{src.name()} (Geocoded)", "memory")
    geo_prov = geo_vl.dataProvider()
    geo_fields = list(src.fields()) + [
        QgsField("geocode_query", QMetaType.Type.QString),
        QgsField("geocode_display", QMetaType.Type.QString),
        QgsField("geocode_source", QMetaType.Type.QString),
        QgsField("latitude", QMetaType.Type.Double),
        QgsField("longitude", QMetaType.Type.Double),
    ]
    geo_prov.addAttributes(geo_fields)
    geo_vl.updateFields()

    miss_vl = QgsVectorLayer("None", f"{src.name()} (Not Found)", "memory")
    miss_prov = miss_vl.dataProvider()
    miss_fields = list(src.fields()) + [
        QgsField("geocode_attempts", QMetaType.Type.QString),
        QgsField("geocode_status", QMetaType.Type.QString),
    ]
    miss_prov.addAttributes(miss_fields)
    miss_vl.updateFields()

    found_feats: list[QgsFeature] = []
    miss_feats: list[QgsFeature] = []
    processed = 0
    repaired_count = 0

    for feat in src.getFeatures():
        if processed >= cap:
            break
        processed += 1
        orig_attrs = list(feat.attributes())
        raw_addr = str(feat[address_field] or "").strip()
        raw_city = str(feat[city_field] or "").strip() if city_field else ""
        if repair_encoding:
            fixed_addr = repair_mojibake(raw_addr)
            fixed_city = repair_mojibake(raw_city)
            if fixed_addr != raw_addr or fixed_city != raw_city:
                repaired_count += 1
            raw_addr, raw_city = fixed_addr, fixed_city

        queries = relax_address_query(raw_addr, city=raw_city, country=country)
        hit = None
        used_q = ""
        for q in queries:
            res = fn(q)
            if isinstance(res, dict) and res.get("lat") is not None and res.get("lon") is not None:
                hit = res
                used_q = q
                break

        if hit is not None:
            lat_f = float(hit["lat"])
            lon_f = float(hit["lon"])
            nf = QgsFeature(geo_vl.fields())
            nf.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon_f, lat_f)))
            nf.setAttributes(
                orig_attrs
                + [used_q, str(hit.get("display_name") or used_q), str(hit.get("source") or "custom"), lat_f, lon_f]
            )
            found_feats.append(nf)
        else:
            mf = QgsFeature(miss_vl.fields())
            mf.setAttributes(orig_attrs + [" | ".join(queries), "not_found"])
            miss_feats.append(mf)

    if found_feats:
        geo_prov.addFeatures(found_feats)
        geo_vl.updateExtents()
    proj.addMapLayer(geo_vl)

    not_found_layer_name = ""
    if miss_feats:
        miss_prov.addFeatures(miss_feats)
        proj.addMapLayer(miss_vl)
        not_found_layer_name = miss_vl.name()

    if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()

    return {
        "success": True,
        "source_layer": src.name(),
        "geocoded_layer": geo_vl.name(),
        "not_found_layer": not_found_layer_name or None,
        "processed": processed,
        "matched_count": len(found_feats),
        "not_found_count": len(miss_feats),
        "mojibake_repaired": repaired_count,
    }


# ---------------------------------------------------------------------------
# 2. Hardened OGC Materialization (WFS hits, WCS GeoTIFF, OAPIF, GL tiles)
# ---------------------------------------------------------------------------

def wfs_hit_count(
    url: str,
    typename: str,
    bbox: Optional[list[float]] = None,
    timeout: int = 20,
) -> Optional[int]:
    """Query WFS ``RESULTTYPE=hits`` to count matching features before downloading."""
    base = str(url or "").strip()
    sep = "&" if "?" in base else "?"
    params = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeNames": str(typename),
        "resultType": "hits",
    }
    if bbox and len(bbox) == 4:
        params["bbox"] = f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]},EPSG:4326"
    full = f"{base}{sep}{urllib.parse.urlencode(params)}"
    try:
        req = urllib.request.Request(full, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_text = resp.read().decode("utf-8", errors="replace")
        try:
            root = ET.fromstring(xml_text)
            for attr in ("numberMatched", "numberOfFeatures"):
                val = root.attrib.get(attr)
                if val is not None and str(val).isdigit():
                    return int(val)
        except ET.ParseError:
            m = re.search(r'(?:numberMatched|numberOfFeatures)\s*=\s*["\'](\d+)["\']', xml_text)
            if m:
                return int(m.group(1))
    except Exception:
        return None
    return None


def build_wcs_getcoverage_url(
    url: str,
    coverage_id: str,
    bbox: Optional[list[float]] = None,
    crs: str = "EPSG:4326",
    version: str = "2.0.1",
    width: int = 1024,
    height: int = 1024,
    fmt: str = "image/tiff",
) -> str:
    """Build a WCS 2.0.1 or WCS 1.0.0 ``GetCoverage`` URL."""
    base = str(url or "").strip()
    cov = str(coverage_id or "").strip()
    ver = str(version or "2.0.1").strip()
    if not base or not cov:
        raise ValueError("Both 'url' and 'coverage_id' are required for WCS.")
    sep = "&" if "?" in base else "?"
    if ver.startswith("1.0"):
        params = [
            ("service", "WCS"),
            ("version", "1.0.0"),
            ("request", "GetCoverage"),
            ("coverage", cov),
            ("crs", str(crs or "EPSG:4326")),
            ("format", "GeoTIFF" if "tif" in fmt.lower() else fmt),
            ("width", str(max(16, int(width)))),
            ("height", str(max(16, int(height)))),
        ]
        if bbox and len(bbox) == 4:
            params.append(("bbox", f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}"))
        return f"{base}{sep}{urllib.parse.urlencode(params)}"

    params = [
        ("service", "WCS"),
        ("version", "2.0.1"),
        ("request", "GetCoverage"),
        ("COVERAGEID", cov),
        ("FORMAT", fmt),
    ]
    if bbox and len(bbox) == 4:
        params.append(("SUBSET", f"Long({bbox[0]},{bbox[2]})"))
        params.append(("SUBSET", f"Lat({bbox[1]},{bbox[3]})"))
    return f"{base}{sep}{urllib.parse.urlencode(params)}"


def _safe_slug(name: str, fallback: str = "ogc") -> str:
    s = re.sub(r"[^A-Za-z0-9_]+", "_", str(name or "").strip()).strip("_").lower()
    return (s or fallback)[:50]


def _default_ogc_path(name: str, ext: str) -> str:
    from qgis.core import QgsProject
    pf = QgsProject.instance().fileName()
    base_dir = os.path.join(os.path.dirname(pf), "ogc_cache") if pf else tempfile.gettempdir()
    os.makedirs(base_dir, exist_ok=True)
    return os.path.join(base_dir, f"{_safe_slug(name)}.{ext}")


def _write_geojson_to_gpkg(geojson_obj: dict[str, Any], gpkg_path: str, table_name: str, display_name: str):
    from qgis.core import QgsProject, QgsVectorFileWriter, QgsVectorLayer

    tmp_json = os.path.join(tempfile.gettempdir(), f"aery_ogc_{_safe_slug(table_name)}.geojson")
    with open(tmp_json, "w", encoding="utf-8") as fh:
        json.dump(geojson_obj, fh)
    try:
        src_vl = QgsVectorLayer(tmp_json, display_name, "ogr")
        if not src_vl.isValid():
            raise RuntimeError(f"Downloaded GeoJSON for '{display_name}' is invalid.")
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = "GPKG"
        opts.layerName = table_name
        opts.actionOnExistingFile = (
            QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
            if os.path.isfile(gpkg_path)
            else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
        )
        res = QgsVectorFileWriter.writeAsVectorFormatV3(
            src_vl, gpkg_path, QgsProject.instance().transformContext(), opts
        )
        err = res[0] if isinstance(res, tuple) else res
        if err != QgsVectorFileWriter.WriterError.NoError:
            raise RuntimeError(f"Failed writing GPKG '{gpkg_path}': {res}")
    finally:
        try:
            os.remove(tmp_json)
        except OSError:
            pass
    uri = f"{gpkg_path}|layername={table_name}"
    out_vl = QgsVectorLayer(uri, display_name, "ogr")
    if not out_vl.isValid():
        raise RuntimeError(f"Failed loading materialized GPKG layer '{uri}'.")
    return out_vl


def materialize_wfs_to_gpkg(
    url: str,
    typename: str,
    display_name: str = "",
    bbox: Optional[list[float]] = None,
    crs: str = "EPSG:4326",
    limit: int = 20000,
    output_gpkg: str = "",
    timeout: int = 60,
    iface=None,
) -> dict[str, Any]:
    """Download a WFS layer (checking ``hits`` first) and save locally as GeoPackage."""
    from qgis.core import QgsProject

    hits = wfs_hit_count(url, typename, bbox=bbox, timeout=min(20, timeout))
    cap = max(1, int(limit or 20000))
    base = str(url or "").strip()
    sep = "&" if "?" in base else "?"
    params = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeNames": str(typename),
        "outputFormat": "application/json",
        "srsName": str(crs or "EPSG:4326"),
        "count": str(cap),
    }
    if bbox and len(bbox) == 4:
        params["bbox"] = f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]},EPSG:4326"
    full = f"{base}{sep}{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(full, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    title = str(display_name or typename).strip()
    tbl = _safe_slug(title, "wfs")
    gpkg = str(output_gpkg or "").strip() or _default_ogc_path(tbl, "gpkg")
    vl = _write_geojson_to_gpkg(data, gpkg, tbl, title)
    QgsProject.instance().addMapLayer(vl)
    if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()
    return {
        "success": True,
        "materialized": True,
        "service_type": "wfs",
        "layer_name": vl.name(),
        "layer_id": vl.id(),
        "path": gpkg,
        "hit_count": hits,
        "truncated": bool(hits is not None and hits > cap),
        "feature_count": vl.featureCount(),
    }


def materialize_wcs_to_geotiff(
    url: str,
    coverage_id: str,
    display_name: str = "",
    bbox: Optional[list[float]] = None,
    crs: str = "EPSG:4326",
    version: str = "2.0.1",
    output_path: str = "",
    timeout: int = 60,
    iface=None,
) -> dict[str, Any]:
    """Download a WCS coverage as local GeoTIFF, verify readability, and mount in QGIS."""
    from qgis.core import QgsProject, QgsRasterLayer
    from aery_plugin.processing_hardening import check_raster_file_readable

    get_url = build_wcs_getcoverage_url(url, coverage_id, bbox=bbox, crs=crs, version=version)
    title = str(display_name or coverage_id).strip()
    out_tif = str(output_path or "").strip() or _default_ogc_path(title, "tif")
    req = urllib.request.Request(get_url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        blob = resp.read()
    with open(out_tif, "wb") as fh:
        fh.write(blob)

    chk = check_raster_file_readable(out_tif)
    if not chk.get("readable", False):
        raise RuntimeError(f"WCS response was not a readable GeoTIFF: {chk.get('error', 'unknown')}")

    rl = QgsRasterLayer(out_tif, title, "gdal")
    if not rl.isValid():
        raise RuntimeError(f"Failed loading materialized WCS GeoTIFF '{out_tif}'.")
    QgsProject.instance().addMapLayer(rl)
    if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()
    return {
        "success": True,
        "materialized": True,
        "service_type": "wcs",
        "layer_name": rl.name(),
        "layer_id": rl.id(),
        "path": out_tif,
        "bytes": os.path.getsize(out_tif),
    }


def materialize_oapif_to_gpkg(
    url: str,
    collection_id: str,
    display_name: str = "",
    bbox: Optional[list[float]] = None,
    limit: int = 20000,
    output_gpkg: str = "",
    timeout: int = 60,
    iface=None,
) -> dict[str, Any]:
    """Page OGC API Features items endpoint into a local GeoPackage."""
    from qgis.core import QgsProject

    base = str(url or "").rstrip("/")
    cap = max(1, int(limit or 20000))
    page_size = min(1000, cap)
    params: dict[str, str] = {"f": "json", "limit": str(page_size)}
    if bbox and len(bbox) == 4:
        params["bbox"] = f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}"
    next_url: Optional[str] = (
        f"{base}/collections/{urllib.parse.quote(collection_id)}/items?{urllib.parse.urlencode(params)}"
    )
    all_feats: list[dict[str, Any]] = []
    pages = 0
    while next_url and len(all_feats) < cap and pages < 50:
        pages += 1
        req = urllib.request.Request(next_url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        feats = data.get("features") or []
        all_feats.extend(feats[: cap - len(all_feats)])
        next_url = None
        for link in data.get("links") or []:
            if isinstance(link, dict) and str(link.get("rel") or "").lower() == "next":
                href = str(link.get("href") or "").strip()
                if href:
                    next_url = href
                    break

    title = str(display_name or collection_id).strip()
    tbl = _safe_slug(title, "oapif")
    gpkg = str(output_gpkg or "").strip() or _default_ogc_path(tbl, "gpkg")
    vl = _write_geojson_to_gpkg({"type": "FeatureCollection", "features": all_feats}, gpkg, tbl, title)
    QgsProject.instance().addMapLayer(vl)
    if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        iface.mapCanvas().refresh()
    return {
        "success": True,
        "materialized": True,
        "service_type": "oapif",
        "layer_name": vl.name(),
        "layer_id": vl.id(),
        "path": gpkg,
        "pages_fetched": pages,
        "feature_count": vl.featureCount(),
    }


def normalize_mapbox_gl_style(style_json: dict[str, Any] | str) -> dict[str, Any]:
    """Validate and normalize a Mapbox GL v8 style document for QGIS vector tiles."""
    raw = json.loads(style_json) if isinstance(style_json, str) else style_json
    if not isinstance(raw, dict):
        raise ValueError("Mapbox GL style must be a JSON object.")
    doc = json.loads(json.dumps(raw))
    warnings: list[str] = []

    if doc.get("version") != 8:
        warnings.append(f"Normalized style version from {doc.get('version')!r} to 8.")
        doc["version"] = 8

    for drop_key in ("sky", "fog", "terrain", "light"):
        if drop_key in doc:
            doc.pop(drop_key, None)
            warnings.append(f"Stripped unsupported GL block '{drop_key}'.")

    if not isinstance(doc.get("sources"), dict):
        doc["sources"] = {}
        warnings.append("Missing 'sources' dict; initialized empty.")
    if not isinstance(doc.get("layers"), list):
        doc["layers"] = []
        warnings.append("Missing 'layers' list; initialized empty.")

    kept_layers: list[dict[str, Any]] = []
    for lyr in doc["layers"]:
        if not isinstance(lyr, dict) or not lyr.get("id") or not lyr.get("type"):
            warnings.append("Skipped malformed GL style layer missing 'id' or 'type'.")
            continue
        if lyr["type"] in ("sky", "hillshade", "model"):
            warnings.append(f"Skipped unsupported GL layer type '{lyr['type']}' ({lyr['id']}).")
            continue
        kept_layers.append(lyr)
    doc["layers"] = kept_layers
    return {"style": doc, "warnings": warnings, "layer_count": len(kept_layers)}


def load_vector_tile_layer(
    url: str,
    display_name: str = "",
    style_url: str = "",
    crs: str = "EPSG:3857",
    zoom_to_layer: bool = True,
    iface=None,
) -> dict[str, Any]:
    """Load a Mapbox GL / XYZ vector tile layer into QGIS."""
    from qgis.core import QgsProject, QgsVectorTileLayer
    from aery_plugin.geospatial_tools import zoom_canvas_to_layer

    base = str(url or "").strip()
    if not base:
        raise ValueError("Vector tile 'url' is required.")
    title = str(display_name or "").strip() or "Vector Tiles"
    parts = [f"type=xyz", f"url={urllib.parse.quote(base, safe=':/?&=%{}')}"]
    if style_url:
        parts.append(f"styleUrl={urllib.parse.quote(style_url, safe=':/?&=%')}")
    uri = "&".join(parts)
    vtl = QgsVectorTileLayer(uri, title)
    if not vtl.isValid():
        detail = vtl.error().summary() if hasattr(vtl, "error") and vtl.error() else ""
        raise RuntimeError(f"Failed loading vector tile layer '{title}'. {detail}".strip())
    QgsProject.instance().addMapLayer(vtl)
    zoomed = False
    if zoom_to_layer and iface is not None:
        z = zoom_canvas_to_layer(vtl, iface, padding=1.1, ensure_visible=True)
        zoomed = bool(z.get("success"))
    return {
        "success": True,
        "service_type": "vectortile",
        "provider": "vectortile",
        "layer_name": vtl.name(),
        "layer_id": vtl.id(),
        "crs": vtl.crs().authid() if vtl.crs() and vtl.crs().isValid() else crs,
        "zoomed": zoomed,
    }


# ---------------------------------------------------------------------------
# 3. SpatiaLite SQL (Cartesian join guard) & Multi-Layer Identify (incl. WMS)
# ---------------------------------------------------------------------------

def _extract_from_tables(sql_clean: str) -> list[str]:
    """Extract table identifiers from `FROM a, b` or `JOIN b` clauses."""
    tables: list[str] = []
    m = re.search(r"\bfrom\b\s+(.+?)(?:\bwhere\b|\bgroup\b|\border\b|\blimit\b|\bhaving\b|;|$)", sql_clean, re.IGNORECASE | re.DOTALL)
    if not m:
        return tables
    clause = m.group(1)
    # Split off JOIN segments
    join_parts = re.split(r"\b(?:inner|left|right|full|cross|natural)?\s*(?:outer\s+)?join\b", clause, flags=re.IGNORECASE)
    first_part = join_parts[0]
    for item in first_part.split(","):
        tok = item.strip().split()
        if tok:
            tname = tok[0].strip('"`[]')
            if tname and not tname.startswith("("):
                tables.append(tname)
    for jp in join_parts[1:]:
        tok = jp.strip().split()
        if tok:
            tname = tok[0].strip('"`[]')
            if tname and not tname.startswith("("):
                tables.append(tname)
    return tables


def check_sql_cartesian_risk(
    sql: str,
    layer_counts: Optional[dict[str, int]] = None,
    max_product: int = 500_000,
) -> Optional[str]:
    """Return a blocking error string if ``sql`` risks an unguarded Cartesian join."""
    text = re.sub(r"--.*?$", "", str(sql or ""), flags=re.MULTILINE)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL).strip()
    if not text:
        return None
    low = text.lower()
    tables = _extract_from_tables(text)
    if len(tables) < 2:
        return None

    has_on = bool(re.search(r"\bon\b\s+\S", low))
    has_using = bool(re.search(r"\busing\s*\(", low))
    has_where = bool(re.search(r"\bwhere\b\s+\S", low))
    has_cross = bool(re.search(r"\bcross\s+join\b", low))

    if has_on or has_using or (has_where and not has_cross):
        return None

    counts_ci = {k.lower(): int(v) for k, v in (layer_counts or {}).items()}
    product = 1
    known_any = False
    for t in tables:
        c = counts_ci.get(t.lower())
        if c is not None and c > 0:
            product *= c
            known_any = True
    if known_any and product > max_product:
        return (
            f"Blocked unguarded Cartesian join across {tables} "
            f"(estimated row product {product:,} > {max_product:,}). "
            "Add an explicit JOIN ... ON or WHERE spatial/attribute predicate."
        )
    if not known_any and (has_cross or not has_where):
        return (
            f"Blocked unguarded Cartesian join across {tables} without ON/USING/WHERE predicate. "
            "Add an explicit join condition (e.g. WHERE ST_Intersects(a.geometry, b.geometry))."
        )
    return None


def execute_spatial_sql(
    sql: str,
    output_layer_name: str = "SQL Result",
    add_to_project: bool = True,
    limit: int = 50,
    iface=None,
) -> dict[str, Any]:
    """Execute a SpatiaLite SQL query against loaded project vector layers via ``virtual`` provider."""
    from qgis.core import QgsProject, QgsVectorLayer

    query = str(sql or "").strip()
    if not query:
        raise ValueError("SQL query is required.")
    proj = QgsProject.instance()
    counts = {
        l.name(): max(0, int(l.featureCount()))
        for l in proj.mapLayers().values()
        if isinstance(l, QgsVectorLayer)
    }
    risk = check_sql_cartesian_risk(query, layer_counts=counts)
    if risk:
        raise ValueError(risk)

    uri = f"?query={urllib.parse.quote(query)}"
    title = str(output_layer_name or "SQL Result").strip()
    vl = QgsVectorLayer(uri, title, "virtual")
    if not vl.isValid():
        detail = vl.error().summary() if hasattr(vl, "error") and vl.error() else ""
        raise RuntimeError(f"SpatiaLite SQL query failed: {detail or 'invalid query or missing layer name'}")

    field_names = vl.fields().names()
    cap = max(1, min(200, int(limit or 50)))
    samples: list[dict[str, Any]] = []
    count = 0
    for feat in vl.getFeatures():
        count += 1
        if len(samples) < cap:
            row = {}
            for fn in field_names[:20]:
                v = feat[fn]
                row[fn] = v if (v is None or isinstance(v, (str, int, float, bool))) else str(v)
            samples.append(row)

    added = False
    if add_to_project:
        proj.addMapLayer(vl)
        added = True
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()

    return {
        "success": True,
        "layer_name": vl.name(),
        "layer_id": vl.id() if added else None,
        "added_to_project": added,
        "row_count": count,
        "columns": field_names,
        "samples": samples,
    }


def build_wms_getfeatureinfo_url(
    base_url: str,
    layer_name: str,
    lon: float,
    lat: float,
    crs: str = "EPSG:4326",
    buffer_deg: float = 0.005,
    info_format: str = "application/json",
    width: int = 101,
    height: int = 101,
) -> str:
    """Construct a WMS 1.1.1 ``GetFeatureInfo`` URL centered at ``(lon, lat)``."""
    base = str(base_url or "").strip()
    if not base or not layer_name:
        raise ValueError("base_url and layer_name are required for GetFeatureInfo.")
    buf = max(1e-6, float(buffer_deg))
    bbox = f"{lon - buf:.6f},{lat - buf:.6f},{lon + buf:.6f},{lat + buf:.6f}"
    params = {
        "SERVICE": "WMS",
        "VERSION": "1.1.1",
        "REQUEST": "GetFeatureInfo",
        "LAYERS": layer_name,
        "QUERY_LAYERS": layer_name,
        "STYLES": "",
        "SRS": crs,
        "BBOX": bbox,
        "WIDTH": str(int(width)),
        "HEIGHT": str(int(height)),
        "X": str(int(width) // 2),
        "Y": str(int(height) // 2),
        "INFO_FORMAT": info_format,
        "FEATURE_COUNT": "10",
    }
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}{urllib.parse.urlencode(params)}"


def _parse_wms_source_params(source: str) -> tuple[str, str]:
    """Extract ``(url, layers)`` from a QGIS WMS provider URI string."""
    parts = urllib.parse.parse_qs(source, keep_blank_values=True)
    url = urllib.parse.unquote((parts.get("url") or [""])[0])
    layers = urllib.parse.unquote((parts.get("layers") or [""])[0])
    return url, layers


def identify_features_at_point(
    point: list[float],
    crs: str = "EPSG:4326",
    tolerance_m: float = 50.0,
    layer_names: Optional[list[str]] = None,
    include_wms: bool = True,
    timeout: int = 10,
    iface=None,
) -> dict[str, Any]:
    """Identify vector features, local raster pixel values, and live WMS features at a point."""
    from qgis.core import (
        Qgis,
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeatureRequest,
        QgsPointXY,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsVectorLayer,
    )

    if not point or len(point) < 2:
        raise ValueError("identify_point must be [x, y] (e.g. [lon, lat]).")
    px, py = float(point[0]), float(point[1])
    proj = QgsProject.instance()
    pt_crs = QgsCoordinateReferenceSystem(str(crs or "EPSG:4326"))
    if not pt_crs.isValid():
        raise ValueError(f"Invalid CRS '{crs}'.")
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    pt_xy = QgsPointXY(px, py)
    pt_wgs = (
        QgsCoordinateTransform(pt_crs, wgs84, proj.transformContext()).transform(pt_xy)
        if pt_crs != wgs84
        else pt_xy
    )

    root = proj.layerTreeRoot()
    want = {str(n).strip().lower() for n in (layer_names or []) if str(n).strip()}
    tol_m = max(0.01, float(tolerance_m or 50.0))
    results: list[dict[str, Any]] = []

    for lyr in proj.mapLayers().values():
        if want:
            if lyr.name().lower() not in want and lyr.id().lower() not in want:
                continue
        elif root is not None:
            node = root.findLayer(lyr.id())
            if node is not None and not node.isVisible():
                continue

        if isinstance(lyr, QgsVectorLayer):
            lcrs = lyr.crs()
            pt_lyr = (
                QgsCoordinateTransform(pt_crs, lcrs, proj.transformContext()).transform(pt_xy)
                if lcrs.isValid() and lcrs != pt_crs
                else pt_xy
            )
            if lcrs.isValid() and lcrs.isGeographic():
                d_lat = tol_m / 111_120.0
                cos_lat = max(0.1, math.cos(math.radians(pt_lyr.y())))
                d_lon = tol_m / (111_120.0 * cos_lat)
            else:
                d_lat = d_lon = tol_m
            rect = QgsRectangle(pt_lyr.x() - d_lon, pt_lyr.y() - d_lat, pt_lyr.x() + d_lon, pt_lyr.y() + d_lat)
            fnames = lyr.fields().names()
            hits = []
            for feat in lyr.getFeatures(QgsFeatureRequest().setFilterRect(rect)):
                attrs = {}
                for fn in fnames[:20]:
                    v = feat[fn]
                    attrs[fn] = v if (v is None or isinstance(v, (str, int, float, bool))) else str(v)
                hits.append({"fid": int(feat.id()), "attributes": attrs})
                if len(hits) >= 20:
                    break
            if hits:
                results.append({"layer_name": lyr.name(), "type": "vector", "matches": hits})

        elif isinstance(lyr, QgsRasterLayer):
            prov = (lyr.providerType() or "").lower()
            if prov == "wms":
                if not include_wms:
                    continue
                base_url, wms_layers = _parse_wms_source_params(lyr.source())
                if not base_url or not wms_layers:
                    continue
                gfi_url = build_wms_getfeatureinfo_url(
                    base_url, wms_layers, pt_wgs.x(), pt_wgs.y(), crs="EPSG:4326"
                )
                try:
                    req = urllib.request.Request(gfi_url, headers={"User-Agent": _USER_AGENT})
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        body = resp.read().decode("utf-8", errors="replace")[:4000]
                    results.append({"layer_name": lyr.name(), "type": "wms", "getfeatureinfo_url": gfi_url, "response": body})
                except Exception as exc:
                    results.append({"layer_name": lyr.name(), "type": "wms", "error": str(exc)})
            else:
                lcrs = lyr.crs()
                pt_lyr = (
                    QgsCoordinateTransform(pt_crs, lcrs, proj.transformContext()).transform(pt_xy)
                    if lcrs.isValid() and lcrs != pt_crs
                    else pt_xy
                )
                try:
                    id_res = lyr.dataProvider().identify(pt_lyr, Qgis.RasterIdentifyFormat.Value)
                    vals = id_res.results() if id_res.isValid() else {}
                    if vals:
                        results.append({
                            "layer_name": lyr.name(),
                            "type": "raster",
                            "values": {str(k): v for k, v in vals.items()},
                        })
                except Exception:
                    pass

    return {
        "success": True,
        "point": [px, py],
        "crs": pt_crs.authid(),
        "tolerance_m": tol_m,
        "hit_layer_count": len(results),
        "results": results,
    }
