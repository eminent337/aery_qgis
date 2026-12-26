"""Pure-Python + NumPy + GDAL hydrology engine (zero GRASS/SAGA dependency).

Implements Wave 2 Tool 3: `analyze_hydrology(action, dem_layer, ...)`
- Barnes Priority-Flood depression filling (heapq + deque + nextafter epsilon slope).
- Vectorized D8 steepest-descent flow direction, slope, and topological flow accumulation.
- Topographic Wetness Index (TWI).
- Reverse-BFS upstream watershed delineation with pour-point flow-acc snapping.
- Strahler stream ordering & connected stream polyline extraction.
"""

from __future__ import annotations

import collections
import heapq
import math
import os
import tempfile
from typing import Any, Optional

import numpy as np

_D8_OFFSETS = (
    (-1, -1, math.sqrt(2.0)),
    (-1, 0, 1.0),
    (-1, 1, math.sqrt(2.0)),
    (0, -1, 1.0),
    (0, 1, 1.0),
    (1, -1, math.sqrt(2.0)),
    (1, 0, 1.0),
    (1, 1, math.sqrt(2.0)),
)


def _find_raster(name_or_id: str):
    from qgis.core import QgsProject, QgsRasterLayer
    proj = QgsProject.instance()
    q = str(name_or_id or "").strip()
    lyr = proj.mapLayer(q) or next(iter(proj.mapLayersByName(q)), None)
    if lyr is None:
        ql = q.lower()
        lyr = next((l for l in proj.mapLayers().values() if isinstance(l, QgsRasterLayer) and l.name().lower() == ql), None)
    if not isinstance(lyr, QgsRasterLayer):
        raise ValueError(f"Raster DEM layer '{name_or_id}' not found.")
    return lyr


def _read_dem_array(dem_layer) -> dict[str, Any]:
    from osgeo import gdal
    src = str(dem_layer.source() or "").strip()
    ds = gdal.Open(src, gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError(f"GDAL could not open DEM '{src}'.")
    band = ds.GetRasterBand(1)
    arr = band.ReadAsArray().astype(np.float64)
    gt = ds.GetGeoTransform()
    proj_wkt = ds.GetProjection()
    nd = band.GetNoDataValue()
    ds = None

    nodata_mask = ~np.isfinite(arr)
    if nd is not None and math.isfinite(float(nd)):
        nodata_mask |= (arr == float(nd))

    rows, cols = arr.shape
    dx = abs(float(gt[1])) if gt[1] != 0 else 1.0
    dy = abs(float(gt[5])) if gt[5] != 0 else 1.0
    crs = dem_layer.crs()
    if crs is not None and crs.isValid() and crs.isGeographic():
        mid_lat = float(gt[3]) + 0.5 * rows * float(gt[5])
        dx_m = dx * 111320.0 * max(0.05, math.cos(math.radians(mid_lat)))
        dy_m = dy * 111320.0
    else:
        dx_m, dy_m = dx, dy

    return {
        "dem": arr,
        "nodata_mask": nodata_mask,
        "gt": gt,
        "proj_wkt": proj_wkt,
        "dx_m": dx_m,
        "dy_m": dy_m,
        "cell_size_m": math.sqrt(dx_m * dy_m),
        "crs": crs,
    }


def _write_geotiff(path: str, arr: np.ndarray, gt: tuple, proj_wkt: str, nodata: float = -9999.0) -> str:
    from osgeo import gdal
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    rows, cols = arr.shape
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(
        path,
        cols,
        rows,
        1,
        gdal.GDT_Float32,
        options=["COMPRESS=DEFLATE", "TILED=YES"],
    )
    ds.SetGeoTransform(gt)
    if proj_wkt:
        ds.SetProjection(proj_wkt)
    b = ds.GetRasterBand(1)
    b.SetNoDataValue(float(nodata))
    b.WriteArray(arr.astype(np.float32))
    b.FlushCache()
    ds = None
    return path


def priority_flood_fill(dem: np.ndarray, nodata_mask: np.ndarray) -> np.ndarray:
    """Barnes Priority-Flood depression filling with epsilon gradient for flat drainage."""
    rows, cols = dem.shape
    filled = dem.copy()
    closed = nodata_mask.copy()
    heap: list[tuple[float, int, int]] = []
    pit_q: collections.deque[tuple[int, int]] = collections.deque()

    # Seed valid boundary cells (and cells adjacent to NoData)
    for r in range(rows):
        for c in range(cols):
            if closed[r, c]:
                continue
            is_edge = (r == 0 or r == rows - 1 or c == 0 or c == cols - 1)
            if not is_edge:
                for dr, dc, _ in _D8_OFFSETS:
                    if nodata_mask[r + dr, c + dc]:
                        is_edge = True
                        break
            if is_edge:
                heapq.heappush(heap, (float(filled[r, c]), r, c))
                closed[r, c] = True

    while heap or pit_q:
        if pit_q:
            r, c = pit_q.popleft()
            cur_z = float(filled[r, c])
        else:
            cur_z, r, c = heapq.heappop(heap)

        for dr, dc, _ in _D8_OFFSETS:
            nr, nc = r + dr, c + dc
            if nr < 0 or nr >= rows or nc < 0 or nc >= cols or closed[nr, nc]:
                continue
            closed[nr, nc] = True
            nz = float(filled[nr, nc])
            if nz <= cur_z:
                # Tiny strictly-increasing epsilon ensures D8 always drains out of flats
                filled[nr, nc] = float(np.nextafter(cur_z, np.inf))
                pit_q.append((nr, nc))
            else:
                heapq.heappush(heap, (nz, nr, nc))
    return filled


def compute_d8_flow(
    filled: np.ndarray,
    nodata_mask: np.ndarray,
    dx_m: float,
    dy_m: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute D8 steepest-descent downstream index, slope tan(beta), and flow accumulation."""
    rows, cols = filled.shape
    n = rows * cols
    downstream = np.full(n, -1, dtype=np.int32)
    max_slope = np.zeros((rows, cols), dtype=np.float64)

    for dr, dc, _ in _D8_OFFSETS:
        dist = math.hypot(dr * dy_m, dc * dx_m)
        r0_s = max(0, -dr)
        r1_s = rows - max(0, dr)
        c0_s = max(0, -dc)
        c1_s = cols - max(0, dc)
        r0_n = r0_s + dr
        r1_n = r1_s + dr
        c0_n = c0_s + dc
        c1_n = c1_s + dc

        src_z = filled[r0_s:r1_s, c0_s:c1_s]
        nbr_z = filled[r0_n:r1_n, c0_n:c1_n]
        valid = (~nodata_mask[r0_s:r1_s, c0_s:c1_s]) & (~nodata_mask[r0_n:r1_n, c0_n:c1_n])
        drop = np.where(valid, (src_z - nbr_z) / dist, -1.0)
        better = drop > max_slope[r0_s:r1_s, c0_s:c1_s]
        if np.any(better):
            max_slope[r0_s:r1_s, c0_s:c1_s][better] = drop[better]
            rr, cc = np.where(better)
            src_idx = (rr + r0_s) * cols + (cc + c0_s)
            dst_idx = (rr + r0_n) * cols + (cc + c0_n)
            downstream[src_idx] = dst_idx

    # Kahn topological accumulation (in-degree wavefront)
    valid_flat = ~nodata_mask.ravel()
    in_deg = np.zeros(n, dtype=np.int32)
    targets = downstream[downstream >= 0]
    if targets.size > 0:
        in_deg += np.bincount(targets, minlength=n).astype(np.int32)

    acc = np.where(valid_flat, 1, 0).astype(np.int32)
    q = collections.deque(int(i) for i in np.where((in_deg == 0) & valid_flat)[0])
    while q:
        u = q.popleft()
        v = int(downstream[u])
        if v >= 0:
            acc[v] += acc[u]
            in_deg[v] -= 1
            if in_deg[v] == 0:
                q.append(v)

    return downstream, max_slope, acc.reshape((rows, cols))


def compute_twi(
    flow_acc: np.ndarray,
    slope_tan: np.ndarray,
    cell_size_m: float,
    nodata_mask: np.ndarray,
) -> np.ndarray:
    """Compute Topographic Wetness Index ln((a) / max(tan_beta, 0.001))."""
    sca = np.maximum(flow_acc.astype(np.float64), 1.0) * max(cell_size_m, 1.0)
    sb = np.maximum(slope_tan, 0.001)
    twi = np.log(sca / sb)
    return np.where(nodata_mask, -9999.0, twi)


def trace_upstream_basin(
    downstream: np.ndarray,
    shape: tuple[int, int],
    pour_row: int,
    pour_col: int,
) -> np.ndarray:
    """Collect all cells draining into ``(pour_row, pour_col)`` via reverse BFS."""
    rows, cols = shape
    n = rows * cols
    rev: list[list[int]] = [[] for _ in range(n)]
    for u, v in enumerate(downstream):
        if v >= 0:
            rev[int(v)].append(u)
    seed = pour_row * cols + pour_col
    mask = np.zeros(n, dtype=np.uint8)
    mask[seed] = 1
    q = collections.deque([seed])
    while q:
        cur = q.popleft()
        for up in rev[cur]:
            if not mask[up]:
                mask[up] = 1
                q.append(up)
    return mask.reshape((rows, cols))


def _cell_center_xy(row: int, col: int, gt: tuple) -> tuple[float, float]:
    return (
        float(gt[0]) + (col + 0.5) * float(gt[1]) + (row + 0.5) * float(gt[2]),
        float(gt[3]) + (col + 0.5) * float(gt[4]) + (row + 0.5) * float(gt[5]),
    )


def _xy_to_cell(x: float, y: float, gt: tuple, shape: tuple[int, int]) -> tuple[int, int]:
    col = int(math.floor((x - float(gt[0])) / float(gt[1])))
    row = int(math.floor((y - float(gt[3])) / float(gt[5])))
    row = max(0, min(shape[0] - 1, row))
    col = max(0, min(shape[1] - 1, col))
    return row, col


def extract_strahler_streams(
    downstream: np.ndarray,
    flow_acc: np.ndarray,
    threshold: int,
    gt: tuple,
    dx_m: float,
    dy_m: float,
) -> list[dict[str, Any]]:
    """Compute Strahler stream orders and trace stream polylines above ``threshold``."""
    rows, cols = flow_acc.shape
    n = rows * cols
    is_stream = (flow_acc >= max(1, int(threshold))).ravel()
    stream_idxs = np.where(is_stream)[0]
    if stream_idxs.size == 0:
        return []

    up_stream: dict[int, list[int]] = {int(i): [] for i in stream_idxs}
    in_deg: dict[int, int] = {int(i): 0 for i in stream_idxs}
    for u in stream_idxs:
        ui = int(u)
        v = int(downstream[ui])
        if v >= 0 and is_stream[v]:
            up_stream[v].append(ui)
            in_deg[v] += 1

    # Topological Strahler order computation
    order: dict[int, int] = {}
    q = collections.deque([u for u, d in in_deg.items() if d == 0])
    while q:
        u = q.popleft()
        ups = up_stream[u]
        if not ups:
            order[u] = 1
        else:
            up_orders = [order.get(p, 1) for p in ups]
            mx = max(up_orders)
            order[u] = mx + 1 if up_orders.count(mx) >= 2 else mx
        v = int(downstream[u])
        if v >= 0 and v in in_deg:
            in_deg[v] -= 1
            if in_deg[v] == 0:
                q.append(v)

    # Trace segments starting at headwaters (0 upstream) or downstream of junctions (>=2 upstream)
    acc_flat = flow_acc.ravel()
    cell_area_km2 = (dx_m * dy_m) / 1e6
    starts = [u for u, ups in up_stream.items() if len(ups) == 0]
    for u, ups in up_stream.items():
        if len(ups) >= 2:
            v = int(downstream[u])
            if v >= 0 and v in up_stream:
                starts.append(u)

    segments: list[dict[str, Any]] = []
    seen_edges: set[tuple[int, int]] = set()
    for s in starts:
        cur = s
        seg_order = order.get(s, 1)
        coords = [_cell_center_xy(cur // cols, cur % cols, gt)]
        length_m = 0.0
        while True:
            nxt = int(downstream[cur])
            if nxt < 0 or not is_stream[nxt] or (cur, nxt) in seen_edges:
                break
            seen_edges.add((cur, nxt))
            r1, c1 = divmod(cur, cols)
            r2, c2 = divmod(nxt, cols)
            length_m += math.hypot((r2 - r1) * dy_m, (c2 - c1) * dx_m)
            coords.append(_cell_center_xy(r2, c2, gt))
            if len(up_stream.get(nxt, ())) >= 2:
                break
            cur = nxt
        if len(coords) >= 2:
            segments.append({
                "strahler": int(seg_order),
                "upstream_cells": int(acc_flat[cur]),
                "upstream_km2": round(float(acc_flat[cur]) * cell_area_km2, 4),
                "length_m": round(length_m, 1),
                "coords": coords,
            })
    return segments


def analyze_hydrology(
    action: str,
    dem_layer: str,
    pour_lon: Optional[float] = None,
    pour_lat: Optional[float] = None,
    pour_layer: str = "",
    snap_cells: int = 5,
    min_cells: int = 25,
    min_area_km2: Optional[float] = None,
    output_dir: str = "",
    iface=None,
) -> dict[str, Any]:
    """Pure-Python hydrology suite: fill_and_flow, delineate_watershed, extract_streams."""
    from PyQt6.QtCore import QMetaType
    from osgeo import gdal, ogr, osr
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    rl = _find_raster(dem_layer)
    info = _read_dem_array(rl)
    dem, nd_mask, gt, proj_wkt = info["dem"], info["nodata_mask"], info["gt"], info["proj_wkt"]
    dx_m, dy_m, cell_m, dem_crs = info["dx_m"], info["dy_m"], info["cell_size_m"], info["crs"]

    filled = priority_flood_fill(dem, nd_mask)
    downstream, slope_tan, flow_acc = compute_d8_flow(filled, nd_mask, dx_m, dy_m)
    twi = compute_twi(flow_acc, slope_tan, cell_m, nd_mask)

    out_root = str(output_dir or "").strip()
    if not out_root:
        out_root = os.path.join(os.path.dirname(proj.fileName()), "outputs") if proj.fileName() else tempfile.gettempdir()
    os.makedirs(out_root, exist_ok=True)
    act = str(action or "").strip().lower()

    if act == "fill_and_flow":
        filled_out = _write_geotiff(os.path.join(out_root, "hydro_filled_dem.tif"), np.where(nd_mask, -9999.0, filled), gt, proj_wkt)
        acc_out = _write_geotiff(os.path.join(out_root, "hydro_flow_acc.tif"), np.where(nd_mask, -9999.0, flow_acc.astype(np.float32)), gt, proj_wkt)
        twi_out = _write_geotiff(os.path.join(out_root, "hydro_twi.tif"), twi, gt, proj_wkt)
        for pth, nm, cmap in (
            (filled_out, f"{rl.name()} Filled DEM", "terrain"),
            (acc_out, f"{rl.name()} Flow Accumulation", "viridis"),
            (twi_out, f"{rl.name()} TWI", "blues"),
        ):
            nl = QgsRasterLayer(pth, nm, "gdal")
            if nl.isValid():
                proj.addMapLayer(nl)
                try:
                    apply_pro_layer_style(nm, mode="pseudocolor", colormap=cmap)
                except Exception:
                    pass
        auto_order_layers(iface=iface)
        valid_twi = twi[~nd_mask]
        return {
            "success": True,
            "action": act,
            "filled_dem": filled_out,
            "flow_acc": acc_out,
            "twi": twi_out,
            "max_flow_acc_cells": int(flow_acc.max()),
            "twi_mean": round(float(valid_twi.mean()), 3) if valid_twi.size else None,
        }

    if act == "delineate_watershed":
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        px, py = None, None
        if pour_layer:
            pl = proj.mapLayer(pour_layer) or next(iter(proj.mapLayersByName(pour_layer)), None)
            if isinstance(pl, QgsVectorLayer):
                feat = next(pl.getFeatures(), None)
                if feat is not None and not feat.geometry().isEmpty():
                    pt = feat.geometry().centroid().asPoint()
                    if pl.crs().isValid() and dem_crs.isValid() and pl.crs() != dem_crs:
                        pt = QgsCoordinateTransform(pl.crs(), dem_crs, proj.transformContext()).transform(pt)
                    px, py = float(pt.x()), float(pt.y())
        elif pour_lon is not None and pour_lat is not None:
            pt = QgsPointXY(float(pour_lon), float(pour_lat))
            if dem_crs.isValid() and dem_crs != wgs84:
                pt = QgsCoordinateTransform(wgs84, dem_crs, proj.transformContext()).transform(pt)
            px, py = float(pt.x()), float(pt.y())
        else:
            # Default to cell with maximum flow accumulation
            mr, mc = np.unravel_index(int(np.argmax(flow_acc)), flow_acc.shape)
            px, py = _cell_center_xy(int(mr), int(mc), gt)

        pr, pc = _xy_to_cell(px, py, gt, dem.shape)
        sc = max(0, int(snap_cells or 0))
        if sc > 0:
            r0, r1 = max(0, pr - sc), min(dem.shape[0], pr + sc + 1)
            c0, c1 = max(0, pc - sc), min(dem.shape[1], pc + sc + 1)
            win = flow_acc[r0:r1, c0:c1]
            dr, dc = np.unravel_index(int(np.argmax(win)), win.shape)
            pr, pc = r0 + int(dr), c0 + int(dc)

        basin_mask = trace_upstream_basin(downstream, dem.shape, pr, pc)
        n_cells = int(basin_mask.sum())
        area_km2 = round(n_cells * dx_m * dy_m / 1e6, 4)

        # Polygonize mask in memory via GDAL -> OGR GeoJSON
        mem_drv = gdal.GetDriverByName("MEM")
        mds = mem_drv.Create("", dem.shape[1], dem.shape[0], 1, gdal.GDT_Byte)
        mds.SetGeoTransform(gt)
        if proj_wkt:
            mds.SetProjection(proj_wkt)
        mb = mds.GetRasterBand(1)
        mb.WriteArray(basin_mask)

        shp_path = os.path.join(out_root, f"watershed_{pr}_{pc}.gpkg")
        ogr_drv = ogr.GetDriverByName("GPKG")
        if os.path.exists(shp_path):
            ogr_drv.DeleteDataSource(shp_path)
        ods = ogr_drv.CreateDataSource(shp_path)
        srs = osr.SpatialReference()
        if proj_wkt:
            srs.ImportFromWkt(proj_wkt)
        olyr = ods.CreateLayer("watershed", srs=srs, geom_type=ogr.wkbPolygon)
        olyr.CreateField(ogr.FieldDefn("basin", ogr.OFTInteger))
        gdal.Polygonize(mb, mb, olyr, 0, [])
        ods = None
        mds = None

        wl = QgsVectorLayer(shp_path, f"{rl.name()} Watershed", "ogr")
        if wl.isValid():
            proj.addMapLayer(wl)
            try:
                apply_pro_layer_style(wl.name(), outline_only=True, outline_color="#2563eb", outline_width=1.0)
            except Exception:
                pass
        auto_order_layers(iface=iface)
        snap_x, snap_y = _cell_center_xy(pr, pc, gt)
        return {
            "success": True,
            "action": act,
            "layer_name": wl.name() if wl.isValid() else "",
            "output_path": shp_path,
            "pour_cell": [pr, pc],
            "pour_xy": [round(snap_x, 4), round(snap_y, 4)],
            "cells": n_cells,
            "area_km2": area_km2,
        }

    if act == "extract_streams":
        if min_area_km2 is not None and float(min_area_km2) > 0:
            thresh = max(2, int(round((float(min_area_km2) * 1e6) / max(dx_m * dy_m, 1.0))))
        else:
            thresh = max(2, int(min_cells or 25))
        segs = extract_strahler_streams(downstream, flow_acc, thresh, gt, dx_m, dy_m)
        auth = dem_crs.authid() if dem_crs.isValid() else "EPSG:4326"
        sl = QgsVectorLayer(f"LineString?crs={auth}", f"{rl.name()} Streams", "memory")
        sp = sl.dataProvider()
        sp.addAttributes([
            QgsField("strahler_order", QMetaType.Type.Int),
            QgsField("upstream_cells", QMetaType.Type.Int),
            QgsField("upstream_km2", QMetaType.Type.Double),
            QgsField("length_m", QMetaType.Type.Double),
        ])
        sl.updateFields()
        feats = []
        for s in segs:
            f = QgsFeature(sl.fields())
            f.setAttribute("strahler_order", s["strahler"])
            f.setAttribute("upstream_cells", s["upstream_cells"])
            f.setAttribute("upstream_km2", s["upstream_km2"])
            f.setAttribute("length_m", s["length_m"])
            f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in s["coords"]]))
            feats.append(f)
        if feats:
            sp.addFeatures(feats)
            sl.updateExtents()
        proj.addMapLayer(sl)
        try:
            apply_pro_layer_style(sl.name(), mode="categorized", field="strahler_order")
        except Exception:
            pass
        auto_order_layers(iface=iface)
        max_ord = max((s["strahler"] for s in segs), default=0)
        return {
            "success": True,
            "action": act,
            "layer_name": sl.name(),
            "threshold_cells": thresh,
            "segment_count": len(segs),
            "max_strahler_order": max_ord,
            "total_length_km": round(sum(s["length_m"] for s in segs) / 1000.0, 3),
        }

    raise ValueError(f"Unknown analyze_hydrology action '{action}'. Use: fill_and_flow, delineate_watershed, extract_streams.")
