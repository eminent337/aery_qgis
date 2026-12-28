"""Deterministic GIS reliability, postcondition, visibility, and cartography QA guards.

Provides four zero-new-dependency engines (zero extra agent tools, zero prompt bloat):
1. Pre-flight Processing Guards (typos, missing required params, invalid fields,
   missing/empty inputs, hillshade-of-hillshade, undeclared NoData sentinels).
2. Postcondition & Invariant Checks (empty output, non-overlap, CRS drift,
   ellipsoidal unit-factor physics, NDVI/index bounds, invalid geometries,
   Web Mercator terrain distortion, placement/cover reporting).
3. True Paint-Fill Inspection, Coverage Reporting, Area-Ratio & Auto-Outlining.
4. Statistical Cartography QA (skewness, dominant class, CIELAB delta-E) and
   Mechanical Print-Layout QA (page containment, auto-clamping, overlay overlaps).
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import statistics
from typing import Any, Optional

HILLSHADE_PROP = "aery/hillshade_of"

TERRAIN_DERIVATIVE_ALGS = frozenset({
    "gdal:hillshade",
    "gdal:slope",
    "gdal:aspect",
    "gdal:roughness",
    "gdal:tpi",
    "gdal:tri",
    "native:hillshade",
    "native:slope",
    "native:aspect",
    "native:ruggednessindex",
})

ZONAL_STAT_ALGS = frozenset({
    "native:zonalstatisticsfb",
    "qgis:zonalstatistics",
    "native:zonalhistogram",
    "native:rasterlayerstatistics",
})

OVERLAY_ALGS = frozenset({
    "native:clip",
    "qgis:clip",
    "native:intersection",
    "native:difference",
    "native:extractbylocation",
    "gdal:clipvectorbymasklayer",
    "gdal:cliprasterbymasklayer",
})

RASTER_CALC_ALGS = frozenset({
    "native:rastercalc",
    "qgis:rastercalculator",
    "gdal:rastercalculator",
})

FIELD_CALC_ALGS = frozenset({
    "native:fieldcalculator",
    "qgis:fieldcalculator",
})

_PRIMARY_INPUT_KEYS = (
    "INPUT",
    "INPUT_LAYER",
    "LAYER",
    "SOURCE",
    "INPUT_VECTOR",
    "OVERLAY",
    "MASK",
)

_NODATA_SENTINELS = (-9999.0, -32768.0, -32767.0)

_REMOTE_PREFIXES = (
    "/vsi",
    "http://",
    "https://",
    "ftp://",
)

# 12 high-contrast colorblind-friendly colors (Okabe-Ito + ColorBrewer Set1/Dark2 blend)
HIGH_CONTRAST_PALETTE = [
    "#0072B2",  # blue
    "#E69F00",  # amber/orange
    "#009E73",  # bluish green
    "#D55E00",  # vermilion
    "#CC79A7",  # reddish purple
    "#56B4E9",  # sky blue
    "#E41A1C",  # crimson
    "#7570B3",  # muted violet
    "#66A61E",  # olive green
    "#A6761D",  # ochre brown
    "#1B9E77",  # teal
    "#E7298A",  # magenta
]


# ---------------------------------------------------------------------------
# Internal QGIS resolution helpers
# ---------------------------------------------------------------------------

def _is_remote_uri(src: str) -> bool:
    low = (src or "").strip().lower()
    return low.startswith(_REMOTE_PREFIXES)


def _resolve_layer(ref: Any):
    """Resolve a layer object or string name/ID against QgsProject."""
    if ref is None:
        return None
    if hasattr(ref, "dataProvider") and hasattr(ref, "id"):
        return ref
    if not isinstance(ref, str):
        return None
    key = ref.strip()
    if not key:
        return None
    try:
        from qgis.core import QgsProject
        proj = QgsProject.instance()
        lyr = proj.mapLayer(key)
        if lyr is not None:
            return lyr
        matches = proj.mapLayersByName(key)
        if matches:
            return matches[0]
        kl = key.lower()
        return next(
            (l for l in proj.mapLayers().values() if l.name().lower() == kl),
            None,
        )
    except Exception:
        return None


def _is_basemap_layer(layer) -> bool:
    """Return True for standard XYZ/WMS basemaps (excluding GEE / TiTiler)."""
    try:
        from qgis.core import QgsRasterLayer
        if not isinstance(layer, QgsRasterLayer):
            return False
        prov = (layer.providerType() or "").lower()
        src_low = (layer.publicSource() or layer.source() or "").lower()
        name_low = (layer.name() or "").lower().strip()
        is_gee = "earthengine.googleapis.com" in src_low
        is_titiler = "planetarycomputer.microsoft.com" in src_low or "titiler" in src_low
        if is_gee or is_titiler:
            return False
        basemap_words = (
            "openstreetmap", "google satellite", "google hybrid", "google maps",
            "google terrain", "esri ", "carto", "positron", "dark matter",
            "basemap", "stamen", "opentopomap",
        )
        is_basemap_name = (
            name_low == "osm"
            or name_low.startswith("osm ")
            or any(w in name_low for w in basemap_words)
        )
        return (prov == "wms" and "type=xyz" in src_low) or is_basemap_name
    except Exception:
        return False


def _layer_opacity(layer) -> float:
    try:
        op = float(layer.opacity())
        ren = layer.renderer() if hasattr(layer, "renderer") else None
        if ren is not None and hasattr(ren, "opacity"):
            try:
                op *= float(ren.opacity())
            except Exception:
                pass
        return max(0.0, min(1.0, op))
    except Exception:
        return 1.0


def _raster_stat_flag(name: str):
    """Safely look up Qgis.RasterBandStatistic.<name> (QGIS 3.40+/4) with fallback."""
    from qgis.core import Qgis, QgsRasterBandStats
    rbs = getattr(Qgis, "RasterBandStatistic", None)
    if rbs is not None and hasattr(rbs, name):
        return getattr(rbs, name)
    stats_enum = getattr(QgsRasterBandStats, "Stats", QgsRasterBandStats)
    return getattr(stats_enum, name)


def _is_optional_param(defn) -> bool:
    try:
        from qgis.core import QgsProcessingParameterDefinition
        flag_enum = getattr(QgsProcessingParameterDefinition, "Flag", QgsProcessingParameterDefinition)
        flag_opt = getattr(flag_enum, "FlagOptional", 0x00000008)
        return bool(defn.flags() & flag_opt)
    except Exception:
        return False


def _safe_is_destination(defn) -> bool:
    try:
        fn = getattr(defn, "isDestination", None)
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


def _safe_default_value(defn):
    try:
        return defn.defaultValue()
    except Exception:
        return None


def _is_local_gdal_raster(layer) -> bool:
    try:
        from qgis.core import QgsRasterLayer
        if not isinstance(layer, QgsRasterLayer):
            return False
        prov = (layer.providerType() or "").lower()
        if prov != "gdal":
            return False
        src = str(layer.source() or "").strip()
        if not src or _is_remote_uri(src):
            return False
        return True
    except Exception:
        return False


def _rect_intersection_area(a, b) -> float:
    try:
        x0 = max(a.xMinimum(), b.xMinimum())
        y0 = max(a.yMinimum(), b.yMinimum())
        x1 = min(a.xMaximum(), b.xMaximum())
        y1 = min(a.yMaximum(), b.yMaximum())
        if x1 <= x0 or y1 <= y0:
            return 0.0
        return float((x1 - x0) * (y1 - y0))
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Engine 1: Pre-Flight Processing Guards
# ---------------------------------------------------------------------------

def detect_hillshade_source(layer) -> Optional[dict[str, str]]:
    """Detect whether a raster layer is already a hillshade rather than a DEM."""
    try:
        from qgis.core import Qgis, QgsRasterLayer
        if not isinstance(layer, QgsRasterLayer):
            return None
        prop = str(layer.customProperty(HILLSHADE_PROP, "") or "").strip()
        if prop:
            return {"how": f"tagged '{HILLSHADE_PROP}'", "dem": prop}
        try:
            meta = layer.metadata()
            history = " ".join(str(item) for item in (meta.history() or []))
            if "hillshade" in history.lower():
                return {"how": "processing history mentions hillshade", "dem": ""}
        except Exception:
            pass
        name_low = (layer.name() or "").lower()
        if "hillshade" in name_low and layer.bandCount() == 1:
            prov = layer.dataProvider()
            if prov is not None:
                dtype = prov.dataType(1)
                byte_type = getattr(getattr(Qgis, "DataType", Qgis), "Byte", None)
                if byte_type is not None and dtype == byte_type:
                    return {"how": "1-band Byte raster named hillshade", "dem": ""}
    except Exception:
        return None
    return None


def check_hillshade_of_hillshade(layer, action: str) -> Optional[str]:
    """Return an actionable refusal string if ``layer`` is already a hillshade."""
    info = detect_hillshade_source(layer)
    if not info:
        return None
    dem_hint = (
        f"'{info['dem']}'"
        if info.get("dem")
        else "the original elevation raster (DEM)"
    )
    name = getattr(layer, "name", lambda: "layer")()
    return (
        f"HILLSHADE_OF_HILLSHADE: '{name}' is already a hillshade ({info['how']}); "
        f"its pixels represent illumination (0-255), not elevation. "
        f"Refusing to run '{action}' on a hillshade — pass {dem_hint} instead."
    )


def preflight_processing_check(alg, algorithm_id: str, parameters: dict) -> list[str]:
    """Validate Processing parameters and inputs before running an algorithm.

    Raises ``QgsProcessingException`` on fatal issues (typos, missing required
    params, invalid field names, missing/empty inputs, hillshade-of-hillshade,
    undeclared NoData sentinels on zonal/raster stats). Returns non-fatal warnings.
    """
    from qgis.core import QgsProcessingException, QgsRasterLayer, QgsVectorLayer

    warnings: list[str] = []
    params = parameters if isinstance(parameters, dict) else {}
    alg_id_str = str(algorithm_id or "")
    alg_id_low = (
        alg.id() if alg is not None and hasattr(alg, "id") and callable(alg.id) else alg_id_str
    ).lower()

    defs = []
    try:
        defs = list(alg.parameterDefinitions()) if alg is not None else []
    except Exception:
        defs = []
    by_name = {d.name(): d for d in defs}
    valid_names = list(by_name.keys())

    # 1) Close parameter typo check & collect extra unknown params
    if by_name:
        for key in params:
            if key in by_name:
                continue
            key_str = str(key)
            near = difflib.get_close_matches(key_str, valid_names, n=1, cutoff=0.75)
            if not near:
                folded = key_str.casefold()
                holders = [
                    name for name in valid_names
                    if folded and folded != name.casefold() and folded in name.casefold()
                ]
                near = holders if len(holders) == 1 else []
            if near:
                raise QgsProcessingException(
                    f"Algorithm '{alg_id_str}' has no parameter '{key_str}'. "
                    f"Did you mean '{near[0]}'? Valid parameters: {', '.join(valid_names)}"
                )
            warnings.append(f"Unknown parameter '{key_str}' for '{alg_id_str}' will be ignored.")

    # 2) Missing required non-destination parameter check
    missing_req: list[str] = []
    for defn in defs:
        dname = defn.name()
        if _safe_is_destination(defn) or _is_optional_param(defn):
            continue
        if _safe_default_value(defn) is not None:
            continue
        val = params.get(dname)
        if val is None or val == "" or (isinstance(val, (list, tuple)) and len(val) == 0):
            missing_req.append(dname)
    if missing_req:
        raise QgsProcessingException(
            f"Algorithm '{alg_id_str}' is missing required parameter(s): "
            f"{', '.join(missing_req)}. Valid parameters: {', '.join(valid_names)}"
        )

    # 3) Invalid field parameter check
    for defn in defs:
        try:
            dtype = defn.type() if callable(getattr(defn, "type", None)) else ""
        except Exception:
            dtype = ""
        if dtype != "field":
            continue
        val = params.get(defn.name())
        if val in (None, "", []):
            continue
        parent_param = ""
        try:
            parent_param = defn.parentLayerParameterName() or ""
        except Exception:
            parent_param = ""
        parent_lyr = _resolve_layer(params.get(parent_param)) if parent_param else None
        if not isinstance(parent_lyr, QgsVectorLayer):
            continue
        avail_fields = list(parent_lyr.fields().names())
        if not avail_fields:
            continue
        candidates = val if isinstance(val, (list, tuple)) else [val]
        missing_fields = [
            str(f) for f in candidates
            if isinstance(f, str) and f.strip() and f not in avail_fields
        ]
        if missing_fields:
            raise QgsProcessingException(
                f"Algorithm '{alg_id_str}' parameter '{defn.name()}' references missing field(s) "
                f"{missing_fields} on layer '{parent_lyr.name()}'. Available fields: {avail_fields}"
            )

    # 4) Missing file on disk / empty vector input check
    for key in _PRIMARY_INPUT_KEYS:
        if key not in params:
            continue
        raw_val = params.get(key)
        items = raw_val if isinstance(raw_val, (list, tuple)) else [raw_val]
        for item in items:
            lyr = _resolve_layer(item)
            if lyr is None:
                continue
            prov = (lyr.providerType() or "").lower()
            src = str(lyr.source() or "").strip()
            if prov in ("ogr", "gdal") and src:
                low_src = src.lower()
                if not (
                    low_src.startswith(_REMOTE_PREFIXES)
                    or low_src.startswith(("memory:", "dbname=", "postgres"))
                ):
                    file_part = src.split("|", 1)[0].strip()
                    if file_part and not os.path.exists(file_part):
                        raise QgsProcessingException(
                            f"Input layer '{lyr.name()}' for parameter '{key}' points to a missing file "
                            f"on disk: {file_part}"
                        )
            if isinstance(lyr, QgsVectorLayer) and prov not in ("wfs", "oapif", "arcgisfeatureserver"):
                try:
                    cnt = int(lyr.featureCount())
                except Exception:
                    cnt = -1
                if cnt == 0:
                    raise QgsProcessingException(
                        f"Input layer '{lyr.name()}' for parameter '{key}' has 0 features, "
                        f"so '{alg_id_str}' would produce an empty output."
                    )

    # 5) Hillshade-of-hillshade refusal
    if alg_id_low in TERRAIN_DERIVATIVE_ALGS:
        inp_lyr = _resolve_layer(params.get("INPUT"))
        if isinstance(inp_lyr, QgsRasterLayer):
            msg = check_hillshade_of_hillshade(inp_lyr, alg_id_str)
            if msg:
                raise QgsProcessingException(msg)

    # 6) Undeclared NoData sentinel check on zonal/raster stats
    if alg_id_low in ZONAL_STAT_ALGS:
        r_raw = params.get("INPUT_RASTER")
        if r_raw is None:
            r_raw = params.get("INPUT")
        r_lyr = _resolve_layer(r_raw)
        if _is_local_gdal_raster(r_lyr):
            band = 1
            for bkey in ("RASTER_BAND", "BAND"):
                if params.get(bkey) not in (None, ""):
                    try:
                        band = max(1, int(params[bkey]))
                    except Exception:
                        band = 1
                    break
            try:
                prov = r_lyr.dataProvider()
                has_nd = bool(prov.sourceHasNoDataValue(band))
                try:
                    user_nd = list(prov.userNoDataValues(band) or [])
                except Exception:
                    user_nd = []
                if not has_nd and not user_nd:
                    min_flag = _raster_stat_flag("Min")
                    stats = prov.bandStatistics(band, min_flag, r_lyr.extent(), 100000)
                    min_val = float(stats.minimumValue)
                    if math.isfinite(min_val) and (
                        min_val in _NODATA_SENTINELS or min_val <= -1e30
                    ):
                        raise QgsProcessingException(
                            f"UNDECLARED_NODATA: Raster '{r_lyr.name()}' band {band} has no declared NoData value, "
                            f"but its minimum pixel is sentinel {min_val:g}. Running '{alg_id_str}' would corrupt "
                            f"statistics by treating missing pixels as {min_val:g}. Assign NoData first "
                            f"(e.g., gdal:translate with NODATA={min_val:g} or provider.setNoDataValue)."
                        )
            except QgsProcessingException:
                raise
            except Exception:
                pass

    return warnings


# ---------------------------------------------------------------------------
# Engine 3: True Paint-Fill Inspection, Coverage, Area-Ratio & Auto-Outlining
# ---------------------------------------------------------------------------

def layer_paints_fill(layer) -> bool:
    """Return True if a polygon vector layer actually paints a visible fill."""
    try:
        from PyQt6.QtCore import Qt
        from qgis.core import Qgis, QgsRenderContext, QgsSimpleFillSymbolLayer, QgsVectorLayer

        if not isinstance(layer, QgsVectorLayer):
            return False
        if layer.geometryType() != Qgis.GeometryType.Polygon:
            return False
        ren = layer.renderer()
        if ren is None:
            return True
        symbols = list(ren.symbols(QgsRenderContext()))
        if not symbols:
            return True
        for sym in symbols:
            if float(sym.opacity()) <= 0.0:
                continue
            for sl in sym.symbolLayers():
                if hasattr(sl, "enabled") and not sl.enabled():
                    continue
                cls_name = type(sl).__name__
                if "Line" in cls_name and "Fill" not in cls_name:
                    continue
                if isinstance(sl, QgsSimpleFillSymbolLayer) or cls_name == "QgsSimpleFillSymbolLayer":
                    try:
                        if sl.brushStyle() == Qt.BrushStyle.NoBrush:
                            continue
                    except Exception:
                        pass
                    try:
                        if sl.fillColor().alpha() == 0:
                            continue
                    except Exception:
                        pass
                return True
        return False
    except Exception:
        return True


def layer_extent_wgs84(layer):
    """Return a layer's extent transformed safely to EPSG:4326, or None."""
    try:
        from qgis.core import (
            QgsCoordinateReferenceSystem,
            QgsCoordinateTransform,
            QgsProject,
            QgsRectangle,
        )
        if layer is None:
            return None

        # Prefer stored WGS84 ROI bbox on mounted GEE tile layers
        try:
            roi_prop = layer.customProperty("aery/roi_bbox", "")
            if roi_prop:
                parsed = json.loads(roi_prop) if isinstance(roi_prop, str) else roi_prop
                if isinstance(parsed, (list, tuple)) and len(parsed) == 4:
                    vals = [float(v) for v in parsed]
                    if all(math.isfinite(v) for v in vals) and vals[0] < vals[2] and vals[1] < vals[3]:
                        return QgsRectangle(vals[0], vals[1], vals[2], vals[3])
        except Exception:
            pass

        ext = layer.extent()
        if ext is None or ext.isEmpty() or not ext.isFinite():
            return None
        crs = layer.crs()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        if crs is not None and crs.isValid() and crs != wgs84:
            ct = QgsCoordinateTransform(crs, wgs84, QgsProject.instance())
            ext = ct.transformBoundingBox(ext)
        if ext is None or ext.isEmpty() or not ext.isFinite():
            return None
        return ext
    except Exception:
        return None


def layer_extent_area_deg2(layer) -> Optional[float]:
    """Return bounding-box area in WGS84 deg^2 (fallback to native units) for tie-breaking."""
    ext = layer_extent_wgs84(layer)
    if ext is not None:
        w = max(0.0, float(ext.width()))
        h = max(0.0, float(ext.height()))
        if w > 0.0 and h > 0.0:
            return w * h
    try:
        raw = layer.extent()
        if raw is not None and not raw.isEmpty() and raw.isFinite():
            w = max(0.0, float(raw.width()))
            h = max(0.0, float(raw.height()))
            if w > 0.0 and h > 0.0:
                return w * h
    except Exception:
        pass
    return None


def _drawn_tree_layers(root):
    """Return visible/all layer objects in top-to-bottom draw order from ``root``."""
    from qgis.core import QgsProject
    if root is None:
        root = QgsProject.instance().layerTreeRoot()
    if root is None:
        return []
    ordered = []
    try:
        ordered = [l for l in root.layerOrder() if l is not None]
    except Exception:
        ordered = []
    if not ordered:
        try:
            for node in root.children():
                lyr = node.layer() if hasattr(node, "layer") else None
                if lyr is not None:
                    ordered.append(lyr)
        except Exception:
            pass
    return ordered


def _node_is_visible(root, layer_id: str) -> bool:
    try:
        node = root.findLayer(layer_id)
        if node is None:
            return True
        return bool(node.isVisible())
    except Exception:
        return True


def layer_cover_report(layer, root=None) -> dict[str, Any]:
    """Report draw position and any visible layers covering or hiding ``layer``."""
    try:
        from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

        if layer is None:
            return {}
        if root is None:
            root = QgsProject.instance().layerTreeRoot()
        if root is None:
            return {}

        ordered = _drawn_tree_layers(root)
        target_id = layer.id()
        idx = next((i for i, l in enumerate(ordered) if l.id() == target_id), None)
        if idx is None:
            return {}

        report: dict[str, Any] = {"position": idx + 1, "of": len(ordered)}
        target_ext = layer_extent_wgs84(layer)
        target_area = (
            float(target_ext.width()) * float(target_ext.height())
            if target_ext is not None else 0.0
        )

        covered_by: list[str] = []
        hidden_by = ""
        for other in reversed(ordered[:idx]):
            if not _node_is_visible(root, other.id()):
                continue
            other_ext = layer_extent_wgs84(other)
            if target_ext is not None and other_ext is not None:
                if not target_ext.intersects(other_ext):
                    continue
            covered_by.append(other.name())
            if hidden_by:
                continue
            if _layer_opacity(other) < 0.90:
                continue
            is_opaque_cover = False
            if isinstance(other, QgsRasterLayer):
                is_opaque_cover = True
            elif isinstance(other, QgsVectorLayer) and layer_paints_fill(other):
                is_opaque_cover = True
            if not is_opaque_cover:
                continue
            if target_ext is None or other_ext is None:
                # Without finite extents, only basemaps confidently hide lower layers
                if _is_basemap_layer(other):
                    hidden_by = other.name()
                continue
            contains = other_ext.contains(target_ext)
            overlap_ok = False
            if not contains and target_area > 0.0:
                inter = _rect_intersection_area(target_ext, other_ext)
                overlap_ok = (inter / target_area) >= 0.85
            if contains or overlap_ok:
                hidden_by = other.name()

        if covered_by:
            report["covered_by"] = covered_by[:8]
        if hidden_by:
            report["hidden_by"] = hidden_by
        return report
    except Exception:
        return {}


def outline_filled_polygons_over_raster(raster_layer, root=None) -> list[str]:
    """Convert opaque single-symbol polygons covering a new analytical raster to hollow outlines.

    Never modifies Categorized, Graduated, or Rule-based choropleths.
    """
    outlined: list[str] = []
    try:
        from PyQt6.QtCore import Qt
        from qgis.core import (
            Qgis,
            QgsProject,
            QgsRasterLayer,
            QgsRenderContext,
            QgsSimpleFillSymbolLayer,
            QgsSingleSymbolRenderer,
            QgsVectorLayer,
        )

        if not isinstance(raster_layer, QgsRasterLayer) or _is_basemap_layer(raster_layer):
            return []
        if root is None:
            root = QgsProject.instance().layerTreeRoot()
        if root is None:
            return []

        ordered = _drawn_tree_layers(root)
        r_idx = next((i for i, l in enumerate(ordered) if l.id() == raster_layer.id()), None)
        if r_idx is None or r_idx == 0:
            return []

        r_ext = layer_extent_wgs84(raster_layer)
        r_area = float(r_ext.width()) * float(r_ext.height()) if r_ext is not None else 0.0
        if r_ext is None or r_area <= 0.0:
            return []

        for other in ordered[:r_idx]:
            if not _node_is_visible(root, other.id()):
                continue
            if not isinstance(other, QgsVectorLayer):
                continue
            if other.geometryType() != Qgis.GeometryType.Polygon:
                continue
            ren = other.renderer()
            if not isinstance(ren, QgsSingleSymbolRenderer):
                continue
            if not layer_paints_fill(other):
                continue
            o_ext = layer_extent_wgs84(other)
            if o_ext is None:
                continue
            inter = _rect_intersection_area(r_ext, o_ext)
            if (inter / r_area) < 0.80:
                continue

            changed = False
            for sym in ren.symbols(QgsRenderContext()):
                for sl in sym.symbolLayers():
                    if not isinstance(sl, QgsSimpleFillSymbolLayer):
                        continue
                    fill_col = sl.fillColor()
                    sl.setBrushStyle(Qt.BrushStyle.NoBrush)
                    try:
                        no_pen = sl.strokeStyle() == Qt.PenStyle.NoPen or sl.strokeColor().alpha() == 0
                    except Exception:
                        no_pen = False
                    if no_pen:
                        fill_col.setAlpha(255)
                        sl.setStrokeColor(fill_col)
                        sl.setStrokeStyle(Qt.PenStyle.SolidLine)
                    sl.setStrokeWidth(max(float(sl.strokeWidth()), 0.6))
                    changed = True
            if changed:
                other.triggerRepaint()
                try:
                    other.emitStyleChanged()
                except Exception:
                    pass
                outlined.append(other.name())
    except Exception:
        return outlined
    return outlined


# ---------------------------------------------------------------------------
# Engine 2: Automatic Postcondition & Invariant Checks
# ---------------------------------------------------------------------------

_AREA_UNITS = {
    "ha": 1e-4,
    "hectare": 1e-4,
    "hectares": 1e-4,
    "km2": 1e-6,
    "sqkm": 1e-6,
    "m2": 1.0,
    "sqm": 1.0,
}

_LENGTH_UNITS = {
    "km": 1e-3,
    "kilometer": 1e-3,
    "kilometers": 1e-3,
    "m": 1.0,
    "meter": 1.0,
    "meters": 1.0,
}

_NORM_DIFF_RE = re.compile(r"\([^)]*-[^)]*\)\s*/\s*\([^)]*\+[^)]*\)")


def _parse_field_unit(field_name: str, geom_kind: str) -> Optional[tuple[str, str, float]]:
    """Infer ``(measure, unit_label, factor_from_si)`` from a field name and geometry kind."""
    fname = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(field_name or "")).replace("²", "2").lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", fname) if t]
    if not tokens:
        return None
    if geom_kind == "polygon":
        for tok in tokens:
            if tok in _AREA_UNITS and (
                tok in ("hectare", "hectares", "sqkm", "sqm")
                or any(w in tokens for w in ("area", "surf", "size", "parcel", "poly", "ha", "km2", "m2"))
            ):
                if len(tokens) > 1 or tok in ("hectare", "hectares", "sqkm", "sqm"):
                    return ("area", tok, _AREA_UNITS[tok])
        if any(w in tokens for w in ("perim", "perimeter")):
            for tok in tokens:
                if tok in _LENGTH_UNITS:
                    return ("length", tok, _LENGTH_UNITS[tok])
    elif geom_kind == "line":
        if any(w in tokens for w in ("len", "length", "dist", "distance", "road", "seg")):
            for tok in tokens:
                if tok in _LENGTH_UNITS:
                    return ("length", tok, _LENGTH_UNITS[tok])
    return None


def check_field_unit_physics(layer, field_name: str) -> Optional[dict[str, Any]]:
    """Compare stored attribute values against ellipsoidal QgsDistanceArea measurements."""
    try:
        from qgis.core import Qgis, QgsDistanceArea, QgsProject, QgsVectorLayer

        if not isinstance(layer, QgsVectorLayer) or not field_name:
            return None
        if field_name not in layer.fields().names():
            return None
        gtype = layer.geometryType()
        geom_kind = (
            "polygon" if gtype == Qgis.GeometryType.Polygon
            else "line" if gtype == Qgis.GeometryType.Line
            else ""
        )
        parsed = _parse_field_unit(field_name, geom_kind)
        if parsed is None:
            return None
        measure, unit_label, factor = parsed

        proj = QgsProject.instance()
        da = QgsDistanceArea()
        da.setSourceCrs(layer.crs(), proj.transformContext())
        ellip = str(proj.ellipsoid() or "")
        da.setEllipsoid(ellip if ellip and ellip.upper() != "NONE" else "EPSG:7030")

        ratios: list[float] = []
        for idx, feat in enumerate(layer.getFeatures()):
            if idx >= 50:
                break
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                continue
            raw_val = feat[field_name]
            try:
                attr_val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(attr_val) or attr_val <= 0.0:
                continue
            try:
                si_val = float(da.measureArea(geom) if measure == "area" else da.measureLength(geom))
            except Exception:
                continue
            expected = si_val * factor
            if math.isfinite(expected) and expected > 0.0:
                ratios.append(attr_val / expected)

        if not ratios:
            return None
        med_ratio = float(statistics.median(ratios))
        out: dict[str, Any] = {
            "field": field_name,
            "measure": measure,
            "unit": unit_label,
            "median_ratio": round(med_ratio, 4),
            "sampled": len(ratios),
        }
        if med_ratio < 0.5 or med_ratio > 2.0:
            out["warning"] = (
                f"Unit mismatch on '{field_name}' (expected {measure} in {unit_label}): "
                f"stored values are {med_ratio:.4g}x the ellipsoidal {unit_label} measurement."
            )
        return out
    except Exception:
        return None


def check_raster_index_range(layer, expression: str = "") -> Optional[dict[str, Any]]:
    """Warn when a normalized-difference raster index falls outside [-1.05, 1.05]."""
    try:
        expr = str(expression or "").strip()
        if not expr or not _NORM_DIFF_RE.search(expr):
            return None
        if not _is_local_gdal_raster(layer):
            return None
        prov = layer.dataProvider()
        flags = _raster_stat_flag("Min") | _raster_stat_flag("Max")
        stats = prov.bandStatistics(1, flags, layer.extent(), 100000)
        lo = float(stats.minimumValue)
        hi = float(stats.maximumValue)
        if not (math.isfinite(lo) and math.isfinite(hi)):
            return None
        out: dict[str, Any] = {"min": round(lo, 4), "max": round(hi, 4)}
        if lo < -1.05 or hi > 1.05:
            out["warning"] = (
                f"Normalized difference raster '{layer.name()}' has values [{lo:.3f}, {hi:.3f}] "
                f"outside expected [-1, 1] bounds — check band scaling or formula."
            )
        return out
    except Exception:
        return None


def verify_processing_postconditions(
    algorithm_id: str,
    parameters: dict,
    results: dict,
) -> Optional[dict[str, Any]]:
    """Inspect real QGIS outputs after a Processing run and return structured checks."""
    try:
        from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

        alg_id_low = str(algorithm_id or "").lower()
        params = parameters if isinstance(parameters, dict) else {}
        res = results if isinstance(results, dict) else {}

        inp_lyr = _resolve_layer(params.get("INPUT") or params.get("INPUT_RASTER"))
        # Locate primary output layer
        out_lyr = None
        for key in ("OUTPUT", "OUTPUT_LAYER", "OUTPUT_RASTER"):
            if key in res:
                cand = _resolve_layer(res[key])
                if cand is not None:
                    out_lyr = cand
                    break
        if out_lyr is None:
            for val in res.values():
                cand = _resolve_layer(val)
                if cand is not None:
                    out_lyr = cand
                    break

        checks: dict[str, Any] = {}
        warnings: list[str] = []

        # 1) Feature counts & empty output
        features_in = None
        features_out = None
        if isinstance(inp_lyr, QgsVectorLayer):
            try:
                features_in = int(inp_lyr.featureCount())
                checks["features_in"] = features_in
            except Exception:
                pass
        if isinstance(out_lyr, QgsVectorLayer):
            try:
                features_out = int(out_lyr.featureCount())
                checks["features_out"] = features_out
            except Exception:
                pass
        if features_in and features_out == 0:
            warnings.append(
                f"output_empty: {features_in} features in, 0 out."
            )

        # 2) Overlay non-overlap
        if alg_id_low in OVERLAY_ALGS:
            ov_lyr = _resolve_layer(
                params.get("OVERLAY") or params.get("MASK") or params.get("INTERSECT")
            )
            e1 = layer_extent_wgs84(inp_lyr)
            e2 = layer_extent_wgs84(ov_lyr)
            if e1 is not None and e2 is not None and not e1.intersects(e2):
                checks["no_overlap"] = True
                warnings.append("no_overlap: input and overlay/mask extents do not intersect.")

        # 2b) Partial raster-vs-mask coverage check for cliprasterbymasklayer
        if alg_id_low == "gdal:cliprasterbymasklayer" and isinstance(inp_lyr, QgsRasterLayer):
            ov_lyr = _resolve_layer(params.get("MASK"))
            e1 = layer_extent_wgs84(inp_lyr)
            e2 = layer_extent_wgs84(ov_lyr)
            if e1 is not None and e2 is not None and e1.intersects(e2):
                inter = e1.intersect(e2)
                mask_area = max(0.0, float(e2.width()) * float(e2.height()))
                if mask_area > 0.0:
                    cov_pct = min(100.0, max(0.0, 100.0 * max(0.0, float(inter.width()) * float(inter.height())) / mask_area))
                    checks["raster_mask_coverage_pct"] = round(cov_pct, 1)
                    if cov_pct < 95.0:
                        warnings.append(
                            f"PARTIAL_RASTER_COVERAGE: Input raster covers only {round(cov_pct, 1)}% of mask "
                            f"'{ov_lyr.name()}'. Study area likely spans multiple DEM/STAC tiles — load & mosaic "
                            "all intersecting tiles with load_cog_layer(urls=[...]) before clipping."
                        )

        # 3) Unexpected CRS drift
        crs_in = inp_lyr.crs().authid() if inp_lyr is not None and inp_lyr.crs().isValid() else ""
        crs_out = out_lyr.crs().authid() if out_lyr is not None and out_lyr.crs().isValid() else ""
        if crs_in:
            checks["crs_in"] = crs_in
        if crs_out:
            checks["crs_out"] = crs_out
        if (
            crs_in
            and crs_out
            and crs_in != crs_out
            and not any(k in alg_id_low for k in ("reproject", "warp", "project", "assignprojection"))
            and not params.get("TARGET_CRS")
        ):
            warnings.append(f"crs_changed: {crs_in} -> {crs_out} unexpectedly.")

        # 4) Unit-factor physics check on field calculator outputs
        if alg_id_low in FIELD_CALC_ALGS and isinstance(out_lyr, QgsVectorLayer):
            fname = str(params.get("FIELD_NAME") or "").strip()
            if fname:
                uf = check_field_unit_physics(out_lyr, fname)
                if uf:
                    checks["unit_factor"] = uf
                    if uf.get("warning"):
                        warnings.append(uf["warning"])

        # 5) Normalized-difference raster index range check
        if alg_id_low in RASTER_CALC_ALGS and isinstance(out_lyr, QgsRasterLayer):
            expr = str(params.get("EXPRESSION") or params.get("FORMULA") or "")
            idx_chk = check_raster_index_range(out_lyr, expr)
            if idx_chk:
                checks["index_range"] = idx_chk
                if idx_chk.get("warning"):
                    warnings.append(idx_chk["warning"])

        # 6) Sampled invalid/empty output geometries
        if isinstance(out_lyr, QgsVectorLayer):
            sampled = 0
            invalid = 0
            empty = 0
            for idx, feat in enumerate(out_lyr.getFeatures()):
                if idx >= 50:
                    break
                sampled += 1
                geom = feat.geometry()
                if geom is None or geom.isNull() or geom.isEmpty():
                    empty += 1
                else:
                    try:
                        if not geom.isGeosValid():
                            invalid += 1
                    except Exception:
                        pass
            if invalid > 0 or empty > 0:
                checks["invalid_geometries"] = {
                    "sampled": sampled,
                    "invalid": invalid,
                    "empty": empty,
                }
                warnings.append(
                    f"Output '{out_lyr.name()}' has {invalid} invalid and {empty} empty "
                    f"geometries in {sampled} sampled features."
                )

        # 7) Terrain Web Mercator / latitude distortion
        if alg_id_low in TERRAIN_DERIVATIVE_ALGS and isinstance(inp_lyr, QgsRasterLayer):
            crs = inp_lyr.crs()
            auth = (crs.authid() or "").upper() if crs is not None and crs.isValid() else ""
            if auth == "EPSG:3857" or "mercator" in (crs.description() or "").lower():
                ext_wgs = layer_extent_wgs84(inp_lyr)
                if ext_wgs is not None:
                    mid_lat = abs(float(ext_wgs.center().y()))
                    if mid_lat > 15.0:
                        scale_err = 1.0 / max(0.01, math.cos(math.radians(mid_lat)))
                        warnings.append(
                            f"Terrain CRS distortion: '{inp_lyr.name()}' is in {auth or 'Mercator'} "
                            f"at |lat|={mid_lat:.1f} deg (horizontal stretch {scale_err:.2f}x); "
                            f"reproject to UTM or scale Z_FACTOR before slope/hillshade."
                        )

        # 8) Placement / cover report
        if out_lyr is not None and QgsProject.instance().mapLayer(out_lyr.id()) is not None:
            cover = layer_cover_report(out_lyr)
            if cover:
                checks["placement"] = cover
                if cover.get("hidden_by"):
                    warnings.append(
                        f"Layer '{out_lyr.name()}' is hidden below '{cover['hidden_by']}'; reorder layers."
                    )

        if warnings:
            checks["warnings"] = warnings
        return checks or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Engine 4: Statistical Cartography QA & Mechanical Print-Layout QA
# ---------------------------------------------------------------------------

def sample_skewness(values: list[float]) -> Optional[float]:
    """Compute sample skewness g1 for >= 8 finite numeric values."""
    clean = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            clean.append(f)
    n = len(clean)
    if n < 8:
        return None
    mean = sum(clean) / n
    diffs = [x - mean for x in clean]
    m2 = sum(d * d for d in diffs) / n
    if m2 <= 0.0:
        return None
    m3 = sum(d * d * d for d in diffs) / n
    return m3 / (m2 ** 1.5)


def choose_graduated_method(
    field: str,
    values: list[float],
    requested_method: str = "auto",
) -> dict[str, Any]:
    """Select graduated classification method from data skewness."""
    req = str(requested_method or "auto").strip().lower()
    clean = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            clean.append(f)

    skew = sample_skewness(clean)
    if req in ("auto", ""):
        if skew is not None and abs(skew) >= 1.0:
            chosen = "quantile"
        else:
            chosen = "equal"
    else:
        chosen = "equal" if req.startswith("equal") else "quantile"

    out: dict[str, Any] = {
        "method": chosen,
        "skewness": round(skew, 3) if skew is not None else None,
    }
    distinct = sorted(set(clean))
    if 0 < len(distinct) <= 7 and all(v == int(v) for v in distinct):
        shown = ", ".join(str(int(v)) for v in distinct)
        out["categorical_hint"] = (
            f"Field '{field}' has only {len(distinct)} distinct integer values ({shown}); "
            f"consider mode='categorized' instead of graduated."
        )
    return out


def rgb_to_lab(qcolor) -> tuple[float, float, float]:
    """Convert a QColor (or (r, g, b) tuple) to CIE L*a*b*."""
    if hasattr(qcolor, "red"):
        r_raw, g_raw, b_raw = qcolor.red(), qcolor.green(), qcolor.blue()
    else:
        r_raw, g_raw, b_raw = qcolor[0], qcolor[1], qcolor[2]

    def _lin(ch: float) -> float:
        c = ch / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = _lin(r_raw), _lin(g_raw), _lin(b_raw)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def _f(t: float) -> float:
        return t ** (1.0 / 3.0) if t > 0.008856 else 7.787 * t + 16.0 / 116.0

    fx, fy, fz = _f(x), _f(y), _f(z)
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


def delta_e_lab(c1, c2) -> float:
    """Return Euclidean CIE76 delta-E perceptual color distance."""
    l1, a1, b1 = rgb_to_lab(c1)
    l2, a2, b2 = rgb_to_lab(c2)
    return math.sqrt((l1 - l2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2)


def assess_vector_style_qa(
    layer,
    renderer,
    field: str = "",
    method: str = "",
    values: Optional[list[float]] = None,
) -> dict[str, Any]:
    """Audit graduated/categorized vector renderers for dominant classes and low color contrast."""
    qa: dict[str, Any] = {}
    warnings: list[str] = []
    try:
        from qgis.core import QgsCategorizedSymbolRenderer, QgsGraduatedSymbolRenderer

        colors = []
        if isinstance(renderer, QgsGraduatedSymbolRenderer):
            ranges = list(renderer.ranges())
            colors = [r.symbol().color() for r in ranges if r.symbol() is not None]
            vals = list(values) if values is not None else []
            if not vals and field:
                for idx, feat in enumerate(layer.getFeatures()):
                    if idx >= 20000:
                        break
                    try:
                        fv = float(feat[field])
                        if math.isfinite(fv):
                            vals.append(fv)
                    except (TypeError, ValueError):
                        continue
            skew = sample_skewness(vals)
            if skew is not None:
                qa["skewness"] = round(skew, 3)
            if vals and ranges:
                counts = [0] * len(ranges)
                for fv in vals:
                    for i, r in enumerate(ranges):
                        lo = float(r.lowerValue())
                        hi = float(r.upperValue())
                        if (i == 0 and lo <= fv <= hi) or (lo < fv <= hi):
                            counts[i] += 1
                            break
                qa["class_counts"] = counts
                total = sum(counts)
                if total > 0 and str(method or "").lower().startswith("equal"):
                    max_share = max(counts) / total
                    if max_share >= 0.70:
                        qa["dominant_class_share"] = round(max_share, 3)
                        warnings.append(
                            f"Dominant class holds {max_share * 100:.0f}% of features under equal-interval "
                            f"classification on '{field}'; consider method='quantile'."
                        )
        elif isinstance(renderer, QgsCategorizedSymbolRenderer):
            cats = list(renderer.categories())
            colors = [c.symbol().color() for c in cats if c.symbol() is not None]

        # Pairwise CIELAB delta-E check (up to 16 classes)
        sample_cols = colors[:16]
        if len(sample_cols) >= 2:
            min_de = float("inf")
            for i in range(len(sample_cols)):
                for j in range(i + 1, len(sample_cols)):
                    de = delta_e_lab(sample_cols[i], sample_cols[j])
                    if de < min_de:
                        min_de = de
            if math.isfinite(min_de):
                qa["min_delta_e"] = round(min_de, 2)
                if min_de < 10.0:
                    warnings.append(
                        f"Low perceptual color contrast detected (min CIELAB delta-E={min_de:.1f} < 10); "
                        f"adjacent classes may be hard to distinguish."
                    )
    except Exception:
        pass

    if warnings:
        qa["warnings"] = warnings
    return qa


def assess_layout_quality(
    layout,
    auto_clamp_offpage: bool = False,
) -> dict[str, Any]:
    """Audit layout item page containment and overlay collisions in mm."""
    from qgis.core import (
        QgsLayoutItem,
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemPage,
        QgsLayoutItemPicture,
        QgsLayoutItemScaleBar,
        QgsLayoutPoint,
        QgsUnitTypes,
    )

    MM = QgsUnitTypes.LayoutUnit.LayoutMillimeters
    tol = 0.5
    off_page_items: list[str] = []
    clamped_items: list[str] = []
    overlaps: list[dict[str, Any]] = []
    warnings: list[str] = []

    def _item_label(item) -> str:
        try:
            given = str(item.id() or "").strip()
        except Exception:
            given = ""
        return given or type(item).__name__.replace("QgsLayoutItem", "").lower()

    def _to_mm(val: float) -> float:
        try:
            return float(layout.convertFromLayoutUnits(float(val), MM).length())
        except Exception:
            return float(val)

    def _scene_box_mm(item) -> tuple[float, float, float, float]:
        r = item.sceneBoundingRect()
        return (_to_mm(r.x()), _to_mm(r.y()), _to_mm(r.width()), _to_mm(r.height()))

    pages = layout.pageCollection()
    if pages.pageCount() == 0:
        return {
            "status": "warning",
            "item_count": 0,
            "off_page_items": [],
            "clamped_items": [],
            "overlaps": [],
            "warnings": ["Layout has no pages."],
        }

    p0 = pages.page(0)
    pr = p0.mapRectToScene(p0.rect())
    px, py, pw, ph = _to_mm(pr.x()), _to_mm(pr.y()), _to_mm(pr.width()), _to_mm(pr.height())

    items = [
        it for it in layout.items()
        if isinstance(it, QgsLayoutItem)
        and not isinstance(it, QgsLayoutItemPage)
        and it.isVisible()
        and not it.excludeFromExports()
    ]

    def _is_off(box: tuple[float, float, float, float]) -> bool:
        x, y, w, h = box
        return (
            x < px - tol
            or y < py - tol
            or (x + w) > px + pw + tol
            or (y + h) > py + ph + tol
        )

    for it in items:
        try:
            box = _scene_box_mm(it)
            name = _item_label(it)
            if not _is_off(box):
                continue
            off_page_items.append(name)
            if auto_clamp_offpage:
                x, y, w, h = box
                target_w = min(w, max(1.0, pw - 2.0))
                target_h = min(h, max(1.0, ph - 2.0))
                new_x = max(px + 1.0, min(x, px + pw - target_w - 1.0))
                new_y = max(py + 1.0, min(y, py + ph - target_h - 1.0))
                it.attemptMove(QgsLayoutPoint(new_x, new_y, MM))
                if target_w < w or target_h < h:
                    from qgis.core import QgsLayoutSize
                    it.attemptResize(QgsLayoutSize(target_w, target_h, MM))
                clamped_items.append(name)
            else:
                warnings.append(f"Item '{name}' extends outside page bounds.")
        except Exception:
            continue

    # Check decorative overlay overlaps (excluding thin dividers and maps/shapes)
    overlay_types = (
        QgsLayoutItemLegend,
        QgsLayoutItemScaleBar,
        QgsLayoutItemPicture,
        QgsLayoutItemLabel,
    )
    overlay_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    for it in items:
        if not isinstance(it, overlay_types):
            continue
        try:
            box = _scene_box_mm(it)
            if box[2] <= 0 or box[3] <= 0 or min(box[2], box[3]) < 1.5:
                continue
            overlay_boxes.append((_item_label(it), box))
        except Exception:
            continue

    for i in range(len(overlay_boxes)):
        n1, (x1, y1, w1, h1) = overlay_boxes[i]
        a1 = w1 * h1
        for j in range(i + 1, len(overlay_boxes)):
            n2, (x2, y2, w2, h2) = overlay_boxes[j]
            a2 = w2 * h2
            ix0, iy0 = max(x1, x2), max(y1, y2)
            ix1, iy1 = min(x1 + w1, x2 + w2), min(y1 + h1, y2 + h2)
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            inter = (ix1 - ix0) * (iy1 - iy0)
            smaller = min(a1, a2)
            if smaller > 0 and (inter / smaller) > 0.10:
                pct = round(100.0 * inter / smaller, 1)
                overlaps.append({"items": [n1, n2], "overlap_pct": pct})
                warnings.append(f"Overlay items '{n1}' and '{n2}' overlap ({pct}%).")

    if clamped_items:
        warnings.append(f"Auto-clamped off-page item(s) inside page bounds: {clamped_items}.")

    status = "warning" if (warnings or off_page_items or overlaps) else "ok"
    return {
        "status": status,
        "item_count": len(items),
        "off_page_items": off_page_items,
        "clamped_items": clamped_items,
        "overlaps": overlaps,
        "warnings": warnings,
    }


_BOUNDARY_WORDS = (
    "boundary", "border", "aoi", "study area", "district",
    "municipality", "region", "extent", "outline", "mask",
)
_CATCHMENT_WORDS = (
    "voronoi", "catchment", "buffer", "corridor", "isochrone", "service area",
)


def ensure_label_halos(layers: list) -> int:
    """Apply a crisp 0.8 mm white halo to any labeled vector layer lacking a text buffer."""
    updated = 0
    try:
        from PyQt6.QtGui import QColor
        from qgis.core import QgsVectorLayer, QgsVectorLayerSimpleLabeling

        for lyr in layers or []:
            if not isinstance(lyr, QgsVectorLayer) or not lyr.isValid():
                continue
            try:
                if not lyr.labelsEnabled():
                    continue
                labeling = lyr.labeling()
                if not isinstance(labeling, QgsVectorLayerSimpleLabeling):
                    continue
                settings = labeling.settings()
                fmt = settings.format()
                buf = fmt.buffer()
                if buf.enabled():
                    continue
                buf.setEnabled(True)
                buf.setSize(0.8)
                buf.setColor(QColor(255, 255, 255))
                buf.setOpacity(0.85)
                fmt.setBuffer(buf)
                settings.setFormat(fmt)
                lyr.setLabeling(QgsVectorLayerSimpleLabeling(settings))
                lyr.triggerRepaint()
                updated += 1
            except Exception:
                continue
    except Exception:
        pass
    return updated


def enforce_cartographic_layer_hygiene(
    iface=None,
    target_layer_ids: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Outline solid boundary polygons, fade opaque catchments/Voronoi, hide raw gray DEMs under hillshade, and enforce layer order."""
    outlined: list[str] = []
    translucented: list[str] = []
    hidden_raw_dems: list[str] = []
    blended_hillshades: list[str] = []
    hidden_duplicate_polygons: list[str] = []
    order: list[str] = []
    try:
        from PyQt6.QtCore import QCoreApplication, QThread
        app = QCoreApplication.instance()
        if app is not None and QThread.currentThread() != app.thread():
            return {
                "outlined": outlined,
                "translucented": translucented,
                "hidden_raw_dems": hidden_raw_dems,
                "blended_hillshades": blended_hillshades,
                "hidden_duplicate_polygons": hidden_duplicate_polygons,
                "order": order,
                "skipped": "off_main_thread",
            }
    except Exception:
        pass
    try:
        from PyQt6.QtGui import QPainter
        from qgis.core import (
            Qgis,
            QgsFillSymbol,
            QgsProject,
            QgsRasterLayer,
            QgsSingleSymbolRenderer,
            QgsVectorLayer,
        )
        from aery_plugin.geospatial_tools import auto_order_layers

        proj = QgsProject.instance()
        root = proj.layerTreeRoot()
        all_layers = list(proj.mapLayers().values())
        visible_layers = [
            l for l in all_layers
            if l is not None and l.isValid() and (root is None or _node_is_visible(root, l.id()))
        ]
        has_context_layers = any(
            (isinstance(l, QgsVectorLayer) and l.geometryType() in (Qgis.GeometryType.Point, Qgis.GeometryType.Line))
            or isinstance(l, QgsRasterLayer)
            for l in visible_layers
        )

        # Hide unstyled raw/clipped singlebandgray DEM rasters when BOTH a visible basemap and hillshade exist
        has_visible_basemap = False
        has_visible_hillshade = False
        for lyr in visible_layers:
            if not isinstance(lyr, QgsRasterLayer):
                continue
            prov_l = str(lyr.providerType() or "").lower()
            src_l = str(lyr.source() or "").lower()
            nm_l = str(lyr.name() or "").lower()
            if prov_l in ("wms", "xyz", "wmts") or "type=xyz" in src_l:
                has_visible_basemap = True
            if lyr.customProperty("aery/hillshade_source") or "hillshade" in nm_l:
                has_visible_hillshade = True
        if has_visible_basemap and has_visible_hillshade and root is not None:
            for lyr in visible_layers:
                if not isinstance(lyr, QgsRasterLayer):
                    continue
                nm_l = str(lyr.name() or "").lower()
                if lyr.customProperty("aery/hillshade_source") or "hillshade" in nm_l:
                    continue
                if not any(k in nm_l for k in ("dem", "elev", "clipraster")):
                    continue
                ren = lyr.renderer()
                if ren is not None and str(ren.type() or "").lower() == "singlebandgray":
                    node = root.findLayer(lyr.id())
                    if node is not None and node.isVisible():
                        node.setItemVisibilityChecked(False)
                        hidden_raw_dems.append(lyr.name())

        # Auto-blend opaque grayscale hillshades so they enhance basemap/land cover instead of covering it
        for lyr in visible_layers:
            if not isinstance(lyr, QgsRasterLayer):
                continue
            nm_l = str(lyr.name() or "").lower()
            if not (lyr.customProperty("aery/hillshade_source") or "hillshade" in nm_l):
                continue
            try:
                if (
                    float(lyr.opacity()) >= 0.85
                    and lyr.blendMode() == QPainter.CompositionMode.CompositionMode_SourceOver
                ):
                    lyr.setBlendMode(QPainter.CompositionMode.CompositionMode_Multiply)
                    lyr.setOpacity(0.35)
                    lyr.triggerRepaint()
                    blended_hillshades.append(lyr.name())
            except Exception:
                continue

        # Auto-hide unstyled duplicate "*(Polygons)" when a matching "*(Points)" sibling is visible
        if root is not None:
            point_prefixes: set[str] = set()
            for lyr in visible_layers:
                if isinstance(lyr, QgsVectorLayer) and lyr.geometryType() == Qgis.GeometryType.Point:
                    nm = str(lyr.name() or "")
                    if nm.lower().endswith(" (points)"):
                        point_prefixes.add(nm[:-9].strip().lower())
            if point_prefixes:
                for lyr in visible_layers:
                    if not isinstance(lyr, QgsVectorLayer) or lyr.geometryType() != Qgis.GeometryType.Polygon:
                        continue
                    nm = str(lyr.name() or "")
                    if not nm.lower().endswith(" (polygons)"):
                        continue
                    prefix = nm[:-11].strip().lower()
                    if (
                        prefix in point_prefixes
                        and not lyr.customProperty("aery/styled")
                        and not bool(lyr.labelsEnabled())
                    ):
                        node = root.findLayer(lyr.id())
                        if node is not None and node.isVisible():
                            node.setItemVisibilityChecked(False)
                            hidden_duplicate_polygons.append(lyr.name())

        for lyr in visible_layers:
            if target_layer_ids is not None and lyr.id() not in target_layer_ids:
                continue
            if not isinstance(lyr, QgsVectorLayer) or lyr.geometryType() != Qgis.GeometryType.Polygon:
                continue
            name_low = (lyr.name() or "").lower()
            is_catchment = any(w in name_low for w in _CATCHMENT_WORDS)
            is_boundary = (not is_catchment) and any(w in name_low for w in _BOUNDARY_WORDS)

            if is_boundary:
                rnd = lyr.renderer()
                if (
                    isinstance(rnd, QgsSingleSymbolRenderer)
                    and layer_paints_fill(lyr)
                    and float(lyr.opacity()) >= 0.75
                ):
                    stroke_color = "#0f172a"
                    stroke_width = "0.8"
                    try:
                        sym = rnd.symbol()
                        if sym is not None and sym.symbolLayerCount() > 0:
                            props = sym.symbolLayer(0).properties() or {}
                            c_raw = str(props.get("outline_color") or "").strip()
                            if c_raw and not c_raw.endswith(",0"):
                                stroke_color = c_raw
                            w_raw = float(props.get("outline_width") or 0.0)
                            if w_raw > 0.8:
                                stroke_width = str(w_raw)
                    except Exception:
                        pass
                    new_sym = QgsFillSymbol.createSimple({
                        "color": "0,0,0,0",
                        "outline_color": stroke_color,
                        "outline_width": stroke_width,
                    })
                    lyr.setRenderer(QgsSingleSymbolRenderer(new_sym))
                    lyr.triggerRepaint()
                    outlined.append(lyr.name())
            elif is_catchment and has_context_layers:
                if layer_paints_fill(lyr) and float(lyr.opacity()) >= 0.75:
                    lyr.setOpacity(0.38)
                    lyr.triggerRepaint()
                    translucented.append(lyr.name())

        order = auto_order_layers(iface=iface)
        drop_empty_purpose_groups(proj)
    except Exception:
        pass

    return {
        "outlined": outlined,
        "translucented": translucented,
        "hidden_raw_dems": hidden_raw_dems,
        "blended_hillshades": blended_hillshades,
        "hidden_duplicate_polygons": hidden_duplicate_polygons,
        "order": order,
    }


PURPOSE_GROUP_PROP = "aery/purpose_group"
PURPOSE_GROUP_TITLES = {
    "results": "Aery Results",
    "reference": "Aery Reference",
}


def retire_layer_safely(project, layer_id: str, *, force: bool = False) -> tuple[bool, str]:
    """Remove a layer from ``project`` unless it has unsaved user edits (unless ``force=True``)."""
    layer = project.mapLayer(layer_id)
    if layer is None:
        return True, "already removed"
    name = layer.name()
    if (
        not force
        and hasattr(layer, "isEditable")
        and layer.isEditable()
        and hasattr(layer, "isModified")
        and layer.isModified()
    ):
        return (
            False,
            f"Refused to remove '{name}': layer has unsaved edits in QGIS. Save or discard edits first.",
        )
    project.removeMapLayer(layer_id)
    return True, f"Removed '{name}'"


def drop_empty_purpose_groups(project=None) -> list[str]:
    """Remove empty layer tree groups managed by Aery purpose organization."""
    dropped: list[str] = []
    try:
        from qgis.core import QgsProject

        proj = project if project is not None else QgsProject.instance()
        root = proj.layerTreeRoot()
        if root is None:
            return dropped
        for group in list(root.findGroups()):
            if group.customProperty(PURPOSE_GROUP_PROP) and not group.children():
                parent = group.parent()
                if parent is not None:
                    dropped.append(group.name())
                    parent.removeChildNode(group)
    except Exception:
        pass
    return dropped


def classify_layer_purpose(layer, root=None) -> str:
    """Classify a layer as ``'reference'`` (basemap/hidden/boundary) or ``'results'``."""
    try:
        if _is_basemap_layer(layer):
            return "reference"
        if root is not None and not _node_is_visible(root, layer.id()):
            return "reference"
        from qgis.core import Qgis, QgsVectorLayer

        if isinstance(layer, QgsVectorLayer) and layer.geometryType() == Qgis.GeometryType.Polygon:
            name_low = str(layer.name() or "").lower()
            if any(w in name_low for w in _BOUNDARY_WORDS) and not any(
                w in name_low for w in _CATCHMENT_WORDS
            ):
                return "reference"
    except Exception:
        pass
    return "results"


def _ensure_purpose_group(root, purpose: str):
    for group in root.findGroups():
        if group.customProperty(PURPOSE_GROUP_PROP) == purpose:
            return group
    title = PURPOSE_GROUP_TITLES[purpose]
    insert_at = 0 if purpose == "results" else len(root.children())
    group = root.insertGroup(insert_at, title)
    group.setCustomProperty(PURPOSE_GROUP_PROP, purpose)
    return group


def organize_layers_by_purpose(
    iface=None,
    layer_ids: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Non-destructively organize layers into 'Aery Results' and 'Aery Reference' groups.

    Only moves top-level layers (or layers already inside Aery purpose groups);
    never disturbs layers placed inside custom user-created groups.
    """
    results_names: list[str] = []
    reference_names: list[str] = []
    dropped: list[str] = []
    try:
        from qgis.core import QgsLayerTreeLayer, QgsProject

        proj = QgsProject.instance()
        root = proj.layerTreeRoot()
        if root is None:
            return {"results": results_names, "reference": reference_names, "dropped_groups": dropped}

        candidates: list[tuple[Any, Any]] = []
        for lyr in proj.mapLayers().values():
            if lyr is None or not lyr.isValid():
                continue
            if layer_ids is not None and lyr.id() not in layer_ids:
                continue
            node = root.findLayer(lyr.id())
            if not isinstance(node, QgsLayerTreeLayer):
                continue
            parent = node.parent()
            if parent is root or (
                parent is not None and parent.customProperty(PURPOSE_GROUP_PROP) in PURPOSE_GROUP_TITLES
            ):
                candidates.append((lyr, node))

        for lyr, node in candidates:
            purpose = classify_layer_purpose(lyr, root=root)
            lyr.setCustomProperty("aery/purpose", purpose)
            target_group = _ensure_purpose_group(root, purpose)
            cur_parent = node.parent()
            if cur_parent is not target_group:
                clone = node.clone()
                target_group.addChildNode(clone)
                if cur_parent is not None:
                    cur_parent.removeChildNode(node)
            if purpose == "results":
                results_names.append(lyr.name())
            else:
                reference_names.append(lyr.name())

        # Keep "Aery Results" above "Aery Reference" if both exist at top level
        res_grp = next((g for g in root.findGroups() if g.customProperty(PURPOSE_GROUP_PROP) == "results"), None)
        ref_grp = next((g for g in root.findGroups() if g.customProperty(PURPOSE_GROUP_PROP) == "reference"), None)
        if res_grp is not None and ref_grp is not None:
            children = list(root.children())
            if res_grp in children and ref_grp in children and children.index(res_grp) > children.index(ref_grp):
                clone = res_grp.clone()
                root.insertChildNode(0, clone)
                root.removeChildNode(res_grp)

        dropped = drop_empty_purpose_groups(proj)
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()
    except Exception:
        pass

    return {
        "results": results_names,
        "reference": reference_names,
        "dropped_groups": dropped,
    }
