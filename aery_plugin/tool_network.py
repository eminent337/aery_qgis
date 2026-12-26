"""Road-network isochrones (Dijkstra), OSRM routing, and bilinear DEM elevation profiles.

Implements Wave 2 Tool 4: `analyze_network_access(action, ...)`
"""

from __future__ import annotations

import collections
import heapq
import json
import math
import os
import tempfile
import urllib.request
from typing import Any, Optional

_SPEED_KMH = {
    "driving": 35.0,
    "walking": 4.8,
    "cycling": 15.0,
}

_USER_AGENT = "AeryQGIS/2.0 (desktop geospatial assistant)"


def _auto_utm_epsg(lon: float, lat: float) -> str:
    zone = max(1, min(60, int(math.floor((lon + 180.0) / 6.0)) + 1))
    return f"EPSG:{32600 + zone if lat >= 0 else 32700 + zone}"


def _find_layer(name: str, geom_filter: Optional[str] = None):
    from qgis.core import Qgis, QgsProject, QgsVectorLayer
    proj = QgsProject.instance()
    q = str(name or "").strip()
    if q:
        hit = proj.mapLayer(q) or next(iter(proj.mapLayersByName(q)), None)
        if hit is None:
            ql = q.lower()
            hit = next((l for l in proj.mapLayers().values() if l.name().lower() == ql), None)
        return hit
    if geom_filter == "line":
        for l in proj.mapLayers().values():
            if isinstance(l, QgsVectorLayer) and l.geometryType() == Qgis.GeometryType.Line:
                if any(k in l.name().lower() for k in ("road", "street", "highway", "network")):
                    return l
        return next(
            (l for l in proj.mapLayers().values() if isinstance(l, QgsVectorLayer) and l.geometryType() == Qgis.GeometryType.Line),
            None,
        )
    return None


def _build_python_graph(roads_utm) -> tuple[dict[tuple[int, int], int], list[tuple[float, float]], list[list[tuple[int, float]]]]:
    """Build an undirected metric graph snapping endpoints to 0.5 m tolerance."""
    node_map: dict[tuple[int, int], int] = {}
    coords: list[tuple[float, float]] = []
    adj: list[list[tuple[int, float]]] = []

    def _get_node(x: float, y: float) -> int:
        key = (int(round(x * 2.0)), int(round(y * 2.0)))
        idx = node_map.get(key)
        if idx is None:
            idx = len(coords)
            node_map[key] = idx
            coords.append((x, y))
            adj.append([])
        return idx

    for feat in roads_utm.getFeatures():
        g = feat.geometry()
        if g is None or g.isEmpty():
            continue
        lines = g.asMultiPolyline() if g.isMultipart() else [g.asPolyline()]
        for pts in lines:
            for i in range(len(pts) - 1):
                p0, p1 = pts[i], pts[i + 1]
                d = math.hypot(p1.x() - p0.x(), p1.y() - p0.y())
                if d <= 0.0:
                    continue
                u = _get_node(p0.x(), p0.y())
                v = _get_node(p1.x(), p1.y())
                if u != v:
                    adj[u].append((v, d))
                    adj[v].append((u, d))
    return node_map, coords, adj


def _main_component_nodes(adj: list[list[tuple[int, float]]]) -> set[int]:
    n = len(adj)
    seen = [False] * n
    best: set[int] = set()
    for start in range(n):
        if seen[start]:
            continue
        comp: set[int] = set()
        q = collections.deque([start])
        seen[start] = True
        while q:
            u = q.popleft()
            comp.add(u)
            for v, _ in adj[u]:
                if not seen[v]:
                    seen[v] = True
                    q.append(v)
        if len(comp) > len(best):
            best = comp
    return best


def _dijkstra(adj: list[list[tuple[int, float]]], starts: list[int], max_dist: float) -> dict[int, float]:
    dist: dict[int, float] = {}
    heap: list[tuple[float, int]] = []
    for s in starts:
        dist[s] = 0.0
        heapq.heappush(heap, (0.0, s))
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist.get(u, float("inf")) or d > max_dist:
            continue
        for v, w in adj[u]:
            nd = d + w
            if nd <= max_dist and nd < dist.get(v, float("inf")):
                dist[v] = nd
                heapq.heappush(heap, (nd, v))
    return dist


def _compute_isochrones(
    roads_layer: str = "",
    origins_layer: str = "",
    origin_lon: Optional[float] = None,
    origin_lat: Optional[float] = None,
    intervals_min: Optional[list[float]] = None,
    distances_m: Optional[list[float]] = None,
    travel_mode: str = "driving",
    snap_m: float = 500.0,
    iface=None,
) -> dict[str, Any]:
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
        QgsVectorLayer,
    )
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    roads = _find_layer(roads_layer, geom_filter="line")
    if not isinstance(roads, QgsVectorLayer):
        raise ValueError("Road network line layer not found.")

    # Choose local UTM CRS from road layer centroid
    r_ext = roads.extent()
    r_crs = roads.crs()
    center_ll = r_ext.center()
    if r_crs.isValid() and r_crs != wgs84:
        center_ll = QgsCoordinateTransform(r_crs, wgs84, proj.transformContext()).transform(center_ll)
    utm_auth = r_crs.authid() if (r_crs.isValid() and not r_crs.isGeographic() and r_crs.authid() != "EPSG:3857") else _auto_utm_epsg(center_ll.x(), center_ll.y())
    utm_crs = QgsCoordinateReferenceSystem(utm_auth)

    # Reproject roads into an in-memory UTM layer
    xf_r = QgsCoordinateTransform(r_crs, utm_crs, proj.transformContext()) if r_crs != utm_crs else None
    roads_utm = QgsVectorLayer(f"MultiLineString?crs={utm_auth}", "_tmp_roads_utm", "memory")
    rp = roads_utm.dataProvider()
    rfeats = []
    for f in roads.getFeatures():
        g = QgsGeometry(f.geometry())
        if g.isEmpty():
            continue
        if xf_r is not None:
            g.transform(xf_r)
        nf = QgsFeature()
        nf.setGeometry(g)
        rfeats.append(nf)
    rp.addFeatures(rfeats)
    roads_utm.updateExtents()

    _node_map, coords, adj = _build_python_graph(roads_utm)
    if not coords:
        raise ValueError(f"Road layer '{roads.name()}' contains no connected line segments.")
    main_comp = _main_component_nodes(adj)

    # Resolve origins in UTM
    origin_pts: list[tuple[float, float]] = []
    if origins_layer:
        ol = _find_layer(origins_layer)
        if not isinstance(ol, QgsVectorLayer):
            raise ValueError(f"Origins layer '{origins_layer}' not found.")
        xf_o = QgsCoordinateTransform(ol.crs(), utm_crs, proj.transformContext()) if ol.crs() != utm_crs else None
        for f in ol.getFeatures():
            g = f.geometry()
            if g is None or g.isEmpty():
                continue
            pt = g.centroid().asPoint()
            if xf_o is not None:
                pt = xf_o.transform(pt)
            origin_pts.append((pt.x(), pt.y()))
    elif origin_lon is not None and origin_lat is not None:
        pt = QgsPointXY(float(origin_lon), float(origin_lat))
        if utm_crs != wgs84:
            pt = QgsCoordinateTransform(wgs84, utm_crs, proj.transformContext()).transform(pt)
        origin_pts.append((pt.x(), pt.y()))
    else:
        c = roads_utm.extent().center()
        origin_pts.append((c.x(), c.y()))

    # Snap origins to nearest node in main connected component
    starts: list[int] = []
    for ox, oy in origin_pts:
        best_n = min(main_comp, key=lambda idx: (coords[idx][0] - ox) ** 2 + (coords[idx][1] - oy) ** 2)
        d = math.hypot(coords[best_n][0] - ox, coords[best_n][1] - oy)
        if d <= max(float(snap_m or 500.0), 100.0) or not starts:
            starts.append(best_n)

    mode = str(travel_mode or "driving").strip().lower()
    speed_kmh = _SPEED_KMH.get(mode, 35.0)
    speed_m_per_min = (speed_kmh * 1000.0) / 60.0

    if distances_m:
        pairs = [(float(d) / speed_m_per_min, float(d)) for d in distances_m if float(d) > 0]
    else:
        mins = intervals_min or [5, 10, 15]
        pairs = [(float(m), float(m) * speed_m_per_min) for m in mins if float(m) > 0]
    pairs.sort(key=lambda p: p[1], reverse=True)  # largest ring first for crisp stacking
    max_d = max(d for _, d in pairs)

    dists = _dijkstra(adj, starts, max_d)

    out_lyr = QgsVectorLayer(f"Polygon?crs={utm_auth}", f"Isochrones ({mode})", "memory")
    op = out_lyr.dataProvider()
    op.addAttributes([
        QgsField("interval_min", QMetaType.Type.Double),
        QgsField("radius_m", QMetaType.Type.Double),
        QgsField("area_km2", QMetaType.Type.Double),
    ])
    out_lyr.updateFields()

    rings_out: list[dict[str, Any]] = []
    feats = []
    for mins_v, dist_v in pairs:
        reach = [coords[nid] for nid, dv in dists.items() if dv <= dist_v]
        if len(reach) < 3:
            pts_geom = [QgsGeometry.fromPointXY(QgsPointXY(x, y)).buffer(max(40.0, dist_v * 0.15), 12) for x, y in reach]
            if not pts_geom:
                continue
            hull = QgsGeometry.unaryUnion(pts_geom)
        else:
            mp = QgsGeometry.fromMultiPointXY([QgsPointXY(x, y) for x, y in reach])
            try:
                hull = mp.concaveHull(0.35, False)
                if hull is None or hull.isEmpty():
                    hull = mp.convexHull()
            except Exception:
                hull = mp.convexHull()
            hull = hull.buffer(min(80.0, max(20.0, dist_v * 0.05)), 8)
        if hull is None or hull.isEmpty():
            continue
        area_km2 = round(float(hull.area()) / 1e6, 4)
        f = QgsFeature(out_lyr.fields())
        f.setAttribute("interval_min", round(mins_v, 2))
        f.setAttribute("radius_m", round(dist_v, 1))
        f.setAttribute("area_km2", area_km2)
        f.setGeometry(hull)
        feats.append(f)
        rings_out.append({"interval_min": round(mins_v, 2), "radius_m": round(dist_v, 1), "area_km2": area_km2})

    op.addFeatures(feats)
    out_lyr.updateExtents()
    proj.addMapLayer(out_lyr)
    try:
        apply_pro_layer_style(out_lyr.name(), mode="graduated", field="interval_min", classes=max(2, len(feats)), opacity=0.45)
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {
        "success": True,
        "action": "isochrone",
        "layer_name": out_lyr.name(),
        "crs": utm_auth,
        "travel_mode": mode,
        "rings": rings_out,
        "reachable_nodes": len(dists),
    }


def _compute_route(
    origin_lon: float,
    origin_lat: float,
    dest_lon: float,
    dest_lat: float,
    travel_mode: str = "driving",
    iface=None,
) -> dict[str, Any]:
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    profile = {"driving": "driving", "walking": "foot", "cycling": "bike"}.get(str(travel_mode).lower(), "driving")
    url = (
        f"https://router.project-osrm.org/route/v1/{profile}/"
        f"{float(origin_lon)},{float(origin_lat)};{float(dest_lon)},{float(dest_lat)}"
        "?overview=full&geometries=geojson"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    routes = (data or {}).get("routes") or []
    if not routes:
        raise RuntimeError(f"OSRM returned no route: {data}")
    r0 = routes[0]
    coords = (r0.get("geometry") or {}).get("coordinates") or []
    dist_km = round(float(r0.get("distance", 0.0)) / 1000.0, 3)
    dur_min = round(float(r0.get("duration", 0.0)) / 60.0, 2)

    vl = QgsVectorLayer("LineString?crs=EPSG:4326", f"Route ({profile})", "memory")
    pr = vl.dataProvider()
    pr.addAttributes([
        QgsField("distance_km", QMetaType.Type.Double),
        QgsField("duration_min", QMetaType.Type.Double),
        QgsField("mode", QMetaType.Type.QString),
    ])
    vl.updateFields()
    f = QgsFeature(vl.fields())
    f.setAttribute("distance_km", dist_km)
    f.setAttribute("duration_min", dur_min)
    f.setAttribute("mode", profile)
    f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(c[0], c[1]) for c in coords]))
    pr.addFeatures([f])
    vl.updateExtents()
    QgsProject.instance().addMapLayer(vl)
    try:
        apply_pro_layer_style(vl.name(), color="#2563eb", outline_width=1.2)
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {
        "success": True,
        "action": "route",
        "layer_name": vl.name(),
        "distance_km": dist_km,
        "duration_min": dur_min,
        "points": len(coords),
    }


def _bilinear_sample(arr, gt: tuple, x: float, y: float) -> Optional[float]:
    rows, cols = arr.shape
    fx = (x - float(gt[0])) / float(gt[1]) - 0.5
    fy = (y - float(gt[3])) / float(gt[5]) - 0.5
    if fx < -0.5 or fy < -0.5 or fx > cols - 0.5 or fy > rows - 0.5:
        return None
    fx = max(0.0, min(cols - 1.001, fx))
    fy = max(0.0, min(rows - 1.001, fy))
    c0, r0 = int(math.floor(fx)), int(math.floor(fy))
    c1, r1 = min(cols - 1, c0 + 1), min(rows - 1, r0 + 1)
    dx, dy = fx - c0, fy - r0
    v00, v10 = float(arr[r0, c0]), float(arr[r0, c1])
    v01, v11 = float(arr[r1, c0]), float(arr[r1, c1])
    if not all(math.isfinite(v) for v in (v00, v10, v01, v11)):
        return None
    return (v00 * (1 - dx) * (1 - dy) + v10 * dx * (1 - dy) + v01 * (1 - dx) * dy + v11 * dx * dy)


def _render_profile_png(dists_m: list[float], elevs: list[float], out_path: str, title: str = "Elevation Profile") -> str:
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen

    w, h = 1000, 360
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor("#ffffff"))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    ml, mr, mt, mb = 68, 28, 44, 48
    pw, ph = w - ml - mr, h - mt - mb
    p.setPen(QColor("#0f172a"))
    f_title = QFont("Sans Serif", 13)
    f_title.setBold(True)
    p.setFont(f_title)
    p.drawText(ml, 28, title)

    max_d = max(dists_m) or 1.0
    lo_e = min(elevs)
    hi_e = max(elevs)
    span_e = max(1.0, hi_e - lo_e)
    lo_p = lo_e - span_e * 0.08
    hi_p = hi_e + span_e * 0.08

    def _px(d: float) -> float:
        return ml + (d / max_d) * pw

    def _py(e: float) -> float:
        return mt + ph - ((e - lo_p) / (hi_p - lo_p)) * ph

    # Gridlines & axes
    p.setFont(QFont("Sans Serif", 8))
    for i in range(5):
        frac = i / 4.0
        yv = mt + ph * (1.0 - frac)
        p.setPen(QPen(QColor("#e2e8f0"), 1))
        p.drawLine(ml, int(yv), ml + pw, int(yv))
        p.setPen(QColor("#475569"))
        p.drawText(6, int(yv) + 4, f"{lo_p + (hi_p - lo_p) * frac:.0f} m")
        xv = ml + pw * frac
        p.drawText(int(xv) - 18, mt + ph + 18, f"{(max_d * frac) / 1000.0:.2f} km")

    # Filled area + profile line
    path = QPainterPath()
    path.moveTo(_px(dists_m[0]), mt + ph)
    for d, e in zip(dists_m, elevs):
        path.lineTo(_px(d), _py(e))
    path.lineTo(_px(dists_m[-1]), mt + ph)
    path.closeSubpath()
    p.fillPath(path, QColor(25, 134, 143, 55))

    line_path = QPainterPath()
    line_path.moveTo(_px(dists_m[0]), _py(elevs[0]))
    for d, e in zip(dists_m[1:], elevs[1:]):
        line_path.lineTo(_px(d), _py(e))
    p.setPen(QPen(QColor("#19868f"), 2.4))
    p.drawPath(line_path)
    p.end()

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def _compute_elevation_profile(
    dem_layer: str,
    line_layer: str = "",
    coords: Optional[list[list[float]]] = None,
    samples: int = 100,
    output_png: str = "",
) -> dict[str, Any]:
    from osgeo import gdal
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )

    proj = QgsProject.instance()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    dem = _find_layer(dem_layer)
    if not isinstance(dem, QgsRasterLayer):
        raise ValueError(f"Raster DEM layer '{dem_layer}' not found.")

    if line_layer:
        ll = _find_layer(line_layer)
        if not isinstance(ll, QgsVectorLayer):
            raise ValueError(f"Line layer '{line_layer}' not found.")
        feat = next(ll.getFeatures(), None)
        if feat is None or feat.geometry().isEmpty():
            raise ValueError(f"Line layer '{line_layer}' has no valid line features.")
        geom = QgsGeometry(feat.geometry())
        line_crs = ll.crs()
    elif coords and len(coords) >= 2:
        geom = QgsGeometry.fromPolylineXY([QgsPointXY(float(c[0]), float(c[1])) for c in coords])
        line_crs = wgs84
    else:
        raise ValueError("Provide line_layer or coords=[[lon, lat], ...] for elevation_profile.")

    # Transform to local UTM for true metric sampling
    ctr = geom.centroid().asPoint()
    ctr_ll = QgsCoordinateTransform(line_crs, wgs84, proj.transformContext()).transform(ctr) if line_crs != wgs84 else ctr
    utm_auth = _auto_utm_epsg(ctr_ll.x(), ctr_ll.y())
    utm_crs = QgsCoordinateReferenceSystem(utm_auth)
    geom_utm = QgsGeometry(geom)
    if line_crs != utm_crs:
        geom_utm.transform(QgsCoordinateTransform(line_crs, utm_crs, proj.transformContext()))

    total_len = float(geom_utm.length())
    n_pts = max(10, min(500, int(samples or 100)))
    ds = gdal.Open(str(dem.source()), gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError(f"Could not open DEM '{dem.source()}'.")
    band = ds.GetRasterBand(1)
    arr = band.ReadAsArray().astype(float)
    nd = band.GetNoDataValue()
    gt = ds.GetGeoTransform()
    ds = None
    if nd is not None:
        arr[arr == float(nd)] = float("nan")

    xf_to_dem = QgsCoordinateTransform(utm_crs, dem.crs(), proj.transformContext()) if utm_crs != dem.crs() else None
    dists_m: list[float] = []
    elevs: list[float] = []
    for i in range(n_pts):
        d = (i / float(n_pts - 1)) * total_len
        pt_g = geom_utm.interpolate(d)
        if pt_g is None or pt_g.isEmpty():
            continue
        pt = pt_g.asPoint()
        if xf_to_dem is not None:
            pt = xf_to_dem.transform(pt)
        z = _bilinear_sample(arr, gt, pt.x(), pt.y())
        if z is not None:
            dists_m.append(d)
            elevs.append(z)
    if len(elevs) < 2:
        raise RuntimeError("Insufficient valid DEM samples along the profile line.")

    ascent = sum(max(0.0, elevs[i] - elevs[i - 1]) for i in range(1, len(elevs)))
    descent = sum(max(0.0, elevs[i - 1] - elevs[i]) for i in range(1, len(elevs)))
    out_p = str(output_png or "").strip() or os.path.join(
        os.path.dirname(proj.fileName()) if proj.fileName() else tempfile.gettempdir(),
        "elevation_profile.png",
    )
    _render_profile_png(dists_m, elevs, out_p, title=f"Elevation Profile — {dem.name()}")
    return {
        "success": True,
        "action": "elevation_profile",
        "output_png": out_p,
        "length_km": round(total_len / 1000.0, 3),
        "samples": len(elevs),
        "min_elev_m": round(min(elevs), 2),
        "max_elev_m": round(max(elevs), 2),
        "total_ascent_m": round(ascent, 2),
        "total_descent_m": round(descent, 2),
    }


def analyze_network_access(
    action: str,
    roads_layer: str = "",
    origins_layer: str = "",
    origin_lon: Optional[float] = None,
    origin_lat: Optional[float] = None,
    dest_lon: Optional[float] = None,
    dest_lat: Optional[float] = None,
    intervals_min: Optional[list[float]] = None,
    distances_m: Optional[list[float]] = None,
    travel_mode: str = "driving",
    snap_m: float = 500.0,
    dem_layer: str = "",
    line_layer: str = "",
    coords: Optional[list[list[float]]] = None,
    samples: int = 100,
    output_png: str = "",
    iface=None,
) -> dict[str, Any]:
    """Dispatch isochrone, route, or elevation_profile analysis."""
    act = str(action or "").strip().lower()
    if act == "isochrone":
        return _compute_isochrones(
            roads_layer=roads_layer,
            origins_layer=origins_layer,
            origin_lon=origin_lon,
            origin_lat=origin_lat,
            intervals_min=intervals_min,
            distances_m=distances_m,
            travel_mode=travel_mode,
            snap_m=snap_m,
            iface=iface,
        )
    if act == "route":
        if None in (origin_lon, origin_lat, dest_lon, dest_lat):
            raise ValueError("route requires origin_lon, origin_lat, dest_lon, dest_lat.")
        return _compute_route(origin_lon, origin_lat, dest_lon, dest_lat, travel_mode=travel_mode, iface=iface)
    if act == "elevation_profile":
        return _compute_elevation_profile(dem_layer=dem_layer, line_layer=line_layer, coords=coords, samples=samples, output_png=output_png)
    raise ValueError(f"Unknown analyze_network_access action '{action}'. Use: isochrone, route, elevation_profile.")
