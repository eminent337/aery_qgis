"""Geospatial helper functions for the Aery QGIS agent.

These functions are:
1. Registered as first-class agent tools (Approach 1)
2. Injected into executor globals for use inside run_qgis_code (Approach 2)
"""

import json
import math
import os
import subprocess
import tempfile
import urllib.request
import base64
from typing import Any
from contextlib import contextmanager
import threading

_proj_env_lock = threading.Lock()


@contextmanager
def clean_proj_env():
    """Temporarily remove PROJ_DATA/PROJ_LIB from environment during file writes.

    pyogrio (geopandas >= 1.0) validates bundled data and can crash if PROJ_DATA
    points elsewhere.
    """
    with _proj_env_lock:
        saved = {}
        for var in ("PROJ_DATA", "PROJ_LIB"):
            if var in os.environ:
                saved[var] = os.environ.pop(var)
        try:
            yield
        finally:
            os.environ.update(saved)


def safe_to_file(gdf, output_path: str, **kwargs) -> None:
    """Write a GeoDataFrame to file with PROJ env vars temporarily cleared.

    Avoids pyogrio PROJ data detection errors inside the QGIS environment.
    """
    with clean_proj_env():
        gdf.to_file(output_path, **kwargs)


def resolve_layer(name_or_id: str):
    """Resolve a QGIS layer by its name or ID with robust fuzzy fallback."""
    from qgis.core import QgsProject
    project = QgsProject.instance()
    # 1. Direct ID lookup
    layer = project.mapLayer(name_or_id)
    if layer:
        return layer
    # 2. Exact name lookup
    layers = project.mapLayersByName(name_or_id)
    if layers:
        return layers[0]
    # 3. Case-insensitive name lookup
    target_lower = name_or_id.lower().strip()
    for l in project.mapLayers().values():
        if l.name().lower().strip() == target_lower:
            return l
    return None


def safe_create_geodataframe(features: Any, crs: str = "EPSG:4326", **kwargs):
    """Safely construct a GeoDataFrame, handling empty or non-spatial inputs without ValueError."""
    import geopandas as gpd
    from shapely.geometry import shape, Point, Polygon, LineString

    if not features:
        return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=crs)

    # If already a GeoDataFrame
    if isinstance(features, gpd.GeoDataFrame):
        return features

    valid_features = []
    if isinstance(features, list):
        for f in features:
            if not isinstance(f, dict):
                continue
            # Case 1: Standard GeoJSON geometry dict or shapely object
            if "geometry" in f and f["geometry"] is not None:
                geom = f["geometry"]
                f_copy = dict(f)
                try:
                    f_copy["geometry"] = shape(geom) if isinstance(geom, dict) else geom
                    valid_features.append(f_copy)
                except Exception:
                    pass
            # Case 2: OSM point elements with lat/lon
            elif "lat" in f and "lon" in f:
                try:
                    f_copy = dict(f)
                    f_copy["geometry"] = Point(float(f["lon"]), float(f["lat"]))
                    valid_features.append(f_copy)
                except Exception:
                    pass
            # Case 3: Shape or Geometry object directly
            elif hasattr(f, "geometry"):
                valid_features.append(f)

    if not valid_features:
        return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=crs)

    try:
        return gpd.GeoDataFrame(valid_features, geometry="geometry", crs=crs, **kwargs)
    except Exception:
        return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=crs)

OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]


def query_overpass(query: str, timeout: int = 30) -> dict:
    """Execute an Overpass QL query with automatic mirror failover, User-Agent, and backoff."""
    import json
    import time
    import urllib.parse
    import urllib.request

    last_err = None
    headers = {
        "User-Agent": "AeryQGISPlugin/1.0 (https://github.com/eminent337/aery; geospatial-assistant)",
        "Accept": "application/json",
    }

    # Strip formatting or wrap in [out:json] if missing
    clean_query = query.strip()
    if not clean_query.startswith("[out:json]"):
        clean_query = f"[out:json][timeout:{timeout}];\n" + clean_query

    encoded_data = urllib.parse.urlencode({"data": clean_query}).encode("utf-8")

    for mirror in OVERPASS_MIRRORS:
        try:
            req = urllib.request.Request(mirror, data=encoded_data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except Exception as e:
            err_str = str(e)
            last_err = e
            # Rate limiting or 500 error - brief pause before trying next mirror
            if "429" in err_str or "500" in err_str or "504" in err_str:
                time.sleep(1.5)
            continue

    raise RuntimeError(f"All Overpass API mirrors failed. Last error: {last_err}")


def _normalize_extent(extent):
    """Normalize an extent into Overpass bbox form ``(south, west, north, east)``.

    Accepts a QgsRectangle / QgsReferencedRectangle (in any CRS), a 4-item
    sequence/list/tuple of numbers (``xmin, ymin, xmax, ymax``), or a string
    containing four comma/whitespace-separated numbers in the same order.
    Returns ``None`` when no usable extent is provided.
    """
    if extent is None:
        return None

    # QgsRectangle / QgsReferencedRectangle
    if hasattr(extent, "xMinimum") and hasattr(extent, "yMaximum"):
        try:
            west, south = float(extent.xMinimum()), float(extent.yMinimum())
            east, north = float(extent.xMaximum()), float(extent.yMaximum())
            crs = getattr(extent, "crs", lambda: None)()
        except Exception:
            return None
        # Transform to EPSG:4326 when the rectangle carries a valid non-4326 CRS
        if crs is not None:
            try:
                authid = crs.authid() if hasattr(crs, "authid") else ""
                if authid and authid.upper() != "EPSG:4326":
                    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform
                    t = QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem(4326))
                    west, south = t.transform(west, south)
                    east, north = t.transform(east, north)
            except Exception:
                pass
        return (south, west, north, east)

    # Sequence of 4 numbers -> xmin, ymin, xmax, ymax
    if isinstance(extent, (tuple, list)) and len(extent) == 4:
        try:
            xmin, ymin, xmax, ymax = (float(v) for v in extent)
            return (ymin, xmin, ymax, xmax)
        except Exception:
            return None

    # String with 4 numbers -> xmin, ymin, xmax, ymax
    if isinstance(extent, str):
        import re
        nums = re.findall(r"-?\d+(?:\.\d+)?", extent)
        if len(nums) >= 4:
            try:
                xmin, ymin, xmax, ymax = (float(v) for v in nums[:4])
                return (ymin, xmin, ymax, xmax)
            except Exception:
                return None
    return None


def build_overpass_query(key: str = "", value: str = "", extent=None, raw_query: str = "") -> str:
    """Build an Overpass QL query.

    When ``raw_query`` is given it is returned verbatim (QuickOSM
    ``downloadosmdatarawquery`` mode). Otherwise a key/value+bbox filter query is
    built for nodes, ways and relations, matching the QuickOSM extent query.
    """
    bbox = _normalize_extent(extent)
    if raw_query and raw_query.strip():
        return raw_query.strip()

    # Build a tag filter: "amenity" (key only), or "amenity"="cafe"
    tag = key.strip() if key and key.strip() else ""
    value_s = value.strip() if value and value.strip() else ""
    if tag:
        if value_s:
            tag = f'["{tag}"="{value_s}"]'
        else:
            tag = f'["{tag}"]'
    else:
        tag = ""

    bbox_round = ",".join(str(round(float(v), 6)) for v in bbox) if bbox else ""
    bbox_f = f"({bbox_round})" if bbox_round else ""

    types = ["node", "way", "relation"]
    parts = [f"{t}{tag}{bbox_f}" for t in types]
    return "[out:json][timeout:25];\n(" + ";\n".join(parts) + ");\nout geom;"


def _overpass_to_features(elements) -> list[dict]:
    """Convert an Overpass ``out geom`` element list into GeoJSON-style features."""
    features = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        el_type = el.get("type")
        props = {
            "osm_type": el_type,
            "osm_id": el.get("id"),
        }
        tags = el.get("tags") or {}
        if isinstance(tags, dict):
            props.update(tags)

        geom = None
        if el_type == "node":
            try:
                geom = {"type": "Point", "coordinates": [float(el["lon"]), float(el["lat"])]}
            except Exception:
                geom = None
        else:
            # way / relation from "out geom" carry a "geometry": [{lat,lon}, ...]
            g = el.get("geometry") or []
            coords = []
            try:
                for pt in g:
                    coords.append([float(pt["lon"]), float(pt["lat"])])
            except Exception:
                coords = []
            if coords:
                if el_type == "way" and len(coords) >= 3 and coords[0] == coords[-1]:
                    geom = {"type": "Polygon", "coordinates": [coords]}
                elif len(coords) >= 2:
                    geom = {"type": "LineString", "coordinates": coords}
                else:
                    geom = {"type": "Point", "coordinates": coords[0]}
        if geom is None:
            continue
        features.append({"type": "Feature", "id": f"{el_type}/{el.get('id')}", "properties": props, "geometry": geom})
    return features

def _load_osm_features_as_layer(features, layer_name):
    """Load GeoJSON features into a QgsVectorLayer and add it to the project.

    Writes the features to a temporary GeoJSON file and loads it via the OGR
    provider, which handles mixed geometry types. Returns the added layer's id,
    or None when there are no features or loading fails.
    """
    if not features:
        return None
    try:
        import json
        import os
        import tempfile
        from qgis.core import QgsVectorLayer, QgsProject

        fc = {
            "type": "FeatureCollection",
            "features": features,
            "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::4326"}},
        }
        fd, path = tempfile.mkstemp(suffix=".geojson", prefix="aery_osm_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(fc, f)
            layer = QgsVectorLayer(path, layer_name, "ogr")
            if not layer.isValid():
                return None
            layer = QgsProject.instance().addMapLayer(layer)
            return layer.id() if layer else None
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass
    except Exception:
        return None


def run_quickosm_query(key: str = "", value: str = "", extent=None, layer_name: str = "OSM Query", raw_query: str = "") -> dict:
    """Fetch OSM data for a key/value (or raw Overpass query) within an extent.

    Native-first: builds an Overpass query and fetches it through the robust
    ``query_overpass()`` helper (mirror failover, User-Agent, backoff). Does NOT
    depend on the QuickOSM plugin's internal processing algorithms, which are
    unreliable in some QGIS versions. Loads the result as a memory layer and
    returns a ``processing.run``-compatible dict (``{"OUTPUT": layer_id, ...}``).
    """
    try:
        query = build_overpass_query(key=key, value=value, extent=extent, raw_query=raw_query)
        data = query_overpass(query)
        elements = (data or {}).get("elements") or []
        features = _overpass_to_features(elements)
        layer_id = _load_osm_features_as_layer(features, layer_name)
        return {
            "success": True,
            "features": features,
            "count": len(features),
            "layer_name": layer_name,
            "output": {"OUTPUT": layer_id} if layer_id else {},
        }
    except Exception as e:
        return {"success": False, "error": f"QuickOSM/Overpass query failed: {e}"}

def smooth_geometry(geom, simplify_tolerance: float = 0.5, preserve_topology: bool = True):
    """Simplify and smooth a polygon or geometry to remove vertex noise.

    Adapted from GeoAI (opengeos/geoai) utils/geometry.py.
    """
    if hasattr(geom, "simplify"):
        return geom.simplify(simplify_tolerance, preserve_topology=preserve_topology)
    return geom


def regularize_polygon(polygon, simplify_tolerance: float = 0.5, orthogonalize: bool = True):
    """Regularize a building footprint polygon by simplifying and aligning dominant angles.

    Adapted from GeoAI (opengeos/geoai) utils/geometry.py.
    """
    import numpy as np
    from shapely.affinity import rotate
    from shapely.geometry import Polygon

    if not hasattr(polygon, "simplify"):
        return polygon

    simplified = polygon.simplify(simplify_tolerance, preserve_topology=True)
    if not orthogonalize or not hasattr(simplified, "exterior") or simplified.exterior is None:
        return simplified

    coords = np.array(simplified.exterior.coords)
    if len(coords) < 3:
        return simplified

    segments = np.diff(coords, axis=0)
    angles = np.arctan2(segments[:, 1], segments[:, 0]) * 180 / np.pi
    binned_angles = np.round(angles / 90) * 90
    dominant_angle = np.bincount(binned_angles.astype(int) % 180).argmax()

    # Rotate to axis, box-simplify, rotate back
    rotated = rotate(simplified, -dominant_angle, origin="centroid")
    minx, miny, maxx, maxy = rotated.bounds
    # If the rotated shape is close to an envelope, return the aligned box
    rect = Polygon([(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)])
    if rotated.intersection(rect).area / max(rotated.area, 1e-6) > 0.85:
        return rotate(rect, dominant_angle, origin="centroid")
    return rotate(rotated, dominant_angle, origin="centroid")


def georeference_image(
    input_image_path: str,
    gcps: list[dict],
    output_path: Optional[str] = None,
    target_crs: str = "EPSG:4326",
    resampling: str = "bilinear",
    load_to_qgis: bool = True,
    iface=None,
) -> dict:
    """Georeference an unreferenced image using Ground Control Points (GCPs) via GDAL.

    Parameters:
        input_image_path: Path to the raw image (PNG, JPG, TIFF).
        gcps: List of Ground Control Points, each formatted as:
              {"pixel_x": float, "pixel_y": float, "map_x": float, "map_y": float}
        output_path: Output GeoTIFF path (defaults to same name with _georef.tif).
        target_crs: Destination coordinate reference system (default: EPSG:4326).
        resampling: Resampling method ('near', 'bilinear', 'cubic').
        load_to_qgis: Automatically add the georeferenced GeoTIFF into QGIS.
    """
    import os, subprocess, tempfile
    from qgis.core import QgsRasterLayer, QgsProject

    if not os.path.exists(input_image_path):
        return {"success": False, "error": f"Input image not found: {input_image_path}"}

    if not gcps or len(gcps) < 3:
        return {"success": False, "error": "Georeferencing requires at least 3 Ground Control Points (GCPs)."}

    if not output_path:
        base, _ = os.path.splitext(input_image_path)
        output_path = f"{base}_georef.tif"

    # 1. Translate image with embedded GCPs to temporary VRT or TIFF
    temp_gcp_tif = tempfile.mktemp(suffix="_gcp.tif")
    gdal_translate_cmd = ["gdal_translate", "-of", "GTiff"]
    for gcp in gcps:
        px, py = gcp.get("pixel_x", 0.0), gcp.get("pixel_y", 0.0)
        mx, my = gcp.get("map_x", 0.0), gcp.get("map_y", 0.0)
        gdal_translate_cmd.extend(["-gcp", str(px), str(py), str(mx), str(my)])
    gdal_translate_cmd.extend([input_image_path, temp_gcp_tif])

    try:
        res1 = subprocess.run(gdal_translate_cmd, capture_output=True, text=True, check=True)
    except Exception as e:
        return {"success": False, "error": f"gdal_translate GCP assignment failed: {e}"}

    # 2. Warp GCP image into rectified output GeoTIFF
    gdalwarp_cmd = [
        "gdalwarp",
        "-t_srs", target_crs,
        "-r", resampling,
        "-co", "COMPRESS=LZW",
        "-overwrite",
        temp_gcp_tif,
        output_path,
    ]

    try:
        res2 = subprocess.run(gdalwarp_cmd, capture_output=True, text=True, check=True)
    except Exception as e:
        return {"success": False, "error": f"gdalwarp rectification failed: {e}"}
    finally:
        if os.path.exists(temp_gcp_tif):
            try: os.remove(temp_gcp_tif)
            except Exception: pass

    # 3. Optionally load into active QGIS project
    if load_to_qgis:
        layer_name = os.path.splitext(os.path.basename(output_path))[0]
        layer = QgsRasterLayer(output_path, layer_name, "gdal")
        if layer.isValid():
            QgsProject.instance().addMapLayer(layer)
            if iface and hasattr(iface, "mapCanvas"):
                iface.mapCanvas().refresh()

    return {
        "success": True,
        "output_path": output_path,
        "gcp_count": len(gcps),
        "crs": target_crs,
    }


# ── Pre-cached Fast Bounding Boxes for Major World Cities ────────────────────
# Adapted from GeoAI STACTools._LOCATION_CACHE (geoai/agents/stac_tools.py)
MAJOR_CITIES_BBOX = {
    "san francisco": [-122.5155, 37.7034, -122.3549, 37.8324],
    "new york": [-74.0479, 40.6829, -73.9067, 40.8820],
    "new york city": [-74.0479, 40.6829, -73.9067, 40.8820],
    "paris": [2.2241, 48.8156, 2.4698, 48.9022],
    "london": [-0.5103, 51.2868, 0.3340, 51.6919],
    "tokyo": [139.5694, 35.5232, 139.9182, 35.8173],
    "los angeles": [-118.6682, 33.7037, -118.1553, 34.3373],
    "chicago": [-87.9401, 41.6445, -87.5241, 42.0230],
    "accra": [-0.3100, 5.5000, -0.1000, 5.6700],
    "nairobi": [36.6500, -1.4500, 37.1000, -1.1500],
    "berlin": [13.0883, 52.3382, 13.7611, 52.6755],
    "sydney": [150.5209, -34.1183, 151.3430, -33.5781],
}


def get_city_bbox(city_name: str) -> Optional[list[float]]:
    """Get fast cached WGS84 bounding box [minx, miny, maxx, maxy] for major cities."""
    return MAJOR_CITIES_BBOX.get(city_name.lower().strip())


# ── STAC & Planetary Data Search Tools ───────────────────────────────────────
# Adapted from GeoAI STACTools & download utilities (geoai/agents/stac_tools.py)

def sign_planetary_computer_url(url: str, timeout: int = 10, force: bool = False) -> str:
    """Sign an unsigned Microsoft Planetary Computer Azure Blob URL via free SAS API.

    When ``force=True``, strips any existing query string (e.g. expired or
    LLM-corrupted SAS token) and requests a fresh signature.
    Fails open (returns the original ``url``) if the URL is not an Azure Blob
    URL or if signing fails due to network/HTTP issues.
    """
    if not isinstance(url, str):
        return url
    s = url.strip()
    if not s.startswith(("http://", "https://")) or ".blob.core.windows.net" not in s:
        return url
    if force and "?" in s:
        s = s.split("?", 1)[0]
    low = s.lower()
    if not force and ("sig=" in low or "se=" in low):
        return s
    try:
        import json
        import urllib.parse
        import urllib.request

        sign_api = (
            "https://planetarycomputer.microsoft.com/api/sas/v1/sign?href="
            + urllib.parse.quote(s, safe="")
        )
        req = urllib.request.Request(sign_api, headers={"User-Agent": "Aery-QGIS-Plugin"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        signed = data.get("href")
        if isinstance(signed, str) and signed.startswith(("http://", "https://")):
            return signed
    except Exception:
        pass
    return s


_ACTIVE_QGIS_TASKS: list[Any] = []


def _is_cloud_aware_collection(collection: str) -> bool:
    """Return True for optical collections where cloud-cover ranking matters."""
    low = str(collection or "").lower()
    return any(tok in low for tok in ("sentinel-2", "landsat", "modis"))


def _cloud_cover_from_properties(properties: dict) -> Optional[float]:
    """Extract STAC cloud cover percentage from common property keys."""
    if not isinstance(properties, dict):
        return None
    for key in ("eo:cloud_cover", "s2:cloudy_pixel_percentage", "cloud_cover"):
        val = properties.get(key)
        if val in (None, ""):
            continue
        try:
            return float(val)
        except (TypeError, ValueError):
            continue
    return None


def _bbox_center(bbox: Optional[list[float]]) -> Optional[tuple[float, float]]:
    if not bbox or len(bbox) != 4:
        return None
    return ((float(bbox[0]) + float(bbox[2])) / 2.0, (float(bbox[1]) + float(bbox[3])) / 2.0)


def _bbox_intersection_area(a: Optional[list[float]], b: Optional[list[float]]) -> float:
    if not a or not b or len(a) != 4 or len(b) != 4:
        return 0.0
    w = max(float(a[0]), float(b[0]))
    s = max(float(a[1]), float(b[1]))
    e = min(float(a[2]), float(b[2]))
    n = min(float(a[3]), float(b[3]))
    return max(0.0, e - w) * max(0.0, n - s)


def _point_in_ring(point: tuple[float, float], ring: list) -> bool:
    if not ring or len(ring) < 3:
        return False
    x, y = point
    inside = False
    j = len(ring) - 1
    for i, coord in enumerate(ring):
        xi, yi = float(coord[0]), float(coord[1])
        xj, yj = float(ring[j][0]), float(ring[j][1])
        if (yi > y) != (yj > y):
            x_at_y = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_at_y:
                inside = not inside
        j = i
    return inside


def _geometry_contains_point(geometry: Optional[dict], point: Optional[tuple[float, float]]) -> bool:
    """Return True if a Polygon/MultiPolygon GeoJSON geometry contains ``point``."""
    if not isinstance(geometry, dict) or point is None:
        return False
    try:
        gtype = geometry.get("type")
        coords = geometry.get("coordinates") or []
        polygons = [coords] if gtype == "Polygon" else coords
        if gtype not in ("Polygon", "MultiPolygon"):
            return False
        for poly in polygons:
            if not poly or not _point_in_ring(point, poly[0]):
                continue
            if any(_point_in_ring(point, hole) for hole in poly[1:]):
                continue
            return True
    except Exception:
        return False
    return False


def _rank_stac_features(
    features: list[dict],
    query_bbox: Optional[list[float]],
    collection: str,
    max_cloud_cover: Optional[float] = None,
) -> list[tuple[dict, Optional[float], bool]]:
    """Filter and rank STAC features by bbox-center containment, overlap, cloud cover, and recency."""
    center = _bbox_center(query_bbox)
    cloud_aware = _is_cloud_aware_collection(collection)
    scored: list[tuple[tuple, dict, Optional[float], bool]] = []
    for feat in features:
        props = feat.get("properties") or {}
        cc = _cloud_cover_from_properties(props)
        if max_cloud_cover is not None and cc is not None and cc > float(max_cloud_cover):
            continue
        geom = feat.get("geometry")
        fbbox = feat.get("bbox")
        covers_center = _geometry_contains_point(geom, center) if center is not None else False
        if not covers_center and center is not None and isinstance(fbbox, list) and len(fbbox) == 4:
            cx, cy = center
            covers_center = float(fbbox[0]) <= cx <= float(fbbox[2]) and float(fbbox[1]) <= cy <= float(fbbox[3])
        inter_area = _bbox_intersection_area(fbbox, query_bbox) if query_bbox else 0.0
        dt_str = str(props.get("datetime") or "")
        cc_sort = cc if (cc is not None and (cloud_aware or max_cloud_cover is not None)) else (cc if cc is not None else 999.0)
        key = (
            0 if covers_center else 1,
            -round(inter_area, 8),
            cc_sort if (cloud_aware or max_cloud_cover is not None) else 0.0,
            "" if not dt_str else f"~{dt_str}",
        )
        # Use negative ordinal-free tie-break via separate datetime descending sort below
        scored.append((key, feat, cc, covers_center))

    # Sort primarily by (containment, overlap, cloud cover), then newest datetime first
    scored.sort(key=lambda row: str((row[1].get("properties") or {}).get("datetime") or ""), reverse=True)
    scored.sort(key=lambda row: row[0][:3])
    return [(feat, cc, covers) for _, feat, cc, covers in scored]


def search_stac(
    collection: str = "sentinel-2-l2a",
    bbox: Optional[list[float]] = None,
    time_range: Optional[str] = None,
    max_items: int = 5,
    endpoint: str = "https://planetarycomputer.microsoft.com/api/stac/v1",
    max_cloud_cover: Optional[float] = None,
) -> dict:
    """Search a STAC API endpoint (e.g. Microsoft Planetary Computer or Earth Search).

    Returns a list of items with their Cloud-Optimized GeoTIFF (COG) asset URLs.
    Automatically signs Microsoft Planetary Computer Azure Blob URLs with a free
    zero-key collection SAS token when available. For optical collections
    (Sentinel-2/Landsat/MODIS) or when ``max_cloud_cover`` is supplied, fetches
    extra candidates and ranks by bbox-center containment, overlap, cloud cover,
    and recency.
    """
    import json
    import urllib.parse
    import urllib.request

    want = max(1, int(max_items or 5))
    fetch_limit = want
    if bbox and (_is_cloud_aware_collection(collection) or max_cloud_cover is not None):
        fetch_limit = min(50, max(want * 5, 25))

    payload: dict = {
        "collections": [collection],
        "limit": fetch_limit,
    }
    if bbox:
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                from aery_plugin.eo_stac import sanitize_wgs84_bbox
                bbox, _ = sanitize_wgs84_bbox(bbox)
            except Exception:
                pass
        payload["bbox"] = bbox
    if time_range:
        payload["datetime"] = time_range

    search_url = endpoint.rstrip("/") + "/search"
    try:
        req = urllib.request.Request(
            search_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "Aery-QGIS-Plugin"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        pc_token = ""
        if "planetarycomputer.microsoft.com" in endpoint.lower() and collection:
            try:
                tok_url = (
                    "https://planetarycomputer.microsoft.com/api/sas/v1/token/"
                    + urllib.parse.quote(str(collection), safe="")
                )
                tok_req = urllib.request.Request(tok_url, headers={"User-Agent": "Aery-QGIS-Plugin"})
                with urllib.request.urlopen(tok_req, timeout=10) as tok_resp:
                    tok_data = json.loads(tok_resp.read().decode("utf-8"))
                raw_tok = tok_data.get("token")
                if isinstance(raw_tok, str) and raw_tok:
                    pc_token = raw_tok.lstrip("?")
            except Exception:
                pc_token = ""

        ranked = _rank_stac_features(
            list(data.get("features", [])),
            bbox,
            collection,
            max_cloud_cover=max_cloud_cover,
        )[:want]

        items = []
        mosaic_urls: list[str] = []
        aoi_area = 0.0
        if bbox and len(bbox) == 4:
            bw, bs, be, bn = (float(v) for v in bbox)
            aoi_area = max(0.0, (be - bw) * (bn - bs))
        for feature, cc, covers_center in ranked:
            assets = {}
            primary_href = ""
            for k, v in feature.get("assets", {}).items():
                raw_href = v.get("href")
                href = raw_href
                unsigned_href = raw_href
                if isinstance(raw_href, str) and ".blob.core.windows.net" in raw_href:
                    unsigned_href = raw_href.split("?", 1)[0]
                    if pc_token and "sig=" not in raw_href.lower():
                        sep = "&" if "?" in raw_href else "?"
                        href = f"{raw_href}{sep}{pc_token}"
                atype = str(v.get("type", "") or "")
                assets[k] = {
                    "href": href,
                    "title": v.get("title", k),
                    "type": atype,
                }
                if not primary_href and isinstance(unsigned_href, str) and unsigned_href:
                    if k == "data" or ("tiff" in atype.lower() and k != "rendered_preview"):
                        primary_href = unsigned_href
            fb = feature.get("bbox")
            aoi_cov_pct = None
            if aoi_area > 0.0 and isinstance(fb, (list, tuple)) and len(fb) >= 4:
                fw, fs, fe, fn = float(fb[0]), float(fb[1]), float(fb[2]), float(fb[3])
                iw = max(0.0, min(be, fe) - max(bw, fw))
                ih = max(0.0, min(bn, fn) - max(bs, fs))
                aoi_cov_pct = round(min(100.0, max(0.0, 100.0 * (iw * ih) / aoi_area)), 1)
                if aoi_cov_pct > 0.0 and primary_href and primary_href not in mosaic_urls:
                    mosaic_urls.append(primary_href)
            item_out = {
                "id": feature.get("id"),
                "datetime": feature.get("properties", {}).get("datetime"),
                "bbox": fb,
                "cloud_cover": cc,
                "covers_bbox_center": covers_center,
                "assets": assets,
            }
            if aoi_cov_pct is not None:
                item_out["aoi_coverage_pct"] = aoi_cov_pct
            items.append(item_out)

        resp_out: dict = {
            "endpoint": endpoint,
            "collection": collection,
            "count": len(items),
            "items": items,
        }
        cov_vals = [float(it["aoi_coverage_pct"]) for it in items if it.get("aoi_coverage_pct") is not None]
        if aoi_area > 0.0 and len(items) >= 2 and cov_vals:
            best_cov = max(cov_vals)
            if best_cov < 95.0 and len(mosaic_urls) >= 2:
                resp_out["requires_mosaic"] = True
                resp_out["best_single_tile_coverage_pct"] = round(best_cov, 1)
                resp_out["mosaic_urls"] = mosaic_urls
                resp_out["warning"] = (
                    f"PARTIAL TILE COVERAGE: Best single tile covers only {round(best_cov, 1)}% of the AOI "
                    f"(study area spans {len(mosaic_urls)} tiles). Pass urls={mosaic_urls} to "
                    "load_cog_layer to mount a seamless 100%-coverage VRT mosaic before clipping."
                )
        return resp_out
    except Exception as e:
        return {"error": str(e), "collection": collection, "count": 0, "items": []}


# ── GDAL /vsicurl/ configuration for remote COG streaming ──────────────────────
# Azure blob (and similar object stores) reject the directory LIST request GDAL
# issues when opening a remote file, which makes QgsRasterLayer report invalid
# with no obvious reason. EMPTY_DIR disables that listing; the rest tune HTTP
# behaviour for large remote rasters. User-set env vars are never overridden.
_GDAL_VSICURL_ENV: dict[str, str] = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "VSI_CACHE": "TRUE",
    "VSI_CACHE_SIZE": "10000000",
    "GDAL_HTTP_TIMEOUT": "30",
    "GDAL_HTTP_MAX_RETRY": "3",
    "GDAL_HTTP_RETRY_DELAY": "2",
}


def _configure_gdal_vsicurl() -> None:
    """Apply GDAL env defaults for reliable /vsicurl/ opens (once per process)."""
    for key, value in _GDAL_VSICURL_ENV.items():
        if not os.environ.get(key):
            os.environ[key] = value


def _probe_cog_url(url: str, timeout: int = 15) -> str | None:
    """Preflight a remote COG URL. Returns None if reachable, else the reason.

    Uses a 1-byte ranged GET (some CDNs reject HEAD) so network/auth problems
    are reported precisely instead of surfacing as a generic GDAL failure.
    """
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "aery-qgis"})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return (
                f"HTTP {e.code}: access denied — the object is private or the "
                "SAS/signed URL is missing or expired"
            )
        if e.code == 404:
            return "HTTP 404: object not found — check the container and object path"
        return f"HTTP {e.code}: {e.reason}"
    except Exception as e:  # timeouts, DNS failures, TLS errors
        return f"network error: {e}"


def _layer_cartographic_rank(layer) -> float:
    """Return top-to-bottom cartographic stacking tier (0 = top, 5 = bottom).

    Tiers:
      0: Vector points
      1: Vector lines (contours, roads, rivers)
      2: Vector polygons (boundaries, AOIs, analysis results)
      2.5: Satellite footprint / swath polygon overlays
      3: Clipped / derived / thematic rasters & GEE analytical layers
      4: Raw / unclipped rasters & satellite imagery
      5: XYZ basemaps (OSM, Google, ESRI, Carto, etc.)
    """
    try:
        from qgis.core import Qgis, QgsRasterLayer, QgsVectorLayer
    except Exception:
        return 4

    name_low = (layer.name() or "").lower()
    src_low = ""
    try:
        src_low = (layer.publicSource() or layer.source() or "").lower()
    except Exception:
        src_low = ""

    if isinstance(layer, QgsVectorLayer):
        gtype = layer.geometryType()
        if gtype == Qgis.GeometryType.Point:
            return 0
        if gtype == Qgis.GeometryType.Line:
            return 1
        if gtype == Qgis.GeometryType.Polygon:
            if any(k in name_low for k in ("footprint", "swath")):
                return 2.5
            if any(k in name_low for k in ("voronoi", "catchment", "corridor", "buffer")):
                return 2.3
            try:
                from aery_plugin.gis_guards import layer_paints_fill
                if not layer_paints_fill(layer):
                    return 1.8
            except Exception:
                pass
            return 2
        return 2

    if isinstance(layer, QgsRasterLayer):
        prov = (layer.providerType() or "").lower()
        is_gee = "earthengine.googleapis.com" in src_low
        is_titiler = "planetarycomputer.microsoft.com" in src_low or "titiler" in src_low
        basemap_words = (
            "openstreetmap", "google satellite", "google hybrid", "google maps",
            "google terrain", "esri ", "carto", "positron", "dark matter",
            "dark gray", "light gray", "basemap", "stamen", "opentopomap",
        )
        is_basemap_name = name_low == "osm" or name_low.startswith("osm ") or any(w in name_low for w in basemap_words)
        if (prov == "wms" and "type=xyz" in src_low and not is_gee and not is_titiler) or (
            is_basemap_name and not is_gee and not is_titiler
        ):
            return 5

        analytical_words = (
            "clip", "ndvi", "ndbi", "ndwi", "evi", "savi", "slope", "aspect",
            "hillshade", "contour", "loss", "gain", "flood", "mask", "class",
            "suitab", "change", "hazard", "risk", "index", "anomaly", "delta",
            "threshold", "gee", "lulc", "land cover", "worldcover", "dynamic world",
        )
        if is_gee or any(w in name_low for w in analytical_words):
            return 3
        return 4

    return 4


def _move_layer_tree_node(parent, node, target_idx: int):
    """Safely move a QgsLayerTreeNode inside ``parent`` without deleting its map layer.

    Uses ``clone() -> insertChildNode() -> removeChildNode()`` because in QGIS 4
    ``QgsLayerTreeGroup.takeChild()`` returns ``bool`` rather than the detached node.
    """
    children = list(parent.children())
    if node not in children:
        return None
    cur_idx = children.index(node)
    target_idx = max(0, min(target_idx, len(children) - 1))
    if cur_idx == target_idx:
        return node
    insert_at = target_idx if target_idx < cur_idx else target_idx + 1
    clone = node.clone()
    parent.insertChildNode(insert_at, clone)
    parent.removeChildNode(node)
    return clone


def auto_order_layers(iface=None) -> list[str]:
    """Arrange top-level layer tree nodes in standard GIS cartographic order.

    Order (top -> bottom):
      Points -> Lines/Contours -> Polygons/Boundaries -> Clipped/Thematic Rasters
      -> Raw Rasters -> Basemaps

    Uses ``clone() + insertChildNode() + removeChildNode()`` so underlying C++
    layer objects are never deleted. Preserves relative order within each tier.
    """
    from qgis.core import QgsLayerTreeLayer, QgsProject

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    try:
        root.setHasCustomLayerOrder(False)
    except Exception:
        pass

    children = list(root.children())
    if len(children) <= 1:
        return [c.name() for c in children]

    def _node_rank(item: tuple[int, object]) -> tuple[int, int]:
        orig_idx, node = item
        if isinstance(node, QgsLayerTreeLayer):
            lyr = node.layer()
            if lyr is not None:
                return (_layer_cartographic_rank(lyr), orig_idx)
        # Keep groups near top/vector level stably
        return (2, orig_idx)

    indexed = list(enumerate(children))
    desired = [node for _, node in sorted(indexed, key=_node_rank)]

    # Ratio-aware stable pass: within the same polygon tier (1.8..2.5), keep smaller
    # extent-area polygons above polygons that are >= 2.5x larger.
    try:
        from aery_plugin.gis_guards import layer_extent_area_deg2

        def _poly_tier_area(n) -> tuple[Optional[float], Optional[float]]:
            if not isinstance(n, QgsLayerTreeLayer):
                return (None, None)
            lyr = n.layer()
            if lyr is None:
                return (None, None)
            rk = _layer_cartographic_rank(lyr)
            if 1.8 <= rk <= 2.5:
                return (rk, layer_extent_area_deg2(lyr))
            return (None, None)

        changed = True
        guard = 0
        max_passes = len(desired) * 2
        while changed and guard < max_passes:
            changed = False
            guard += 1
            for i in range(len(desired) - 1):
                r_hi, a_hi = _poly_tier_area(desired[i])
                r_lo, a_lo = _poly_tier_area(desired[i + 1])
                if (
                    r_hi is not None
                    and r_hi == r_lo
                    and a_hi is not None
                    and a_lo is not None
                    and a_lo > 0.0
                    and a_hi >= a_lo * 2.5
                ):
                    desired[i], desired[i + 1] = desired[i + 1], desired[i]
                    changed = True
    except Exception:
        pass

    if desired != children:
        for target_idx, node in enumerate(desired):
            cur_children = list(root.children())
            if target_idx < len(cur_children) and cur_children[target_idx] is node:
                continue
            _move_layer_tree_node(root, node, target_idx)

    try:
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()
    except Exception:
        pass

    return [c.name() for c in root.children()]


def zoom_canvas_to_layer(
    layer,
    iface,
    padding: float = 1.1,
    ensure_visible: bool = False,
) -> dict:
    """Zoom the QGIS map canvas to a layer using proper CRS transformation and bridge flushing.

    Handles:
    - GEE / XYZ layers carrying ``customProperty("aery/roi_bbox")`` (WGS84 ``[w, s, e, n]``).
    - Geographic layers (e.g. EPSG:4326 DEMs) on projected canvases (e.g. EPSG:3857) and UTM
      layers on geographic/Mercator canvases, clamping latitude to ``[-85.05, 85.05]`` for
      Web Mercator so global rasters never blow up to infinity.
    - Empty/unset project CRS (adopts layer CRS, falling back to EPSG:3857).
    - Deferred ``QgsLayerTreeMapCanvasBridge`` extent resets via ``processEvents()`` +
      ``QTimer.singleShot(0, _reapply)``.
    """
    import json
    import math
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRectangle,
        QgsVectorLayer,
    )

    if layer is None or not layer.isValid():
        return {"success": False, "error": "Layer is missing or invalid."}
    if iface is None or not hasattr(iface, "mapCanvas"):
        return {"success": False, "error": "QGIS iface/mapCanvas is unavailable."}
    canvas = iface.mapCanvas()
    if canvas is None:
        return {"success": False, "error": "QGIS mapCanvas is None."}

    proj = QgsProject.instance()
    ext = None
    src_crs = None

    # 1) Prefer tight WGS84 ROI bbox stored on mounted GEE XYZ layers.
    try:
        roi_prop = layer.customProperty("aery/roi_bbox", "")
        if roi_prop:
            parsed = json.loads(roi_prop) if isinstance(roi_prop, str) else roi_prop
            if isinstance(parsed, (list, tuple)) and len(parsed) == 4:
                vals = [float(v) for v in parsed]
                if all(math.isfinite(v) for v in vals) and vals[0] < vals[2] and vals[1] < vals[3]:
                    ext = QgsRectangle(vals[0], vals[1], vals[2], vals[3])
                    src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    except Exception:
        ext = None
        src_crs = None

    # 2) Otherwise use the layer's native extent and CRS.
    if ext is None:
        ext = layer.extent()
        src_crs = layer.crs()

    if ext is None or ext.isEmpty() or not ext.isFinite():
        return {"success": False, "error": "Layer extent is empty or non-finite."}

    if ext.width() <= 0 or ext.height() <= 0:
        if (
            isinstance(layer, QgsVectorLayer)
            and math.isfinite(ext.xMinimum())
            and math.isfinite(ext.yMinimum())
        ):
            pad = 0.005 if (src_crs is not None and src_crs.isValid() and src_crs.isGeographic()) else 250.0
            ext = QgsRectangle(
                ext.xMinimum() - pad,
                ext.yMinimum() - pad,
                ext.xMaximum() + pad,
                ext.yMaximum() + pad,
            )
        else:
            return {"success": False, "error": "Layer extent is degenerate (zero width or height)."}

    # 3) Resolve destination CRS.
    dst_crs = canvas.mapSettings().destinationCrs()
    if not dst_crs.isValid() or not dst_crs.authid():
        dst_crs = proj.crs()
    if not dst_crs.isValid() or not dst_crs.authid():
        if src_crs is not None and src_crs.isValid() and src_crs.authid():
            dst_crs = src_crs
        else:
            dst_crs = QgsCoordinateReferenceSystem("EPSG:3857")
        proj.setCrs(dst_crs)

    # 4) Transform bounding box if CRSs differ (clamp geographic lat for EPSG:3857).
    target_rect = QgsRectangle(ext)
    transformed = False
    if src_crs is not None and src_crs.isValid() and dst_crs.isValid() and src_crs != dst_crs:
        if src_crs.isGeographic() and dst_crs.authid() == "EPSG:3857":
            target_rect = QgsRectangle(
                target_rect.xMinimum(),
                max(-85.05, target_rect.yMinimum()),
                target_rect.xMaximum(),
                min(85.05, target_rect.yMaximum()),
            )
        try:
            target_rect = QgsCoordinateTransform(src_crs, dst_crs, proj).transformBoundingBox(target_rect)
            transformed = True
        except Exception as exc:
            return {
                "success": False,
                "error": f"CRS transform failed ({src_crs.authid()} -> {dst_crs.authid()}): {exc}",
            }

    if target_rect is None or target_rect.isEmpty() or not target_rect.isFinite():
        return {"success": False, "error": "Transformed layer extent is empty or non-finite."}

    if padding and float(padding) != 1.0:
        target_rect.scale(float(padding))

    if ensure_visible:
        try:
            node = proj.layerTreeRoot().findLayer(layer.id())
            if node is not None:
                node.setItemVisibilityChecked(True)
        except Exception:
            pass

    # 5) Flush QgsLayerTreeMapCanvasBridge before setting extent.
    try:
        from qgis.PyQt.QtCore import QCoreApplication

        app = QCoreApplication.instance()
        if app is not None:
            app.processEvents()
    except Exception:
        pass

    canvas.setDestinationCrs(dst_crs)
    canvas.setRenderFlag(True)
    canvas.setExtent(target_rect)
    try:
        layer.triggerRepaint()
    except Exception:
        pass
    if hasattr(canvas, "refreshAllLayers"):
        canvas.refreshAllLayers()
    canvas.refresh()

    # 6) Guard against secondary queued bridge extent resets on the next tick.
    saved_rect = QgsRectangle(target_rect)
    saved_crs = QgsCoordinateReferenceSystem(dst_crs)

    def _reapply() -> None:
        try:
            canvas.setDestinationCrs(saved_crs)
            canvas.setExtent(saved_rect)
            if hasattr(canvas, "refreshAllLayers"):
                canvas.refreshAllLayers()
            canvas.refresh()
        except Exception:
            pass

    try:
        from qgis.PyQt.QtCore import QTimer

        QTimer.singleShot(0, _reapply)
    except Exception:
        pass

    return {
        "success": True,
        "layer_name": layer.name(),
        "layer_id": layer.id(),
        "layer_crs": src_crs.authid() if (src_crs is not None and src_crs.isValid()) else "",
        "canvas_crs": dst_crs.authid() if dst_crs.isValid() else "",
        "transformed": bool(transformed),
        "extent": [
            target_rect.xMinimum(),
            target_rect.yMinimum(),
            target_rect.xMaximum(),
            target_rect.yMaximum(),
        ],
    }


def load_cog_layer(
    url: str = "",
    layer_name: str = "Satellite COG",
    iface=None,
    probe: bool = True,
    zoom_to_layer: bool = True,
    background: bool = False,
    extract_window_path: str = "",
    bbox: Optional[list] = None,
    urls: Optional[list[str]] = None,
) -> dict:
    """Load one remote COG or a seamless multi-tile VRT mosaic into the QGIS map canvas.

    Uses GDAL's /vsicurl/ virtual filesystem for tile streaming. Pass ``urls=[u1, u2, ...]``
    when a study area spans multiple STAC/DEM tiles to build a seamless VRT mosaic.
    When ``extract_window_path`` and ``bbox=[west, south, east, north]`` are provided,
    extracts a local block-aligned DEFLATE TILED GeoTIFF window.
    """
    import time as _time
    import tempfile as _tempfile
    from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsProject, QgsRasterLayer, QgsTask

    url_list = [str(u).strip() for u in (urls or []) if str(u or "").strip()]
    if not url_list and str(url or "").strip():
        url_list = [str(url).strip()]
    if not url_list:
        return {"success": False, "error": "Provide either 'url' or non-empty 'urls'."}

    if len(url_list) >= 2:
        vsi_uris: list[str] = []
        any_http = any(u.startswith(("http://", "https://")) for u in url_list)
        if any_http:
            _configure_gdal_vsicurl()
        force_resign = False
        for idx, u in enumerate(url_list):
            if u.startswith(("http://", "https://")):
                u = sign_planetary_computer_url(u, force=force_resign)
                if idx == 0 and probe and not background:
                    problem = _probe_cog_url(u)
                    if problem and "403" in str(problem) and ".blob.core.windows.net" in u:
                        force_resign = True
                        u = sign_planetary_computer_url(u, force=True)
                        problem = _probe_cog_url(u)
                    if problem:
                        return {
                            "success": False,
                            "error": f"COG mosaic URL is not reachable: {problem}",
                            "url": u,
                        }
                vsi_uris.append(f"/vsicurl/{u}")
            else:
                vsi_uris.append(u)
        try:
            from osgeo import gdal
            proj_fn = QgsProject.instance().fileName()
            out_dir = (
                os.path.join(os.path.dirname(os.path.abspath(proj_fn)), "outputs")
                if proj_fn else _tempfile.gettempdir()
            )
            os.makedirs(out_dir, exist_ok=True)
            vrt_path = os.path.join(out_dir, f"cog_mosaic_{int(_time.time() * 1000)}.vrt")
            ds = gdal.BuildVRT(vrt_path, vsi_uris)
            if ds is None:
                return {"success": False, "error": f"GDAL BuildVRT failed for {len(vsi_uris)} tiles."}
            ds.FlushCache()
            ds = None
            source_uri = vrt_path
            url = url_list[0]
        except Exception as _vrt_exc:
            return {"success": False, "error": f"COG VRT mosaic build failed: {_vrt_exc}"}
    else:
        url = url_list[0]
        if url.startswith(("http://", "https://")):
            url = sign_planetary_computer_url(url)
            if probe and not background:
                problem = _probe_cog_url(url)
                if problem and "403" in str(problem) and ".blob.core.windows.net" in url:
                    url = sign_planetary_computer_url(url, force=True)
                    problem = _probe_cog_url(url)
                if problem:
                    return {
                        "success": False,
                        "error": f"COG URL is not reachable: {problem}",
                        "url": url,
                    }
            _configure_gdal_vsicurl()
            source_uri = f"/vsicurl/{url}"
        else:
            source_uri = url

    if extract_window_path and bbox and len(bbox) == 4:
        try:
            from osgeo import gdal
            os.makedirs(os.path.dirname(os.path.abspath(extract_window_path)), exist_ok=True)
            west, south, east, north = (float(v) for v in bbox)
            gdal.Translate(
                extract_window_path,
                source_uri,
                projWin=[west, north, east, south],
                projWinSRS="EPSG:4326",
                format="GTiff",
                creationOptions=["COMPRESS=DEFLATE", "TILED=YES"],
            )
            if os.path.isfile(extract_window_path) and os.path.getsize(extract_window_path) > 0:
                source_uri = extract_window_path
                background = False
        except Exception as _win_exc:
            return {"success": False, "error": f"COG window extraction failed: {_win_exc}"}

    if background:
        class _CogLoadTask(QgsTask):
            def __init__(self) -> None:
                super().__init__(f"Load COG raster: {layer_name}")
                self.error = ""

            def run(self) -> bool:
                try:
                    from osgeo import gdal

                    _configure_gdal_vsicurl()
                    gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
                    self.setProgress(10)
                    ds = gdal.Open(source_uri)
                    ok = ds is not None
                    if not ok:
                        self.error = gdal.GetLastErrorMsg() or "GDAL could not open COG URI."
                    ds = None
                    self.setProgress(100 if ok else 0)
                    return ok
                except Exception as exc:
                    self.error = f"{type(exc).__name__}: {exc}"
                    return False

        task = _CogLoadTask()
        callbacks: dict[str, Any] = {}

        def _cleanup() -> None:
            try:
                _ACTIVE_QGIS_TASKS.remove(task)
            except ValueError:
                pass
            callbacks.clear()

        def _on_completed() -> None:
            try:
                lyr = QgsRasterLayer(source_uri, layer_name, "gdal")
                if lyr.isValid():
                    QgsProject.instance().addMapLayer(lyr)
                    try:
                        auto_order_layers(iface=None)
                    except Exception:
                        pass
                    if iface and zoom_to_layer:
                        zoom_canvas_to_layer(lyr, iface, padding=1.1, ensure_visible=True)
                    QgsMessageLog.logMessage(f"Loaded COG layer '{layer_name}'.", "AeryQGIS", Qgis.MessageLevel.Info)
                else:
                    detail = lyr.error().summary() if lyr.error() else task.error
                    QgsMessageLog.logMessage(f"Failed loading COG '{layer_name}': {detail}", "AeryQGIS", Qgis.MessageLevel.Critical)
            finally:
                _cleanup()

        def _on_terminated() -> None:
            QgsMessageLog.logMessage(
                f"COG load task terminated for '{layer_name}': {task.error or 'unknown error'}",
                "AeryQGIS",
                Qgis.MessageLevel.Critical,
            )
            _cleanup()

        callbacks["completed"] = _on_completed
        callbacks["terminated"] = _on_terminated
        task._aery_callbacks = callbacks
        task.taskCompleted.connect(_on_completed)
        task.taskTerminated.connect(_on_terminated)
        _ACTIVE_QGIS_TASKS.append(task)
        QgsApplication.taskManager().addTask(task)
        return {
            "success": True,
            "queued": True,
            "load_mode": "qgis_task",
            "layer_name": layer_name,
            "uri": source_uri,
            "message": f"Queued background QgsTask to validate and load COG '{layer_name}'.",
        }

    layer = QgsRasterLayer(source_uri, layer_name, "gdal")
    fallback_downloaded = False
    local_fallback_path = ""
    if (
        not layer.isValid()
        and len(url_list) == 1
        and url.startswith(("http://", "https://"))
        and source_uri.startswith("/vsicurl/")
    ):
        try:
            import re as _re_cog
            import urllib.request as _urllib_req
            proj_fn = QgsProject.instance().fileName()
            out_dir = (
                os.path.join(os.path.dirname(os.path.abspath(proj_fn)), "outputs")
                if proj_fn else _tempfile.gettempdir()
            )
            os.makedirs(out_dir, exist_ok=True)
            safe_stem = _re_cog.sub(r"[^A-Za-z0-9_-]+", "_", str(layer_name or "cog")).strip("_") or "cog"
            local_fallback_path = os.path.join(out_dir, f"{safe_stem}_{int(_time.time() * 1000)}.tif")
            req = _urllib_req.Request(url, headers={"User-Agent": "AeryQGIS/2.0"})
            cap_bytes = 250 * 1024 * 1024
            written = 0
            with _urllib_req.urlopen(req, timeout=45) as resp, open(local_fallback_path, "wb") as out_fh:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > cap_bytes:
                        raise RuntimeError("Remote raster exceeds 250 MB fallback cap.")
                    out_fh.write(chunk)
            if os.path.isfile(local_fallback_path) and os.path.getsize(local_fallback_path) > 0:
                fb_layer = QgsRasterLayer(local_fallback_path, layer_name, "gdal")
                if fb_layer.isValid():
                    layer = fb_layer
                    source_uri = local_fallback_path
                    fallback_downloaded = True
                else:
                    try:
                        os.remove(local_fallback_path)
                    except OSError:
                        pass
                    local_fallback_path = ""
        except Exception:
            if local_fallback_path and os.path.exists(local_fallback_path):
                try:
                    os.remove(local_fallback_path)
                except OSError:
                    pass
            local_fallback_path = ""

    if not layer.isValid():
        detail = layer.error().summary() if layer.error() else ""
        result: dict = {
            "success": False,
            "error": f"Failed to load COG layer from {url}",
            "url": url,
        }
        if detail:
            result["detail"] = detail
        return result

    QgsProject.instance().addMapLayer(layer)
    try:
        auto_order_layers(iface=None)
    except Exception:
        pass
    zoomed = False
    canvas_crs = ""
    if iface:
        if zoom_to_layer:
            z = zoom_canvas_to_layer(layer, iface, padding=1.1, ensure_visible=True)
            zoomed = bool(z.get("success"))
            canvas_crs = str(z.get("canvas_crs") or "")
        else:
            iface.mapCanvas().refresh()

    out_info = {
        "success": True,
        "layer_name": layer.name(),
        "layer_id": layer.id(),
        "crs": layer.crs().authid(),
        "zoomed": zoomed,
        "canvas_crs": canvas_crs,
    }
    if fallback_downloaded:
        out_info["fallback_downloaded"] = True
        out_info["local_path"] = local_fallback_path
    try:
        from aery_plugin.executor_canvas import _detect_partial_raster_coverage
        proj_layers = [layer] + [l for l in QgsProject.instance().mapLayers().values() if l.id() != layer.id()]
        cov_hits = [
            h for h in _detect_partial_raster_coverage(proj_layers, layer.crs())
            if h.get("raster") == layer.name()
        ]
        if cov_hits:
            out_info["aoi_coverage_pct"] = cov_hits[0]["coverage_pct"]
            out_info["partial_coverage_warning"] = cov_hits[0]["warning"]
    except Exception:
        pass
    return out_info


def get_gee_tile_url(image_or_map_id, vis_params: Optional[dict] = None) -> str:
    """Get an XYZ tile URL template from a Google Earth Engine image or mapId dict.

    Adapted from GeoLibre MapLibre Earth Engine plugin (maplibre-earth-engine.ts).
    """
    if isinstance(image_or_map_id, dict):
        # Already a mapId dictionary from ee.data.getMapId
        tile_url = image_or_map_id.get("tile_fetcher", {}).get("url_format", "")
        if not tile_url and "mapid" in image_or_map_id:
            mapid = image_or_map_id["mapid"]
            token = image_or_map_id.get("token", "")
            tile_url = f"https://earthengine.googleapis.com/v1/{mapid}/tiles/{{z}}/{{x}}/{{y}}?token={token}"
        return tile_url

    # Earth Engine Image object
    try:
        import ee
        map_id_dict = ee.data.getMapId({"image": image_or_map_id, **(vis_params or {})})
        return map_id_dict.get("tile_fetcher", {}).get("url_format", "")
    except Exception:
        return ""


def load_gee_tile_layer(
    image_or_map_id,
    layer_name: str = "Earth Engine Layer",
    vis_params: Optional[dict] = None,
    iface=None,
) -> dict:
    """Load a live GEE tile stream directly into QGIS as an XYZ raster layer.

    Eliminates downloading heavy GeoTIFFs to disk; streams tiles instantly.
    """
    from qgis.core import QgsRasterLayer, QgsProject

    tile_url = get_gee_tile_url(image_or_map_id, vis_params)
    if not tile_url:
        return {"success": False, "error": "Failed to generate GEE tile URL."}

    # Construct QGIS XYZ WMS URI
    uri = f"type=xyz&url={tile_url}&zmax=24&zmin=0"
    layer = QgsRasterLayer(uri, layer_name, "wms")

    if not layer.isValid():
        return {"success": False, "error": f"Failed to initialize live GEE raster layer from {tile_url}"}

    QgsProject.instance().addMapLayer(layer)
    if iface:
        iface.mapCanvas().refresh()

    return {
        "success": True,
        "layer_name": layer.name(),
        "layer_id": layer.id(),
        "tile_url": tile_url,
    }

def _extract_webmap_style(lyr) -> dict:
    """Extract a simple Leaflet path style dict from a QGIS vector layer renderer."""
    from PyQt6.QtCore import Qt
    from qgis.core import Qgis

    gtype = lyr.geometryType()
    layer_op = max(0.0, min(1.0, float(lyr.opacity())))
    style: dict = {
        "geom": (
            "point" if gtype == Qgis.GeometryType.Point
            else "line" if gtype == Qgis.GeometryType.Line
            else "polygon"
        ),
        "color": "#19868f",
        "fillColor": "#19868f",
        "opacity": round(max(0.25, layer_op), 3),
        "fillOpacity": round(0.35 * layer_op, 3) if gtype == Qgis.GeometryType.Polygon else 0.0,
        "weight": 2.0,
        "dashArray": "",
    }
    try:
        renderer = lyr.renderer()
        sym = renderer.symbol() if renderer is not None and hasattr(renderer, "symbol") else None
        if sym is None:
            return style
        sl = sym.symbolLayer(0) if sym.symbolLayerCount() > 0 else None
        base_col = sym.color()
        sym_op = max(0.0, min(1.0, float(sym.opacity())))
        eff_op = layer_op * sym_op

        if gtype == Qgis.GeometryType.Polygon:
            stroke_col = sl.strokeColor() if sl is not None and hasattr(sl, "strokeColor") else base_col
            style["color"] = stroke_col.name()
            style["opacity"] = round(max(0.0, min(1.0, stroke_col.alphaF() * eff_op)), 3)
            try:
                sw = float(sl.strokeWidth()) if sl is not None and hasattr(sl, "strokeWidth") else 0.4
                style["weight"] = round(max(1.0, min(4.5, sw * 2.5 if sw < 2.0 else sw)), 2)
            except Exception:
                pass
            if sl is not None and hasattr(sl, "strokeStyle"):
                st = sl.strokeStyle()
                if st in (Qt.PenStyle.DashLine, Qt.PenStyle.DashDotLine, Qt.PenStyle.DotLine):
                    style["dashArray"] = "6 4"
            is_no_brush = False
            if sl is not None and hasattr(sl, "brushStyle"):
                try:
                    is_no_brush = sl.brushStyle() == Qt.BrushStyle.NoBrush
                except Exception:
                    is_no_brush = False
            fill_col = sl.fillColor() if sl is not None and hasattr(sl, "fillColor") else base_col
            style["fillColor"] = fill_col.name()
            if is_no_brush or fill_col.alpha() == 0:
                style["fillOpacity"] = 0.0
                if style["opacity"] <= 0.0:
                    style["opacity"] = round(max(0.6, eff_op), 3)
            else:
                style["fillOpacity"] = round(max(0.0, min(1.0, fill_col.alphaF() * eff_op)), 3)
        elif gtype == Qgis.GeometryType.Line:
            style["color"] = base_col.name()
            style["fillColor"] = base_col.name()
            style["opacity"] = round(max(0.0, min(1.0, base_col.alphaF() * eff_op)), 3)
            style["fillOpacity"] = 0.0
            try:
                lw = float(sl.width()) if sl is not None and hasattr(sl, "width") else 0.6
                style["weight"] = round(max(1.2, min(4.5, lw * 2.5 if lw < 2.0 else lw)), 2)
            except Exception:
                pass
        else:
            stroke_col = sl.strokeColor() if sl is not None and hasattr(sl, "strokeColor") else base_col
            style["fillColor"] = base_col.name()
            style["color"] = stroke_col.name()
            style["opacity"] = round(max(0.0, min(1.0, stroke_col.alphaF() * eff_op)), 3)
            style["fillOpacity"] = round(max(0.0, min(1.0, base_col.alphaF() * eff_op)), 3)
            style["weight"] = 1.2
    except Exception:
        pass
    return style


def export_webmap(output_dir: str, basemap: str = "osm",
                  extent: str = "", include_search: bool = False,
                  title: str = "", iface=None) -> dict:
    """Export the current QGIS project as an interactive Leaflet.js web map.

    Exports visible vector layers to EPSG:4326 GeoJSON (plus file://-safe JS
    companion scripts) preserving QGIS colors/opacity, includes live analytical
    XYZ overlays (e.g. Sentinel-1 RTC / GEE tiles), excludes standard basemaps
    from duplicate overlays, and fits bounds to non-footprint study layers.
    """
    import re
    import urllib.parse
    from qgis.core import (
        Qgis,
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRectangle,
        QgsVectorFileWriter,
    )

    project = QgsProject.instance()
    root = project.layerTreeRoot()
    raw_out = str(output_dir or "").strip()
    if not raw_out:
        raise ValueError("output_dir is required for export_webmap.")
    if not os.path.isabs(raw_out):
        pf = project.fileName()
        base_dir = os.path.dirname(pf) if pf else os.getcwd()
        raw_out = os.path.abspath(os.path.join(base_dir, raw_out))

    if raw_out.lower().endswith((".html", ".htm")):
        out_html = raw_out
        out_dir = os.path.dirname(out_html) or os.getcwd()
        stem = os.path.splitext(os.path.basename(out_html))[0]
        data_subdir = f"{stem}_data"
    else:
        out_dir = raw_out
        out_html = os.path.join(out_dir, "index.html")
        data_subdir = "data"

    os.makedirs(out_dir, exist_ok=True)
    data_dir = os.path.join(out_dir, data_subdir)
    os.makedirs(data_dir, exist_ok=True)
    # Remove stale layer files from previous exports into the same directory
    for stale in os.listdir(data_dir):
        if stale.lower().endswith((".geojson", ".js")):
            try:
                os.remove(os.path.join(data_dir, stale))
            except OSError:
                pass

    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    proj_crs = project.crs() if project.crs().isValid() else wgs84
    ordered_layers = [l for l in root.layerOrder() if l is not None and l.isValid()]
    if not ordered_layers:
        ordered_layers = [l for l in project.mapLayers().values() if l is not None and l.isValid()]

    # Reverse to bottom-to-top so Leaflet draws layers in matching cartographic order
    layer_files: list[dict] = []
    study_bbox = QgsRectangle()
    all_vec_bbox = QgsRectangle()

    for i, lyr in enumerate(reversed(ordered_layers)):
        node = root.findLayer(lyr.id())
        if node is not None and not node.isVisible():
            continue

        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", lyr.name()).strip("_") or f"layer_{i}"
        try:
            if lyr.type() == Qgis.LayerType.Vector:
                if lyr.featureCount() == 0:
                    continue
                export_name = f"{safe_name}_{i}.geojson"
                export_path = os.path.join(data_dir, export_name)
                rel_geojson = f"{data_subdir}/{export_name}"
                js_name = f"{safe_name}_{i}.js"
                js_path = os.path.join(data_dir, js_name)
                rel_js = f"{data_subdir}/{js_name}"

                opts = QgsVectorFileWriter.SaveVectorOptions()
                opts.driverName = "GeoJSON"
                opts.fileEncoding = "UTF-8"
                opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
                if lyr.crs().isValid() and lyr.crs() != wgs84:
                    opts.ct = QgsCoordinateTransform(lyr.crs(), wgs84, project.transformContext())

                res = QgsVectorFileWriter.writeAsVectorFormatV3(
                    lyr, export_path, project.transformContext(), opts
                )
                err = res[0] if isinstance(res, tuple) else res
                if err != QgsVectorFileWriter.WriterError.NoError or not os.path.isfile(export_path):
                    err_msg = res[1] if isinstance(res, tuple) and len(res) > 1 else err
                    print(f"  skip {lyr.name()}: GeoJSON write failed ({err_msg})")
                    continue

                # Companion JS file allows file:// browser viewing with zero CORS issues
                with open(export_path, "r", encoding="utf-8") as gf:
                    gj_text = gf.read().strip()
                with open(js_path, "w", encoding="utf-8") as jf:
                    jf.write(
                        f"window.__AERY_GEOJSON=window.__AERY_GEOJSON||{{}};\n"
                        f"window.__AERY_GEOJSON[{json.dumps(rel_geojson)}]={gj_text};\n"
                    )

                is_fp = any(k in lyr.name().lower() for k in ("footprint", "swath"))
                ext = lyr.extent()
                if ext is not None and not ext.isEmpty() and not ext.isNull():
                    try:
                        if lyr.crs().isValid() and lyr.crs() != wgs84:
                            ext = QgsCoordinateTransform(lyr.crs(), wgs84, project.transformContext()).transformBoundingBox(ext)
                        if all_vec_bbox.isEmpty():
                            all_vec_bbox = QgsRectangle(ext)
                        else:
                            all_vec_bbox.combineExtentWith(ext)
                        if not is_fp:
                            if study_bbox.isEmpty():
                                study_bbox = QgsRectangle(ext)
                            else:
                                study_bbox.combineExtentWith(ext)
                    except Exception:
                        pass

                layer_files.append({
                    "name": lyr.name(),
                    "kind": "geojson",
                    "file": rel_geojson,
                    "js_file": rel_js,
                    "count": int(lyr.featureCount()),
                    "style": _extract_webmap_style(lyr),
                    "is_footprint": is_fp,
                })
            elif lyr.type() == Qgis.LayerType.Raster:
                # Skip standard basemaps (Leaflet adds the requested basemap itself)
                if _layer_cartographic_rank(lyr) >= 5:
                    continue
                src = str(lyr.source() or "")
                prov = str(lyr.providerType() or "").lower()
                if prov == "wms" and "type=xyz" in src.lower():
                    parsed_qs = urllib.parse.parse_qs(src, keep_blank_values=False)
                    raw_url = (parsed_qs.get("url") or [""])[0]
                    tile_url = urllib.parse.unquote(raw_url).strip()
                    if tile_url:
                        layer_files.append({
                            "name": lyr.name(),
                            "kind": "xyz",
                            "tile_url": tile_url,
                            "opacity": round(max(0.05, min(1.0, float(lyr.opacity()))), 3),
                        })
                elif src and os.path.isfile(src):
                    # Browsers cannot decode GeoTIFF (.tif) in <img>/L.imageOverlay.
                    # Render each local raster with its live QGIS symbology to a transparent
                    # RGBA PNG in EPSG:3857 with accurate WGS84 bounds.
                    png_name = f"{safe_name}_{i}.png"
                    png_path = os.path.join(data_dir, png_name)
                    exported_png = False
                    r_bounds = None
                    try:
                        from PyQt6.QtCore import QSize
                        from PyQt6.QtGui import QColor, QImage, QPainter
                        from qgis.core import QgsMapRendererCustomPainterJob, QgsMapSettings
                        merc = QgsCoordinateReferenceSystem("EPSG:3857")
                        r_ext = QgsRectangle(lyr.extent())
                        if not r_ext.isEmpty():
                            r_ext_wgs = (
                                QgsCoordinateTransform(lyr.crs(), wgs84, project.transformContext()).transformBoundingBox(r_ext)
                                if lyr.crs().isValid() and lyr.crs() != wgs84
                                else r_ext
                            )
                            r_ext_merc = (
                                QgsCoordinateTransform(lyr.crs(), merc, project.transformContext()).transformBoundingBox(r_ext)
                                if lyr.crs().isValid() and lyr.crs() != merc
                                else r_ext
                            )
                            if r_ext_merc.width() > 0 and r_ext_merc.height() > 0:
                                max_dim = 1600
                                aspect = r_ext_merc.width() / r_ext_merc.height()
                                if aspect >= 1.0:
                                    w_px, h_px = max_dim, max(64, int(round(max_dim / aspect)))
                                else:
                                    h_px, w_px = max_dim, max(64, int(round(max_dim * aspect)))
                                qimg = QImage(QSize(w_px, h_px), QImage.Format.Format_ARGB32_Premultiplied)
                                qimg.fill(QColor(0, 0, 0, 0))
                                ms = QgsMapSettings()
                                ms.setLayers([lyr])
                                ms.setDestinationCrs(merc)
                                ms.setTransformContext(project.transformContext())
                                ms.setExtent(r_ext_merc)
                                ms.setOutputSize(QSize(w_px, h_px))
                                ms.setBackgroundColor(QColor(0, 0, 0, 0))
                                painter = QPainter(qimg)
                                job = QgsMapRendererCustomPainterJob(ms, painter)
                                job.start()
                                job.waitForFinished()
                                painter.end()
                                if qimg.save(png_path, "PNG"):
                                    exported_png = True
                                    r_bounds = [
                                        [float(r_ext_wgs.yMinimum()), float(r_ext_wgs.xMinimum())],
                                        [float(r_ext_wgs.yMaximum()), float(r_ext_wgs.xMaximum())],
                                    ]
                    except Exception:
                        exported_png = False
                    if not exported_png:
                        try:
                            from osgeo import gdal
                            ds = gdal.Open(src)
                            if ds:
                                gdal.Translate(
                                    png_path,
                                    ds,
                                    format="PNG",
                                    outputType=gdal.GDT_Byte,
                                    scaleParams=[[]],
                                    width=min(1600, ds.RasterXSize),
                                    height=0,
                                )
                                if os.path.isfile(png_path):
                                    exported_png = True
                                    r_ext = QgsRectangle(lyr.extent())
                                    if not r_ext.isEmpty():
                                        r_ext_wgs = (
                                            QgsCoordinateTransform(lyr.crs(), wgs84, project.transformContext()).transformBoundingBox(r_ext)
                                            if lyr.crs().isValid() and lyr.crs() != wgs84
                                            else r_ext
                                        )
                                        r_bounds = [
                                            [float(r_ext_wgs.yMinimum()), float(r_ext_wgs.xMinimum())],
                                            [float(r_ext_wgs.yMaximum()), float(r_ext_wgs.xMaximum())],
                                        ]
                        except Exception:
                            pass
                    if exported_png:
                        layer_files.append({
                            "name": lyr.name(),
                            "kind": "png",
                            "file": f"{data_subdir}/{png_name}",
                            "bounds": r_bounds,
                            "opacity": round(max(0.05, min(1.0, float(lyr.opacity()))), 3),
                        })
        except Exception as e:
            print(f"  skip {lyr.name()}: {e}")

    # Resolve WGS84 bounding box (explicit > study vectors > all vectors > canvas)
    bbox = None
    if extent:
        try:
            parts = [float(v) for v in extent.split(",")]
            if len(parts) == 4:
                xmin, ymin, xmax, ymax = min(parts[0], parts[1]), min(parts[2], parts[3]), max(parts[0], parts[1]), max(parts[2], parts[3])
                rect = QgsRectangle(xmin, ymin, xmax, ymax)
                if proj_crs != wgs84 and not (abs(xmin) <= 180 and abs(xmax) <= 180 and abs(ymin) <= 90 and abs(ymax) <= 90):
                    rect = QgsCoordinateTransform(proj_crs, wgs84, project.transformContext()).transformBoundingBox(rect)
                bbox = rect
        except Exception:
            pass

    if bbox is None and not study_bbox.isEmpty():
        bbox = study_bbox
    elif bbox is None and not all_vec_bbox.isEmpty():
        bbox = all_vec_bbox
    elif bbox is None and iface is not None and iface.mapCanvas() is not None:
        c_ext = iface.mapCanvas().extent()
        c_crs = iface.mapCanvas().mapSettings().destinationCrs()
        if c_ext is not None and not c_ext.isEmpty():
            if c_crs.isValid() and c_crs != wgs84:
                c_ext = QgsCoordinateTransform(c_crs, wgs84, project.transformContext()).transformBoundingBox(c_ext)
            bbox = c_ext

    html = _build_leaflet_html(layer_files, basemap, include_search, title or None, bbox)
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html)

    exported_count = len(layer_files)
    layer_files.append({"name": os.path.basename(out_html), "file": os.path.basename(out_html), "size": len(html)})
    print(f"Webmap: {exported_count} layers -> {out_html}")
    return {
        "format": "leaflet",
        "files": layer_files,
        "output_dir": out_dir,
        "html_path": out_html,
        "layer_count": exported_count,
    }


def publish_geoserver(layer: str, geoserver_url: str, username: str, password: str,
                      workspace: str = "default", layer_name: str = "",
                      publish_as: str = "auto") -> dict:
    """Publish a vector or raster layer to a GeoServer REST endpoint.

    Args:
        layer: QGIS layer name to publish.
        geoserver_url: GeoServer base URL (e.g. 'https://geoserver.example.com/geoserver').
        username: GeoServer admin username.
        password: GeoServer admin password.
        workspace: GeoServer workspace name (default: 'default').
        layer_name: GeoServer layer name (default: same as QGIS layer).
        publish_as: 'auto', 'vector', or 'raster'.

    Returns:
        Dict with published status, URLs, and layer info.
    """
    from qgis.core import QgsProject

    # Validate HTTPS — warn if credentials would travel in plaintext
    if geoserver_url.startswith("http://"):
        import warnings
        warnings.warn(
            f"GeoServer URL uses HTTP — credentials will be sent in plaintext. "
            f"Use HTTPS for production: https://{geoserver_url[7:]}",
            UserWarning,
        )

    layer_name = layer_name or layer
    gs_url = geoserver_url.rstrip("/")

    lyr = resolve_layer(layer)
    if lyr is None:
        raise ValueError(f"Layer not found: {layer}")

    is_raster = str(lyr.type()) == "Raster"
    publish_type = "raster" if is_raster or publish_as == "raster" else "vector"
    src_path = lyr.source()
    if not src_path or not os.path.isfile(src_path):
        raise FileNotFoundError(f"Layer source not found: {src_path}")

    tmp = tempfile.mkdtemp(prefix="gs_upload_")
    ext = ".tif" if publish_type == "raster" else ".gpkg"
    upload_path = os.path.join(tmp, layer_name + ext)

    if publish_type == "vector":
        subprocess.run(["ogr2ogr", "-overwrite", "-f", "GPKG", upload_path, src_path],
                       check=True, capture_output=True)
    else:
        import shutil
        shutil.copy2(src_path, upload_path)

    boundary = "----GeoServerBoundary7MA4YWxk"
    with open(upload_path, "rb") as f:
        payload = f.read()

    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{os.path.basename(upload_path)}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + payload + f"\r\n--{boundary}--\r\n".encode()

    rest = f"/rest/workspaces/{workspace}/datastores/{layer_name}/file.{ext[1:]}"
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    req = urllib.request.Request(gs_url + rest, data=body, method="PUT")
    req.add_header("Authorization", f"Basic {auth}")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")

    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            status = resp.status
        ok, reason = True, ""
        print(f"Published: {status}")
    except Exception as exc:
        ok, reason = False, str(exc)
        print(f"Error: {exc}")

    result = {
        "published": ok, "layer": layer_name, "workspace": workspace,
        "type": publish_type, "geoserver_url": gs_url,
        "wfs_url": f"{gs_url}/{workspace}/wfs", "wms_url": f"{gs_url}/{workspace}/wms",
    }
    if reason:
        result["error"] = reason
    print(json.dumps(result))
    return result


def set_layer_style(layer: str, style: str, band: int = 1,
                    colormap: str = "viridis", min: float = None, max: float = None,
                    red: int = 1, green: int = 2, blue: int = 3,
                    column: str = "", classes: int = 5,
                    method: str = "jenks", color_ramp: str = "Reds",
                    legend_title: str = "", legend_expression: str = "",
                    iface=None) -> dict:
    """Apply visual styles to raster and vector layers.

    Args:
        layer: Layer name or ID.
        style: 'singleband', 'multiband', 'graduated', 'categorized', or 'paletted'.
        band: Band for singleband (default: 1).
        colormap: Colormap name (viridis, gray, rdylgn, spectral, terrain, etc.).
        min: Min pixel value for stretch (auto-detected if None).
        max: Max pixel value for stretch (auto-detected if None).
        red/green/blue: Band indices for multiband RGB.
        column: Attribute column for graduated/categorized style.
        classes: Number of class bins for graduated (default: 5).
        method: Classification method (jenks, equal, quantile, std).
        color_ramp: Named colour ramp (Reds, Blues, Spectral, Viridis, etc.).
        legend_title: Legend header text.
        legend_expression: Rule-based legend entries separated by '|'.
        iface: QGIS iface object (auto-injected by executor).

    Returns:
        Dict with styled layer info.
    """
    from qgis.core import (
        QgsColorRampShader, QgsRasterShader,
        QgsSingleBandPseudoColorRenderer, QgsMultiBandColorRenderer,
        QgsGraduatedSymbolRenderer, QgsCategorizedSymbolRenderer,
        QgsStyle, QgsClassificationJenks, Qgis,
    )
    from PyQt6.QtGui import QColor

    lyr = resolve_layer(layer)
    if lyr is None:
        raise ValueError(f"Layer not found: {layer}")

    renderer = None

    if style == "singleband":
        prov = lyr.dataProvider()
        stats = None
        try:
            stats = prov.bandStatistics(band, Qgis.BandStatistics.All)
        except Exception:
            pass
        mn = float(min if min is not None else (stats.minimumValue if stats else 0))
        mx = float(max if max is not None else (stats.maximumValue if stats else 255))
        ramp = QgsColorRampShader()
        ramp.setColorRampType(QgsColorRampShader.Type.Interpolated)
        ramp.setColorRampItemList([
            QgsColorRampShader.ColorRampItem(mn, QColor("#313695"), str(mn)),
            QgsColorRampShader.ColorRampItem((mn + mx) / 3, QColor("#74add1"), "lo"),
            QgsColorRampShader.ColorRampItem((mn + mx) / 3 * 2, QColor("#ffffbf"), "mid"),
            QgsColorRampShader.ColorRampItem(mx, QColor("#d73027"), str(mx)),
        ])
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(ramp)
        renderer = QgsSingleBandPseudoColorRenderer(prov, band, shader)

    elif style == "multiband":
        renderer = QgsMultiBandColorRenderer(lyr.dataProvider(), red, green, blue)

    elif style == "graduated":
        fields = [f.name() for f in lyr.fields()]
        idx = fields.index(column) if column in fields else -1
        style_hnd = QgsStyle.defaultStyle()
        cr = style_hnd.colorRamp(color_ramp) or QgsStyle.defaultStyle().colorRamp("Reds")
        renderer = QgsGraduatedSymbolRenderer.createRenderer(lyr, idx, classes, cr, None)
        renderer.setClassificationMethod(QgsClassificationJenks())

    elif style == "categorized":
        fields = [f.name() for f in lyr.fields()]
        idx = fields.index(column) if column in fields else -1
        renderer = QgsCategorizedSymbolRenderer.createRenderer(lyr, idx, QgsStyle.defaultStyle())

    elif style == "paletted":
        renderer = lyr.renderer()

    if renderer:
        lyr.setRenderer(renderer)
    lyr.triggerRepaint()

    if legend_title:
        lyr.setName(legend_title)

    result = {
        "styled": layer,
        "style": style,
        "renderer": type(renderer).__name__ if renderer else "none",
    }
    print(json.dumps(result))
    return result


def multi_map_layout(layout_name: str = "", output_path: str = "",
                     paper_format: str = "A3", orientation: str = "landscape",
                     grid: str = "", panels: list = None,
                     margin_mm: float = 15,
                     subtitle: str = "", data_source: str = "",
                     author: str = "", show_grid: bool = True,
                     layout_style: str = "full_map",
                     sidebar_width_mm: float = 54.0,
                     show_legend: bool = True,
                     show_scalebar: bool = True,
                     show_north_arrow: bool = True,
                     legend_title: str = "LEGEND",
                     legend_position: str = "auto",
                     north_arrow_position: str = "auto",
                     scalebar_position: str = "auto",
                     notes: str = "",
                     accent_color: str = "#19868f",
                     title: str = "",
                     iface=None,
                     **_extra_kwargs) -> dict:
    """Create a publication-grade QGIS 4 print-layout PDF.

    Single-panel maps support two styles:
    - ``full_map`` (default): map fills nearly the entire neatline width with
      compact translucent floating cards in the map corners (North Arrow,
      Legend, Scale Bar, and optional Notes) plus a slim bottom metadata footer.
    - ``compact_sidebar``: slimmer framed right sidebar (default 54 mm) packing
      North Arrow, wrapped Legend (excluding XYZ basemaps), optional Notes box,
      km/m Double Box scale bar, and metadata block.

    Multi-panel layouts arrange titled framed panels in a grid with coordinate
    grids and a scale bar on panel 0.
    """
    import datetime as _dt
    import glob as _glob
    import math
    import os
    import textwrap as _textwrap
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor, QFont
    from qgis.core import (
        Qgis,
        QgsApplication,
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFillSymbol,
        QgsLayoutExporter,
        QgsLayoutItem,
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemMapGrid,
        QgsLayoutItemPage,
        QgsLayoutItemPicture,
        QgsLayoutItemScaleBar,
        QgsLayoutItemShape,
        QgsLayoutMeasurement,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsLegendStyle,
        QgsLineSymbol,
        QgsPrintLayout,
        QgsProject,
        QgsRectangle,
        QgsTextFormat,
        QgsUnitTypes,
    )

    MM = QgsUnitTypes.LayoutUnit.LayoutMillimeters
    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    mgr = proj.layoutManager()

    # Resolve output path & ensure parent directory exists
    out_file = str(output_path or "").strip()
    if not out_file:
        raise ValueError("output_path is required for multi_map_layout.")
    layout_name = str(layout_name or title or "Map Layout").strip()
    banner_title = str(title or layout_name).strip()
    if not os.path.isabs(out_file):
        pf = proj.fileName()
        base_dir = os.path.dirname(pf) if pf else os.getcwd()
        out_file = os.path.abspath(os.path.join(base_dir, out_file))
    parent_dir = os.path.dirname(out_file)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    # Enforce cartographic hygiene (outline boundaries, translucent Voronoi, points/lines on top)
    try:
        from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
        enforce_cartographic_layer_hygiene(iface=iface)
    except Exception:
        pass

    # Remove any existing layout with the same name (QGIS 4 returns a Python list)
    for existing in list(mgr.printLayouts()):
        if existing.name() == layout_name:
            mgr.removeLayout(existing)

    layout = QgsPrintLayout(proj)
    layout.initializeDefaults()
    layout.setName(layout_name)
    page = layout.pageCollection().page(0)
    # Build ordered map of layers in layer-tree order (top -> bottom)
    tree_layers = [l for l in root.layerOrder() if l is not None and l.isValid()]
    if not tree_layers:
        tree_layers = [l for l in proj.mapLayers().values() if l.isValid()]
    visible_layers = []
    for lyr in tree_layers:
        node = root.findLayer(lyr.id())
        if node is None or node.isVisible():
            visible_layers.append(lyr)

    # Resolve orientation='auto' from subject extent aspect ratio
    eff_orient = str(orientation or "landscape").strip().lower()
    if eff_orient == "auto":
        try:
            from aery_plugin.layout_engine import choose_page_orientation
            _tmp_ext = QgsRectangle()
            for _l in visible_layers:
                try:
                    _src = str(_l.source() or "").lower()
                    _prov = str(_l.providerType() or "").lower()
                    if _prov == "wms" and "type=xyz" in _src and "earthengine.googleapis.com" not in _src:
                        continue
                    _le = _l.extent()
                    if _le and not _le.isEmpty() and _le.isFinite():
                        if _tmp_ext.isEmpty():
                            _tmp_ext = QgsRectangle(_le)
                        else:
                            _tmp_ext.combineExtentWith(_le)
                except Exception:
                    continue
            eff_orient = choose_page_orientation(_tmp_ext, "auto")
        except Exception:
            eff_orient = "landscape"

    page.setPageSize(
        paper_format,
        QgsLayoutItemPage.Orientation.Landscape
        if eff_orient == "landscape"
        else QgsLayoutItemPage.Orientation.Portrait,
    )
    page_w = float(page.pageSize().width())
    page_h = float(page.pageSize().height())
    margin = max(6.0, float(margin_mm or 15.0))

    def _is_basemap_lyr(lyr) -> bool:
        try:
            src = str(lyr.source() or "").lower()
            prov = str(lyr.providerType() or "").lower()
            return prov == "wms" and "type=xyz" in src and "earthengine.googleapis.com" not in src
        except Exception:
            return False

    def _resolve_panel_layers(layer_set) -> list:
        if not layer_set:
            return list(visible_layers)
        want = [str(nm or "").strip() for nm in layer_set if str(nm or "").strip()]
        want_low = [w.lower() for w in want]
        picked = []
        seen = set()
        for lyr in tree_layers:
            nm_low = lyr.name().lower()
            if lyr.name() in want or lyr.id() in want or nm_low in want_low:
                if lyr.id() not in seen:
                    picked.append(lyr)
                    seen.add(lyr.id())
        # Fallback: substring match for any unresolved names
        if len(picked) < len(want):
            for w_low in want_low:
                for lyr in tree_layers:
                    if lyr.id() not in seen and w_low in lyr.name().lower():
                        picked.append(lyr)
                        seen.add(lyr.id())
                        break
        # Ensure panel_layers follow cartographic order (points -> lines -> polygons -> rasters -> basemaps)
        return sorted(
            picked if picked else list(visible_layers),
            key=lambda l: _layer_cartographic_rank(l),
        )

    proj_crs = proj.crs()
    if not proj_crs.isValid():
        proj_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")

    def _compute_panel_extent(pdef: dict, panel_layers: list) -> QgsRectangle:
        ext_raw = pdef.get("extent")
        if ext_raw:
            try:
                if isinstance(ext_raw, (list, tuple)) and len(ext_raw) == 4:
                    xy = [float(v) for v in ext_raw]
                else:
                    xy = [float(v.strip()) for v in str(ext_raw).split(",") if v.strip()]
                if len(xy) == 4:
                    xmin, ymin, xmax, ymax = xy[0], xy[1], xy[2], xy[3]
                    if xmin > xmax:
                        xmin, xmax = xmax, xmin
                    if ymin > ymax:
                        ymin, ymax = ymax, ymin
                    rect = QgsRectangle(xmin, ymin, xmax, ymax)
                    # Auto-transform degree extents into projected project CRS
                    if (
                        not proj_crs.isGeographic()
                        and abs(xmin) <= 180.0
                        and abs(xmax) <= 180.0
                        and abs(ymin) <= 90.0
                        and abs(ymax) <= 90.0
                    ):
                        xf = QgsCoordinateTransform(wgs84, proj_crs, proj.transformContext())
                        rect = xf.transformBoundingBox(rect)
                    if not rect.isEmpty() and rect.width() > 0 and rect.height() > 0:
                        return rect
            except Exception:
                pass

        from qgis.core import QgsVectorLayer
        all_rect = QgsRectangle()
        vec_rect = QgsRectangle()
        for lyr in panel_layers:
            if _is_basemap_lyr(lyr):
                continue
            ext = lyr.extent()
            if ext.isEmpty() or ext.isNull():
                continue
            try:
                if lyr.crs().isValid() and lyr.crs() != proj_crs:
                    xf = QgsCoordinateTransform(lyr.crs(), proj_crs, proj.transformContext())
                    ext = xf.transformBoundingBox(ext)
            except Exception:
                continue
            if all_rect.isEmpty():
                all_rect = QgsRectangle(ext)
            else:
                all_rect.combineExtentWith(ext)
            if isinstance(lyr, QgsVectorLayer):
                if vec_rect.isEmpty():
                    vec_rect = QgsRectangle(ext)
                else:
                    vec_rect.combineExtentWith(ext)

        union_rect = all_rect
        if (
            not vec_rect.isEmpty()
            and vec_rect.width() > 0
            and vec_rect.height() > 0
            and not all_rect.isEmpty()
            and all_rect.width() > 0
            and all_rect.height() > 0
        ):
            vec_area = vec_rect.width() * vec_rect.height()
            all_area = all_rect.width() * all_rect.height()
            if all_area > vec_area * 4.0:
                union_rect = vec_rect

        if not union_rect.isEmpty() and union_rect.width() > 0 and union_rect.height() > 0:
            union_rect.scale(1.08)
            return union_rect

        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            canvas_ext = iface.mapCanvas().extent()
            c_crs = iface.mapCanvas().mapSettings().destinationCrs()
            if c_crs.isValid() and c_crs != proj_crs:
                try:
                    canvas_ext = QgsCoordinateTransform(c_crs, proj_crs, proj.transformContext()).transformBoundingBox(canvas_ext)
                except Exception:
                    pass
            if not canvas_ext.isEmpty():
                return canvas_ext
        return QgsRectangle(-180, -90, 180, 90)

    eff_panels = list(panels) if panels else [{"title": banner_title, "layer_set": []}]
    n_panels = len(eff_panels)
    today_str = _dt.date.today().isoformat()

    valid_corners = ("top_left", "top_right", "bottom_left", "bottom_right")
    eff_style = str(layout_style or "full_map").strip().lower()
    if eff_style not in ("full_map", "compact_sidebar"):
        eff_style = "full_map"
    leg_pos = str(legend_position or "auto").strip().lower()
    na_pos = str(north_arrow_position or "auto").strip().lower()
    sb_pos = str(scalebar_position or "auto").strip().lower()
    if leg_pos == "sidebar":
        eff_style = "compact_sidebar"
    accent_raw = str(accent_color or "").strip()
    accent_hex = accent_raw if accent_raw and QColor(accent_raw).isValid() else "#19868f"
    clean_notes = str(notes or "").replace("\\r\\n", "\n").replace("\\n", "\n").strip()

    def _style_overlay_card(item) -> None:
        item.setBackgroundEnabled(True)
        item.setBackgroundColor(QColor(255, 255, 255, 235))
        item.setFrameEnabled(True)
        item.setFrameStrokeColor(QColor("#cbd5e1"))
        item.setFrameStrokeWidth(QgsLayoutMeasurement(0.25, MM))

    def _place_in_corner(item, corner: str, map_x: float, map_y: float,
                         map_w: float, map_h: float, inset: float = 3.5) -> None:
        if corner == "top_left":
            ref, x, y = QgsLayoutItem.ReferencePoint.UpperLeft, map_x + inset, map_y + inset
        elif corner == "top_right":
            ref, x, y = QgsLayoutItem.ReferencePoint.UpperRight, map_x + map_w - inset, map_y + inset
        elif corner == "bottom_left":
            ref, x, y = QgsLayoutItem.ReferencePoint.LowerLeft, map_x + inset, map_y + map_h - inset
        else:
            ref, x, y = QgsLayoutItem.ReferencePoint.LowerRight, map_x + map_w - inset, map_y + map_h - inset
        item.setReferencePoint(ref)
        item.attemptMove(QgsLayoutPoint(x, y, MM))

    def _wrap_notes_lines(notes_text: str, max_chars: int) -> list[str]:
        wrapped: list[str] = []
        for raw_ln in notes_text.splitlines():
            stripped = raw_ln.rstrip()
            if not stripped:
                wrapped.append("")
                continue
            wrapped.extend(_textwrap.wrap(stripped, width=max_chars) or [stripped])
        return wrapped

    def _add_north_arrow_overlay(corner: str, map_x: float, map_y: float,
                                 map_w: float, map_h: float) -> None:
        badge = QgsLayoutItemShape(layout)
        badge.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
        badge.setSymbol(QgsFillSymbol.createSimple({
            "color": "255,255,255,235",
            "outline_color": "#cbd5e1",
            "outline_width": "0.25",
        }))
        badge.attemptResize(QgsLayoutSize(13.5, 15.5, MM))
        _place_in_corner(badge, corner, map_x, map_y, map_w, map_h, inset=3.5)
        layout.addLayoutItem(badge)

        na_svg = _find_north_arrow_svg()
        if na_svg:
            pic = QgsLayoutItemPicture(layout)
            pic.setPicturePath(na_svg)
            pic.attemptResize(QgsLayoutSize(10.5, 12.5, MM))
            _place_in_corner(pic, corner, map_x, map_y, map_w, map_h, inset=5.0)
            layout.addLayoutItem(pic)
        else:
            north_lbl = QgsLayoutItemLabel(layout)
            north_lbl.setText("N\n▲")
            north_lbl.setTextFormat(_make_text_format(12.0, bold=True, color_hex="#0f172a"))
            north_lbl.setHAlign(Qt.AlignmentFlag.AlignHCenter)
            north_lbl.setVAlign(Qt.AlignmentFlag.AlignVCenter)
            north_lbl.attemptResize(QgsLayoutSize(10.5, 12.5, MM))
            _place_in_corner(north_lbl, corner, map_x, map_y, map_w, map_h, inset=5.0)
            layout.addLayoutItem(north_lbl)

    def _build_legend(map_itm, panel_layers: list, wrap_chars: int, overlay: bool):
        leg = QgsLayoutItemLegend(layout)
        leg.setTitle(str(legend_title or "LEGEND").strip())
        leg.setLinkedMap(map_itm)
        leg.setSyncMode(Qgis.LegendSyncMode.Manual)
        leg.setLegendFilterByMapEnabled(False)
        leg.setAutoWrapLinesAfter(wrap_chars)
        leg.setSymbolWidth(5.2 if overlay else 5.0)
        leg.setSymbolHeight(3.0)
        leg.setBoxSpace(2.5 if overlay else 1.5)
        leg.rstyle(QgsLegendStyle.Style.Title).setTextFormat(_make_text_format(8.8, bold=True, color_hex="#0f172a"))
        leg.rstyle(QgsLegendStyle.Style.SymbolLabel).setTextFormat(_make_text_format(7.4, bold=False, color_hex="#1e293b"))
        leg.rstyle(QgsLegendStyle.Style.Title).setMargin(QgsLegendStyle.Side.Bottom, 1.8)
        leg.rstyle(QgsLegendStyle.Style.Symbol).setMargin(QgsLegendStyle.Side.Top, 1.2)

        rg = leg.model().rootGroup()
        rg.removeAllChildren()
        legend_layers = [l for l in panel_layers if not _is_basemap_lyr(l)]
        if not legend_layers:
            legend_layers = list(panel_layers)
        try:
            from aery_plugin.layout_engine import _humanize_layer_name
        except Exception:
            _humanize_layer_name = lambda s: s
        seen_leg_names: set[str] = set()
        for lyr in legend_layers:
            nm = str(lyr.name() or "").strip()
            key = str(_humanize_layer_name(nm) or nm).strip().lower()
            if not nm or key in seen_leg_names:
                continue
            seen_leg_names.add(key)
            rg.addLayer(lyr)

        if overlay:
            _style_overlay_card(leg)
            leg.setResizeToContents(True)
        else:
            leg.setBackgroundEnabled(False)
            leg.setFrameEnabled(False)
            try:
                leg.setResizeToContents(False)
            except Exception:
                pass
        try:
            from aery_plugin.layout_engine import curate_layout_legend
            curate_layout_legend(leg, layout, legend_layers)
        except Exception:
            pass
        return leg

    def _add_notes_card(notes_text: str, corner: str, map_x: float, map_y: float,
                        map_w: float, map_h: float) -> None:
        max_card_w = min(84.0, max(54.0, map_w * 0.34))
        wrap_chars = max(34, int((max_card_w - 6.0) / 1.48))
        wrapped_lines = _wrap_notes_lines(notes_text, wrap_chars)
        n_lines = max(1, len(wrapped_lines))
        font_pt = 7.2 if n_lines <= 14 else (6.6 if n_lines <= 22 else 6.0)
        line_h_mm = font_pt * 0.50 + 0.45
        max_ch = max((len(ln) for ln in wrapped_lines), default=12)
        card_w = min(max_card_w, max(40.0, max_ch * (font_pt * 0.21) + 7.5))
        max_card_h = max(55.0, map_h * 0.62)
        card_h = min(max_card_h, max(12.0, n_lines * line_h_mm + 6.5))
        nlbl = QgsLayoutItemLabel(layout)
        nlbl.setText("\n".join(wrapped_lines))
        nlbl.setTextFormat(_make_text_format(font_pt, bold=False, color_hex="#1e293b"))
        _style_overlay_card(nlbl)
        nlbl.setMarginX(2.5)
        nlbl.setMarginY(2.2)
        nlbl.attemptResize(QgsLayoutSize(card_w, card_h, MM))
        _place_in_corner(nlbl, corner, map_x, map_y, map_w, map_h, inset=3.5)
        layout.addLayoutItem(nlbl)

    def _make_text_format(size_pt: float, bold: bool = False, color_hex: str = "#0f172a") -> QgsTextFormat:
        tf = QgsTextFormat()
        fnt = QFont("Sans Serif", int(max(6, round(size_pt))))
        fnt.setBold(bool(bold))
        tf.setFont(fnt)
        tf.setSize(float(size_pt))
        tf.setColor(QColor(color_hex))
        return tf

    def _find_north_arrow_svg() -> str:
        candidates: list[str] = []
        try:
            for sp in QgsApplication.svgPaths():
                if not sp or not os.path.isdir(sp):
                    continue
                for preferred in ("NorthArrow_02.svg", "NorthArrow_01.svg", "NorthArrow_06.svg"):
                    hits = _glob.glob(os.path.join(sp, "**", preferred), recursive=True)
                    if hits:
                        return hits[0]
                candidates.extend(_glob.glob(os.path.join(sp, "**", "*NorthArrow*.svg"), recursive=True))
        except Exception:
            pass
        return sorted(candidates)[0] if candidates else ""

    def _pick_wgs84_grid_interval(span_deg: float) -> float:
        nice = (0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)
        target = max(span_deg, 1e-4) / 4.2
        for val in nice:
            if val >= target:
                return val
        return nice[-1]

    def _attach_coord_grid(map_item) -> None:
        if not show_grid:
            return
        try:
            ext = map_item.extent()
            if ext.isEmpty() or ext.width() <= 0 or ext.height() <= 0:
                return
            ext_ll = ext
            if proj_crs != wgs84:
                ext_ll = QgsCoordinateTransform(proj_crs, wgs84, proj.transformContext()).transformBoundingBox(ext)
            interval = _pick_wgs84_grid_interval(max(ext_ll.width(), ext_ll.height()))
            g = QgsLayoutItemMapGrid("WGS84 Grid", map_item)
            g.setCrs(wgs84)
            g.setIntervalX(interval)
            g.setIntervalY(interval)
            g.setLineSymbol(QgsLineSymbol.createSimple({
                "line_color": "100,116,139,70",
                "line_width": "0.15",
            }))
            g.setFrameStyle(QgsLayoutItemMapGrid.FrameStyle.ExteriorTicks)
            g.setFrameWidth(1.5)
            g.setFramePenSize(0.25)
            g.setFramePenColor(QColor("#334155"))
            g.setAnnotationEnabled(True)
            g.setAnnotationFormat(QgsLayoutItemMapGrid.AnnotationFormat.DecimalWithSuffix)
            g.setAnnotationPrecision(2 if interval < 0.1 else 1)
            g.setAnnotationTextFormat(_make_text_format(6.8, bold=False, color_hex="#334155"))
            g.setAnnotationFrameDistance(1.2)
            for side in (
                QgsLayoutItemMapGrid.BorderSide.Left,
                QgsLayoutItemMapGrid.BorderSide.Right,
                QgsLayoutItemMapGrid.BorderSide.Top,
                QgsLayoutItemMapGrid.BorderSide.Bottom,
            ):
                g.setAnnotationPosition(QgsLayoutItemMapGrid.AnnotationPosition.OutsideMapFrame, side)
            g.setAnnotationDirection(QgsLayoutItemMapGrid.AnnotationDirection.Vertical, QgsLayoutItemMapGrid.BorderSide.Left)
            g.setAnnotationDirection(QgsLayoutItemMapGrid.AnnotationDirection.Vertical, QgsLayoutItemMapGrid.BorderSide.Right)
            g.setAnnotationDirection(QgsLayoutItemMapGrid.AnnotationDirection.Horizontal, QgsLayoutItemMapGrid.BorderSide.Top)
            g.setAnnotationDirection(QgsLayoutItemMapGrid.AnnotationDirection.Horizontal, QgsLayoutItemMapGrid.BorderSide.Bottom)
            map_item.grids().addGrid(g)
        except Exception:
            pass

    def _configure_scale_bar(sb_item, map_item, max_width_mm: float) -> None:
        sb_item.setLinkedMap(map_item)
        sb_item.setStyle("Double Box")
        ext = map_item.extent()
        width_m = ext.width()
        if proj_crs.isGeographic():
            width_m = ext.width() * 111120.0
        sb_item.setNumberOfSegments(2)
        sb_item.setNumberOfSegmentsLeft(0)
        sb_item.setHeight(2.2)
        sb_item.setLineSymbol(QgsLineSymbol.createSimple({
            "line_color": "#1e293b",
            "line_width": "0.25",
        }))
        sb_item.setTextFormat(_make_text_format(7.2, bold=False, color_hex="#1e293b"))
        try:
            sb_item.setMaximumBarWidth(max(20.0, max_width_mm))
        except Exception:
            pass
        sb_item.applyDefaultSize()
        # Re-apply desired units AFTER applyDefaultSize(), which resets units to meters
        map_w_mm = max(10.0, float(map_item.rect().width()))
        target_ground_m = (width_m * (max_width_mm * 0.72)) / map_w_mm
        if width_m >= 3000.0:
            sb_item.setUnits(QgsUnitTypes.DistanceUnit.DistanceKilometers)
            sb_item.setUnitLabel("km")
            raw_seg = (target_ground_m / 1000.0) / 2.0
            nice_steps = (0.5, 1.0, 2.0, 2.5, 5.0, 10.0, 20.0, 25.0, 50.0, 100.0, 200.0, 500.0)
            seg_val = max((s for s in nice_steps if s <= raw_seg), default=0.5)
            sb_item.setUnitsPerSegment(seg_val)
        else:
            sb_item.setUnits(QgsUnitTypes.DistanceUnit.DistanceMeters)
            sb_item.setUnitLabel("m")
            raw_seg = target_ground_m / 2.0
            nice_steps_m = (10.0, 25.0, 50.0, 100.0, 200.0, 250.0, 500.0, 1000.0)
            seg_val = max((s for s in nice_steps_m if s <= raw_seg), default=10.0)
            sb_item.setUnitsPerSegment(seg_val)

    # Outer neatline frame (8 mm inset)
    nl_inset = 8.0
    neatline = QgsLayoutItemShape(layout)
    neatline.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
    neatline.setSymbol(QgsFillSymbol.createSimple({
        "color": "0,0,0,0",
        "outline_color": "#1e293b",
        "outline_width": "0.35",
    }))
    neatline.attemptMove(QgsLayoutPoint(nl_inset, nl_inset, MM))
    neatline.attemptResize(QgsLayoutSize(page_w - 2 * nl_inset, page_h - 2 * nl_inset, MM))
    layout.addLayoutItem(neatline)

    # Header banner (title + subtitle + teal accent rule)
    inner_x = nl_inset + 4.0
    inner_w = page_w - 2 * inner_x
    header_y = nl_inset + 3.0

    title_text = str(eff_panels[0].get("title") or banner_title) if n_panels == 1 else banner_title
    title_lbl = QgsLayoutItemLabel(layout)
    title_lbl.setText(title_text)
    title_lbl.setTextFormat(_make_text_format(14.5, bold=True, color_hex="#0f172a"))
    title_lbl.attemptMove(QgsLayoutPoint(inner_x, header_y, MM))
    title_lbl.attemptResize(QgsLayoutSize(inner_w, 7.5, MM))
    layout.addLayoutItem(title_lbl)

    sub_text = str(subtitle or "").strip() or f"Cartographic Overview  •  {proj_crs.authid()}  •  {today_str}"
    sub_lbl = QgsLayoutItemLabel(layout)
    sub_lbl.setText(sub_text)
    sub_lbl.setTextFormat(_make_text_format(8.2, bold=False, color_hex="#475569"))
    sub_lbl.attemptMove(QgsLayoutPoint(inner_x, header_y + 7.8, MM))
    sub_lbl.attemptResize(QgsLayoutSize(inner_w, 5.0, MM))
    layout.addLayoutItem(sub_lbl)

    accent_bar = QgsLayoutItemShape(layout)
    accent_bar.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
    accent_bar.setSymbol(QgsFillSymbol.createSimple({
        "color": accent_hex,
        "outline_style": "no",
    }))
    accent_bar.attemptMove(QgsLayoutPoint(inner_x, header_y + 12.6, MM))
    accent_bar.attemptResize(QgsLayoutSize(inner_w, 0.8, MM))
    layout.addLayoutItem(accent_bar)

    body_top = header_y + 16.0
    body_bottom = page_h - nl_inset - 4.0
    body_h = body_bottom - body_top

    if n_panels == 1:
        pdef = eff_panels[0]
        # Reserve margins for WGS84 exterior grid coordinate labels around the map frame
        gpad_l = 9.0 if show_grid else 0.0
        gpad_r = 7.0 if show_grid else 0.0
        gpad_t = 5.5 if show_grid else 0.0
        gpad_b = 7.0 if show_grid else 0.0

        panel_layers = _resolve_panel_layers(pdef.get("layer_set"))
        try:
            from aery_plugin.gis_guards import ensure_label_halos
            ensure_label_halos(panel_layers)
        except Exception:
            pass

        if eff_style == "full_map":
            footer_h = 6.2
            footer_y = body_bottom - footer_h

            map_x = inner_x + gpad_l
            map_y = body_top + gpad_t
            map_w = inner_w - gpad_l - gpad_r
            map_h = (footer_y - 1.8) - body_top - gpad_t - gpad_b

            map_itm = QgsLayoutItemMap(layout)
            map_itm.attemptMove(QgsLayoutPoint(map_x, map_y, MM))
            map_itm.attemptResize(QgsLayoutSize(map_w, map_h, MM))
            map_itm.setCrs(proj_crs)
            map_itm.setLayers(panel_layers)
            map_itm.setKeepLayerSet(True)
            map_itm.setFrameEnabled(True)
            map_itm.setFrameStrokeWidth(QgsLayoutMeasurement(0.35, MM))
            rect = _compute_panel_extent(pdef, panel_layers)
            map_itm.zoomToExtent(rect)
            _attach_coord_grid(map_itm)
            layout.addLayoutItem(map_itm)

            na_corner = na_pos if na_pos in valid_corners else "top_right"
            leg_corner = leg_pos if leg_pos in valid_corners else "bottom_right"
            sb_corner = sb_pos if sb_pos in valid_corners else "bottom_left"
            used_corners: set[str] = set()

            if show_north_arrow:
                _add_north_arrow_overlay(na_corner, map_x, map_y, map_w, map_h)
                used_corners.add(na_corner)

            if show_legend:
                leg = _build_legend(map_itm, panel_layers, wrap_chars=26, overlay=True)
                _place_in_corner(leg, leg_corner, map_x, map_y, map_w, map_h, inset=3.5)
                layout.addLayoutItem(leg)
                used_corners.add(leg_corner)

            if show_scalebar:
                sb = QgsLayoutItemScaleBar(layout)
                _configure_scale_bar(sb, map_itm, min(58.0, map_w * 0.28))
                sb.setBoxContentSpace(2.0)
                _style_overlay_card(sb)
                sb.update()
                _place_in_corner(sb, sb_corner, map_x, map_y, map_w, map_h, inset=3.5)
                layout.addLayoutItem(sb)
                used_corners.add(sb_corner)

            if clean_notes:
                notes_corner = next(
                    (c for c in ("top_left", "bottom_left", "top_right", "bottom_right") if c not in used_corners),
                    "top_left",
                )
                _add_notes_card(clean_notes, notes_corner, map_x, map_y, map_w, map_h)

            # Horizontal divider & single-line metadata footer
            footer_rule = QgsLayoutItemShape(layout)
            footer_rule.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
            footer_rule.setSymbol(QgsFillSymbol.createSimple({"color": "#cbd5e1", "outline_style": "no"}))
            footer_rule.attemptMove(QgsLayoutPoint(inner_x, footer_y - 1.0, MM))
            footer_rule.attemptResize(QgsLayoutSize(inner_w, 0.25, MM))
            layout.addLayoutItem(footer_rule)

            try:
                scale_str = f"1 : {int(round(map_itm.scale())):,}"
            except Exception:
                scale_str = "N/A"
            meta_parts = [
                f"Scale: {scale_str}",
                f"CRS: {proj_crs.authid()}",
                f"Source: {str(data_source or '').strip() or 'OpenStreetMap / QGIS'}",
                f"Date: {today_str}",
            ]
            if str(author or "").strip():
                meta_parts.append(f"Prepared by: {str(author).strip()}")
            footer_lbl = QgsLayoutItemLabel(layout)
            footer_lbl.setText("   |   ".join(meta_parts))
            footer_lbl.setTextFormat(_make_text_format(7.0, bold=False, color_hex="#334155"))
            footer_lbl.setVAlign(Qt.AlignmentFlag.AlignVCenter)
            footer_lbl.attemptMove(QgsLayoutPoint(inner_x, footer_y, MM))
            footer_lbl.attemptResize(QgsLayoutSize(inner_w, footer_h, MM))
            layout.addLayoutItem(footer_lbl)
        else:
            # compact_sidebar
            sidebar_w = min(72.0, max(46.0, float(sidebar_width_mm or 54.0)))
            gap = 4.5

            map_x = inner_x + gpad_l
            map_y = body_top + gpad_t
            map_w = inner_w - sidebar_w - gap - gpad_l - gpad_r
            map_h = body_h - gpad_t - gpad_b

            map_itm = QgsLayoutItemMap(layout)
            map_itm.attemptMove(QgsLayoutPoint(map_x, map_y, MM))
            map_itm.attemptResize(QgsLayoutSize(map_w, map_h, MM))
            map_itm.setCrs(proj_crs)
            map_itm.setLayers(panel_layers)
            map_itm.setKeepLayerSet(True)
            map_itm.setFrameEnabled(True)
            map_itm.setFrameStrokeWidth(QgsLayoutMeasurement(0.35, MM))
            rect = _compute_panel_extent(pdef, panel_layers)
            map_itm.zoomToExtent(rect)
            _attach_coord_grid(map_itm)
            layout.addLayoutItem(map_itm)

            # Slim framed right cartographic sidebar
            sb_x = inner_x + inner_w - sidebar_w
            sb_bg = QgsLayoutItemShape(layout)
            sb_bg.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
            sb_bg.setSymbol(QgsFillSymbol.createSimple({
                "color": "#f8fafc",
                "outline_color": "#cbd5e1",
                "outline_width": "0.25",
            }))
            sb_bg.attemptMove(QgsLayoutPoint(sb_x, body_top, MM))
            sb_bg.attemptResize(QgsLayoutSize(sidebar_w, body_h, MM))
            layout.addLayoutItem(sb_bg)

            pad = 3.0
            content_x = sb_x + pad
            content_w = sidebar_w - 2 * pad
            cur_y = body_top + 2.5

            # 1) North Arrow (corner overlay on map if specified, else compact sidebar top)
            if show_north_arrow:
                if na_pos in valid_corners:
                    _add_north_arrow_overlay(na_pos, map_x, map_y, map_w, map_h)
                else:
                    na_svg = _find_north_arrow_svg()
                    if na_svg:
                        pic = QgsLayoutItemPicture(layout)
                        pic.setPicturePath(na_svg)
                        na_w, na_h = 11.0, 13.0
                        pic.attemptMove(QgsLayoutPoint(sb_x + (sidebar_w - na_w) / 2.0, cur_y, MM))
                        pic.attemptResize(QgsLayoutSize(na_w, na_h, MM))
                        layout.addLayoutItem(pic)
                    else:
                        north_lbl = QgsLayoutItemLabel(layout)
                        north_lbl.setText("N\n▲")
                        north_lbl.setTextFormat(_make_text_format(12.5, bold=True, color_hex="#0f172a"))
                        north_lbl.setHAlign(Qt.AlignmentFlag.AlignHCenter)
                        north_lbl.setVAlign(Qt.AlignmentFlag.AlignVCenter)
                        north_lbl.attemptMove(QgsLayoutPoint(content_x, cur_y, MM))
                        north_lbl.attemptResize(QgsLayoutSize(content_w, 13.0, MM))
                        layout.addLayoutItem(north_lbl)

                    div1 = QgsLayoutItemShape(layout)
                    div1.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
                    div1.setSymbol(QgsFillSymbol.createSimple({"color": "#cbd5e1", "outline_style": "no"}))
                    div1.attemptMove(QgsLayoutPoint(content_x, cur_y + 14.5, MM))
                    div1.attemptResize(QgsLayoutSize(content_w, 0.25, MM))
                    layout.addLayoutItem(div1)
                    cur_y += 16.5

            # Compute bottom-anchored slot heights
            meta_h = 18.0
            sb_in_sidebar = show_scalebar and sb_pos not in valid_corners
            sb_block_h = 16.0 if sb_in_sidebar else 0.0
            notes_wrap_chars = max(20, int(content_w * 0.48))
            notes_lines = _wrap_notes_lines(clean_notes, notes_wrap_chars) if clean_notes else []
            notes_h = min(46.0, max(14.0, len(notes_lines) * 3.2 + 7.2)) if notes_lines else 0.0
            bottom_div_y = body_bottom - meta_h - sb_block_h - 3.0
            notes_top_y = bottom_div_y - (notes_h + 3.0 if notes_h else 0.0)

            # 2) Legend (corner overlay on map if specified, else sidebar middle slot)
            if show_legend:
                if leg_pos in valid_corners:
                    leg = _build_legend(map_itm, panel_layers, wrap_chars=26, overlay=True)
                    _place_in_corner(leg, leg_pos, map_x, map_y, map_w, map_h, inset=3.5)
                    layout.addLayoutItem(leg)
                else:
                    leg = _build_legend(
                        map_itm,
                        panel_layers,
                        wrap_chars=max(20, int(content_w * 0.49)),
                        overlay=False,
                    )
                    leg_h = max(30.0, notes_top_y - cur_y - 2.0)
                    leg.attemptMove(QgsLayoutPoint(content_x, cur_y, MM))
                    leg.attemptResize(QgsLayoutSize(content_w, leg_h, MM))
                    layout.addLayoutItem(leg)

            # 3) Optional Notes card right above the bottom divider
            if notes_lines:
                ncard = QgsLayoutItemShape(layout)
                ncard.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
                ncard.setSymbol(QgsFillSymbol.createSimple({
                    "color": "#ffffff",
                    "outline_color": "#cbd5e1",
                    "outline_width": "0.25",
                }))
                ncard.attemptMove(QgsLayoutPoint(content_x, notes_top_y, MM))
                ncard.attemptResize(QgsLayoutSize(content_w, notes_h, MM))
                layout.addLayoutItem(ncard)

                ntitle = QgsLayoutItemLabel(layout)
                ntitle.setText("NOTES")
                ntitle.setTextFormat(_make_text_format(6.8, bold=True, color_hex=accent_hex))
                ntitle.attemptMove(QgsLayoutPoint(content_x + 2.0, notes_top_y + 1.5, MM))
                ntitle.attemptResize(QgsLayoutSize(content_w - 4.0, 4.0, MM))
                layout.addLayoutItem(ntitle)

                nbody = QgsLayoutItemLabel(layout)
                nbody.setText("\n".join(notes_lines))
                nbody.setTextFormat(_make_text_format(7.0, bold=False, color_hex="#1e293b"))
                nbody.attemptMove(QgsLayoutPoint(content_x + 2.0, notes_top_y + 5.2, MM))
                nbody.attemptResize(QgsLayoutSize(content_w - 4.0, notes_h - 6.5, MM))
                layout.addLayoutItem(nbody)

            # Bottom divider above Scale Bar & Metadata
            div2 = QgsLayoutItemShape(layout)
            div2.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
            div2.setSymbol(QgsFillSymbol.createSimple({"color": "#cbd5e1", "outline_style": "no"}))
            div2.attemptMove(QgsLayoutPoint(content_x, bottom_div_y, MM))
            div2.attemptResize(QgsLayoutSize(content_w, 0.25, MM))
            layout.addLayoutItem(div2)

            # 4) Smart Double-Box Scale Bar (in sidebar or corner overlay)
            if show_scalebar:
                sb = QgsLayoutItemScaleBar(layout)
                if sb_in_sidebar:
                    _configure_scale_bar(sb, map_itm, content_w - 2.0)
                    sb.attemptMove(QgsLayoutPoint(content_x, bottom_div_y + 2.0, MM))
                    layout.addLayoutItem(sb)
                else:
                    _configure_scale_bar(sb, map_itm, min(58.0, map_w * 0.28))
                    sb.setBoxContentSpace(2.0)
                    _style_overlay_card(sb)
                    sb.update()
                    _place_in_corner(sb, sb_pos, map_x, map_y, map_w, map_h, inset=3.5)
                    layout.addLayoutItem(sb)

            # 5) Metadata Block (Scale, CRS, Data Source, Date, optional Author)
            try:
                scale_str = f"1 : {int(round(map_itm.scale())):,}"
            except Exception:
                scale_str = "N/A"
            meta_lines = [
                f"Scale: {scale_str}",
                f"CRS: {proj_crs.authid()}",
                f"Source: {str(data_source or '').strip() or 'OpenStreetMap / QGIS'}",
                f"Date: {today_str}",
            ]
            if str(author or "").strip():
                meta_lines.append(f"Prepared by: {str(author).strip()}")
            meta_lbl = QgsLayoutItemLabel(layout)
            meta_lbl.setText("\n".join(meta_lines))
            meta_lbl.setTextFormat(_make_text_format(6.8, bold=False, color_hex="#334155"))
            meta_lbl.attemptMove(QgsLayoutPoint(content_x, body_bottom - meta_h, MM))
            meta_lbl.attemptResize(QgsLayoutSize(content_w, meta_h - 0.5, MM))
            layout.addLayoutItem(meta_lbl)
    else:
        if grid == "auto" or not grid:
            cols = math.ceil(math.sqrt(n_panels))
            rows = math.ceil(n_panels / cols)
        else:
            parts = [int(p.strip()) for p in str(grid).split(",") if p.strip()]
            rows = parts[0] if parts else math.ceil(math.sqrt(n_panels))
            cols = parts[1] if len(parts) > 1 else rows
        footer_h = 6.2
        footer_y = body_bottom - footer_h
        avail_h = (footer_y - 1.8) - body_top
        gap = 6.0
        gpad_l = 8.0 if show_grid else 0.0
        gpad_r = 5.0 if show_grid else 0.0
        gpad_t = 4.5 if show_grid else 0.0
        gpad_b = 6.0 if show_grid else 0.0
        cell_w = (inner_w - gap * (cols - 1)) / cols
        cell_h = (avail_h - gap * (rows - 1)) / rows
        panel_records = []
        union_layers = []
        seen_union_ids: set[str] = set()
        for idx, pdef in enumerate(eff_panels):
            row, col = idx // cols, idx % cols
            x = inner_x + col * (cell_w + gap)
            y = body_top + row * (cell_h + gap)
            lbl_h = 5.5 if pdef.get("title") else 0.0
            if lbl_h:
                plbl = QgsLayoutItemLabel(layout)
                plbl.setText(str(pdef.get("title")))
                plbl.setTextFormat(_make_text_format(9.2, bold=True, color_hex="#0f172a"))
                plbl.attemptMove(QgsLayoutPoint(x, y, MM))
                plbl.attemptResize(QgsLayoutSize(cell_w, lbl_h, MM))
                layout.addLayoutItem(plbl)
            panel_layers = _resolve_panel_layers(pdef.get("layer_set"))
            try:
                from aery_plugin.gis_guards import ensure_label_halos
                ensure_label_halos(panel_layers)
            except Exception:
                pass
            for lyr in panel_layers:
                if lyr.id() not in seen_union_ids and not _is_basemap_lyr(lyr):
                    union_layers.append(lyr)
                    seen_union_ids.add(lyr.id())
            mx = x + gpad_l
            my = y + lbl_h + gpad_t
            mw = max(20.0, cell_w - gpad_l - gpad_r)
            mh = max(20.0, cell_h - lbl_h - gpad_t - gpad_b)
            map_itm = QgsLayoutItemMap(layout)
            map_itm.attemptMove(QgsLayoutPoint(mx, my, MM))
            map_itm.attemptResize(QgsLayoutSize(mw, mh, MM))
            map_itm.setCrs(proj_crs)
            map_itm.setLayers(panel_layers)
            map_itm.setKeepLayerSet(True)
            map_itm.setFrameEnabled(True)
            map_itm.setFrameStrokeWidth(QgsLayoutMeasurement(0.3, MM))
            rect = _compute_panel_extent(pdef, panel_layers)
            map_itm.zoomToExtent(rect)
            _attach_coord_grid(map_itm)
            layout.addLayoutItem(map_itm)
            panel_records.append((map_itm, panel_layers, mx, my, mw, mh))

        m0, _l0, mx0, my0, mw0, mh0 = panel_records[0]
        mlast, _llast, mxl, myl, mwl, mhl = panel_records[-1]
        if show_north_arrow:
            na_corner = na_pos if na_pos in valid_corners else "top_right"
            _add_north_arrow_overlay(na_corner, mx0, my0, mw0, mh0)
        if show_scalebar:
            sb0 = QgsLayoutItemScaleBar(layout)
            _configure_scale_bar(sb0, m0, min(48.0, mw0 * 0.40))
            sb0.setBoxContentSpace(1.8)
            _style_overlay_card(sb0)
            sb0.update()
            _place_in_corner(sb0, sb_pos if sb_pos in valid_corners else "bottom_left", mx0, my0, mw0, mh0, inset=3.0)
            layout.addLayoutItem(sb0)
            if len(panel_records) == 2:
                m1, _l1, mx1, my1, mw1, mh1 = panel_records[1]
                sb1 = QgsLayoutItemScaleBar(layout)
                _configure_scale_bar(sb1, m1, min(42.0, mw1 * 0.40))
                sb1.setBoxContentSpace(1.8)
                _style_overlay_card(sb1)
                sb1.update()
                _place_in_corner(sb1, "bottom_left", mx1, my1, mw1, mh1, inset=3.0)
                layout.addLayoutItem(sb1)
        if show_legend and union_layers:
            leg = _build_legend(m0, union_layers, wrap_chars=24, overlay=True)
            leg_target = panel_records[0] if leg_pos in valid_corners else panel_records[-1]
            _place_in_corner(leg, leg_pos if leg_pos in valid_corners else "bottom_right", leg_target[2], leg_target[3], leg_target[4], leg_target[5], inset=3.0)
            layout.addLayoutItem(leg)
        if clean_notes:
            n_target = panel_records[1] if len(panel_records) >= 2 else panel_records[0]
            _add_notes_card(clean_notes, "top_left", n_target[2], n_target[3], n_target[4], n_target[5])

        footer_rule = QgsLayoutItemShape(layout)
        footer_rule.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
        footer_rule.setSymbol(QgsFillSymbol.createSimple({"color": "#cbd5e1", "outline_style": "no"}))
        footer_rule.attemptMove(QgsLayoutPoint(inner_x, footer_y - 1.0, MM))
        footer_rule.attemptResize(QgsLayoutSize(inner_w, 0.25, MM))
        layout.addLayoutItem(footer_rule)

        try:
            scale_str = f"1 : {int(round(m0.scale())):,}"
        except Exception:
            scale_str = "N/A"
        meta_parts = [
            f"Overview Scale: {scale_str}",
            f"CRS: {proj_crs.authid()}",
            f"Source: {str(data_source or '').strip() or 'OpenStreetMap / QGIS'}",
            f"Date: {today_str}",
        ]
        if str(author or "").strip():
            meta_parts.append(f"Prepared by: {str(author).strip()}")
        footer_lbl = QgsLayoutItemLabel(layout)
        footer_lbl.setText("   |   ".join(meta_parts))
        footer_lbl.setTextFormat(_make_text_format(7.0, bold=False, color_hex="#334155"))
        footer_lbl.setVAlign(Qt.AlignmentFlag.AlignVCenter)
        footer_lbl.attemptMove(QgsLayoutPoint(inner_x, footer_y, MM))
        footer_lbl.attemptResize(QgsLayoutSize(inner_w, footer_h, MM))
        layout.addLayoutItem(footer_lbl)

    mgr.addLayout(layout)
    collision_adjustments = []
    furniture = {}
    try:
        from aery_plugin.layout_engine import PixelSizeHold, furniture_check, resolve_overlay_collisions
        collision_adjustments = resolve_overlay_collisions(layout)
        furniture = furniture_check(layout)
    except Exception:
        PixelSizeHold = None
    try:
        from aery_plugin.gis_guards import assess_layout_quality
        layout_qa = assess_layout_quality(layout, auto_clamp_offpage=True)
    except Exception as _qa_exc:
        layout_qa = {"status": "unknown", "warnings": [str(_qa_exc)]}
    if collision_adjustments:
        layout_qa["collision_adjustments"] = collision_adjustments
    if furniture:
        layout_qa["furniture"] = furniture
        _swatchless = furniture.get("legend_layers_without_swatches") or []
        if _swatchless:
            layout_qa.setdefault("warnings", []).append(
                "Legend layers without color swatches (pre-rendered XYZ/WMS/GEE tiles): "
                + ", ".join(str(x) for x in _swatchless)
                + ". Add a styled vector/local raster copy or a manual legend key/note."
            )
    try:
        from aery_plugin.layout_engine import audit_layout_notes_numbers
        num_warns = audit_layout_notes_numbers(notes, list(proj.mapLayers().values()))
        if num_warns:
            layout_qa["numeric_audit_warnings"] = num_warns
            layout_qa.setdefault("warnings", []).extend(num_warns)
    except Exception:
        pass
    exporter = QgsLayoutExporter(layout)
    if PixelSizeHold is not None:
        with PixelSizeHold(proj, 300):
            exported = exporter.exportToPdf(out_file, QgsLayoutExporter.PdfExportSettings())
    else:
        exported = exporter.exportToPdf(out_file, QgsLayoutExporter.PdfExportSettings())
    ok = exported == QgsLayoutExporter.ExportResult.Success
    n_bytes = os.path.getsize(out_file) if ok and os.path.isfile(out_file) else 0
    return {
        "success": ok,
        "output_path": out_file,
        "layout_name": layout_name,
        "bytes": n_bytes,
        "crs": proj_crs.authid(),
        "panel_count": n_panels,
        "layout_style": eff_style,
        "layout_qa": layout_qa,
    }


def save_map_theme(theme_name: str) -> dict:
    """Save the current QGIS 4 map theme (layer visibility + renderer state)."""
    from qgis.core import QgsLayerTreeModel, QgsMapThemeCollection, QgsProject

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    mgr = proj.mapThemeCollection()
    theme_name = str(theme_name or "").strip()
    if not theme_name:
        raise ValueError("theme_name is required.")

    model = QgsLayerTreeModel(root)
    rec = QgsMapThemeCollection.createThemeFromCurrentState(root, model)
    if mgr.hasMapTheme(theme_name):
        mgr.update(theme_name, rec)
    else:
        mgr.insert(theme_name, rec)

    if proj.fileName():
        proj.write()
    visible_ids = list(mgr.mapThemeVisibleLayerIds(theme_name))
    result = {
        "saved": theme_name,
        "visible_count": len(visible_ids),
        "themes": sorted(mgr.mapThemes()),
    }
    print(json.dumps(result))
    return result


def load_map_theme(theme_name: str, refresh: bool = True, iface=None) -> dict:
    """Load a previously saved QGIS 4 map theme."""
    from qgis.core import QgsLayerTreeModel, QgsProject

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    mgr = proj.mapThemeCollection()
    theme_name = str(theme_name or "").strip()
    if not mgr.hasMapTheme(theme_name):
        raise ValueError(f"Theme not found: '{theme_name}'. Available: {sorted(mgr.mapThemes())}")

    model = QgsLayerTreeModel(root)
    mgr.applyTheme(theme_name, root, model)

    if proj.fileName():
        proj.write()

    if refresh and iface and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        iface.mapCanvas().refreshAllLayers()
        iface.mapCanvas().refresh()

    visible_ids = list(mgr.mapThemeVisibleLayerIds(theme_name))
    result = {
        "loaded": theme_name,
        "records": len(visible_ids),
        "visible_count": len(visible_ids),
    }
    print(json.dumps(result))
    return result


def _build_leaflet_html(layer_files: list, basemap: str = "osm",
                        include_search: bool = False, title: str = None,
                        bbox=None) -> str:
    """Build a self-contained, file://-safe Leaflet.js HTML web map."""
    import html as _html

    _is_rect = hasattr(bbox, "center") and hasattr(bbox, "yMinimum")
    if _is_rect and not bbox.isEmpty():
        center = [float(bbox.center().y()), float(bbox.center().x())]
        bounds = [
            [float(bbox.yMinimum()), float(bbox.xMinimum())],
            [float(bbox.yMaximum()), float(bbox.xMaximum())],
        ]
    else:
        center, bounds = [0.0, 0.0], None

    basemap_specs = {
        "osm": (
            "Esri World Street Map",
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
            'Tiles &copy; Esri, HERE, Garmin, &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        ),
        "satellite": (
            "Esri Satellite",
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
            "Tiles &copy; Esri",
        ),
        "topo": (
            "OpenTopoMap",
            "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
            '&copy; <a href="https://opentopomap.org">OpenTopoMap</a>',
        ),
        "stamen_toner": (
            "Esri Light Gray Canvas",
            "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
            "Tiles &copy; Esri, HERE, Garmin, &copy; OpenStreetMap contributors",
        ),
    }

    safe_title = _html.escape(title or "QGIS Web Map")
    js_scripts = []
    for lf in layer_files:
        js_f = lf.get("js_file")
        if js_f:
            js_scripts.append(f'<script src="{_html.escape(js_f)}"></script>')
    script_tags = "\n".join(js_scripts)

    search_block = ""
    if include_search:
        search_block = (
            '<div id="search">'
            '<input id="q" placeholder="Search location...">'
            '<button onclick="doSearch()">Go</button></div>\n'
            '<script>\nfunction doSearch(){'
            'var q=document.getElementById("q").value;'
            'fetch("https://nominatim.openstreetmap.org/search?format=json&q="+encodeURIComponent(q))'
            '.then(function(r){return r.json();}).then(function(d){if(d&&d[0]){'
            'map.setView([parseFloat(d[0].lat),parseFloat(d[0].lon)],12);'
            'L.marker([parseFloat(d[0].lat),parseFloat(d[0].lon)]).addTo(map);}});}\n</script>'
        )

    all_basemaps = [
        {"id": k, "name": v[0], "url": v[1], "attribution": v[2]}
        for k, v in basemap_specs.items()
    ]
    default_bm = basemap if basemap in basemap_specs else "osm"

    layers_json = json.dumps(layer_files)
    bm_list_json = json.dumps(all_basemaps)
    default_bm_json = json.dumps(default_bm)
    bounds_json = json.dumps(bounds)
    center_json = json.dumps(center)
    layer_count = len(layer_files)

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_title}</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  :root {{ --bg:#0f172a; --panel:rgba(255,255,255,0.95); --border:#e2e8f0; --accent:#19868f; --text:#0f172a; --muted:#64748b; }}
  html, body {{ margin:0; padding:0; height:100%; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; color:var(--text); }}
  #topbar {{ height:50px; background:var(--bg); color:#f8fafc; display:flex; align-items:center; justify-content:space-between; padding:0 16px; box-sizing:border-box; box-shadow:0 2px 8px rgba(0,0,0,0.2); position:relative; z-index:1100; }}
  #topbar .title-wrap {{ display:flex; align-items:center; gap:10px; min-width:0; }}
  #topbar h1 {{ font-size:15px; font-weight:600; margin:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
  #topbar .badge {{ font-size:11px; background:rgba(25,134,143,0.28); color:#99f6e4; border:1px solid rgba(153,246,228,0.3); padding:2px 8px; border-radius:999px; white-space:nowrap; }}
  #topbar .actions {{ display:flex; align-items:center; gap:8px; }}
  .tb-btn {{ font-size:12px; padding:5px 10px; border-radius:6px; border:1px solid rgba(255,255,255,0.2); background:rgba(255,255,255,0.08); color:#f8fafc; cursor:pointer; }}
  .tb-btn:hover {{ background:rgba(25,134,143,0.85); border-color:transparent; }}
  #map {{ height:calc(100vh - 50px); width:100%; background:#e2e8f0; }}
  #search {{ position:absolute; top:62px; left:58px; z-index:1000; display:flex; gap:4px; background:var(--panel); padding:4px; border-radius:8px; box-shadow:0 4px 14px rgba(15,23,42,0.14); border:1px solid var(--border); }}
  #search input {{ padding:5px 8px; width:190px; border:1px solid #cbd5e1; border-radius:5px; font-size:12px; outline:none; }}
  #search button {{ padding:5px 10px; border:none; border-radius:5px; background:var(--accent); color:#fff; cursor:pointer; font-size:12px; font-weight:600; }}
  #panel {{ position:absolute; top:62px; right:14px; z-index:1000; width:272px; max-height:calc(100vh - 108px); display:flex; flex-direction:column; background:var(--panel); backdrop-filter:blur(8px); border:1px solid var(--border); border-radius:10px; box-shadow:0 8px 24px rgba(15,23,42,0.16); overflow:hidden; }}
  #panel.collapsed .panel-body {{ display:none; }}
  .panel-hdr {{ display:flex; align-items:center; justify-content:space-between; padding:10px 12px; background:#f8fafc; border-bottom:1px solid var(--border); font-size:12px; font-weight:700; letter-spacing:0.4px; text-transform:uppercase; color:#334155; cursor:pointer; user-select:none; }}
  .panel-body {{ overflow-y:auto; padding:10px 12px; display:flex; flex-direction:column; gap:10px; }}
  .sec-title {{ font-size:10px; font-weight:700; text-transform:uppercase; letter-spacing:0.6px; color:var(--muted); margin-bottom:4px; }}
  .bm-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:5px; }}
  .bm-btn {{ font-size:11px; padding:5px 6px; border-radius:6px; border:1px solid #cbd5e1; background:#fff; color:#334155; cursor:pointer; text-align:center; }}
  .bm-btn.active {{ background:var(--accent); color:#fff; border-color:var(--accent); font-weight:600; }}
  .lyr-row {{ display:flex; flex-direction:column; gap:3px; padding:6px 0; border-bottom:1px solid #f1f5f9; }}
  .lyr-row:last-child {{ border-bottom:none; }}
  .lyr-top {{ display:flex; align-items:center; justify-content:space-between; gap:6px; font-size:12px; }}
  .lyr-lbl {{ display:flex; align-items:center; gap:6px; cursor:pointer; min-width:0; flex:1; }}
  .lyr-name {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .lyr-cnt {{ font-size:10px; color:var(--muted); background:#f1f5f9; padding:1px 6px; border-radius:999px; flex-shrink:0; }}
  .swatch {{ display:inline-block; width:12px; height:12px; flex-shrink:0; border-radius:3px; border:1.5px solid #334155; }}
  .swatch-raster {{ background:linear-gradient(135deg,#2b83ba,#abdda4,#fdae61,#d7191c); border-color:#475569; }}
  .op-slider {{ width:100%; height:4px; accent-color:var(--accent); cursor:pointer; margin:0; }}
  #coords {{ position:absolute; bottom:24px; left:10px; z-index:999; background:rgba(15,23,42,0.78); color:#f8fafc; font-size:11px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; padding:3px 8px; border-radius:5px; pointer-events:none; }}
  .leaflet-popup-content-wrapper {{ border-radius:8px; box-shadow:0 6px 20px rgba(15,23,42,0.2); }}
</style>
{script_tags}
</head><body>
<div id="topbar">
  <div class="title-wrap"><h1>{safe_title}</h1><span class="badge">{layer_count} layers</span></div>
  <div class="actions"><button class="tb-btn" id="fitBtn" title="Zoom to study area">Zoom to Fit</button><button class="tb-btn" id="togglePanelBtn">Layers</button></div>
</div>
{search_block}
<div id="panel">
  <div class="panel-hdr" id="panelHdr"><span>Layers &amp; Basemap</span><span id="panelChevron">&#9662;</span></div>
  <div class="panel-body">
    <div><div class="sec-title">Basemap</div><div class="bm-grid" id="bmGrid"></div></div>
    <div><div class="sec-title">Map Layers</div><div id="layerList"></div></div>
  </div>
</div>
<div id="coords">Lat: &mdash;, Lon: &mdash;</div>
<div id="map"></div>
<script>
window.__AERY_GEOJSON = window.__AERY_GEOJSON || {{}};
var center = {center_json};
var bounds = {bounds_json};
var basemapSpecs = {bm_list_json};
var defaultBmId = {default_bm_json};
var layerSpecs = {layers_json};

var map = L.map("map", {{ preferCanvas: true }});
// Dedicated panes guarantee clean cartographic stacking regardless of async load order
map.createPane("rasterPane"); map.getPane("rasterPane").style.zIndex = 250;
map.createPane("polyPane");   map.getPane("polyPane").style.zIndex = 350;
map.createPane("linePane");   map.getPane("linePane").style.zIndex = 420;
map.createPane("pointPane");  map.getPane("pointPane").style.zIndex = 480;

function fitStudyArea() {{
  if (bounds) map.fitBounds(bounds, {{ padding: [24, 24] }});
  else map.setView(center, 9);
}}
fitStudyArea();
L.control.scale({{ metric: true, imperial: false, position: "bottomleft" }}).addTo(map);

document.getElementById("fitBtn").onclick = fitStudyArea;
var panelEl = document.getElementById("panel");
function togglePanel() {{
  panelEl.classList.toggle("collapsed");
  document.getElementById("panelChevron").innerHTML = panelEl.classList.contains("collapsed") ? "&#9656;" : "&#9662;";
}}
document.getElementById("panelHdr").onclick = togglePanel;
document.getElementById("togglePanelBtn").onclick = togglePanel;

var coordsEl = document.getElementById("coords");
map.on("mousemove", function(e) {{
  coordsEl.textContent = "Lat: " + e.latlng.lat.toFixed(5) + ", Lon: " + e.latlng.lng.toFixed(5);
}});

var activeBmLayer = null;
var bmGrid = document.getElementById("bmGrid");
function setBasemap(bm) {{
  if (activeBmLayer) map.removeLayer(activeBmLayer);
  activeBmLayer = L.tileLayer(bm.url, {{ attribution: bm.attribution, maxZoom: 20 }});
  activeBmLayer.addTo(map);
  activeBmLayer.bringToBack();
  Array.prototype.forEach.call(bmGrid.children, function(b) {{
    b.classList.toggle("active", b.dataset.id === bm.id);
  }});
}}
basemapSpecs.forEach(function(bm) {{
  var btn = document.createElement("button");
  btn.className = "bm-btn";
  btn.dataset.id = bm.id;
  btn.textContent = bm.name.replace("Esri ", "").replace("World ", "").replace(" Canvas", "");
  btn.onclick = function() {{ setBasemap(bm); }};
  bmGrid.appendChild(btn);
}});
var initBm = basemapSpecs.find(function(b) {{ return b.id === defaultBmId; }}) || basemapSpecs[0];
if (initBm) setBasemap(initBm);

function escapeHtml(val) {{
  return String(val).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}}

function bindAttrs(feature, layer, lyrName) {{
  if (!feature || !feature.properties) return;
  var rows = [];
  var keys = Object.keys(feature.properties);
  for (var i = 0; i < keys.length && rows.length < 10; i++) {{
    var k = keys[i], v = feature.properties[k];
    if (v === null || v === undefined || v === "") continue;
    rows.push("<tr><th style='text-align:left;padding:2px 8px 2px 0;color:#64748b;font-weight:600'>" + escapeHtml(k) + "</th><td style='padding:2px 0'>" + escapeHtml(v) + "</td></tr>");
  }}
  if (rows.length > 0) {{
    layer.bindPopup("<div style='font-size:11px;font-weight:700;color:#0f172a;margin-bottom:4px;border-bottom:1px solid #e2e8f0;padding-bottom:3px'>" + escapeHtml(lyrName) + "</div><table style='font-size:12px;border-collapse:collapse'>" + rows.join("") + "</table>");
  }}
}}

var layerListEl = document.getElementById("layerList");
function registerLayerRow(spec, leafletLayer, initOpacity, isRaster) {{
  var row = document.createElement("div");
  row.className = "lyr-row";
  var top = document.createElement("div");
  top.className = "lyr-top";
  var lbl = document.createElement("label");
  lbl.className = "lyr-lbl";
  var cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = true;
  cb.onchange = function() {{
    if (cb.checked) leafletLayer.addTo(map);
    else map.removeLayer(leafletLayer);
  }};
  var sw = document.createElement("span");
  if (isRaster) {{
    sw.className = "swatch swatch-raster";
  }} else {{
    var st = spec.style || {{}};
    sw.className = "swatch";
    sw.style.borderColor = st.color || "#334155";
    sw.style.background = (st.fillOpacity && st.fillOpacity > 0) ? (st.fillColor || st.color || "#19868f") : "transparent";
  }}
  var nm = document.createElement("span");
  nm.className = "lyr-name";
  nm.title = spec.name;
  nm.textContent = spec.name;
  lbl.appendChild(cb); lbl.appendChild(sw); lbl.appendChild(nm);
  top.appendChild(lbl);
  if (typeof spec.count === "number") {{
    var cnt = document.createElement("span");
    cnt.className = "lyr-cnt";
    cnt.textContent = spec.count.toLocaleString();
    top.appendChild(cnt);
  }}
  row.appendChild(top);
  var slider = document.createElement("input");
  slider.type = "range"; slider.min = "0"; slider.max = "100";
  slider.value = String(Math.round(initOpacity * 100));
  slider.className = "op-slider";
  slider.title = "Opacity";
  slider.oninput = function() {{
    var op = parseInt(slider.value, 10) / 100;
    if (typeof leafletLayer.setOpacity === "function") {{
      leafletLayer.setOpacity(op);
    }} else if (typeof leafletLayer.setStyle === "function") {{
      var st = spec.style || {{}};
      var baseFill = (typeof st.fillOpacity === "number") ? st.fillOpacity : 0.35;
      leafletLayer.setStyle({{ opacity: op, fillOpacity: baseFill * op }});
    }}
  }};
  row.appendChild(slider);
  layerListEl.appendChild(row);
}}

function addGeoJsonLayer(spec, data) {{
  var st = spec.style || {{}};
  var g = (st.geom || "").toLowerCase();
    if (typeof spec.count === "number" && spec.count === 1 && !st.fillTransparent) {{
      var _nl = (spec.name || "").toLowerCase();
      var _isBoundaryLike = /boundary|district|region|aoi|utm|border|extent|study.?area|municipality|mask/.test(_nl);
      if (_isBoundaryLike && (typeof st.fillOpacity === "number" && st.fillOpacity >= 0.8)) {{
        st.fillOpacity = 0.0;
        st.weight = Math.max(2.2, (typeof st.weight === "number") ? st.weight : 2.2);
      }}
    }}
    var baseOp = (typeof st.opacity === "number") ? st.opacity : 0.9;
    var baseFillOp = (typeof st.fillOpacity === "number") ? st.fillOpacity : 0.3;
    var denseLayer = (typeof spec.count === "number" && spec.count > 2500);
    var pane = spec._paneName || (g.indexOf("point") >= 0 ? "pointPane" : (g.indexOf("line") >= 0 ? "linePane" : "polyPane"));
    var lyr = L.geoJSON(data, {{
      pane: pane,
      style: function() {{
        var s = {{
          color: st.color || "#19868f",
          fillColor: st.fillColor || "#19868f",
          opacity: baseOp,
          fillOpacity: baseFillOp,
          weight: (typeof st.weight === "number") ? st.weight : 2
        }};
        if (st.dashArray) s.dashArray = st.dashArray;
        return s;
      }},
      pointToLayer: function(feat, latlng) {{
        return L.circleMarker(latlng, {{
          pane: pane,
          radius: 5.5,
          color: st.color || "#0f172a",
          fillColor: st.fillColor || st.color || "#19868f",
          opacity: baseOp,
          fillOpacity: Math.max(0.7, baseFillOp),
          weight: 1.5
        }});
      }},
      onEachFeature: function(feat, layer) {{
        bindAttrs(feat, layer, spec.name);
        if (!denseLayer) {{
          layer.on("mouseover", function() {{ if (layer.setStyle && g.indexOf("point") < 0) layer.setStyle({{ weight: ((typeof st.weight === "number") ? st.weight : 2) + 1.5 }}); }});
          layer.on("mouseout", function() {{ lyr.resetStyle(layer); }});
        }}
      }}
    }});
    lyr.addTo(map);
    registerLayerRow(spec, lyr, baseOp, false);
}}

// Create one dedicated pane per layer matching QGIS stacking order (index 0 = bottom, last = top)
for (var pi = 0; pi < layerSpecs.length; pi++) {{
  var _pName = "aeryLayerPane_" + pi;
  map.createPane(_pName);
  map.getPane(_pName).style.zIndex = 220 + (pi * 5);
  layerSpecs[pi]._paneName = _pName;
}}

for (var i = 0; i < layerSpecs.length; i++) {{
  (function(spec) {{
    var kind = spec.kind || (spec.file && spec.file.endsWith(".geojson") ? "geojson" : "");
    var pane = spec._paneName || "rasterPane";
    if (kind === "geojson") {{
      if (window.__AERY_GEOJSON[spec.file]) {{
        addGeoJsonLayer(spec, window.__AERY_GEOJSON[spec.file]);
      }} else {{
        fetch(spec.file).then(function(r) {{ return r.json(); }}).then(function(d) {{
          addGeoJsonLayer(spec, d);
        }}).catch(function(err) {{ console.warn("Failed to load", spec.file, err); }});
      }}
    }} else if (kind === "xyz" && spec.tile_url) {{
      var op = (typeof spec.opacity === "number") ? spec.opacity : 0.85;
      var xyz = L.tileLayer(spec.tile_url, {{ opacity: op, maxZoom: 20, pane: pane }});
      xyz.addTo(map);
      registerLayerRow(spec, xyz, op, true);
    }} else if (kind === "png" && spec.file) {{
      var b = spec.bounds || bounds;
      if (b) {{
        var rop = (typeof spec.opacity === "number") ? spec.opacity : 0.85;
        var imgOv = L.imageOverlay(spec.file, b, {{ opacity: rop, pane: pane }});
        imgOv.addTo(map);
        registerLayerRow(spec, imgOv, rop, true);
      }}
    }} else if (kind === "tif" && spec.file) {{
      console.warn("Skipping non-browser raster GeoTIFF:", spec.file);
    }}
  }})(layerSpecs[i]);
}}
</script></body></html>"""


def list_map_themes() -> dict:
    """List all saved map themes in the current QGIS project.

    Returns:
        Dict with list of theme names.
    """
    from qgis.core import QgsProject

    proj = QgsProject.instance()
    mgr = proj.mapThemeCollection()
    themes = sorted(mgr.mapThemes())
    result = {"themes": themes, "count": len(themes)}
    print(json.dumps(result))
    return result


def refresh_canvas(iface=None) -> dict:
    """Refresh the QGIS map canvas and all layers.

    Call after set_layer_style, set visibility toggles, layer removals,
    or any operation that changes the visual state.

    Args:
        iface: QGIS iface object (auto-injected by executor).

    Returns:
        Dict with refresh status.
    """
    if iface:
        iface.mapCanvas().refreshAllLayers()
        iface.mapCanvas().refresh()
    result = {"refreshed": True}
    print(json.dumps(result))
    return result


# Tool definitions for registration in tools.py
GEOSPATIAL_TOOLS = [
    {
        "name": "export_webmap",
        "description": (
            "Export the current QGIS project as an interactive web map using Leaflet.js. "
            "Serializes visible vector layers as GeoJSON and raster tiles as GeoTIFF, "
            "then builds a self-contained index.html with Leaflet.js. "
            "Output: index.html + data/ directory."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "output_dir": {"type": "string", "description": "Full path to output directory (created if missing)"},
                "basemap": {"type": "string", "enum": ["osm", "satellite", "topo", "stamen_toner", "none"],
                            "description": "Basemap (default: osm)"},
                "extent": {"type": "string", "description": "Bbox override 'xmin,xmax,ymin,ymax' in project CRS"},
                "include_search": {"type": "boolean", "description": "Add geocoding search box (default: false)"},
                "title": {"type": "string", "description": "HTML page title (default: project name)"},
            },
            "required": ["output_dir"],
        },
        "execute": export_webmap,
    },
    {
        "name": "publish_geoserver",
        "description": (
            "Publish a vector or raster layer to a GeoServer REST endpoint. "
            "Exports to a temp file, uploads via multipart REST PUT, "
            "creates/updates the datastore and publishes the layer for WFS/WMS access."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "QGIS layer name to publish"},
                "workspace": {"type": "string", "description": "GeoServer workspace name (default: 'default')"},
                "geoserver_url": {"type": "string", "description": "GeoServer base URL"},
                "layer_name": {"type": "string", "description": "GeoServer layer name (default: same as QGIS layer)"},
                "username": {"type": "string", "description": "GeoServer admin username"},
                "password": {"type": "string", "description": "GeoServer admin password"},
                "publish_as": {"type": "string", "enum": ["vector", "raster", "auto"],
                               "description": "'auto' (default), 'vector', or 'raster'"},
            },
            "required": ["layer", "geoserver_url", "username", "password"],
        },
        "execute": publish_geoserver,
    },
    {
        "name": "set_layer_style",
        "description": (
            "Apply visual styles (colormaps, RGB bands, graduated or categorized renderers) "
            "to raster and vector layers without writing raw QGIS Python."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or ID"},
                "style": {"type": "string", "enum": ["singleband", "multiband", "graduated", "categorized", "paletted"],
                          "description": "Style type"},
                "band": {"type": "number", "description": "Band for singleband (default: 1)"},
                "colormap": {"type": "string", "description": "Colormap: viridis, gray, rdylgn, spectral, terrain"},
                "min": {"type": "number", "description": "Min pixel value for stretch (auto-detected if omitted)"},
                "max": {"type": "number", "description": "Max pixel value for stretch (auto-detected if omitted)"},
                "red": {"type": "number", "description": "Red band index for multiband RGB"},
                "green": {"type": "number", "description": "Green band index for multiband RGB"},
                "blue": {"type": "number", "description": "Blue band index for multiband RGB"},
                "column": {"type": "string", "description": "Attribute column for graduated/categorized"},
                "classes": {"type": "number", "description": "Number of class bins for graduated (default: 5)"},
                "method": {"type": "string", "enum": ["jenks", "equal", "quantile", "std"],
                           "description": "Classification method (default: jenks)"},
                "color_ramp": {"type": "string", "description": "Named colour ramp (Reds, Blues, Spectral, Viridis)"},
                "legend_title": {"type": "string", "description": "Legend header text"},
                "legend_expression": {"type": "string", "description": "Rule-based legend entries separated by '|'"},
            },
            "required": ["layer", "style"],
        },
        "execute": set_layer_style,
    },
    {
        "name": "multi_map_layout",
        "description": (
            "Create a QGIS 4 print-layout PDF: single publication map (defaults to 'full_map' with "
            "floating corner cards and slim bottom footer, or 'compact_sidebar' with slimmer framed "
            "sidebar) or multi-panel grid. Directly toggle/position legend, north arrow, scale bar, "
            "notes, grid, sidebar width, legend title, and accent color."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layout_name": {"type": "string", "description": "Name for the new QgsPrintLayout"},
                "output_path": {"type": "string", "description": "Output PDF path (relative to project dir if saved)"},
                "paper_format": {"type": "string", "enum": ["A2", "A3", "A4", "Letter"],
                                 "description": "Default: A3"},
                "orientation": {"type": "string", "enum": ["portrait", "landscape"],
                                "description": "Default: landscape"},
                "grid": {"type": "string", "description": "'rows,cols' e.g. '2,2' (default: auto)"},
                "panels": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "Panel/map title"},
                            "layer_set": {"type": "array", "items": {"type": "string"},
                                          "description": "Layer names to show (omit for currently visible layers)"},
                            "extent": {"type": "string", "description": "Optional 'xmin,ymin,xmax,ymax' (auto-fits layers if omitted)"},
                        },
                    },
                    "description": "Optional list of panels (1 panel = single publication map; 2+ panels = side-by-side overview + inset).",
                },
                "margin_mm": {"type": "number", "description": "Page margin in mm (default: 15)"},
                "subtitle": {"type": "string", "description": "Optional subtitle under the header banner"},
                "data_source": {"type": "string", "description": "Optional data source attribution (e.g. 'OSM, ESA WorldCover')"},
                "author": {"type": "string", "description": "Optional 'Prepared by' credit in metadata block"},
                "show_grid": {"type": "boolean", "description": "Draw WGS84 coordinate grid ticks & labels (default: true)"},
                "layout_style": {"type": "string", "enum": ["full_map", "compact_sidebar"],
                                 "description": "Single-panel layout style: 'full_map' (default, zero wasted space) or 'compact_sidebar'"},
                "sidebar_width_mm": {"type": "number", "description": "Sidebar width in mm for 'compact_sidebar' (clamped 46..72, default: 54)"},
                "show_legend": {"type": "boolean", "description": "Show legend element (default: true)"},
                "show_scalebar": {"type": "boolean", "description": "Show Double Box scale bar (default: true)"},
                "show_north_arrow": {"type": "boolean", "description": "Show SVG north arrow (default: true)"},
                "legend_title": {"type": "string", "description": "Legend title text (default: 'LEGEND')"},
                "legend_position": {"type": "string",
                                    "enum": ["auto", "sidebar", "top_left", "top_right", "bottom_left", "bottom_right"],
                                    "description": "Legend placement ('sidebar' switches to compact_sidebar; default: auto)"},
                "north_arrow_position": {"type": "string",
                                         "enum": ["auto", "sidebar", "top_left", "top_right", "bottom_left", "bottom_right"],
                                         "description": "North arrow placement (default: auto)"},
                "scalebar_position": {"type": "string",
                                      "enum": ["auto", "sidebar", "top_left", "top_right", "bottom_left", "bottom_right"],
                                      "description": "Scale bar placement (default: auto)"},
                "notes": {"type": "string", "description": "Optional multi-line key findings or methodology notes card"},
                "accent_color": {"type": "string", "description": "Hex accent color for header rule and notes title (default: '#19868f')"},
                "title": {"type": "string", "description": "Display title for the map header (alias for layout_name)"},
            },
            "required": ["output_path"],
        },
        "execute": multi_map_layout,
    },
    {
        "name": "save_map_theme",
        "description": (
            "Save the current QGIS map theme (layer visibility + renderer state) under a name. "
            "Restore it later with load_map_theme to backtrack without rerunning code."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "theme_name": {"type": "string", "description": "Name for the saved theme"},
            },
            "required": ["theme_name"],
        },
        "execute": save_map_theme,
    },
    {
        "name": "load_map_theme",
        "description": (
            "Load a previously saved QGIS map theme: sets layer visibility to the saved state. "
            "The fastest way to reset layer visibility without rerunning anything."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "theme_name": {"type": "string", "description": "Name of the theme to restore"},
                "refresh": {"type": "boolean", "description": "Redraw canvas after loading (default: true)"},
            },
            "required": ["theme_name"],
        },
        "execute": load_map_theme,
    },
    {
        "name": "list_map_themes",
        "description": (
            "List all saved map themes in the current QGIS project. "
            "Use before load_map_theme to see available themes."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
        },
        "execute": list_map_themes,
        "execute": list_map_themes,
    },
    {
        "name": "refresh_canvas",
        "description": (
            "Refresh the QGIS map canvas and all layers. "
            "Call after set_layer_style, set visibility toggles, layer removals, "
            "or any operation that changes the visual state."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
        },
        "execute": refresh_canvas,
    },
]
# ---------------------------------------------------------------------------
# Layer helpers (GeoLibre-style convenience helpers)
# ---------------------------------------------------------------------------
iface = None  # Set by plugin at runtime via set_iface()
def set_iface(qgis_iface):
    """Set the global QGIS interface handle."""
    global iface
    iface = qgis_iface
_GEOM_TYPE_MAP = {
    "point": "Point",
    "linestring": "LineString",
    "line": "LineString",
    "polygon": "Polygon",
    "multipoint": "MultiPoint",
    "multilinestring": "MultiLineString",
    "multipolygon": "MultiPolygon",
}
_QGIS_VARIANT_TYPES = {
    "int": "int",
    "integer": "int",
    "double": "double",
    "float": "double",
    "string": "string",
    "bool": "bool",
    "boolean": "bool",
    "date": "date",
    "datetime": "datetime",
}
def create_scratch_layer(
    geom_type: str,
    name: str = "",
    fields: list[tuple] | None = None,
    crs: str = "EPSG:4326",
) -> "QgsVectorLayer":
    """Create an in-memory scratch vector layer and add it to the project.

    Returns:
        The newly created (and project-added) QgsVectorLayer.
    Raises:
        RuntimeError: If the geometry type is invalid.
    """
    from qgis.core import QgsProject, QgsVectorLayer, QgsFields, QgsField
    from PyQt6.QtCore import QVariant
    gt = _GEOM_TYPE_MAP.get(geom_type.lower())
    if gt is None:
        raise RuntimeError(f"Invalid geometry type: {geom_type}")
    layer_name = name or gt.lower()
    layer = QgsVectorLayer(f"{gt}?crs={crs}", layer_name, "memory")
    if not layer.isValid():
        raise RuntimeError(f"Failed to create scratch layer: {gt}")
    prov = layer.dataProvider()
    field_defs = []
    # Always include a 'name' field by default
    if fields is None:
        field_defs.append(QgsField("name", QVariant.String))
    else:
        for fname, ftype in fields:
            qt_type_name = _QGIS_VARIANT_TYPES.get(str(ftype).lower(), "string")
            variant_type = getattr(QVariant, qt_type_name.capitalize(), QVariant.String)
            field_defs.append(QgsField(fname, variant_type))
    prov.addAttributes(field_defs)
    layer.updateFields()
    QgsProject.instance().addMapLayer(layer)
    return layer


def resolve_layer(layer_ref) -> "QgsVectorLayer | None":
    """Resolve a layer reference (object, id, or name) to a layer.
    Returns None if not found.
    """
    from qgis.core import QgsProject
    if layer_ref is None:
        return None
    # Already a layer object
    if hasattr(layer_ref, "id"):
        return layer_ref
    if isinstance(layer_ref, str):
        project = QgsProject.instance()
        # Try layer id first (most reliable)
        layer = project.mapLayer(layer_ref)
        if layer is not None:
            return layer
        # Try by name (layer name is user-visible, ids are internal)
        for lyr in project.mapLayers().values():
            if lyr.name() == layer_ref:
                return lyr
    return None


def _is_remote_source(layer) -> bool:
    """True if the layer's data source is streamed over HTTP/object storage."""
    try:
        src = layer.source() or ""
    except Exception:
        return False
    return any(
        p in src
        for p in ("/vsicurl/", "/vsis3/", "/vsiaz/", "/vsigs/", "/vsioss/")
    ) or src.startswith(("http://", "https://"))


def reproject_layer(layer, crs: str, output_path: str | None = None) -> "QgsVectorLayer | str | None":
    """Reproject a layer to a different CRS.

    Uses native:reprojectlayer for vector layers and gdal:warpreproject for
    raster layers. Remote rasters (/vsicurl/, /vsis3/, /vsiaz/...) get GDAL
    HTTP tuning (timeout/retries) passed to the spawned gdalwarp CLI and a
    cancellable QgsProcessingFeedback, so large warps over the network fail
    fast + retry instead of hanging silently until the executor deadline.

    Args:
        layer: QgsVectorLayer or QgsRasterLayer to reproject.
        crs: Target CRS (e.g. 'EPSG:3857').
        output_path: Output file path. Defaults: vector -> memory:, raster ->
            TEMPORARY_OUTPUT. For very large remote rasters pass a real path
            (GeoTIFF) and constrain the region via the tool's extent guidance.

    Returns:
        Reprojected layer (vector) or output path (raster), or None on failure.
    """
    from qgis.core import QgsProject, QgsProcessingFeedback
    import processing

    remote = _is_remote_source(layer)
    if remote:
        _configure_gdal_vsicurl()

    params: dict = {}
    if layer.type() == 0:  # Vector
        params = {
            "INPUT": layer,
            "TARGET_CRS": crs,
            "OUTPUT": output_path or "memory:",
        }
        result = processing.run("native:reprojectlayer", params, feedback=QgsProcessingFeedback())
        output = result.get("OUTPUT")
        if isinstance(output, str):
            return output
        if hasattr(output, "isValid"):
            QgsProject.instance().addMapLayer(output)
        return output
    elif layer.type() == 1:  # Raster
        params = {
            "INPUT": layer,
            "TARGET_CRS": crs,
            "OUTPUT": output_path or "TEMPORARY_OUTPUT",
        }
        if remote:
            params["EXTRA"] = (
                "--config GDAL_HTTP_TIMEOUT 30 GDAL_HTTP_MAX_RETRY 3 "
                "GDAL_HTTP_RETRY_DELAY 2 GDAL_DISABLE_READDIR_ON_OPEN EMPTY_DIR"
            )
        result = processing.run("gdal:warpreproject", params, feedback=QgsProcessingFeedback())
        output = result.get("OUTPUT")
        if isinstance(output, str):
            return output
        if hasattr(output, "isValid"):
            QgsProject.instance().addMapLayer(output)
        return output
    return None


def get_active_layer() -> "QgsVectorLayer | None":
    """Get the currently active layer from the QGIS interface.
    Returns None if no interface is available or no layer is active.
    """
    if iface is None:
        return None
    try:
        return iface.activeLayer()
    except Exception:
        return None


def load_layer(path: str) -> "QgsVectorLayer | None":
    """Load a vector layer from a file path (GeoJSON, Shapefile, GPKG, etc.).
    Returns the layer if valid, None otherwise.
    """
    from qgis.core import QgsProject, QgsVectorLayer
    layer = QgsVectorLayer(path, os.path.basename(path), "ogr")
    if layer.isValid():
        QgsProject.instance().addMapLayer(layer)
        return layer
    return None
def set_layer_style_simple(
    layer,
    style: str = "single",
    color_or_ramp: str | list = "#ff0000",
    **kwargs,
) -> bool:
    """Apply a simple style to a layer.
    Args:
        layer: QgsVectorLayer or QgsRasterLayer.
        style: "single", "categorized", "graduated", "rule", "heatmap".
        color_or_ramp: Single color hex for "single", or field name(s) for
                       categorized/graduated.
        **kwargs: Additional style parameters (e.g., field, classes, opacity).
    Returns:
        True if styling was applied successfully.
    """
    from qgis.core import (
        QgsFillSymbol,
        QgsLineSymbol,
        QgsMarkerSymbol,
        QgsSingleSymbolRenderer,
        QgsCategorizedSymbolRenderer,
        QgsGraduatedSymbolRenderer,
        QgsRendererCategory,
        QgsStyle,
    )
    try:
        if style == "single":
            if hasattr(layer, "geometryType"):
                gt = layer.geometryType()
                if gt == 0:  # Point
                    symbol = QgsMarkerSymbol.createSimple({"color": color_or_ramp, "size": "3"})
                elif gt == 1:  # Line
                    symbol = QgsLineSymbol.createSimple({"color": color_or_ramp, "width": "1"})
                elif gt == 2:  # Polygon
                    symbol = QgsFillSymbol.createSimple({"color": color_or_ramp, "outline_color": "#000000"})
                else:
                    symbol = QgsFillSymbol.createSimple({"color": color_or_ramp})
            else:
                symbol = QgsFillSymbol.createSimple({"color": color_or_ramp})
            renderer = QgsSingleSymbolRenderer(symbol)
            layer.setRenderer(renderer)
        elif style == "categorized":
            field = kwargs.get("field", "")
            if not field:
                return False
            categories = []
            if isinstance(color_or_ramp, list):
                values = color_or_ramp
            else:
                values = [layer.uniqueValues(layer.fields().lookupField(field))]
            if isinstance(values, list) and len(values) > 0 and isinstance(values[0], list):
                values = values[0]
            symbol = QgsFillSymbol.createSimple({"color": "#ff0000"})
            for i, val in enumerate(values):
                category = QgsRendererCategory(val, symbol, str(val))
                categories.append(category)
            renderer = QgsCategorizedSymbolRenderer(categories, layer.fields().lookupField(field))
            layer.setRenderer(renderer)
        elif style == "graduated":
            field = kwargs.get("field", "")
            classes = kwargs.get("classes", 5)
            if not field:
                return False
            renderer = QgsGraduatedSymbolRenderer.createRenderer(
                layer, field, classes, QgsGraduatedSymbolRenderer.Mode(0),
            )
            layer.setRenderer(renderer)
        layer.triggerRepaint()
        return True
    except Exception:
        return False