"""4-mode geodesic Area-of-Interest (AOI) capture, prompt formatting, and canvas preview.

Inspired by Aino's AOI capture module (`extent` / `polygon` / `radius`),
adapted locally for AeryQGIS without requiring cloud uploads or new agent tools.
"""

from __future__ import annotations

import json
import math
from typing import Any, Optional

from PyQt6.QtCore import QObject

_EARTH_RADIUS_M = 6371008.8


def _clamp_lat(lat: float) -> float:
    return max(-89.999, min(89.999, float(lat)))


def _wrap_lon(lon: float) -> float:
    val = ((float(lon) + 180.0) % 360.0) - 180.0
    if val == -180.0 and lon > 0:
        return 180.0
    return val


def _round_coord(lon: float, lat: float, precision: int = 6) -> list[float]:
    return [round(float(lon), precision), round(float(lat), precision)]


def _spherical_destination(lon_deg: float, lat_deg: float, dist_m: float, bearing_rad: float) -> tuple[float, float]:
    """Pure spherical great-circle fallback when QgsDistanceArea.computeSpheroidProject is unavailable."""
    lat1 = math.radians(lat_deg)
    lon1 = math.radians(lon_deg)
    ang = float(dist_m) / _EARTH_RADIUS_M
    sin_lat1 = math.sin(lat1)
    cos_lat1 = math.cos(lat1)
    sin_ang = math.sin(ang)
    cos_ang = math.cos(ang)

    lat2 = math.asin(max(-1.0, min(1.0, sin_lat1 * cos_ang + cos_lat1 * sin_ang * math.cos(bearing_rad))))
    lon2 = lon1 + math.atan2(
        math.sin(bearing_rad) * sin_ang * cos_lat1,
        cos_ang - sin_lat1 * math.sin(lat2),
    )
    return _wrap_lon(math.degrees(lon2)), _clamp_lat(math.degrees(lat2))


def _make_geodesic_area_calc(transform_context=None):
    from qgis.core import QgsCoordinateReferenceSystem, QgsDistanceArea

    da = QgsDistanceArea()
    da.setEllipsoid("WGS84")
    if transform_context is not None:
        da.setSourceCrs(QgsCoordinateReferenceSystem("EPSG:4326"), transform_context)
    return da


def _count_vertices(geom) -> int:
    try:
        return sum(1 for _ in geom.vertices())
    except Exception:
        return 0


def _bbox_from_geom(geom) -> list[float]:
    bb = geom.boundingBox()
    return [
        round(float(bb.xMinimum()), 6),
        round(float(bb.yMinimum()), 6),
        round(float(bb.xMaximum()), 6),
        round(float(bb.yMaximum()), 6),
    ]


def _geom_to_geojson_dict(geom) -> Optional[dict[str, Any]]:
    try:
        raw = geom.asJson(6)
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _capture_extent(canvas) -> dict[str, Any]:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
    )

    if canvas is None:
        raise ValueError("Map canvas is not available to capture the current view.")
    rect = canvas.extent()
    if rect is None or rect.isEmpty() or not rect.isFinite():
        raise ValueError("Current map view extent is empty or invalid.")

    ms = canvas.mapSettings()
    src_crs = ms.destinationCrs() if ms is not None else QgsCoordinateReferenceSystem("EPSG:4326")
    if not src_crs.isValid():
        raise ValueError("Current map canvas CRS is invalid.")
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    tctx = ms.transformContext() if ms is not None else QgsProject.instance().transformContext()
    xform = QgsCoordinateTransform(src_crs, wgs84, tctx)

    xmin, ymin, xmax, ymax = rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()
    samples = 16
    ring_src: list[QgsPointXY] = []
    # bottom, right, top, left edges
    for i in range(samples):
        t = i / samples
        ring_src.append(QgsPointXY(xmin + (xmax - xmin) * t, ymin))
    for i in range(samples):
        t = i / samples
        ring_src.append(QgsPointXY(xmax, ymin + (ymax - ymin) * t))
    for i in range(samples):
        t = i / samples
        ring_src.append(QgsPointXY(xmax - (xmax - xmin) * t, ymax))
    for i in range(samples):
        t = i / samples
        ring_src.append(QgsPointXY(xmin, ymax - (ymax - ymin) * t))

    ring_wgs: list[QgsPointXY] = []
    for pt in ring_src:
        tp = pt if src_crs == wgs84 else xform.transform(pt)
        if not (math.isfinite(tp.x()) and math.isfinite(tp.y())):
            raise ValueError("Map view extent could not be transformed to WGS84.")
        ring_wgs.append(QgsPointXY(_wrap_lon(tp.x()), _clamp_lat(tp.y())))
    ring_wgs.append(ring_wgs[0])

    geom_wgs = QgsGeometry.fromPolygonXY([ring_wgs])
    da = _make_geodesic_area_calc(tctx)
    try:
        area_m2 = float(da.measureArea(geom_wgs))
    except Exception:
        area_m2 = 0.0
    if not math.isfinite(area_m2) or area_m2 < 0:
        area_m2 = 0.0

    bbox_wgs = _bbox_from_geom(geom_wgs)
    geojson = {
        "type": "Polygon",
        "coordinates": [[_round_coord(p.x(), p.y()) for p in ring_wgs]],
    }
    return {
        "mode": "extent",
        "label": "Current map view",
        "bbox_wgs84": bbox_wgs,
        "area_km2": round(area_m2 / 1_000_000.0, 3),
        "geometry_geojson": geojson,
    }


def _resolve_selected_polygon_layer(polygon_layer=None, canvas=None):
    from qgis.core import Qgis, QgsProject, QgsVectorLayer

    def _is_poly(lyr) -> bool:
        return (
            isinstance(lyr, QgsVectorLayer)
            and lyr.isValid()
            and lyr.geometryType() == Qgis.GeometryType.Polygon
        )

    if polygon_layer is not None:
        if not _is_poly(polygon_layer):
            raise ValueError("Selected layer is not a valid polygon vector layer.")
        return polygon_layer

    # Try active layer via QGIS iface if available
    try:
        from qgis.utils import iface as qgis_iface
        if qgis_iface is not None and hasattr(qgis_iface, "activeLayer"):
            active = qgis_iface.activeLayer()
            if _is_poly(active) and active.selectedFeatureCount() > 0:
                return active
    except Exception:
        pass

    proj = QgsProject.instance()
    for lyr in proj.mapLayers().values():
        if _is_poly(lyr) and lyr.selectedFeatureCount() > 0:
            return lyr
    return None


def _capture_polygon(polygon_layer=None, canvas=None) -> dict[str, Any]:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsProject,
    )

    layer = _resolve_selected_polygon_layer(polygon_layer=polygon_layer, canvas=canvas)
    if layer is None or layer.selectedFeatureCount() == 0:
        raise ValueError("Select one or more polygon features on a polygon layer first.")

    geoms = [
        f.geometry()
        for f in layer.selectedFeatures()
        if f.hasGeometry() and f.geometry() is not None and not f.geometry().isEmpty()
    ]
    if not geoms:
        raise ValueError("Selected features have empty geometries.")

    unioned = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else QgsGeometry(geoms[0])
    if unioned is None or unioned.isEmpty():
        raise ValueError("Could not union selected polygon geometries.")

    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    tctx = QgsProject.instance().transformContext()
    if layer.crs().isValid() and layer.crs() != wgs84:
        xform = QgsCoordinateTransform(layer.crs(), wgs84, tctx)
        unioned.transform(xform)

    bbox_wgs = _bbox_from_geom(unioned)
    da = _make_geodesic_area_calc(tctx)
    try:
        area_m2 = float(da.measureArea(unioned))
    except Exception:
        area_m2 = 0.0
    if not math.isfinite(area_m2) or area_m2 < 0:
        area_m2 = 0.0

    geom_for_json = unioned
    if _count_vertices(unioned) > 60:
        simplified = unioned.simplify(0.0001)
        if simplified is not None and not simplified.isEmpty():
            geom_for_json = simplified

    geojson = _geom_to_geojson_dict(geom_for_json)
    feat_count = len(geoms)
    return {
        "mode": "polygon",
        "label": f"{layer.name()} ({feat_count} selected)",
        "layer_name": layer.name(),
        "feature_count": feat_count,
        "bbox_wgs84": bbox_wgs,
        "area_km2": round(area_m2 / 1_000_000.0, 3),
        "geometry_geojson": geojson,
        "qgs_wkt": unioned.asWkt(6),
    }


def _capture_radius(
    canvas=None,
    center: Optional[tuple[float, float]] = None,
    radius_m: Optional[float] = None,
    center_crs=None,
    segments: int = 72,
) -> dict[str, Any]:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
    )

    if center is None or len(center) != 2:
        raise ValueError("Click a center point on the map to set a radius AOI.")
    try:
        cx, cy = float(center[0]), float(center[1])
        r_m = float(radius_m) if radius_m is not None else 0.0
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid center coordinates or radius.") from exc
    if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(r_m) and r_m > 0):
        raise ValueError("Radius must be a positive finite distance in meters.")

    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    tctx = QgsProject.instance().transformContext()
    src_crs = center_crs
    if src_crs is None and canvas is not None:
        ms = canvas.mapSettings()
        if ms is not None and ms.destinationCrs().isValid():
            src_crs = ms.destinationCrs()
            tctx = ms.transformContext()
    if src_crs is None:
        src_crs = wgs84

    pt_center = QgsPointXY(cx, cy)
    if src_crs != wgs84:
        xform = QgsCoordinateTransform(src_crs, wgs84, tctx)
        pt_center = xform.transform(pt_center)

    lon0 = _wrap_lon(pt_center.x())
    lat0 = _clamp_lat(pt_center.y())
    if not (math.isfinite(lon0) and math.isfinite(lat0)):
        raise ValueError("Center point could not be transformed to WGS84.")

    seg_n = max(16, int(segments))
    da = _make_geodesic_area_calc(tctx)
    use_spheroid = hasattr(da, "computeSpheroidProject")

    ring: list[QgsPointXY] = []
    for i in range(seg_n):
        az = math.radians(i * 360.0 / seg_n)
        if use_spheroid:
            try:
                p = da.computeSpheroidProject(QgsPointXY(lon0, lat0), r_m, az)
                lon_i, lat_i = _wrap_lon(p.x()), _clamp_lat(p.y())
            except Exception:
                lon_i, lat_i = _spherical_destination(lon0, lat0, r_m, az)
        else:
            lon_i, lat_i = _spherical_destination(lon0, lat0, r_m, az)
        ring.append(QgsPointXY(lon_i, lat_i))
    ring.append(ring[0])

    geom_wgs = QgsGeometry.fromPolygonXY([ring])
    bbox_wgs = _bbox_from_geom(geom_wgs)
    area_km2 = math.pi * ((r_m / 1000.0) ** 2)

    geojson = {
        "type": "Polygon",
        "coordinates": [[_round_coord(p.x(), p.y()) for p in ring]],
    }
    return {
        "mode": "radius",
        "label": f"Point + {r_m:g} m radius",
        "center_wgs84": [round(lon0, 6), round(lat0, 6)],
        "radius_m": r_m,
        "bbox_wgs84": bbox_wgs,
        "area_km2": round(area_km2, 3),
        "geometry_geojson": geojson,
    }


def capture_aoi(
    mode: str,
    canvas=None,
    polygon_layer=None,
    center: Optional[tuple[float, float]] = None,
    radius_m: Optional[float] = None,
    center_crs=None,
    segments: int = 72,
) -> dict[str, Any]:
    """Capture a WGS84 AOI dict using ``'extent'``, ``'polygon'``, or ``'radius'`` mode."""
    m = str(mode or "").strip().lower()
    if m == "extent":
        return _capture_extent(canvas)
    if m == "polygon":
        return _capture_polygon(polygon_layer=polygon_layer, canvas=canvas)
    if m == "radius":
        return _capture_radius(
            canvas=canvas,
            center=center,
            radius_m=radius_m,
            center_crs=center_crs,
            segments=segments,
        )
    raise ValueError(f"Unknown AOI mode '{mode}'. Use 'extent', 'polygon', or 'radius'.")


def format_aoi_context(aoi: Optional[dict[str, Any]]) -> str:
    """Format a user-pinned AOI dict as a concise system/turn context block."""
    if not isinstance(aoi, dict) or not aoi.get("mode"):
        return ""
    mode = str(aoi.get("mode") or "")
    label = str(aoi.get("label") or mode)
    bbox = aoi.get("bbox_wgs84")
    area_km2 = aoi.get("area_km2")

    lines = [
        "User-Pinned Analysis Area (AOI — use this exact boundary/extent; do not guess another location):",
        f"- Mode: {label} ({mode})",
    ]
    if bbox:
        lines.append(f"- BBox (EPSG:4326): {bbox}")
    if area_km2 is not None:
        lines.append(f"- Area: ~{area_km2} km²")
    if mode == "radius" and aoi.get("center_wgs84") is not None:
        lines.append(
            f"- Center (WGS84): {aoi['center_wgs84']}, Radius: {aoi.get('radius_m')} m"
        )
    elif mode == "polygon" and aoi.get("layer_name"):
        lines.append(
            f"- Source layer: '{aoi['layer_name']}' ({aoi.get('feature_count', 0)} selected polygon(s))"
        )

    geojson = aoi.get("geometry_geojson")
    if isinstance(geojson, dict):
        compact = json.dumps(geojson, separators=(",", ":"))
        if len(compact) <= 1200:
            lines.append(f"- GeoJSON ring (WGS84): {compact}")
        else:
            ref = f"layer '{aoi['layer_name']}'" if aoi.get("layer_name") else "bbox above"
            lines.append(f"- GeoJSON ring (WGS84): omitted ({len(compact)} chars); use {ref}")
    return "\n".join(lines)


class AoiCanvasPreview(QObject):
    """Lightweight translucent teal QgsRubberBand preview of the pinned AOI."""

    def __init__(self, canvas=None, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._canvas = canvas
        self._band = None

    def _ensure_band(self):
        if self._canvas is None:
            return None
        if self._band is not None:
            return self._band
        try:
            from PyQt6.QtGui import QColor
            from qgis.core import Qgis
            from qgis.gui import QgsRubberBand

            band = QgsRubberBand(self._canvas, Qgis.GeometryType.Polygon)
            band.setFillColor(QColor(25, 134, 143, 35))
            band.setStrokeColor(QColor("#19868f"))
            band.setWidth(2)
            self._band = band
            return band
        except Exception:
            return None

    def set_aoi(self, aoi: Optional[dict[str, Any]]) -> None:
        if not aoi or self._canvas is None:
            self.clear()
            return
        band = self._ensure_band()
        if band is None:
            return
        try:
            from qgis.core import (
                Qgis,
                QgsCoordinateReferenceSystem,
                QgsCoordinateTransform,
                QgsGeometry,
                QgsProject,
            )

            geom = None
            wkt = aoi.get("qgs_wkt")
            if isinstance(wkt, str) and wkt.strip():
                geom = QgsGeometry.fromWkt(wkt)
            if geom is None or geom.isEmpty():
                geojson = aoi.get("geometry_geojson")
                if not isinstance(geojson, dict):
                    self.clear()
                    return
                from osgeo import ogr

                ogr_geom = ogr.CreateGeometryFromJson(json.dumps(geojson))
                if ogr_geom is None:
                    self.clear()
                    return
                geom = QgsGeometry.fromWkt(ogr_geom.ExportToWkt())
            if geom is None or geom.isEmpty():
                self.clear()
                return

            ms = self._canvas.mapSettings()
            dest_crs = ms.destinationCrs() if ms is not None else QgsCoordinateReferenceSystem("EPSG:4326")
            wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
            tctx = ms.transformContext() if ms is not None else QgsProject.instance().transformContext()
            if dest_crs.isValid() and dest_crs != wgs84:
                geom.transform(QgsCoordinateTransform(wgs84, dest_crs, tctx))

            band.setToGeometry(geom, None)
            band.show()
            try:
                band.setZValue(1000)
            except Exception:
                pass
            self._canvas.refresh()
        except Exception:
            self.clear()

    def clear(self) -> None:
        if self._band is not None:
            try:
                from qgis.core import Qgis

                self._band.reset(Qgis.GeometryType.Polygon)
                self._band.hide()
            except Exception:
                pass
        if self._canvas is not None:
            try:
                self._canvas.refresh()
            except Exception:
                pass

    def close(self) -> None:
        if self._band is not None:
            try:
                if self._canvas is not None and self._canvas.scene() is not None:
                    self._canvas.scene().removeItem(self._band)
            except Exception:
                pass
            self._band = None
