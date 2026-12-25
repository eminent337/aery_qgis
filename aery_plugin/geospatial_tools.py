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

def sign_planetary_computer_url(url: str, timeout: int = 10) -> str:
    """Sign an unsigned Microsoft Planetary Computer Azure Blob URL via free SAS API.

    Fails open (returns the original ``url``) if the URL is not an unsigned Azure
    Blob URL or if signing fails due to network/HTTP issues.
    """
    if not isinstance(url, str):
        return url
    s = url.strip()
    if not s.startswith(("http://", "https://")) or ".blob.core.windows.net" not in s:
        return url
    low = s.lower()
    if "sig=" in low or "se=" in low:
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
        for feature, cc, covers_center in ranked:
            assets = {}
            for k, v in feature.get("assets", {}).items():
                href = v.get("href")
                if (
                    pc_token
                    and isinstance(href, str)
                    and ".blob.core.windows.net" in href
                    and "sig=" not in href.lower()
                ):
                    sep = "&" if "?" in href else "?"
                    href = f"{href}{sep}{pc_token}"
                assets[k] = {
                    "href": href,
                    "title": v.get("title", k),
                    "type": v.get("type", ""),
                }
            items.append({
                "id": feature.get("id"),
                "datetime": feature.get("properties", {}).get("datetime"),
                "bbox": feature.get("bbox"),
                "cloud_cover": cc,
                "covers_bbox_center": covers_center,
                "assets": assets,
            })

        return {
            "endpoint": endpoint,
            "collection": collection,
            "count": len(items),
            "items": items,
        }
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


def _layer_cartographic_rank(layer) -> int:
    """Return top-to-bottom cartographic stacking tier (0 = top, 5 = bottom).

    Tiers:
      0: Vector points
      1: Vector lines (contours, roads, rivers)
      2: Vector polygons (boundaries, AOIs, footprints)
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
            return 2
        return 2

    if isinstance(layer, QgsRasterLayer):
        prov = (layer.providerType() or "").lower()
        is_gee = "earthengine.googleapis.com" in src_low
        is_titiler = "planetarycomputer.microsoft.com" in src_low or "titiler" in src_low
        basemap_words = (
            "openstreetmap", "google satellite", "google hybrid", "google maps",
            "google terrain", "esri ", "carto", "positron", "dark matter",
            "basemap", "stamen", "opentopomap",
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
    url: str,
    layer_name: str = "Satellite COG",
    iface=None,
    probe: bool = True,
    zoom_to_layer: bool = True,
    background: bool = False,
) -> dict:
    """Load a remote Cloud-Optimized GeoTIFF (COG) directly into the QGIS map canvas.

    Uses GDAL's /vsicurl/ virtual filesystem for tile streaming. When ``background=True``,
    validates the remote COG inside a non-blocking ``QgsTask`` and mounts it on the GUI
    thread upon completion. Default ``background=False`` keeps multi-step pipelines
    (e.g. immediate GDAL clip) race-free.
    """
    from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsProject, QgsRasterLayer, QgsTask

    if url.startswith(("http://", "https://")):
        url = sign_planetary_computer_url(url)
        if probe and not background:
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

    return {
        "success": True,
        "layer_name": layer.name(),
        "layer_id": layer.id(),
        "crs": layer.crs().authid(),
        "zoomed": zoomed,
        "canvas_crs": canvas_crs,
    }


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

def export_webmap(output_dir: str, basemap: str = "osm",
                  extent: str = "", include_search: bool = False,
                  title: str = "", iface=None) -> dict:
    """Export the current QGIS project as an interactive Leaflet.js web map.

    Args:
        output_dir: Full path to output directory (created if missing).
        basemap: 'osm', 'satellite', 'topo', 'stamen_toner', or 'none'.
        extent: Bbox override 'xmin,xmax,ymin,ymax' in project CRS (default: canvas).
        include_search: Add a nominatim geocoding search box.
        title: HTML page title (default: project name).
        iface: QGIS iface object (auto-injected by executor).

    Returns:
        Dict with format, files list, and output_dir.
    """
    from qgis.core import QgsProject, QgsVectorLayer, QgsVectorFileWriter, Qgis

    out_dir = output_dir
    os.makedirs(out_dir, exist_ok=True)
    data_dir = os.path.join(out_dir, "data")
    os.makedirs(data_dir, exist_ok=True)

    project = QgsProject.instance()
    all_layers = list(project.mapLayers().values())
    layer_files = []

    for i, lyr in enumerate(all_layers):
        name = lyr.name().replace(" ", "_").replace("/", "_")
        try:
            if lyr.type() == Qgis.LayerType.Vector:
                export_path = os.path.join(data_dir, f"{name}_{i}.geojson")
                options = QgsVectorLayer.LayerOptions()
                exp = QgsVectorFileWriter(export_path, "UTF-8", lyr.fields(),
                                          lyr.wkbType(), lyr.crs(), options)
                exp.addFeatures(lyr.getFeatures())
                exp = None
                layer_files.append({"name": lyr.name(), "file": f"data/{name}_{i}.geojson",
                                    "count": lyr.featureCount()})
            elif lyr.type() == Qgis.LayerType.Raster:
                src = lyr.source()
                if src and os.path.isfile(src):
                    try:
                        from osgeo import gdal
                        ds = gdal.Open(src)
                        if ds:
                            gdal.Translate(os.path.join(data_dir, f"{name}_{i}.tif"), ds)
                            layer_files.append({"name": lyr.name(), "file": f"data/{name}_{i}.tif",
                                                "bandcount": ds.RasterCount})
                    except ImportError:
                        pass
        except Exception as e:
            print(f"  skip {lyr.name()}: {e}")

    # Parse extent
    bbox = None
    if extent:
        try:
            parts = [float(v) for v in extent.split(",")]
            if len(parts) == 4:
                from qgis.core import QgsRectangle
                bbox = QgsRectangle(parts[0], parts[2], parts[1], parts[3])
        except Exception:
            pass

    if not bbox and iface:
        bbox = iface.mapCanvas().extent()

    html = _build_leaflet_html(layer_files, basemap, include_search, title or None, bbox)
    with open(os.path.join(out_dir, "index.html"), "w") as f:
        f.write(html)

    layer_files.append({"name": "index.html", "file": "index.html", "size": len(html)})
    print(f"Webmap: {len(layer_files)} files to {out_dir}")
    return {"format": "leaflet", "files": layer_files, "output_dir": out_dir}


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


def multi_map_layout(layout_name: str, output_path: str,
                     paper_format: str = "A3", orientation: str = "landscape",
                     grid: str = "", panels: list = None,
                     margin_mm: float = 15, iface=None) -> dict:
    """Create a QGIS 4 print-layout PDF (single map w/ legend+scalebar+north arrow, or multi-panel grid).

    Args:
        layout_name: Name for the new QgsPrintLayout.
        output_path: Output PDF path (relative to project dir if saved).
        paper_format: Paper size (A2, A3, A4, Letter).
        orientation: 'portrait' or 'landscape'.
        grid: 'rows,cols' e.g. '2,2' (default: auto from panel count).
        panels: List of dicts with 'title', 'layer_set', 'extent' ('xmin,ymin,xmax,ymax' or list).
        margin_mm: Page margin in mm (default: 15).
        iface: QGIS iface object (auto-injected by executor).

    Returns:
        Dict with success status, output path, layout metadata, and byte size.
    """
    import math
    import os
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor, QFont
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsLayoutExporter,
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemPage,
        QgsLayoutItemScaleBar,
        QgsLayoutMeasurement,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
        QgsRectangle,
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
    if not os.path.isabs(out_file):
        pf = proj.fileName()
        base_dir = os.path.dirname(pf) if pf else os.getcwd()
        out_file = os.path.abspath(os.path.join(base_dir, out_file))
    parent_dir = os.path.dirname(out_file)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    # Remove any existing layout with the same name (QGIS 4 returns a Python list)
    for existing in list(mgr.printLayouts()):
        if existing.name() == layout_name:
            mgr.removeLayout(existing)

    layout = QgsPrintLayout(proj)
    layout.initializeDefaults()
    layout.setName(layout_name)
    page = layout.pageCollection().page(0)
    page.setPageSize(
        paper_format,
        QgsLayoutItemPage.Orientation.Landscape
        if str(orientation).strip().lower() == "landscape"
        else QgsLayoutItemPage.Orientation.Portrait,
    )
    page_w = float(page.pageSize().width())
    page_h = float(page.pageSize().height())
    margin = max(6.0, float(margin_mm or 15.0))

    # Build ordered map of layers in layer-tree order (top -> bottom)
    tree_layers = [l for l in root.layerOrder() if l is not None and l.isValid()]
    if not tree_layers:
        tree_layers = [l for l in proj.mapLayers().values() if l.isValid()]
    visible_layers = []
    for lyr in tree_layers:
        node = root.findLayer(lyr.id())
        if node is None or node.isVisible():
            visible_layers.append(lyr)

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
        return picked if picked else list(visible_layers)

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

        union_rect = QgsRectangle()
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
            if union_rect.isEmpty():
                union_rect = QgsRectangle(ext)
            else:
                union_rect.combineExtentWith(ext)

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

    eff_panels = list(panels) if panels else [{"title": layout_name, "layer_set": []}]
    n_panels = len(eff_panels)

    # Top title banner
    title_h = 12.0
    title_lbl = QgsLayoutItemLabel(layout)
    title_lbl.setText(eff_panels[0].get("title") or layout_name if n_panels == 1 else layout_name)
    title_lbl.setFont(QFont("Sans Serif", 14, QFont.Weight.Bold))
    title_lbl.attemptMove(QgsLayoutPoint(margin, margin - 4.0, MM))
    title_lbl.attemptResize(QgsLayoutSize(page_w - 2 * margin, title_h, MM))
    layout.addLayoutItem(title_lbl)

    body_top = margin + title_h - 1.0
    body_h = page_h - body_top - margin

    if n_panels == 1:
        pdef = eff_panels[0]
        sidebar_w = min(64.0, max(50.0, page_w * 0.22))
        gap = 6.0
        map_w = page_w - 2 * margin - sidebar_w - gap
        map_h = body_h

        panel_layers = _resolve_panel_layers(pdef.get("layer_set"))
        map_itm = QgsLayoutItemMap(layout)
        map_itm.attemptMove(QgsLayoutPoint(margin, body_top, MM))
        map_itm.attemptResize(QgsLayoutSize(map_w, map_h, MM))
        map_itm.setCrs(proj_crs)
        map_itm.setLayers(panel_layers)
        map_itm.setKeepLayerSet(True)
        map_itm.setFrameEnabled(True)
        map_itm.setFrameStrokeWidth(QgsLayoutMeasurement(0.3, MM))
        rect = _compute_panel_extent(pdef, panel_layers)
        map_itm.zoomToExtent(rect)
        layout.addLayoutItem(map_itm)

        sb_x = margin + map_w + gap
        # North Arrow
        north_lbl = QgsLayoutItemLabel(layout)
        north_lbl.setText("N\n▲")
        north_lbl.setFont(QFont("Sans Serif", 16, QFont.Weight.Bold))
        north_lbl.setHAlign(Qt.AlignmentFlag.AlignHCenter)
        north_lbl.setVAlign(Qt.AlignmentFlag.AlignVCenter)
        north_lbl.attemptMove(QgsLayoutPoint(sb_x, body_top, MM))
        north_lbl.attemptResize(QgsLayoutSize(sidebar_w, 16.0, MM))
        layout.addLayoutItem(north_lbl)

        # Legend linked to map item
        leg = QgsLayoutItemLegend(layout)
        leg.setTitle("Legend")
        leg.setLinkedMap(map_itm)
        leg.setLegendFilterByMapEnabled(False)
        leg.setAutoUpdateModel(True)
        try:
            leg.setResizeToContents(True)
        except Exception:
            pass
        leg.attemptMove(QgsLayoutPoint(sb_x, body_top + 18.0, MM))
        leg.attemptResize(QgsLayoutSize(sidebar_w, max(40.0, map_h - 46.0), MM))
        layout.addLayoutItem(leg)

        # Scale Bar
        sb = QgsLayoutItemScaleBar(layout)
        sb.setLinkedMap(map_itm)
        sb.setStyle("Single Box")
        sb.setNumberOfSegments(2)
        sb.setNumberOfSegmentsLeft(0)
        sb.applyDefaultSize()
        sb.attemptMove(QgsLayoutPoint(sb_x, body_top + map_h - 22.0, MM))
        layout.addLayoutItem(sb)

        # CRS caption
        crs_lbl = QgsLayoutItemLabel(layout)
        crs_lbl.setText(f"CRS: {proj_crs.authid()}")
        crs_lbl.setFont(QFont("Sans Serif", 8))
        crs_lbl.attemptMove(QgsLayoutPoint(sb_x, body_top + map_h - 6.0, MM))
        crs_lbl.attemptResize(QgsLayoutSize(sidebar_w, 6.0, MM))
        layout.addLayoutItem(crs_lbl)
    else:
        if grid == "auto" or not grid:
            cols = math.ceil(math.sqrt(n_panels))
            rows = math.ceil(n_panels / cols)
        else:
            parts = [int(p.strip()) for p in str(grid).split(",") if p.strip()]
            rows = parts[0] if parts else math.ceil(math.sqrt(n_panels))
            cols = parts[1] if len(parts) > 1 else rows
        gap = 8.0
        usable_w = page_w - 2 * margin
        cell_w = (usable_w - gap * (cols - 1)) / cols
        cell_h = (body_h - gap * (rows - 1)) / rows
        for idx, pdef in enumerate(eff_panels):
            row, col = idx // cols, idx % cols
            x = margin + col * (cell_w + gap)
            y = body_top + row * (cell_h + gap)
            lbl_h = 6.0 if pdef.get("title") else 0.0
            if lbl_h:
                plbl = QgsLayoutItemLabel(layout)
                plbl.setText(str(pdef.get("title")))
                plbl.setFont(QFont("Sans Serif", 10, QFont.Weight.Bold))
                plbl.attemptMove(QgsLayoutPoint(x, y, MM))
                plbl.attemptResize(QgsLayoutSize(cell_w, lbl_h, MM))
                layout.addLayoutItem(plbl)
            panel_layers = _resolve_panel_layers(pdef.get("layer_set"))
            map_itm = QgsLayoutItemMap(layout)
            map_itm.attemptMove(QgsLayoutPoint(x, y + lbl_h, MM))
            map_itm.attemptResize(QgsLayoutSize(cell_w, cell_h - lbl_h, MM))
            map_itm.setCrs(proj_crs)
            map_itm.setLayers(panel_layers)
            map_itm.setKeepLayerSet(True)
            map_itm.setFrameEnabled(True)
            rect = _compute_panel_extent(pdef, panel_layers)
            map_itm.zoomToExtent(rect)
            layout.addLayoutItem(map_itm)
            if idx == 0:
                sb = QgsLayoutItemScaleBar(layout)
                sb.setLinkedMap(map_itm)
                sb.setStyle("Single Box")
                sb.setNumberOfSegments(2)
                sb.applyDefaultSize()
                sb.attemptMove(QgsLayoutPoint(x + 2.0, y + cell_h - 10.0, MM))
                layout.addLayoutItem(sb)

    mgr.addLayout(layout)
    exporter = QgsLayoutExporter(layout)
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
    }


def save_map_theme(theme_name: str) -> dict:
    """Save the current QGIS map theme (layer visibility + renderer state).

    Args:
        theme_name: Name for the saved theme.

    Returns:
        Dict with saved theme name and all available themes.
    """
    from qgis.core import QgsProject, QgsMapThemeCollection

    proj = QgsProject.instance()
    mgr = proj.mapThemeCollection()
    theme_name = theme_name.strip()

    layer_records = [
        QgsMapThemeCollection.MapThemeLayerRecord(l)
        for l in proj.mapLayers().values() if l.isValid()
    ]

    try:
        mgr.addMapTheme(theme_name, layer_records)
    except Exception:
        pass

    proj.write()
    result = {"saved": theme_name, "themes": sorted(mgr.mapThemes())}
    print(json.dumps(result))
    return result


def load_map_theme(theme_name: str, refresh: bool = True, iface=None) -> dict:
    """Load a previously saved QGIS map theme.

    Args:
        theme_name: Name of the theme to restore.
        refresh: Redraw canvas after loading (default: True).
        iface: QGIS iface object (auto-injected by executor).

    Returns:
        Dict with loaded theme name and record count.
    """
    from qgis.core import QgsProject

    proj = QgsProject.instance()
    mgr = proj.mapThemeCollection()

    records = mgr.mapThemeRecords(theme_name)
    if not records:
        raise ValueError(f"Theme not found: {sorted(mgr.mapThemes())}")

    root = proj.layerTreeRoot()
    for rec in records:
        lyr = rec.layer()
        if lyr:
            node = root.findLayer(lyr.id())
            if node is not None:
                node.setItemVisibilityChecked(bool(rec.isVisible()))

    proj.write()

    if refresh and iface:
        iface.mapCanvas().refreshAllLayers()
        iface.mapCanvas().refresh()

    result = {"loaded": theme_name, "records": len(records)}
    print(json.dumps(result))
    return result


def _build_leaflet_html(layer_files: list, basemap: str = "osm",
                        include_search: bool = False, title: str = None,
                        bbox=None) -> str:
    """Build a self-contained Leaflet.js HTML string from layer file references."""
    _is_rect = hasattr(bbox, "center") and hasattr(bbox, "yMinimum")
    if _is_rect:
        center = [bbox.center().y(), bbox.center().x()]
        bounds = [[bbox.yMinimum(), bbox.xMinimum()], [bbox.yMaximum(), bbox.xMaximum()]]
    else:
        center, bounds = [0, 0], None

    basemap_urls = {
        "osm": "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
        "satellite": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "topo": "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
        "stamen_toner": "https://stamen-tiles-{s}.a.ssl.fastly.net/toner/{z}/{x}/{y}.png",
        "none": None,
    }
    bm_url = basemap_urls.get(basemap)
    bm_attr = (
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
        if basemap == "osm"
        else '&copy; Esri'
        if basemap == "satellite"
        else ""
    )

    layer_js = []
    for lf in layer_files:
        f = lf.get("file", "")
        if f.endswith(".geojson"):
            layer_js.append(f'fetch("{f}").then(r=>r.json()).then(data=>L.geoJSON(data,{{}}).addTo(map))')
        elif f.endswith(".tif") or f.endswith(".tiff"):
            layer_js.append(f'L.imageOverlay("{f}", bounds).addTo(map)')

    search_block = ""
    if include_search:
        search_block = (
            '<div id="search" style="position:absolute;top:10px;left:60px;z-index:1000;">'
            '<input id="q" placeholder="Search location..." style="padding:4px 8px;width:200px;">'
            '<button onclick="doSearch()">Go</button></div>\n'
            '<script>\nfunction doSearch(){'
            'var q=document.getElementById("q").value;'
            'fetch("https://nominatim.openstreetmap.org/search?format=json&q="+encodeURIComponent(q))'
            '.then(r=>r.json()).then(d=>{if(d[0]){'
            'map.setView([d[0].lat,d[0].lon],12);'
            'L.marker([d[0].lat,d[0].lon]).addTo(map);}})}\n</script>'
        )

    bounds_js = f"var bounds={json.dumps(bounds)};" if bounds else ""
    center_js = f"var center={json.dumps(center)};"
    tile_js = f'L.tileLayer("{bm_url}", {{attribution: "{bm_attr}"}}).addTo(map);' if bm_url else ""
    layer_js_str = "\n    ".join(layer_js)

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title or "QGIS Web Map"}</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>#map{{height:600px;}}</style>
</head><body>
<h1>{title or "QGIS Web Map"}</h1>
{search_block}
<div id="map"></div>
<script>
{center_js}
{bounds_js}
var map = L.map('map');
{"map.fitBounds(bounds);" if bounds else "map.setView(center, 8);"}
{tile_js}
{layer_js_str}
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
            "Create a QGIS 4 print-layout PDF: single publication map (with title, legend, scale bar, "
            "and north arrow) or multi-panel grid. Auto-fits visible/specified layers in the project CRS "
            "and auto-transforms EPSG:4326 extents to projected CRS."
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
                    "description": "Optional list of panels (1 panel = full map w/ legend, scale bar & north arrow).",
                },
                "margin_mm": {"type": "number", "description": "Page margin in mm (default: 15)"},
            },
            "required": ["layout_name", "output_path"],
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