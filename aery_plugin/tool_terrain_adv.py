"""Advanced terrain relief (LRM, SVF, Openness), anomaly detection, DGGS grids, and parcel splitting.

Implements Wave 2 Tool 6: `analyze_terrain_advanced(action, ...)`
"""

from __future__ import annotations

import math
import os
import tempfile
from typing import Any, Optional

import numpy as np

# ---------------------------------------------------------------------------
# Pure-Python Geohash & Open Location Code (Plus Codes) encoders
# ---------------------------------------------------------------------------

_GH_BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"
_OLC_ALPHA = "23456789CFGHJMPQRVWX"


def geohash_encode(lat: float, lon: float, precision: int = 5) -> str:
    lat_r = [-90.0, 90.0]
    lon_r = [-180.0, 180.0]
    is_lon = True
    bit = 0
    ch = 0
    bits = (16, 8, 4, 2, 1)
    out = []
    while len(out) < precision:
        if is_lon:
            mid = 0.5 * (lon_r[0] + lon_r[1])
            if lon >= mid:
                ch |= bits[bit]
                lon_r[0] = mid
            else:
                lon_r[1] = mid
        else:
            mid = 0.5 * (lat_r[0] + lat_r[1])
            if lat >= mid:
                ch |= bits[bit]
                lat_r[0] = mid
            else:
                lat_r[1] = mid
        is_lon = not is_lon
        bit += 1
        if bit == 5:
            out.append(_GH_BASE32[ch])
            bit = 0
            ch = 0
    return "".join(out)


def geohash_cell_sizes(precision: int) -> tuple[float, float]:
    """Return ``(dlon_deg, dlat_deg)`` for a given geohash length."""
    lon_bits = (precision * 5 + 1) // 2
    lat_bits = (precision * 5) // 2
    return (360.0 / (2 ** lon_bits), 180.0 / (2 ** lat_bits))


def olc_encode(lat: float, lon: float, code_len: int = 8) -> str:
    """Encode WGS84 lat/lon into an Open Location Code (Plus Code, 4/6/8/10 chars)."""
    lat_c = max(-90.0, min(90.0 - 1e-12, lat)) + 90.0
    lon_c = ((lon + 180.0) % 360.0)
    res = [20.0, 1.0, 0.05, 0.0025, 0.000125]
    code = []
    for i in range(min(5, code_len // 2)):
        ld = int(math.floor(lat_c / res[i])) % 20
        nd = int(math.floor(lon_c / res[i])) % 20
        code.append(_OLC_ALPHA[ld])
        code.append(_OLC_ALPHA[nd])
        lat_c -= ld * res[i]
        lon_c -= nd * res[i]
    raw = "".join(code)
    if len(raw) >= 8:
        return raw[:8] + "+" + raw[8:]
    return raw.ljust(8, "0") + "+"


def _auto_utm_epsg(lon: float, lat: float) -> str:
    zone = max(1, min(60, int(math.floor((lon + 180.0) / 6.0)) + 1))
    return f"EPSG:{32600 + zone if lat >= 0 else 32700 + zone}"


def _write_tif(path: str, arr: np.ndarray, gt: tuple, proj_wkt: str, nodata: float = -9999.0) -> str:
    from osgeo import gdal
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    rows, cols = arr.shape
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(path, cols, rows, 1, gdal.GDT_Float32, options=["COMPRESS=DEFLATE", "TILED=YES"])
    ds.SetGeoTransform(gt)
    if proj_wkt:
        ds.SetProjection(proj_wkt)
    b = ds.GetRasterBand(1)
    b.SetNoDataValue(float(nodata))
    b.WriteArray(arr.astype(np.float32))
    b.FlushCache()
    try:
        ds.BuildOverviews("AVERAGE", [2, 4])
    except Exception:
        pass
    ds = None
    return path


def _compute_lrm(dem: np.ndarray, nd_mask: np.ndarray, radius_px: int = 15) -> np.ndarray:
    """Compute Local Relief Model via O(1)/pixel 2D summed-area table."""
    r = max(1, int(radius_px))
    rows, cols = dem.shape
    valid = (~nd_mask).astype(np.float64)
    vals = np.where(nd_mask, 0.0, dem)

    # Zero-padded integral images
    iv = np.zeros((rows + 1, cols + 1), dtype=np.float64)
    ic = np.zeros((rows + 1, cols + 1), dtype=np.float64)
    iv[1:, 1:] = vals.cumsum(axis=0).cumsum(axis=1)
    ic[1:, 1:] = valid.cumsum(axis=0).cumsum(axis=1)

    rr = np.arange(rows)
    cc = np.arange(cols)
    r0 = np.clip(rr - r, 0, rows)
    r1 = np.clip(rr + r + 1, 0, rows)
    c0 = np.clip(cc - r, 0, cols)
    c1 = np.clip(cc + r + 1, 0, cols)

    sum_v = (
        iv[r1[:, None], c1[None, :]]
        - iv[r0[:, None], c1[None, :]]
        - iv[r1[:, None], c0[None, :]]
        + iv[r0[:, None], c0[None, :]]
    )
    sum_c = (
        ic[r1[:, None], c1[None, :]]
        - ic[r0[:, None], c1[None, :]]
        - ic[r1[:, None], c0[None, :]]
        + ic[r0[:, None], c0[None, :]]
    )
    with np.errstate(invalid="ignore", divide="ignore"):
        mean_v = np.where(sum_c > 0, sum_v / sum_c, np.nan)
    return np.where(nd_mask | ~np.isfinite(mean_v), np.nan, dem - mean_v)


def _compute_svf_openness(
    dem: np.ndarray,
    nd_mask: np.ndarray,
    cell_m: float,
    radius_px: int = 10,
    n_azimuths: int = 8,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized multi-azimuth horizon scan producing (SVF, pos_openness, neg_openness)."""
    rows, cols = dem.shape
    max_r = max(2, int(radius_px))
    radii = sorted(set(max(1, int(round(v))) for v in np.geomspace(1.0, float(max_r), num=min(8, max_r))))
    svf_acc = np.zeros((rows, cols), dtype=np.float64)
    pos_acc = np.zeros((rows, cols), dtype=np.float64)
    neg_acc = np.zeros((rows, cols), dtype=np.float64)

    safe_dem = np.where(nd_mask, np.nan, dem)
    for k in range(n_azimuths):
        ang = (2.0 * math.pi * k) / n_azimuths
        dx_dir = math.cos(ang)
        dy_dir = math.sin(ang)
        max_elev = np.full((rows, cols), -math.pi / 2.0, dtype=np.float64)
        min_elev = np.full((rows, cols), math.pi / 2.0, dtype=np.float64)
        for rad in radii:
            dc = int(round(dx_dir * rad))
            dr = int(round(dy_dir * rad))
            if dr == 0 and dc == 0:
                continue
            dist_m = math.hypot(dr, dc) * max(cell_m, 1e-3)
            r0_s, r1_s = max(0, -dr), rows - max(0, dr)
            c0_s, c1_s = max(0, -dc), cols - max(0, dc)
            r0_n, r1_n = r0_s + dr, r1_s + dr
            c0_n, c1_n = c0_s + dc, c1_s + dc
            dz = safe_dem[r0_n:r1_n, c0_n:c1_n] - safe_dem[r0_s:r1_s, c0_s:c1_s]
            with np.errstate(invalid="ignore"):
                elev_ang = np.arctan2(dz, dist_m)
                np.fmax(max_elev[r0_s:r1_s, c0_s:c1_s], elev_ang, out=max_elev[r0_s:r1_s, c0_s:c1_s])
                np.fmin(min_elev[r0_s:r1_s, c0_s:c1_s], elev_ang, out=min_elev[r0_s:r1_s, c0_s:c1_s])

        max_pos = np.maximum(0.0, max_elev)
        svf_acc += 1.0 - np.sin(max_pos)
        pos_acc += (math.pi / 2.0) - max_elev
        neg_acc += (math.pi / 2.0) + min_elev

    svf = np.where(nd_mask, np.nan, np.clip(svf_acc / n_azimuths, 0.0, 1.0))
    pos_open = np.where(nd_mask, np.nan, pos_acc / n_azimuths)
    neg_open = np.where(nd_mask, np.nan, neg_acc / n_azimuths)
    return svf, pos_open, neg_open


def _read_dem(dem_layer: str):
    from osgeo import gdal
    from qgis.core import QgsProject, QgsRasterLayer
    proj = QgsProject.instance()
    rl = proj.mapLayer(dem_layer) or next(iter(proj.mapLayersByName(dem_layer)), None)
    if not isinstance(rl, QgsRasterLayer):
        raise ValueError(f"DEM raster layer '{dem_layer}' not found.")
    ds = gdal.Open(str(rl.source()), gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError(f"GDAL could not open DEM '{rl.source()}'.")
    b = ds.GetRasterBand(1)
    arr = b.ReadAsArray().astype(np.float64)
    gt = ds.GetGeoTransform()
    wkt = ds.GetProjection()
    nd = b.GetNoDataValue()
    ds = None
    nd_mask = ~np.isfinite(arr)
    if nd is not None and math.isfinite(float(nd)):
        nd_mask |= (arr == float(nd))
    dx = abs(float(gt[1])) if gt[1] != 0 else 1.0
    dy = abs(float(gt[5])) if gt[5] != 0 else 1.0
    if rl.crs().isValid() and rl.crs().isGeographic():
        mid_lat = float(gt[3]) + 0.5 * arr.shape[0] * float(gt[5])
        cell_m = math.sqrt((dx * 111320.0 * max(0.05, math.cos(math.radians(mid_lat)))) * (dy * 111320.0))
    else:
        cell_m = math.sqrt(dx * dy)
    return rl, arr, nd_mask, gt, wkt, cell_m


def _relief_suite(
    dem_layer: str,
    products: Optional[list[str]] = None,
    radius_px: int = 10,
    output_dir: str = "",
    iface=None,
) -> dict[str, Any]:
    from osgeo import gdal
    from qgis.core import QgsProject, QgsRasterLayer
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    rl, dem, nd_mask, gt, wkt, cell_m = _read_dem(dem_layer)
    want = [str(p).lower() for p in (products or ["lrm", "svf", "hillshade"])]
    out_root = str(output_dir or "").strip() or (
        os.path.join(os.path.dirname(proj.fileName()), "outputs") if proj.fileName() else tempfile.gettempdir()
    )
    os.makedirs(out_root, exist_ok=True)
    written: dict[str, str] = {}

    if "lrm" in want:
        lrm = _compute_lrm(dem, nd_mask, radius_px=radius_px)
        p = _write_tif(os.path.join(out_root, "relief_lrm.tif"), np.where(np.isfinite(lrm), lrm, -9999.0), gt, wkt)
        nl = QgsRasterLayer(p, f"{rl.name()} LRM", "gdal")
        if nl.isValid():
            proj.addMapLayer(nl)
            apply_pro_layer_style(nl.name(), mode="pseudocolor", colormap="rdbu")
        written["lrm"] = p

    if any(k in want for k in ("svf", "openness", "pos_openness", "neg_openness")):
        svf, pos_op, neg_op = _compute_svf_openness(dem, nd_mask, cell_m, radius_px=radius_px)
        if "svf" in want:
            p = _write_tif(os.path.join(out_root, "relief_svf.tif"), np.where(np.isfinite(svf), svf, -9999.0), gt, wkt)
            nl = QgsRasterLayer(p, f"{rl.name()} SVF", "gdal")
            if nl.isValid():
                proj.addMapLayer(nl)
                apply_pro_layer_style(nl.name(), mode="gray")
            written["svf"] = p
        if "openness" in want or "pos_openness" in want:
            p = _write_tif(os.path.join(out_root, "relief_pos_openness.tif"), np.where(np.isfinite(pos_op), pos_op, -9999.0), gt, wkt)
            written["pos_openness"] = p
        if "openness" in want or "neg_openness" in want:
            p = _write_tif(os.path.join(out_root, "relief_neg_openness.tif"), np.where(np.isfinite(neg_op), neg_op, -9999.0), gt, wkt)
            written["neg_openness"] = p

    if "hillshade" in want:
        hs_p = os.path.join(out_root, "relief_multidir_hs.tif")
        scale = 111120.0 if (rl.crs().isValid() and rl.crs().isGeographic()) else 1.0
        ds = gdal.DEMProcessing(hs_p, str(rl.source()), "hillshade", options=gdal.DEMProcessingOptions(multiDirectional=True, scale=scale, computeEdges=True))
        ds = None
        if os.path.isfile(hs_p):
            nl = QgsRasterLayer(hs_p, f"{rl.name()} Multi-Dir Hillshade", "gdal")
            if nl.isValid():
                proj.addMapLayer(nl)
                nl.setCustomProperty("aery/hillshade_of", rl.name())
            written["hillshade"] = hs_p

    auto_order_layers(iface=iface)
    return {"success": True, "action": "relief_suite", "products": written}


def _detect_anomalies(
    dem_layer: str,
    radius_px: int = 10,
    z_thresh: float = 2.0,
    min_area_m2: float = 0.0,
    output_dir: str = "",
    iface=None,
) -> dict[str, Any]:
    from PyQt6.QtCore import QMetaType
    from osgeo import gdal, ogr, osr
    from qgis.core import QgsFeature, QgsField, QgsProject, QgsVectorLayer
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    rl, dem, nd_mask, gt, wkt, cell_m = _read_dem(dem_layer)
    lrm = _compute_lrm(dem, nd_mask, radius_px=radius_px)
    valid = lrm[np.isfinite(lrm)]
    if valid.size == 0:
        raise RuntimeError("DEM contains no valid LRM values.")
    std = float(valid.std())
    mean = float(valid.mean())
    mask = ((np.abs(lrm - mean) >= float(z_thresh) * max(std, 1e-6)) & np.isfinite(lrm)).astype(np.uint8)

    out_root = str(output_dir or "").strip() or (
        os.path.join(os.path.dirname(proj.fileName()), "outputs") if proj.fileName() else tempfile.gettempdir()
    )
    os.makedirs(out_root, exist_ok=True)
    mem_drv = gdal.GetDriverByName("MEM")
    mds = mem_drv.Create("", dem.shape[1], dem.shape[0], 1, gdal.GDT_Byte)
    mds.SetGeoTransform(gt)
    if wkt:
        mds.SetProjection(wkt)
    mb = mds.GetRasterBand(1)
    mb.WriteArray(mask)

    gpkg = os.path.join(out_root, "terrain_anomalies.gpkg")
    odrv = ogr.GetDriverByName("GPKG")
    if os.path.exists(gpkg):
        odrv.DeleteDataSource(gpkg)
    ods = odrv.CreateDataSource(gpkg)
    srs = osr.SpatialReference()
    if wkt:
        srs.ImportFromWkt(wkt)
    olyr = ods.CreateLayer("anomalies", srs=srs, geom_type=ogr.wkbPolygon)
    olyr.CreateField(ogr.FieldDefn("val", ogr.OFTInteger))
    gdal.Polygonize(mb, mb, olyr, 0, [])
    ods = None
    mds = None

    raw_vl = QgsVectorLayer(gpkg, "_raw_anom", "ogr")
    out_vl = QgsVectorLayer(f"Polygon?crs={rl.crs().authid() or 'EPSG:4326'}", f"{rl.name()} Terrain Anomalies", "memory")
    op = out_vl.dataProvider()
    op.addAttributes([
        QgsField("area_m2", QMetaType.Type.Double),
        QgsField("circularity", QMetaType.Type.Double),
        QgsField("elongation", QMetaType.Type.Double),
        QgsField("rectangularity", QMetaType.Type.Double),
        QgsField("solidity", QMetaType.Type.Double),
        QgsField("hole_share", QMetaType.Type.Double),
    ])
    out_vl.updateFields()

    is_geo = rl.crs().isValid() and rl.crs().isGeographic()
    feats = []
    for f in raw_vl.getFeatures():
        g = f.geometry()
        if g is None or g.isEmpty():
            continue
        area = float(g.area()) * ((111320.0 ** 2) if is_geo else 1.0)
        if area < float(min_area_m2 or 0.0):
            continue
        perim = float(g.length()) * (111320.0 if is_geo else 1.0)
        circ = min(1.0, (4.0 * math.pi * area) / max(perim * perim, 1e-9))
        ch = g.convexHull()
        ch_area = float(ch.area()) * ((111320.0 ** 2) if is_geo else 1.0)
        solidity = min(1.0, area / max(ch_area, 1e-9))
        try:
            omb, _omb_area, _ang, omb_w, omb_h = g.orientedMinimumBoundingBox()
            rect_area = float(omb.area()) * ((111320.0 ** 2) if is_geo else 1.0)
            rectangularity = min(1.0, area / max(rect_area, 1e-9))
            elong = max(omb_w, omb_h) / max(min(omb_w, omb_h), 1e-9)
        except Exception:
            rectangularity, elong = 0.0, 1.0
        polys = g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
        hole_share = 0.0
        if polys and polys[0] and len(polys[0]) > 1:
            hole_share = min(1.0, (len(polys[0]) - 1) * 0.1)

        nf = QgsFeature(out_vl.fields())
        nf.setAttribute("area_m2", round(area, 2))
        nf.setAttribute("circularity", round(circ, 3))
        nf.setAttribute("elongation", round(elong, 3))
        nf.setAttribute("rectangularity", round(rectangularity, 3))
        nf.setAttribute("solidity", round(solidity, 3))
        nf.setAttribute("hole_share", round(hole_share, 3))
        nf.setGeometry(g)
        feats.append(nf)

    if feats:
        op.addFeatures(feats)
        out_vl.updateExtents()
    proj.addMapLayer(out_vl)
    try:
        apply_pro_layer_style(out_vl.name(), outline_only=True, outline_color="#ea580c", outline_width=0.8)
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {
        "success": True,
        "action": "detect_anomalies",
        "layer_name": out_vl.name(),
        "count": len(feats),
        "z_thresh": float(z_thresh),
    }


def _create_grid(
    grid_type: str = "geohash",
    bbox: Optional[list[float]] = None,
    aoi_layer: str = "",
    precision: int = 5,
    max_cells: int = 5000,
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
    if aoi_layer:
        al = proj.mapLayer(aoi_layer) or next(iter(proj.mapLayersByName(aoi_layer)), None)
        if al is None:
            raise ValueError(f"AOI layer '{aoi_layer}' not found.")
        ext = al.extent()
        if al.crs().isValid() and al.crs() != wgs84:
            ext = QgsCoordinateTransform(al.crs(), wgs84, proj.transformContext()).transformBoundingBox(ext)
        west, south, east, north = ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()
    elif bbox and len(bbox) == 4:
        west, south, east, north = (float(v) for v in bbox)
    else:
        raise ValueError("Provide aoi_layer or bbox=[west, south, east, north] for create_grid.")

    gt = str(grid_type or "geohash").strip().lower()
    if gt == "geohash":
        prec = max(2, min(8, int(precision or 5)))
        dlon, dlat = geohash_cell_sizes(prec)
    elif gt == "olc":
        step = 0.0025 if int(precision or 8) >= 8 else 0.05
        dlon = dlat = step
    else:
        # square / hex metric fallback in degrees
        w_span = max(1e-4, east - west)
        h_span = max(1e-4, north - south)
        step = max(w_span, h_span) / 10.0
        dlon = dlat = step

    nx = max(1, int(math.ceil((east - west) / dlon)))
    ny = max(1, int(math.ceil((north - south) / dlat)))
    while nx * ny > max_cells:
        dlon *= 2.0
        dlat *= 2.0
        nx = max(1, int(math.ceil((east - west) / dlon)))
        ny = max(1, int(math.ceil((north - south) / dlat)))

    vl = QgsVectorLayer("Polygon?crs=EPSG:4326", f"Grid ({gt})", "memory")
    pr = vl.dataProvider()
    pr.addAttributes([QgsField("cell_id", QMetaType.Type.QString)])
    vl.updateFields()
    feats = []
    for ix in range(nx):
        for iy in range(ny):
            x0 = west + ix * dlon
            y0 = south + iy * dlat
            x1 = x0 + dlon
            y1 = y0 + dlat
            cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
            if gt == "geohash":
                cid = geohash_encode(cy, cx, precision=max(2, min(8, int(precision or 5))))
            elif gt == "olc":
                cid = olc_encode(cy, cx, code_len=8 if dlon <= 0.005 else 6)
            else:
                cid = f"{ix}_{iy}"
            f = QgsFeature(vl.fields())
            f.setAttribute("cell_id", cid)
            f.setGeometry(QgsGeometry.fromPolygonXY([[
                QgsPointXY(x0, y0), QgsPointXY(x1, y0), QgsPointXY(x1, y1), QgsPointXY(x0, y1), QgsPointXY(x0, y0),
            ]]))
            feats.append(f)

    pr.addFeatures(feats)
    vl.updateExtents()
    proj.addMapLayer(vl)
    try:
        apply_pro_layer_style(vl.name(), outline_only=True, outline_color="#475569", outline_width=0.35)
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {"success": True, "action": "create_grid", "grid_type": gt, "layer_name": vl.name(), "cells": len(feats)}


def _split_parcel(
    layer_name: str,
    parts: int = 2,
    lot_area_m2: Optional[float] = None,
    azimuth: Optional[float] = None,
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
    vl = proj.mapLayer(layer_name) or next(iter(proj.mapLayersByName(layer_name)), None)
    if not isinstance(vl, QgsVectorLayer):
        raise ValueError(f"Polygon parcel layer '{layer_name}' not found.")

    sel = list(vl.selectedFeatures())
    feat = sel[0] if sel else next(vl.getFeatures(), None)
    if feat is None or feat.geometry().isEmpty():
        raise ValueError(f"Layer '{vl.name()}' has no polygon feature to split.")

    geom = QgsGeometry(feat.geometry())
    src_crs = vl.crs()
    if src_crs.isValid() and not src_crs.isGeographic() and src_crs.authid() != "EPSG:3857":
        utm_crs = src_crs
    else:
        ctr = geom.centroid().asPoint()
        if src_crs.isValid() and src_crs != wgs84:
            ctr = QgsCoordinateTransform(src_crs, wgs84, proj.transformContext()).transform(ctr)
        utm_crs = QgsCoordinateReferenceSystem(_auto_utm_epsg(ctr.x(), ctr.y()))
        geom.transform(QgsCoordinateTransform(src_crs, utm_crs, proj.transformContext()))

    total_area = float(geom.area())
    if lot_area_m2 is not None and float(lot_area_m2) > 0:
        n_parts = max(2, int(round(total_area / float(lot_area_m2))))
        target_area = float(lot_area_m2)
    else:
        n_parts = max(2, int(parts or 2))
        target_area = total_area / n_parts

    # Determine cut orientation perpendicular to major axis
    if azimuth is not None:
        ang_rad = math.radians(float(azimuth))
    else:
        try:
            _omb, _a, ang_deg, _w, _h = geom.orientedMinimumBoundingBox()
            ang_rad = math.radians(float(ang_deg))
        except Exception:
            ang_rad = 0.0

    # Rotate geometry so cuts are vertical slabs along X
    ctr_m = geom.centroid().asPoint()
    work = QgsGeometry(geom)
    work.rotate(-math.degrees(ang_rad), ctr_m)
    bb = work.boundingBox()
    x_min, x_max = bb.xMinimum() - 1.0, bb.xMaximum() + 1.0
    y_min, y_max = bb.yMinimum() - 10.0, bb.yMaximum() + 10.0

    def _slab_clip(xa: float, xb: float) -> QgsGeometry:
        rect = QgsGeometry.fromPolygonXY([[
            QgsPointXY(xa, y_min), QgsPointXY(xb, y_min), QgsPointXY(xb, y_max), QgsPointXY(xa, y_max), QgsPointXY(xa, y_min),
        ]])
        return work.intersection(rect)

    lots = []
    cur_x = x_min
    for p_idx in range(n_parts - 1):
        lo, hi = cur_x, x_max
        for _ in range(44):
            mid = 0.5 * (lo + hi)
            a = float(_slab_clip(cur_x, mid).area())
            if a < target_area:
                lo = mid
            else:
                hi = mid
        split_x = 0.5 * (lo + hi)
        lot = _slab_clip(cur_x, split_x)
        lot.rotate(math.degrees(ang_rad), ctr_m)
        lots.append(lot)
        cur_x = split_x
    last_lot = _slab_clip(cur_x, x_max)
    last_lot.rotate(math.degrees(ang_rad), ctr_m)
    lots.append(last_lot)

    out_vl = QgsVectorLayer(f"Polygon?crs={utm_crs.authid()}", f"{vl.name()} Split Lots", "memory")
    op = out_vl.dataProvider()
    op.addAttributes([QgsField("lot_id", QMetaType.Type.Int), QgsField("area_m2", QMetaType.Type.Double)])
    out_vl.updateFields()
    areas = []
    feats = []
    for i, lg in enumerate(lots):
        if lg is None or lg.isEmpty():
            continue
        ar = round(float(lg.area()), 2)
        areas.append(ar)
        nf = QgsFeature(out_vl.fields())
        nf.setAttribute("lot_id", i + 1)
        nf.setAttribute("area_m2", ar)
        nf.setGeometry(lg)
        feats.append(nf)
    op.addFeatures(feats)
    out_vl.updateExtents()
    proj.addMapLayer(out_vl)
    try:
        apply_pro_layer_style(out_vl.name(), mode="categorized", field="lot_id")
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {
        "success": True,
        "action": "split_parcel",
        "layer_name": out_vl.name(),
        "crs": utm_crs.authid(),
        "total_area_m2": round(total_area, 2),
        "lot_areas_m2": areas,
    }


def analyze_terrain_advanced(
    action: str,
    dem_layer: str = "",
    products: Optional[list[str]] = None,
    radius_px: int = 10,
    z_thresh: float = 2.0,
    min_area_m2: float = 0.0,
    grid_type: str = "geohash",
    bbox: Optional[list[float]] = None,
    aoi_layer: str = "",
    precision: int = 5,
    layer_name: str = "",
    parts: int = 2,
    lot_area_m2: Optional[float] = None,
    azimuth: Optional[float] = None,
    output_dir: str = "",
    iface=None,
) -> dict[str, Any]:
    """Dispatch relief_suite, detect_anomalies, create_grid, or split_parcel."""
    act = str(action or "").strip().lower()
    if act == "relief_suite":
        return _relief_suite(dem_layer, products=products, radius_px=radius_px, output_dir=output_dir, iface=iface)
    if act == "detect_anomalies":
        return _detect_anomalies(dem_layer, radius_px=radius_px, z_thresh=z_thresh, min_area_m2=min_area_m2, output_dir=output_dir, iface=iface)
    if act == "create_grid":
        return _create_grid(grid_type=grid_type, bbox=bbox, aoi_layer=aoi_layer, precision=precision, iface=iface)
    if act == "split_parcel":
        return _split_parcel(layer_name=layer_name, parts=parts, lot_area_m2=lot_area_m2, azimuth=azimuth, iface=iface)
    raise ValueError(f"Unknown analyze_terrain_advanced action '{action}'. Use: relief_suite, detect_anomalies, create_grid, split_parcel.")
