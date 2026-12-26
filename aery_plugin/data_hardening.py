"""Universal data loading, smart CSV sniffing, CRS-at-load checks, and OSM ring assembly.

Ports TerraLab AI Agent's data-handling reliability engines:
- Smart CSV sniffer (encoding, delimiter, decimal comma, WKT/XY, projected-CRS guard).
- Universal `load_any_layer` (.csv/.tsv, tile-only .gpkg/.mbtiles, .zip /vsizip/, .dxf, vector/raster).
- CRS-at-load normalization & 5 silent CRS bug warnings.
- OverpassQL auto-repair, bbox tiling, and full OSM multipolygon inner-hole ring assembly.
"""

from __future__ import annotations

import csv
import io
import math
import os
import re
import sqlite3
import tempfile
import zipfile
from typing import Any, Optional

_X_NAMES = ("lon", "lng", "longitude", "long", "x", "easting", "east", "coord_x", "point_x")
_Y_NAMES = ("lat", "latitude", "y", "northing", "north", "coord_y", "point_y")
_WKT_NAMES = ("wkt", "geom", "geometry", "the_geom", "shape_wkt")

_VECTOR_EXTS = frozenset({
    ".gpkg", ".shp", ".geojson", ".json", ".kml", ".kmz",
    ".tab", ".fgb", ".gml", ".parquet", ".geoparquet",
})
_RASTER_EXTS = frozenset({
    ".tif", ".tiff", ".img", ".vrt", ".jp2", ".png", ".jpg", ".jpeg", ".nc", ".asc", ".dem",
})


# ---------------------------------------------------------------------------
# Smart CSV Sniffer & Projected-CRS Guard
# ---------------------------------------------------------------------------

def _read_sample_text(path: str, max_bytes: int = 32768) -> tuple[str, str]:
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes)
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace"), "latin-1"


def _parse_float(raw: str, decimal_comma: bool) -> Optional[float]:
    s = str(raw or "").strip()
    if not s:
        return None
    if decimal_comma:
        # Handle European decimal comma (only if no conflicting dot decimal)
        if "," in s and "." not in s:
            s = s.replace(",", ".")
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def sniff_csv(path: str) -> dict[str, Any]:
    """Inspect a CSV/TSV file and detect encoding, delimiter, decimal comma, and geometry columns."""
    text, encoding = _read_sample_text(path)
    lines = [ln for ln in text.splitlines() if ln.strip()][:26]
    if not lines:
        return {"encoding": encoding, "delimiter": ",", "decimal_comma": False, "headers": []}

    # Pick delimiter yielding most consistent column count > 1
    best_delim = ","
    best_score = -1.0
    for delim in (",", ";", "\t", "|"):
        counts = []
        for ln in lines[:15]:
            try:
                row = next(csv.reader([ln], delimiter=delim))
                counts.append(len(row))
            except Exception:
                continue
        if not counts or max(counts) <= 1:
            continue
        consistent = sum(1 for c in counts if c == counts[0]) / len(counts)
        score = consistent * 10.0 + min(counts[0], 20) * 0.1
        if score > best_score:
            best_score = score
            best_delim = delim

    rows = []
    for row in csv.reader(io.StringIO("\n".join(lines)), delimiter=best_delim):
        if row:
            rows.append(row)
    if not rows:
        return {"encoding": encoding, "delimiter": best_delim, "decimal_comma": False, "headers": []}

    headers = [h.strip() for h in rows[0]]
    lower_map = {h.lower(): h for h in headers}
    data_rows = rows[1:25]

    wkt_field = next((lower_map[n] for n in _WKT_NAMES if n in lower_map), "")
    x_field = next((lower_map[n] for n in _X_NAMES if n in lower_map), "")
    y_field = next((lower_map[n] for n in _Y_NAMES if n in lower_map), "")

    # Detect European decimal comma when delimiter is not ','
    decimal_comma = False
    if best_delim in (";", "\t", "|") and x_field and y_field:
        xi = headers.index(x_field)
        yi = headers.index(y_field)
        comma_hits = 0
        dot_hits = 0
        for row in data_rows:
            for col_i in (xi, yi):
                if col_i >= len(row):
                    continue
                val = row[col_i].strip()
                if re.match(r"^-?\d+,\d+$", val):
                    comma_hits += 1
                elif re.match(r"^-?\d+\.\d+$", val):
                    dot_hits += 1
        if comma_hits > 0 and comma_hits >= dot_hits:
            decimal_comma = True

    sample_xs: list[float] = []
    sample_ys: list[float] = []
    if x_field and y_field:
        xi = headers.index(x_field)
        yi = headers.index(y_field)
        for row in data_rows:
            if xi < len(row) and yi < len(row):
                xv = _parse_float(row[xi], decimal_comma)
                yv = _parse_float(row[yi], decimal_comma)
                if xv is not None and yv is not None:
                    sample_xs.append(xv)
                    sample_ys.append(yv)

    return {
        "encoding": encoding,
        "delimiter": best_delim,
        "decimal_comma": decimal_comma,
        "headers": headers,
        "wkt_field": wkt_field,
        "x_field": x_field,
        "y_field": y_field,
        "sample_xs": sample_xs,
        "sample_ys": sample_ys,
    }


def _find_sidecar_prj_crs(path: str):
    base = os.path.splitext(path)[0]
    for ext in (".prj", ".PRJ"):
        cand = base + ext
        if os.path.isfile(cand):
            try:
                from qgis.core import QgsCoordinateReferenceSystem
                wkt = open(cand, "r", encoding="utf-8", errors="ignore").read().strip()
                if wkt:
                    crs = QgsCoordinateReferenceSystem()
                    crs.createFromWkt(wkt)
                    if crs.isValid():
                        return crs
            except Exception:
                pass
    return None


def load_smart_csv(path: str, layer_name: str = "", crs: str = ""):
    """Load a CSV/TSV into QGIS with delimiter/decimal-comma sniffing and projected-CRS guard."""
    import urllib.parse
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsVectorLayer

    info = sniff_csv(path)
    name = (layer_name or "").strip() or os.path.splitext(os.path.basename(path))[0]
    delim = info["delimiter"]
    dec_comma = info["decimal_comma"]
    wkt_field = info.get("wkt_field", "")
    x_field = info.get("x_field", "")
    y_field = info.get("y_field", "")
    xs = info.get("sample_xs") or []
    ys = info.get("sample_ys") or []
    swapped_note = ""

    # Determine CRS with projected-coordinate guard
    eff_crs = str(crs or "").strip()
    if x_field and y_field and xs and ys:
        looks_projected = any(abs(x) > 180.0 for x in xs) or any(abs(y) > 90.0 for y in ys)
        if not looks_projected and not eff_crs:
            eff_crs = "EPSG:4326"
        elif looks_projected and not eff_crs:
            # Check swapped lat/lon first (X in [-90..90], Y in (90..180])
            if all(abs(x) <= 90.0 for x in xs) and all(90.0 < abs(y) <= 180.0 for y in ys):
                x_field, y_field = y_field, x_field
                xs, ys = ys, xs
                eff_crs = "EPSG:4326"
                swapped_note = "Detected swapped lat/lon columns and swapped X/Y automatically."
            else:
                sidecar = _find_sidecar_prj_crs(path)
                if sidecar is not None:
                    eff_crs = sidecar.authid() or sidecar.toProj()
                else:
                    proj_crs = QgsProject.instance().crs()
                    if proj_crs.isValid() and not proj_crs.isGeographic():
                        eff_crs = proj_crs.authid()
                    else:
                        raise ValueError(
                            f"CSV '{os.path.basename(path)}' contains projected coordinates "
                            f"(sample X={xs[0]:.2f}, Y={ys[0]:.2f}) outside WGS84 [-180..180, -90..90] "
                            f"and has no sidecar .prj file or projected project CRS. "
                            f"Refusing to silently load as EPSG:4326 — pass explicit crs='EPSG:...'."
                        )

    params: dict[str, str] = {
        "encoding": info["encoding"],
        "delimiter": delim,
        "detectTypes": "yes",
    }
    if dec_comma:
        params["decimalPoint"] = ","
    if wkt_field:
        params["wktField"] = wkt_field
    elif x_field and y_field:
        params["xField"] = x_field
        params["yField"] = y_field
    else:
        params["geomType"] = "none"

    if eff_crs:
        crs_obj = QgsCoordinateReferenceSystem(eff_crs)
        if crs_obj.isValid():
            params["crs"] = crs_obj.authid() or eff_crs

    file_url = "file://" + urllib.parse.quote(os.path.abspath(path), safe="/:")
    # QGIS delimitedtext expects literal ';', ',', '|' for delimiter/decimalPoint (NOT %3B/%2C)
    parts = []
    for k, v in params.items():
        if k in ("delimiter", "decimalPoint"):
            esc_v = "\\t" if v == "\t" else v
            parts.append(f"{k}={esc_v}")
        else:
            parts.append(f"{urllib.parse.quote(k)}={urllib.parse.quote(str(v), safe=':')}")
    uri = f"{file_url}?{'&'.join(parts)}"
    lyr = QgsVectorLayer(uri, name, "delimitedtext")
    if not lyr.isValid():
        raise RuntimeError(f"Failed to load CSV '{path}' (delimiter={repr(delim)}, decimal_comma={dec_comma}).")
    if swapped_note:
        lyr.setCustomProperty("aery/csv_note", swapped_note)
    return lyr


# ---------------------------------------------------------------------------
# CRS-at-Load Normalization & Sanity Audit
# ---------------------------------------------------------------------------

def check_loaded_layer_crs(layer) -> list[str]:
    """Normalize custom WKT CRS lacking authid() and return silent CRS warnings."""
    warnings: list[str] = []
    try:
        from qgis.core import QgsRasterLayer
        crs = layer.crs()
        if crs is None or not crs.isValid():
            warnings.append("missing_crs: layer has no valid CRS assigned.")
            return warnings

        # Normalize custom WKT to matching EPSG authid when possible
        if not crs.authid():
            try:
                srsid = crs.findMatchingProj()
                if srsid:
                    from qgis.core import QgsCoordinateReferenceSystem
                    matched = QgsCoordinateReferenceSystem.fromSrsId(srsid)
                    if matched.isValid() and matched.authid():
                        layer.setCrs(matched)
                        crs = matched
            except Exception:
                pass

        ext = layer.extent()
        if ext is None or ext.isEmpty() or not ext.isFinite():
            return warnings
        xmin, ymin, xmax, ymax = ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()

        # Detect un-georeferenced pixel-space raster
        if isinstance(layer, QgsRasterLayer):
            w, h = float(layer.width()), float(layer.height())
            if (
                w > 10 and h > 10
                and abs(xmin) < 1e-6 and abs(ymax) < 1e-6
                and abs(xmax - w) < 1.0 and abs(ymin + h) < 1.0
            ):
                warnings.append("not_georeferenced: raster extent matches raw pixel dimensions.")

        if crs.isGeographic():
            if abs(xmin) > 180.5 or abs(xmax) > 180.5 or abs(ymin) > 90.5 or abs(ymax) > 90.5:
                warnings.append(
                    f"projected_declared_geographic: CRS is {crs.authid() or 'geographic'} "
                    f"but coordinates span [{xmin:.1f}, {ymin:.1f}, {xmax:.1f}, {ymax:.1f}]."
                )
            elif (abs(xmin) <= 90.0 and abs(xmax) <= 90.0) and (abs(ymin) > 90.5 or abs(ymax) > 90.5):
                warnings.append("swapped_axes: geographic X/Y values appear swapped (lat/lon).")
        else:
            if (
                xmin >= -180.5 and xmax <= 180.5
                and ymin >= -90.5 and ymax <= 90.5
                and (xmax - xmin) > 0 and (ymax - ymin) > 0
                and (xmax - xmin) <= 360.0 and (ymax - ymin) <= 180.0
                and (abs(xmax) > 1e-4 or abs(ymax) > 1e-4)
            ):
                # Only warn if the extent is clearly tiny degree-like numbers inside a projected CRS
                if (xmax - xmin) < 10.0 and (ymax - ymin) < 10.0:
                    warnings.append(
                        f"degrees_declared_projected: CRS is {crs.authid() or 'projected'} "
                        f"but extent looks like degrees [{xmin:.4f}, {ymin:.4f}, {xmax:.4f}, {ymax:.4f}]."
                    )
    except Exception:
        pass
    return warnings


# ---------------------------------------------------------------------------
# Universal Smart Loader
# ---------------------------------------------------------------------------

def _is_tile_only_sqlite(path: str, ext: str) -> bool:
    """Return True if a .gpkg or .mbtiles file holds raster tiles only (no vector features)."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if ext == ".mbtiles":
                cur = con.execute("SELECT value FROM metadata WHERE name='format'")
                row = cur.fetchone()
                if row and str(row[0]).lower() in ("png", "jpg", "jpeg", "webp"):
                    return True
                return False
            if ext == ".gpkg":
                rows = con.execute("SELECT data_type FROM gpkg_contents").fetchall()
                types = {str(r[0]).lower() for r in rows}
                return "tiles" in types and "features" not in types
        finally:
            con.close()
    except Exception:
        return False
    return False


def load_any_layer(path: str, layer_name: str = "", crs: str = "") -> dict[str, Any]:
    """Load any supported local vector, raster, CSV, ZIP, DXF, or tile-only GPKG/MBTiles."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsRasterLayer, QgsVectorLayer

    p = str(path or "").strip()
    if not p:
        raise ValueError("Layer path cannot be empty.")
    if not os.path.exists(p) and not p.startswith(("/vsi", "http://", "https://")):
        raise FileNotFoundError(f"File not found: {p}")

    ext = os.path.splitext(p.lower())[1]
    name = (layer_name or "").strip() or os.path.splitext(os.path.basename(p))[0]
    layer = None
    extra_notes: list[str] = []

    if ext in (".csv", ".tsv", ".txt"):
        layer = load_smart_csv(p, layer_name=name, crs=crs)
        csv_note = layer.customProperty("aery/csv_note", "")
        if csv_note:
            extra_notes.append(str(csv_note))
    elif ext in (".gpkg", ".mbtiles") and _is_tile_only_sqlite(p, ext):
        layer = QgsRasterLayer(p, name, "gdal")
    elif ext == ".zip":
        with zipfile.ZipFile(p, "r") as zf:
            members = [m for m in zf.namelist() if not m.endswith("/")]
            shp = next((m for m in members if m.lower().endswith(".shp")), None)
            gpkg = next((m for m in members if m.lower().endswith(".gpkg")), None)
            gj = next((m for m in members if m.lower().endswith((".geojson", ".json"))), None)
            tif = next((m for m in members if m.lower().endswith((".tif", ".tiff"))), None)
            csv_m = next((m for m in members if m.lower().endswith(".csv")), None)
            if shp:
                layer = QgsVectorLayer(f"/vsizip/{p}/{shp}", name, "ogr")
            elif gpkg:
                layer = QgsVectorLayer(f"/vsizip/{p}/{gpkg}", name, "ogr")
            elif gj:
                layer = QgsVectorLayer(f"/vsizip/{p}/{gj}", name, "ogr")
            elif tif:
                layer = QgsRasterLayer(f"/vsizip/{p}/{tif}", name, "gdal")
            elif csv_m:
                out_dir = tempfile.mkdtemp(prefix="aery_zipcsv_")
                zf.extract(csv_m, out_dir)
                layer = load_smart_csv(os.path.join(out_dir, csv_m), layer_name=name, crs=crs)
            else:
                raise ValueError(f"No supported geospatial layer found inside ZIP archive: {p}")
    elif ext == ".dxf":
        layer = QgsVectorLayer(p, name, "ogr")
        if layer.isValid() and (not layer.crs().isValid()):
            proj_crs = QgsProject.instance().crs()
            if proj_crs.isValid() and not proj_crs.isGeographic():
                layer.setCrs(proj_crs)
                extra_notes.append(f"DXF lacked CRS; inherited project CRS {proj_crs.authid()}.")
            else:
                extra_notes.append("DXF lacks CRS; assign CRS explicitly before analysis.")
    elif ext in _VECTOR_EXTS:
        layer = QgsVectorLayer(p, name, "ogr")
    elif ext in _RASTER_EXTS:
        layer = QgsRasterLayer(p, name, "gdal")
    else:
        # Try GDAL then OGR
        rl = QgsRasterLayer(p, name, "gdal")
        layer = rl if rl.isValid() else QgsVectorLayer(p, name, "ogr")

    if layer is None or not layer.isValid():
        raise RuntimeError(f"Failed to load layer from '{p}'")

    if crs and str(crs).strip() and ext not in (".csv", ".tsv", ".txt"):
        c_obj = QgsCoordinateReferenceSystem(str(crs).strip())
        if c_obj.isValid():
            layer.setCrs(c_obj)

    crs_warnings = check_loaded_layer_crs(layer)
    return {
        "layer": layer,
        "type": "vector" if isinstance(layer, QgsVectorLayer) else "raster",
        "crs": layer.crs().authid() if layer.crs() and layer.crs().isValid() else "",
        "crs_warnings": crs_warnings,
        "notes": extra_notes,
    }


# ---------------------------------------------------------------------------
# OSM OverpassQL Repair, Bbox Tiling & Multipolygon Inner-Hole Assembly
# ---------------------------------------------------------------------------

def repair_overpass_query(query: str, bbox_swne: Optional[tuple] = None) -> str:
    """Repair common OverpassQL syntax errors (bare key=val, colon keys, (?i), missing out)."""
    q = str(query or "").strip()
    if not q:
        return q

    # Rewrite Python-style (?i) regex flag to Overpass ,i
    q = re.sub(r'\(\?i\)([^"\]]+)', r"\1,i", q)

    # Quote unquoted colon keys inside [...] e.g. [addr:city=Accra] -> ["addr:city"="Accra"]
    def _quote_colon(match: re.Match) -> str:
        key = match.group(1)
        op = match.group(2)
        val = match.group(3).strip()
        if not val.startswith(('"', "'")):
            val = f'"{val}"'
        return f'["{key}"{op}{val}]'

    q = re.sub(r'\[([a-zA-Z_][a-zA-Z0-9_]*:[a-zA-Z0-9_:]+)\s*(=|!=|~|!~)\s*([^\]]+)\]', _quote_colon, q)

    # Bare filter like "amenity=hospital" -> full Overpass query
    if re.match(r'^[a-zA-Z0-9_:]+(?:=[a-zA-Z0-9_:|*]+)?$', q):
        if "=" in q:
            k, v = q.split("=", 1)
            if v == "*":
                flt = f'["{k}"]'
            elif "|" in v:
                flt = f'["{k}"~"^({v})$"]'
            else:
                flt = f'["{k}"="{v}"]'
        else:
            flt = f'["{q}"]'
        bbox_str = (
            f"({bbox_swne[0]:.6f},{bbox_swne[1]:.6f},{bbox_swne[2]:.6f},{bbox_swne[3]:.6f})"
            if bbox_swne and len(bbox_swne) == 4
            else "({{bbox}})"
        )
        return f"nwr{flt}{bbox_str};\nout body;\n>;\nout skel qt;"

    # Ensure drawable output for way/relation queries
    if re.search(r"\bout\s*;", q) and not re.search(r"\bout\s+geom\b|>\s*;", q):
        q = re.sub(r"\bout\s*;", "out body; >; out skel qt;", q)
    elif "out " not in q:
        q = q.rstrip(";") + ";\nout body;\n>;\nout skel qt;"

    return q


def _shoelace_area(ring: list[tuple[float, float]]) -> float:
    n = len(ring)
    if n < 3:
        return 0.0
    total = 0.0
    for i in range(n - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        total += (x1 * y2) - (x2 * y1)
    return 0.5 * total


def _point_in_ring(pt: tuple[float, float], ring: list[tuple[float, float]]) -> bool:
    px, py = pt
    inside = False
    n = len(ring)
    for i in range(n - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        if (y1 > py) != (y2 > py):
            denom = (y2 - y1)
            if denom != 0.0:
                x_int = (x2 - x1) * (py - y1) / denom + x1
                if px < x_int:
                    inside = not inside
    return inside


def _ring_bbox(ring: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def stitch_closed_rings(
    member_ways: list[list[tuple[float, float]]],
) -> list[list[tuple[float, float]]]:
    """Assemble closed, non-degenerate rings from OSM relation member way segments."""
    rings: list[list[tuple[float, float]]] = []
    open_segs: list[list[tuple[float, float]]] = []
    for seg in member_ways:
        if len(seg) < 2:
            continue
        if len(seg) >= 4 and seg[0] == seg[-1]:
            if abs(_shoelace_area(seg)) >= 1e-12:
                rings.append(list(seg))
        else:
            open_segs.append(list(seg))

    while open_segs:
        cur = open_segs.pop(0)
        changed = True
        while changed and cur[0] != cur[-1]:
            changed = False
            for idx, seg in enumerate(open_segs):
                if cur[-1] == seg[0]:
                    cur.extend(seg[1:])
                    open_segs.pop(idx)
                    changed = True
                    break
                if cur[-1] == seg[-1]:
                    cur.extend(reversed(seg[:-1]))
                    open_segs.pop(idx)
                    changed = True
                    break
                if cur[0] == seg[-1]:
                    cur = seg[:-1] + cur
                    open_segs.pop(idx)
                    changed = True
                    break
                if cur[0] == seg[0]:
                    cur = list(reversed(seg[1:])) + cur
                    open_segs.pop(idx)
                    changed = True
                    break
        if len(cur) >= 4 and cur[0] == cur[-1] and abs(_shoelace_area(cur)) >= 1e-12:
            rings.append(cur)
    return rings


def assemble_multipolygon_rings(
    outer_ways: list[list[tuple[float, float]]],
    inner_ways: Optional[list[list[tuple[float, float]]]] = None,
) -> list[list[list[tuple[float, float]]]]:
    """Assemble OSM multipolygon geometries preserving inner hole rings.

    Returns a list of polygons where each polygon is ``[outer_ring, hole1, hole2, ...]``.
    """
    outers = stitch_closed_rings(outer_ways or [])
    if not outers:
        return []
    inners = stitch_closed_rings(inner_ways or [])
    outer_meta = [
        (abs(_shoelace_area(r)), _ring_bbox(r), r)
        for r in outers
    ]
    # Sort smallest area first so nested holes attach to the tightest enclosing outer ring
    outer_meta.sort(key=lambda t: t[0])
    polygons: list[list[list[tuple[float, float]]]] = [[t[2]] for t in outer_meta]

    for hole in inners:
        pt = hole[0]
        for idx, (_area, (xmin, ymin, xmax, ymax), outer_ring) in enumerate(outer_meta):
            if xmin <= pt[0] <= xmax and ymin <= pt[1] <= ymax:
                if _point_in_ring(pt, outer_ring):
                    polygons[idx].append(hole)
                    break

    return polygons


def split_bbox_tiles(
    west: float,
    south: float,
    east: float,
    north: float,
    max_deg: float = 0.5,
    max_tiles: int = 16,
) -> list[tuple[float, float, float, float]]:
    """Split an oversized WGS84 bbox into a balanced grid of tiles (<= max_tiles)."""
    w_span = max(0.0, east - west)
    h_span = max(0.0, north - south)
    if w_span <= max_deg and h_span <= max_deg:
        return [(west, south, east, north)]
    nx = max(1, math.ceil(w_span / max_deg))
    ny = max(1, math.ceil(h_span / max_deg))
    while nx * ny > max_tiles:
        if nx >= ny and nx > 1:
            nx -= 1
        elif ny > 1:
            ny -= 1
        else:
            break
    dx = w_span / nx
    dy = h_span / ny
    tiles = []
    for ix in range(nx):
        for iy in range(ny):
            tiles.append((
                west + ix * dx,
                south + iy * dy,
                west + (ix + 1) * dx if ix < nx - 1 else east,
                south + (iy + 1) * dy if iy < ny - 1 else north,
            ))
    return tiles
