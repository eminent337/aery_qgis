"""Professional GIS tools for AeryQGIS (styling, querying, 3D terrain, .model3, OGC).

Designed to eliminate brittle ``run_qgis_code`` fallbacks on everyday desktop GIS
workflows in QGIS 4 / PyQt6.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
from typing import Any, Optional

_OPEN_3D_CANVASES: list[Any] = []
_OPEN_MODEL_DESIGNERS: list[Any] = []
_ACTIVE_HILLSHADE_TASKS: list[Any] = []


def _is_remote_raster_source(layer) -> bool:
    """Return True for remote HTTP(S) / /vsicurl/ raster sources whose stats reads can block."""
    try:
        src = str(layer.source() or "").strip().lower()
    except Exception:
        src = ""
    return src.startswith(("http://", "https://", "/vsicurl/http://", "/vsicurl/https://"))

_COLORMAP_STOPS: dict[str, list[tuple[float, str]]] = {
    "terrain": [
        (0.00, "#1d4e89"),
        (0.20, "#2d8a4e"),
        (0.45, "#a6d96a"),
        (0.65, "#fdae61"),
        (0.85, "#a6611a"),
        (1.00, "#f7f7f7"),
    ],
    "viridis": [
        (0.00, "#440154"),
        (0.25, "#3b528b"),
        (0.50, "#21918c"),
        (0.75, "#5ec962"),
        (1.00, "#fde725"),
    ],
    "turbo": [
        (0.00, "#30123b"),
        (0.25, "#28bbec"),
        (0.50, "#a2fc3c"),
        (0.75, "#fb8022"),
        (1.00, "#7a0403"),
    ],
    "rdylgn": [
        (0.00, "#d73027"),
        (0.25, "#fc8d59"),
        (0.50, "#ffffbf"),
        (0.75, "#91cf60"),
        (1.00, "#1a9850"),
    ],
    "blues": [
        (0.00, "#f7fbff"),
        (0.33, "#9ecae1"),
        (0.66, "#3182bd"),
        (1.00, "#08306b"),
    ],
    "reds": [
        (0.00, "#fff5f0"),
        (0.33, "#fc9272"),
        (0.66, "#de2d26"),
        (1.00, "#67000d"),
    ],
    "spectral": [
        (0.00, "#9e0142"),
        (0.25, "#f46d43"),
        (0.50, "#ffffbf"),
        (0.75, "#66c2a5"),
        (1.00, "#5e4fa2"),
    ],
    "magma": [
        (0.00, "#000004"),
        (0.25, "#51127c"),
        (0.50, "#b73779"),
        (0.75, "#fc8961"),
        (1.00, "#fcfdbf"),
    ],
    "gray": [
        (0.00, "#111111"),
        (1.00, "#f5f5f5"),
    ],
}

_STYLE_RAMP_NAMES: dict[str, str] = {
    "viridis": "Viridis",
    "turbo": "Turbo",
    "rdylgn": "RdYlGn",
    "blues": "Blues",
    "reds": "Reds",
    "spectral": "Spectral",
    "magma": "Magma",
}


def _find_layer(layer_name: str, *, vector_only: bool = False, raster_only: bool = False):
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    proj = QgsProject.instance()
    layers = list(proj.mapLayers().values())
    if vector_only:
        layers = [l for l in layers if isinstance(l, QgsVectorLayer)]
    elif raster_only:
        layers = [l for l in layers if isinstance(l, QgsRasterLayer)]

    q = str(layer_name or "").strip()
    if not q:
        return None
    hit = next((l for l in layers if l.name() == q or l.id() == q), None)
    if hit is None:
        ql = q.lower()
        hit = next((l for l in layers if l.name().lower() == ql), None)
    if hit is None:
        ql = q.lower()
        hit = next((l for l in layers if ql in l.name().lower()), None)
    return hit


def _apply_blend_mode(layer, blend_mode: str) -> None:
    if not blend_mode:
        return
    try:
        from PyQt6.QtGui import QPainter

        modes = {
            "normal": QPainter.CompositionMode.CompositionMode_SourceOver,
            "multiply": QPainter.CompositionMode.CompositionMode_Multiply,
            "overlay": QPainter.CompositionMode.CompositionMode_Overlay,
            "screen": QPainter.CompositionMode.CompositionMode_Screen,
        }
        cm = modes.get(str(blend_mode).strip().lower())
        if cm is not None and hasattr(layer, "setBlendMode"):
            layer.setBlendMode(cm)
    except Exception:
        pass


def _build_vector_symbol(
    geom_type,
    color: str,
    outline_only: bool,
    outline_color: str,
    outline_width: float,
    marker_size: Optional[float] = None,
):
    from qgis.core import Qgis, QgsFillSymbol, QgsLineSymbol, QgsMarkerSymbol

    if geom_type == Qgis.GeometryType.Point:
        props = {
            "color": color,
            "outline_color": outline_color,
            "outline_width": str(outline_width),
        }
        if marker_size is not None:
            props["size"] = str(max(0.5, float(marker_size)))
        return QgsMarkerSymbol.createSimple(props)
    if geom_type == Qgis.GeometryType.Line:
        return QgsLineSymbol.createSimple({
            "color": outline_color or color,
            "width": str(outline_width),
        })
    fill = "0,0,0,0" if outline_only else color
    props = {
        "color": fill,
        "outline_color": outline_color,
        "outline_width": str(outline_width),
    }
    if outline_only:
        props["style"] = "no"
    return QgsFillSymbol.createSimple(props)


def apply_pro_layer_style(
    layer_name: str,
    mode: str = "auto",
    color: str = "#19868f",
    outline_only: bool = False,
    outline_color: str = "",
    outline_width: float = 0.8,
    colormap: str = "terrain",
    band: int = 1,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    discrete: bool = False,
    field: str = "",
    classes: int = 5,
    method: str = "quantile",
    opacity: Optional[float] = None,
    blend_mode: str = "",
    label_field: str = "",
    marker_size: Optional[float] = None,
    # Optional extra kwargs for Wave 1 cartography features
    null_class_color: str = "",
    null_class_label: str = "No data",
    iface=None,
) -> dict[str, Any]:
    """Apply professional symbology to both vector and raster layers in QGIS 4."""
    from PyQt6.QtGui import QColor, QFont
    from qgis.core import (
        Qgis,
        QgsCategorizedSymbolRenderer,
        QgsClassificationEqualInterval,
        QgsClassificationQuantile,
        QgsColorRampShader,
        QgsGraduatedSymbolRenderer,
        QgsPalLayerSettings,
        QgsProject,
        QgsRasterLayer,
        QgsRasterShader,
        QgsRendererCategory,
        QgsSingleBandGrayRenderer,
        QgsSingleBandPseudoColorRenderer,
        QgsSingleSymbolRenderer,
        QgsStyle,
        QgsTextBufferSettings,
        QgsTextFormat,
        QgsVectorLayer,
        QgsVectorLayerSimpleLabeling,
    )

    layer = _find_layer(layer_name)
    if layer is None:
        avail = [l.name() for l in QgsProject.instance().mapLayers().values()]
        raise ValueError(f"Layer '{layer_name}' not found. Available: {avail}")

    req_mode = str(mode or "auto").strip().lower()
    cmap_key = str(colormap or "terrain").strip().lower()
    if cmap_key not in _COLORMAP_STOPS:
        cmap_key = "terrain"

    notes: list[str] = []
    style_qa: dict[str, Any] = {}

    if isinstance(layer, QgsRasterLayer):
        prov = layer.dataProvider()
        is_wms = (layer.providerType() or "").lower() == "wms"
        applied_mode = req_mode

        if is_wms:
            # Live XYZ/WMS streams are pre-rendered RGB tiles — only opacity/blend mode apply.
            if opacity is not None:
                _op = max(0.0, min(1.0, float(opacity)))
                if layer.renderer() is not None and hasattr(layer.renderer(), "setOpacity"):
                    layer.renderer().setOpacity(_op)
                elif hasattr(layer, "setOpacity"):
                    layer.setOpacity(_op)
            _apply_blend_mode(layer, blend_mode)
            applied_mode = "tile_opacity_blend"
            notes.append(
                "Layer is a pre-rendered XYZ/WMS tile stream; applied opacity/blend_mode only. "
                "Pseudocolor ramps require a local GDAL raster."
            )
        else:
            b = max(1, min(int(band or 1), max(1, layer.bandCount())))
            if req_mode == "keep":
                applied_mode = "keep"
            elif req_mode in ("auto", "pseudocolor", "single"):
                # Auto-detect discrete integer class rasters in mode="auto"
                _paletted_applied = False
                if req_mode == "auto" and not discrete and not _is_remote_raster_source(layer) and layer.bandCount() >= b:
                    try:
                        from aery_plugin.cartography_engine import (
                            build_paletted_raster_renderer,
                            detect_discrete_raster_codes,
                        )
                        _codes = detect_discrete_raster_codes(layer, band=b)
                        if _codes:
                            layer.setRenderer(build_paletted_raster_renderer(layer, _codes, band=b))
                            applied_mode = f"paletted:{len(_codes)} classes"
                            _paletted_applied = True
                    except Exception:
                        _paletted_applied = False
                if not _paletted_applied:
                    lo = float(min_val) if min_val is not None else None
                    hi = float(max_val) if max_val is not None else None
                    if (lo is None or hi is None) and _is_remote_raster_source(layer):
                        if lo is None:
                            lo = 0.0
                        if hi is None:
                            hi = 255.0 if cmap_key == "gray" else 3000.0
                        notes.append(
                            f"Remote COG detected; skipped blocking bandStatistics() HTTP read and used "
                            f"estimated range {lo:g}..{hi:g}. Pass min_val/max_val for a custom stretch."
                        )
                    elif lo is None or hi is None:
                        try:
                            stats = prov.bandStatistics(b)
                            if lo is None:
                                lo = float(stats.minimumValue)
                            if hi is None:
                                hi = float(stats.maximumValue)
                        except Exception:
                            pass
                    if lo is None or hi is None or hi <= lo:
                        lo, hi = 0.0, 255.0

                    ramp = QgsColorRampShader()
                    ramp.setColorRampType(
                        QgsColorRampShader.Type.Discrete if discrete else QgsColorRampShader.Type.Interpolated
                    )
                    stops = _COLORMAP_STOPS[cmap_key]
                    items = [
                        QgsColorRampShader.ColorRampItem(
                            lo + (hi - lo) * frac,
                            QColor(hex_col),
                            f"{lo + (hi - lo) * frac:.1f}",
                        )
                        for frac, hex_col in stops
                    ]
                    ramp.setColorRampItemList(items)
                    shader = QgsRasterShader()
                    shader.setRasterShaderFunction(ramp)
                    renderer = QgsSingleBandPseudoColorRenderer(prov, b, shader)
                    layer.setRenderer(renderer)
                    applied_mode = f"pseudocolor:{cmap_key} ({lo:.2f}..{hi:.2f})"
            elif req_mode == "gray":
                renderer = QgsSingleBandGrayRenderer(prov, b)
                layer.setRenderer(renderer)
                applied_mode = "gray"
            else:
                notes.append(f"Unsupported raster style mode '{req_mode}', kept existing renderer.")

            if opacity is not None:
                _op = max(0.0, min(1.0, float(opacity)))
                if layer.renderer() is not None and hasattr(layer.renderer(), "setOpacity"):
                    layer.renderer().setOpacity(_op)
                elif hasattr(layer, "setOpacity"):
                    layer.setOpacity(_op)
            _apply_blend_mode(layer, blend_mode)

        layer.triggerRepaint()
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()
        return {
            "success": True,
            "layer_name": layer.name(),
            "layer_type": "raster",
            "applied_mode": applied_mode,
            "opacity": opacity,
            "blend_mode": blend_mode or "normal",
            **({"notes": notes} if notes else {}),
        }

    if isinstance(layer, QgsVectorLayer):
        gt = layer.geometryType()
        if (
            gt == Qgis.GeometryType.Polygon
            and not bool(outline_only)
            and opacity is not None
            and float(opacity) <= 0.01
            and (bool(outline_color) or outline_width is not None)
        ):
            outline_only = True
            opacity = 1.0
            notes.append(
                "opacity=0 with outline_color/outline_width on a polygon auto-enabled outline_only=True "
                "(transparent fill, layer opacity 1.0) so the boundary stays visible."
            )
        if gt == Qgis.GeometryType.Line:
            eff_outline = outline_color or color or "#0f172a"
        elif gt == Qgis.GeometryType.Polygon and outline_only:
            eff_outline = outline_color or color or "#dc2626"
        else:
            eff_outline = outline_color or "#0f172a"
        eff_width = float(outline_width if outline_width is not None else 0.8)
        applied_mode = "single"

        if req_mode == "keep":
            applied_mode = "keep"
        elif req_mode == "graduated" and field:
            if field not in layer.fields().names():
                raise ValueError(f"Field '{field}' not found. Available: {layer.fields().names()}")
            from aery_plugin.cartography_engine import (
                append_null_rule_if_needed,
                build_diverging_ramp,
                densify_ramp_oklab,
                format_range_label,
                is_diverging_data,
                merge_duplicate_graduated_ranges,
                stratified_jenks_sample,
            )
            from aery_plugin.gis_guards import assess_vector_style_qa, choose_graduated_method
            import math as _math

            vals_num: list[float] = []
            for _idx, _feat in enumerate(layer.getFeatures()):
                if _idx >= 20000:
                    break
                try:
                    _fv = float(_feat[field])
                    if _math.isfinite(_fv):
                        vals_num.append(_fv)
                except (TypeError, ValueError):
                    continue
            req_m = str(method or "auto").strip().lower()
            if req_m.startswith("jenks"):
                chosen_method = "jenks"
                choice = {"method": "jenks", "skewness": None}
            else:
                choice = choose_graduated_method(field, vals_num, method)
                chosen_method = choice["method"]
            if choice.get("categorical_hint"):
                notes.append(choice["categorical_hint"])
            renderer = QgsGraduatedSymbolRenderer(field)
            base_sym = _build_vector_symbol(gt, color, False, eff_outline, max(0.3, eff_width * 0.6), marker_size=marker_size)
            renderer.setSourceSymbol(base_sym)

            # Perceptual OKLab ramp (auto-diverging zero-centered when data spans zero)
            _stops_hex = [hc for _, hc in _COLORMAP_STOPS.get(cmap_key, _COLORMAP_STOPS["viridis"])]
            if vals_num and is_diverging_data(vals_num) and str(colormap or "").strip().lower() in ("", "auto", "terrain"):
                cramp = build_diverging_ramp(min(vals_num), max(vals_num), palette="RdBu")
                notes.append("Detected signed data spanning zero; applied zero-centered diverging RdBu OKLab ramp.")
            else:
                cramp = densify_ramp_oklab(_stops_hex, steps_per_segment=6)
            if cramp is not None:
                renderer.setSourceColorRamp(cramp)

            if chosen_method == "jenks":
                try:
                    from qgis.core import QgsClassificationJenks
                    cls_method = QgsClassificationJenks()
                except Exception:
                    cls_method = QgsClassificationQuantile()
            elif chosen_method.startswith("equal"):
                cls_method = QgsClassificationEqualInterval()
            else:
                cls_method = QgsClassificationQuantile()
            renderer.setClassificationMethod(cls_method)
            n_cls = max(2, min(12, int(classes or 5)))
            renderer.updateClasses(layer, n_cls)
            if vals_num:
                span = max(vals_num) - min(vals_num)
                for r in renderer.ranges():
                    r.setLabel(format_range_label(r.lowerValue(), r.upperValue(), span))
                merge_duplicate_graduated_ranges(renderer)
            style_qa = assess_vector_style_qa(layer, renderer, field=field, method=chosen_method, values=vals_num)
            if choice.get("categorical_hint"):
                style_qa.setdefault("categorical_hint", choice["categorical_hint"])
            final_renderer = renderer
            if null_class_color:
                final_renderer = append_null_rule_if_needed(
                    layer, renderer, field, null_color=null_class_color, null_label=null_class_label
                )
            layer.setRenderer(final_renderer)
            applied_mode = f"graduated:{field} ({n_cls} classes, {chosen_method})"
        elif req_mode == "categorized" and field:
            if field not in layer.fields().names():
                raise ValueError(f"Field '{field}' not found. Available: {layer.fields().names()}")
            from aery_plugin.cartography_engine import generate_oklab_categorical_palette
            from aery_plugin.gis_guards import assess_vector_style_qa

            vals = []
            seen = set()
            for feat in layer.getFeatures():
                v = feat[field]
                if v not in seen:
                    seen.add(v)
                    vals.append(v)
                if len(vals) >= 48:
                    break
            palette = generate_oklab_categorical_palette(len(vals))
            cats = []
            for idx, v in enumerate(vals):
                sym = _build_vector_symbol(gt, palette[idx % len(palette)], outline_only, eff_outline, eff_width, marker_size=marker_size)
                cats.append(QgsRendererCategory(v, sym, str(v)))
            renderer = QgsCategorizedSymbolRenderer(field, cats)
            layer.setRenderer(renderer)
            style_qa = assess_vector_style_qa(layer, renderer, field=field)
            applied_mode = f"categorized:{field} ({len(cats)} categories)"
        else:
            sym = _build_vector_symbol(gt, color, bool(outline_only), eff_outline, eff_width, marker_size=marker_size)
            layer.setRenderer(QgsSingleSymbolRenderer(sym))
            applied_mode = "outline_only" if outline_only else f"single:{color}"

        if marker_size is not None and gt == Qgis.GeometryType.Point:
            eff_sz = max(0.5, float(marker_size))
            ren = layer.renderer()
            if isinstance(ren, QgsCategorizedSymbolRenderer):
                for idx, cat in enumerate(ren.categories()):
                    c_sym = cat.symbol()
                    if c_sym is not None:
                        c_copy = c_sym.clone()
                        c_copy.setSize(eff_sz)
                        ren.updateCategorySymbol(idx, c_copy)
            elif isinstance(ren, QgsGraduatedSymbolRenderer):
                for idx, rng in enumerate(ren.ranges()):
                    r_sym = rng.symbol()
                    if r_sym is not None:
                        r_copy = r_sym.clone()
                        r_copy.setSize(eff_sz)
                        ren.updateRangeSymbol(idx, r_copy)
            elif ren is not None and hasattr(ren, "symbol") and ren.symbol() is not None:
                ren.symbol().setSize(eff_sz)

        eff_opacity = None
        if opacity is not None:
            if bool(outline_only) and float(opacity) <= 0.0:
                eff_opacity = 1.0
                layer.setOpacity(1.0)
                notes.append(
                    "outline_only=True already makes the fill transparent; kept layer opacity at 1.0 so the outline remains visible."
                )
            else:
                eff_opacity = max(0.0, min(1.0, float(opacity)))
                layer.setOpacity(eff_opacity)
        _apply_blend_mode(layer, blend_mode)

        if label_field:
            from aery_plugin.cartography_engine import apply_cartographic_labels
            _lbl_warn = apply_cartographic_labels(layer, label_field)
            if _lbl_warn:
                notes.append(_lbl_warn)

        layer.setCustomProperty("aery/styled", True)
        layer.triggerRepaint()
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()
        return {
            "success": True,
            "layer_name": layer.name(),
            "layer_type": "vector",
            "applied_mode": applied_mode,
            "opacity": eff_opacity,
            "label_field": label_field or None,
            **({"notes": notes} if notes else {}),
            **({"style_qa": style_qa} if style_qa else {}),
        }

    raise ValueError(f"Unsupported layer type for styling: {type(layer).__name__}")


def query_vector_features(
    layer_name: str = "",
    expression: str = "",
    spatial_layer: str = "",
    spatial_predicate: str = "intersects",
    select_on_map: bool = True,
    stats_field: str = "",
    limit: int = 20,
    sql: str = "",
    output_layer_name: str = "SQL Result",
    identify_point: Optional[list[float]] = None,
    tolerance_m: float = 50.0,
    crs: str = "EPSG:4326",
    include_wms: bool = True,
    iface=None,
) -> dict[str, Any]:
    """Filter vector features, execute SpatiaLite SQL, or multi-layer identify at a point."""
    if sql and str(sql).strip():
        from aery_plugin.tool_wave3_gis import execute_spatial_sql
        return execute_spatial_sql(
            sql=sql,
            output_layer_name=output_layer_name or "SQL Result",
            add_to_project=True,
            limit=limit,
            iface=iface,
        )
    if identify_point is not None:
        from aery_plugin.tool_wave3_gis import identify_features_at_point
        lnames = [layer_name] if layer_name else None
        return identify_features_at_point(
            point=identify_point,
            crs=crs,
            tolerance_m=tolerance_m,
            layer_names=lnames,
            include_wms=include_wms,
            iface=iface,
        )
    if not layer_name or not str(layer_name).strip():
        raise ValueError("Provide 'layer_name', 'sql', or 'identify_point'.")

    from qgis.core import (
        QgsCoordinateTransform,
        QgsFeatureRequest,
        QgsGeometry,
        QgsProject,
    )

    proj = QgsProject.instance()
    layer = _find_layer(layer_name, vector_only=True)
    if layer is None:
        vnames = [l.name() for l in proj.mapLayers().values() if hasattr(l, "fields")]
        raise ValueError(f"Vector layer '{layer_name}' not found. Available: {vnames}")

    req = QgsFeatureRequest()
    if expression and str(expression).strip():
        req.setFilterExpression(str(expression).strip())

    mask_geom = None
    if spatial_layer and str(spatial_layer).strip():
        sl = _find_layer(spatial_layer, vector_only=True)
        if sl is None:
            raise ValueError(f"Spatial filter layer '{spatial_layer}' not found.")
        tx = (
            QgsCoordinateTransform(sl.crs(), layer.crs(), proj)
            if sl.crs().isValid() and layer.crs().isValid() and sl.crs() != layer.crs()
            else None
        )
        geoms = []
        for f in sl.getFeatures():
            g = QgsGeometry(f.geometry())
            if g.isNull() or g.isEmpty():
                continue
            if tx is not None:
                g.transform(tx)
            geoms.append(g)
        if geoms:
            mask_geom = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]

    pred = str(spatial_predicate or "intersects").strip().lower()
    matched_ids: list[int] = []
    samples: list[dict[str, Any]] = []
    field_names = layer.fields().names()
    num_vals: list[float] = []
    cap = max(1, min(100, int(limit or 20)))

    for feat in layer.getFeatures(req):
        if mask_geom is not None:
            fg = feat.geometry()
            if fg is None or fg.isNull() or fg.isEmpty():
                continue
            if pred == "within":
                ok = fg.within(mask_geom)
            elif pred == "contains":
                ok = fg.contains(mask_geom)
            elif pred == "disjoint":
                ok = fg.disjoint(mask_geom)
            else:
                ok = fg.intersects(mask_geom)
            if not ok:
                continue

        matched_ids.append(feat.id())
        if stats_field and stats_field in field_names:
            try:
                v = feat[stats_field]
                if v is not None:
                    num_vals.append(float(v))
            except (TypeError, ValueError):
                pass
        if len(samples) < cap:
            row = {}
            for fn in field_names[:20]:
                val = feat[fn]
                if val is None or isinstance(val, (str, int, float, bool)):
                    row[fn] = val
                else:
                    row[fn] = str(val)
            samples.append(row)

    if select_on_map:
        try:
            layer.selectByIds(matched_ids)
            if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
                iface.mapCanvas().refresh()
        except Exception:
            pass

    out: dict[str, Any] = {
        "layer_name": layer.name(),
        "matched_count": len(matched_ids),
        "total_features": layer.featureCount(),
        "selected_on_map": bool(select_on_map),
        "samples": samples,
    }
    if stats_field:
        if num_vals:
            out["stats"] = {
                "field": stats_field,
                "count": len(num_vals),
                "min": min(num_vals),
                "max": max(num_vals),
                "mean": sum(num_vals) / len(num_vals),
                "sum": sum(num_vals),
            }
        else:
            out["stats"] = {"field": stats_field, "count": 0}
    return out


def open_qgis_3d_terrain(
    dem_layer: str = "",
    vertical_exaggeration: float = 2.0,
    tile_resolution: int = 16,
    show_window: bool = True,
    iface=None,
) -> dict[str, Any]:
    """Configure and open a native QGIS 4 3D terrain view backed by a local DEM raster."""
    from qgis.core import QgsProject, QgsRasterLayer
    import qgis._3d as q3d

    proj = QgsProject.instance()
    if dem_layer:
        dem = _find_layer(dem_layer, raster_only=True)
    else:
        dem = next(
            (
                l for l in proj.mapLayers().values()
                if isinstance(l, QgsRasterLayer) and (l.providerType() or "").lower() != "wms"
            ),
            None,
        )
    if dem is None:
        raise ValueError("No local DEM raster layer found. Download or clip a local GeoTIFF DEM first.")
    if (dem.providerType() or "").lower() == "wms":
        raise ValueError(
            f"Layer '{dem.name()}' is a live XYZ/WMS tile stream (provider='wms'). "
            "QGIS 3D Terrain requires a local GDAL GeoTIFF DEM (e.g. clipped cop-dem-glo-30)."
        )

    terrain = q3d.QgsDemTerrainSettings()
    terrain.setLayer(dem)
    terrain.setVerticalScale(float(vertical_exaggeration or 2.0))
    terrain.setResolution(max(4, min(128, int(tile_resolution or 16))))

    settings = q3d.Qgs3DMapSettings()
    crs = proj.crs() if proj.crs().isValid() else dem.crs()
    settings.setCrs(crs)
    settings.setTerrainSettings(terrain)
    visible_layers = [dem]
    for lyr in proj.mapLayers().values():
        if lyr.id() != dem.id() and (getattr(lyr, "providerType", lambda: "")() or "").lower() != "wms":
            visible_layers.append(lyr)
    settings.setLayers(visible_layers)
    try:
        ext = dem.extent()
        if ext and not ext.isEmpty() and ext.isFinite():
            settings.setExtent(ext)
    except Exception:
        pass

    opened_ui = False
    is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
    if show_window and not is_offscreen:
        try:
            canvas3d = None
            if iface is not None and hasattr(iface, "createNewMapCanvas3D"):
                canvas3d = iface.createNewMapCanvas3D(f"3D: {dem.name()}")
            if canvas3d is None:
                canvas3d = q3d.Qgs3DMapCanvas()
                canvas3d.setWindowTitle(f"AeryQGIS 3D Terrain — {dem.name()}")
                canvas3d.resize(900, 620)
            canvas3d.setMapSettings(settings)
            canvas3d.show()
            _OPEN_3D_CANVASES.append(canvas3d)
            opened_ui = True
        except Exception as exc:
            return {
                "success": True,
                "dem_layer": dem.name(),
                "vertical_exaggeration": float(vertical_exaggeration),
                "tile_resolution": int(tile_resolution),
                "crs": crs.authid(),
                "opened_window": False,
                "note": f"3D terrain settings validated, but window creation returned: {exc}",
            }

    return {
        "success": True,
        "dem_layer": dem.name(),
        "vertical_exaggeration": float(vertical_exaggeration),
        "tile_resolution": int(tile_resolution),
        "crs": crs.authid(),
        "layers_count": len(visible_layers),
        "opened_window": opened_ui,
    }


def _ensure_qgis_processing_importable():
    """Import QGIS's ``processing`` plugin module, adding standard plugin dirs if needed."""
    import sys

    for p in ("/usr/share/qgis/python/plugins", "/usr/local/share/qgis/python/plugins"):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    import processing  # type: ignore

    return processing


def _resolve_model_output_path(model_name: str, output_path: str = "") -> str:
    from qgis.core import QgsProject

    clean_name = str(model_name or "Aery Workflow").strip() or "Aery Workflow"
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", clean_name).strip("_") or "aery_workflow"
    if output_path and str(output_path).strip():
        out_path = str(output_path).strip()
        if not out_path.lower().endswith(".model3"):
            out_path += ".model3"
    else:
        proj_file = QgsProject.instance().fileName()
        base_dir = os.path.join(os.path.dirname(proj_file), "models") if proj_file else tempfile.gettempdir()
        out_path = os.path.join(base_dir, f"{slug}.model3")
    parent_dir = os.path.dirname(os.path.abspath(out_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    return out_path


def _resolve_existing_model_path(model_path: str) -> str:
    from qgis.core import QgsProject

    raw = str(model_path or "").strip()
    if not raw:
        raise ValueError("model_path is required.")
    candidates = [raw]
    if not raw.lower().endswith(".model3"):
        candidates.append(f"{raw}.model3")
    proj_file = QgsProject.instance().fileName()
    if proj_file:
        models_dir = os.path.join(os.path.dirname(proj_file), "models")
        candidates.append(os.path.join(models_dir, raw))
        if not raw.lower().endswith(".model3"):
            candidates.append(os.path.join(models_dir, f"{raw}.model3"))
    for cand in candidates:
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    raise FileNotFoundError(f"Could not find QGIS .model3 file matching '{raw}'.")


def _open_model_in_designer(model_path: str, iface=None) -> bool:
    """Open a saved ``.model3`` file in QGIS's native Model Designer window if GUI is available."""
    if not model_path or not os.path.isfile(model_path):
        return False
    try:
        from qgis.PyQt.QtWidgets import QApplication

        if QApplication.instance() is None:
            return False
    except Exception:
        return False

    parent = None
    if iface is not None and hasattr(iface, "mainWindow") and callable(iface.mainWindow):
        try:
            parent = iface.mainWindow()
        except Exception:
            parent = None

    try:
        from qgis.gui import QgsModelDesignerDialog

        dlg = QgsModelDesignerDialog(parent)
        dlg.loadModel(model_path)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        _OPEN_MODEL_DESIGNERS.append(dlg)
        if len(_OPEN_MODEL_DESIGNERS) > 8:
            del _OPEN_MODEL_DESIGNERS[:-8]
        return True
    except Exception:
        pass

    try:
        from qgis.core import QgsProcessingModelAlgorithm

        _ensure_qgis_processing_importable()
        from processing.modeler.ModelerDialog import ModelerDialog  # type: ignore

        alg = QgsProcessingModelAlgorithm()
        if not alg.fromFile(model_path):
            return False
        dlg = ModelerDialog.create(alg)
        if dlg is not None:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            _OPEN_MODEL_DESIGNERS.append(dlg)
            if len(_OPEN_MODEL_DESIGNERS) > 8:
                del _OPEN_MODEL_DESIGNERS[:-8]
            return True
    except Exception:
        pass
    return False


def _build_model_input_param(spec: dict[str, Any]):
    """Build a ``QgsProcessingParameterDefinition`` from a JSON input spec."""
    from qgis.core import (
        QgsProcessingParameterBoolean,
        QgsProcessingParameterCrs,
        QgsProcessingParameterExtent,
        QgsProcessingParameterField,
        QgsProcessingParameterNumber,
        QgsProcessingParameterRasterLayer,
        QgsProcessingParameterString,
        QgsProcessingParameterVectorLayer,
    )

    name = str(spec.get("name") or "").strip()
    if not name:
        raise ValueError("Every model input requires a non-empty 'name'.")
    desc = str(spec.get("description") or name.replace("_", " ").title()).strip()
    kind = str(spec.get("type") or "vector").strip().lower()
    optional = bool(spec.get("optional", False))
    default = spec.get("default")

    if kind in ("vector", "vector_layer", "layer"):
        return QgsProcessingParameterVectorLayer(name, desc, defaultValue=default, optional=optional)
    if kind in ("raster", "raster_layer"):
        return QgsProcessingParameterRasterLayer(name, desc, defaultValue=default, optional=optional)
    if kind in ("number", "float", "double"):
        return QgsProcessingParameterNumber(
            name,
            desc,
            QgsProcessingParameterNumber.Type.Double,
            defaultValue=float(default) if default is not None else 0.0,
            optional=optional,
        )
    if kind in ("int", "integer"):
        return QgsProcessingParameterNumber(
            name,
            desc,
            QgsProcessingParameterNumber.Type.Integer,
            defaultValue=int(default) if default is not None else 0,
            optional=optional,
        )
    if kind in ("string", "text", "str"):
        return QgsProcessingParameterString(
            name,
            desc,
            defaultValue=str(default) if default is not None else "",
            optional=optional,
        )
    if kind in ("boolean", "bool"):
        return QgsProcessingParameterBoolean(
            name,
            desc,
            defaultValue=bool(default) if default is not None else False,
            optional=optional,
        )
    if kind == "field":
        parent_layer = str(spec.get("parent_layer") or spec.get("layer_param") or "")
        return QgsProcessingParameterField(
            name,
            desc,
            defaultValue=str(default) if default is not None else None,
            parentLayerParameterName=parent_layer,
            optional=optional,
        )
    if kind == "crs":
        return QgsProcessingParameterCrs(
            name,
            desc,
            defaultValue=str(default) if default is not None else "EPSG:4326",
            optional=optional,
        )
    if kind == "extent":
        return QgsProcessingParameterExtent(
            name,
            desc,
            defaultValue=str(default) if default is not None else None,
            optional=optional,
        )
    raise ValueError(
        f"Unsupported model input type '{kind}' for '{name}'. "
        "Use vector, raster, number, int, string, boolean, field, crs, or extent."
    )


def _compute_step_depths(step_ids: list[str], deps_by_id: dict[str, list[str]]) -> dict[str, int]:
    """Compute topological column depth for clean non-overlapping Model Designer layout."""
    memo: dict[str, int] = {}
    visiting: set[str] = set()
    known = set(step_ids)

    def _depth(sid: str) -> int:
        if sid in memo:
            return memo[sid]
        if sid in visiting:
            return 0
        visiting.add(sid)
        d = 0
        for dep in deps_by_id.get(sid, []):
            if dep in known:
                d = max(d, _depth(dep) + 1)
        visiting.discard(sid)
        memo[sid] = d
        return d

    for sid in step_ids:
        _depth(sid)
    return memo


def build_qgis_model3(
    model_name: str,
    steps: list[dict[str, Any]],
    inputs: Optional[list[dict[str, Any]]] = None,
    output_path: str = "",
    group_name: str = "AeryQGIS",
    open_in_designer: bool = False,
    iface=None,
) -> dict[str, Any]:
    """Build, validate, save, and optionally open a real wired QGIS ``.model3`` workflow."""
    from qgis.core import (
        QgsApplication,
        QgsProcessingModelAlgorithm,
        QgsProcessingModelChildAlgorithm,
        QgsProcessingModelChildDependency,
        QgsProcessingModelChildParameterSource,
        QgsProcessingModelOutput,
        QgsProcessingModelParameter,
    )
    from qgis.PyQt.QtCore import QPointF

    if not steps or not isinstance(steps, list):
        raise ValueError("Provide at least one step in `steps`.")

    clean_name = str(model_name or "Aery Workflow").strip() or "Aery Workflow"
    out_path = _resolve_model_output_path(clean_name, output_path)
    registry = QgsApplication.processingRegistry()
    has_registry = bool(registry and len(registry.algorithms()) > 0)

    model = QgsProcessingModelAlgorithm(clean_name, str(group_name or "AeryQGIS"))

    # 1. Declare model inputs in column 0
    declared_inputs: set[str] = set()
    input_names: list[str] = []
    for idx, spec in enumerate(inputs or []):
        if not isinstance(spec, dict):
            continue
        pdef = _build_model_input_param(spec)
        pname = pdef.name()
        if pname in declared_inputs:
            raise ValueError(f"Duplicate model input name '{pname}'.")
        comp = QgsProcessingModelParameter(pname)
        comp.setPosition(QPointF(120.0, 100.0 + idx * 110.0))
        model.addModelParameter(pdef, comp)
        declared_inputs.add(pname)
        input_names.append(pname)

    # 2. Assign stable step IDs and collect dependencies for layout
    step_ids: list[str] = []
    seen_ids: set[str] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step {idx + 1} must be an object.")
        alg_id = str(step.get("algorithm_id") or step.get("algorithm") or "").strip()
        if not alg_id:
            raise ValueError(f"Step {idx + 1} is missing 'algorithm_id'.")
        if has_registry and registry.algorithmById(alg_id) is None:
            raise ValueError(
                f"Unknown QGIS processing algorithm '{alg_id}' in step {idx + 1}. "
                "Verify algorithm IDs with discover_qgis_algorithms first."
            )
        raw_id = str(step.get("id") or f"{re.sub(r'[^a-zA-Z0-9_]+', '_', alg_id)}_{idx + 1}").strip()
        cid = raw_id
        if cid in seen_ids:
            cid = f"{raw_id}_{idx + 1}"
        seen_ids.add(cid)
        step_ids.append(cid)

    known_step_ids = set(step_ids)
    deps_by_id: dict[str, list[str]] = {}
    for idx, step in enumerate(steps):
        cid = step_ids[idx]
        deps: list[str] = []
        raw_deps = step.get("dependencies") or []
        if isinstance(raw_deps, list):
            for d in raw_deps:
                ds = str(d).strip()
                if ds and ds not in deps:
                    if ds not in known_step_ids:
                        raise ValueError(f"Step '{cid}' depends on unknown step '{ds}'.")
                    deps.append(ds)
        for pv in (step.get("parameters") or {}).values():
            if isinstance(pv, dict) and pv.get("from_step"):
                ds = str(pv["from_step"]).strip()
                if ds not in known_step_ids:
                    raise ValueError(f"Step '{cid}' references unknown step '{ds}'.")
                if ds not in deps:
                    deps.append(ds)
            elif isinstance(pv, str) and pv.startswith("$step:"):
                ref = pv[len("$step:"):].split(".", 1)[0].strip()
                if ref not in known_step_ids:
                    raise ValueError(f"Step '{cid}' references unknown step '{ref}'.")
                if ref not in deps:
                    deps.append(ref)
        deps_by_id[cid] = deps

    depths = _compute_step_depths(step_ids, deps_by_id)
    row_counts: dict[int, int] = {}
    any_declared_output = False
    children_info: list[tuple[Any, float, float, dict[str, Any]]] = []

    # 3. Build child algorithms with wired parameter sources & clean layout
    for idx, step in enumerate(steps):
        cid = step_ids[idx]
        alg_id = str(step.get("algorithm_id") or step.get("algorithm") or "").strip()
        child = QgsProcessingModelChildAlgorithm(alg_id)
        child.setChildId(cid)
        child.setDescription(str(step.get("description") or f"Step {idx + 1}: {alg_id}"))

        depth = depths.get(cid, 0)
        row = row_counts.get(depth, 0)
        row_counts[depth] = row + 1
        sx = 400.0 + depth * 290.0
        sy = 100.0 + row * 130.0
        child.setPosition(QPointF(sx, sy))

        explicit_deps = step.get("dependencies") or []
        if isinstance(explicit_deps, list) and explicit_deps:
            child.setDependencies(
                [QgsProcessingModelChildDependency(str(d).strip()) for d in explicit_deps if str(d).strip()]
            )

        raw_params = step.get("parameters") or {}
        if isinstance(raw_params, dict):
            for pk, pv in raw_params.items():
                if pv is None or str(pk).upper() == "OUTPUT":
                    continue
                if isinstance(pv, dict):
                    if "model_input" in pv:
                        iname = str(pv["model_input"]).strip()
                        if iname not in declared_inputs:
                            raise ValueError(
                                f"Step '{cid}' parameter '{pk}' references undeclared model input '{iname}'."
                            )
                        src = QgsProcessingModelChildParameterSource.fromModelParameter(iname)
                    elif "from_step" in pv:
                        sid = str(pv["from_step"]).strip()
                        oname = str(pv.get("output") or "OUTPUT").strip() or "OUTPUT"
                        src = QgsProcessingModelChildParameterSource.fromChildOutput(sid, oname)
                    elif "expression" in pv:
                        src = QgsProcessingModelChildParameterSource.fromExpression(str(pv["expression"]))
                    else:
                        src = QgsProcessingModelChildParameterSource.fromStaticValue(pv)
                elif isinstance(pv, str) and pv.startswith("$input:"):
                    iname = pv[len("$input:"):].strip()
                    if iname not in declared_inputs:
                        raise ValueError(
                            f"Step '{cid}' parameter '{pk}' references undeclared model input '{iname}'."
                        )
                    src = QgsProcessingModelChildParameterSource.fromModelParameter(iname)
                elif isinstance(pv, str) and pv.startswith("$step:"):
                    body = pv[len("$step:"):].strip()
                    if "." in body:
                        sid, oname = body.split(".", 1)
                    else:
                        sid, oname = body, "OUTPUT"
                    src = QgsProcessingModelChildParameterSource.fromChildOutput(sid.strip(), oname.strip() or "OUTPUT")
                else:
                    src = QgsProcessingModelChildParameterSource.fromStaticValue(pv)
                child.addParameterSources(str(pk), [src])

        raw_outputs = step.get("outputs") or {}
        model_outputs: dict[str, Any] = {}
        if isinstance(raw_outputs, dict) and raw_outputs:
            for oidx, (child_out_name, out_label) in enumerate(raw_outputs.items()):
                label_str = str(out_label or child_out_name).strip()
                out_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", label_str.lower()).strip("_") or f"out_{idx + 1}"
                out = QgsProcessingModelOutput(out_slug, label_str)
                out.setChildId(cid)
                out.setChildOutputName(str(child_out_name))
                out.setPosition(QPointF(sx + 270.0, sy + oidx * 80.0))
                model_outputs[out_slug] = out
            child.setModelOutputs(model_outputs)
            any_declared_output = True

        children_info.append((child, sx, sy, step))
        model.addChildAlgorithm(child)

    # Auto-declare terminal output(s) when no step declared any output
    if not any_declared_output and children_info:
        last_child, lx, ly, _ = children_info[-1]
        out_name = "output"
        out = QgsProcessingModelOutput(out_name, f"{clean_name} Output")
        out.setChildId(last_child.childId())
        out.setChildOutputName("OUTPUT")
        out.setPosition(QPointF(lx + 270.0, ly))
        last_child.setModelOutputs({out_name: out})
        model.setChildAlgorithm(last_child)

    model.updateDestinationParameters()
    val_ok, val_issues = model.validate()
    if not model.toFile(out_path) or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError(f"QGIS failed to write .model3 file to '{out_path}'.")

    # Verify round-trip reload
    reloaded = QgsProcessingModelAlgorithm()
    reloaded_ok = bool(reloaded.fromFile(out_path))
    if not reloaded_ok:
        raise RuntimeError(f"Saved .model3 file '{out_path}' failed round-trip reload.")

    dest_params = [p.name() for p in reloaded.destinationParameterDefinitions()]
    opened = _open_model_in_designer(out_path, iface=iface) if open_in_designer else False

    return {
        "success": True,
        "model_name": clean_name,
        "path": out_path,
        "bytes": os.path.getsize(out_path),
        "step_count": len(reloaded.childAlgorithms()),
        "input_parameters": input_names,
        "destination_parameters": dest_params,
        "validation_ok": bool(val_ok),
        "validation_issues": [str(x) for x in (val_issues or [])],
        "opened_in_designer": opened,
    }


def run_qgis_model3(
    model_path: str,
    parameters: Optional[dict[str, Any]] = None,
    load_outputs: bool = True,
    output_dir: str = "",
    auto_order: bool = True,
    iface=None,
) -> dict[str, Any]:
    """Execute a saved QGIS ``.model3`` file and optionally mount its outputs onto the map canvas."""
    import time
    from qgis.core import (
        QgsMapLayer,
        QgsProcessing,
        QgsProcessingContext,
        QgsProcessingFeedback,
        QgsProcessingModelAlgorithm,
        QgsProcessingParameterMapLayer,
        QgsProcessingParameterRasterDestination,
        QgsProcessingParameterRasterLayer,
        QgsProcessingParameterVectorLayer,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )

    t0 = time.monotonic()
    resolved_path = _resolve_existing_model_path(model_path)
    model = QgsProcessingModelAlgorithm()
    if not model.fromFile(resolved_path):
        raise RuntimeError(f"Failed to load QGIS model from '{resolved_path}'.")

    processing = _ensure_qgis_processing_importable()
    proj = QgsProject.instance()
    run_params: dict[str, Any] = {}
    user_params = dict(parameters or {})

    # Resolve layer names/ids for layer parameters
    param_defs = {p.name(): p for p in model.parameterDefinitions()}
    for pk, pv in user_params.items():
        pdef = param_defs.get(pk)
        if (
            isinstance(pv, str)
            and pdef is not None
            and isinstance(
                pdef,
                (QgsProcessingParameterVectorLayer, QgsProcessingParameterRasterLayer, QgsProcessingParameterMapLayer),
            )
            and not os.path.exists(pv)
        ):
            match = proj.mapLayer(pv)
            if match is None:
                named = proj.mapLayersByName(pv)
                match = named[0] if named else None
            run_params[pk] = match if match is not None else pv
        else:
            run_params[pk] = pv

    # Populate missing destination parameters
    if output_dir and str(output_dir).strip():
        os.makedirs(str(output_dir).strip(), exist_ok=True)
    for dest in model.destinationParameterDefinitions():
        dname = dest.name()
        if dname in run_params:
            continue
        if output_dir and str(output_dir).strip():
            ext = ".tif" if isinstance(dest, QgsProcessingParameterRasterDestination) else ".gpkg"
            run_params[dname] = os.path.join(str(output_dir).strip(), f"{dname}{ext}")
        else:
            run_params[dname] = QgsProcessing.TEMPORARY_OUTPUT

    ctx = QgsProcessingContext()
    ctx.setProject(proj)
    fb = QgsProcessingFeedback()
    results = processing.run(model, run_params, context=ctx, feedback=fb)

    loaded_layers: list[dict[str, Any]] = []
    serialized_outputs: dict[str, Any] = {}
    if isinstance(results, dict):
        for rk, rv in results.items():
            if rv is None:
                continue
            lyr = None
            if load_outputs:
                if isinstance(rv, QgsMapLayer):
                    lyr = rv
                elif isinstance(rv, str) and rv:
                    lyr = ctx.takeResultLayer(rv)
                    if lyr is None and os.path.isfile(rv):
                        ext = os.path.splitext(rv)[1].lower()
                        if ext in (".tif", ".tiff", ".img", ".vrt", ".asc"):
                            cand = QgsRasterLayer(rv, rk)
                        else:
                            cand = QgsVectorLayer(rv, rk, "ogr")
                        if cand.isValid():
                            lyr = cand
                if lyr is not None and lyr.isValid():
                    if not lyr.name():
                        lyr.setName(str(rk))
                    proj.addMapLayer(lyr)
                    info: dict[str, Any] = {
                        "name": lyr.name(),
                        "id": lyr.id(),
                        "output_key": rk,
                    }
                    if isinstance(lyr, QgsVectorLayer):
                        info["type"] = "vector"
                        info["feature_count"] = int(lyr.featureCount())
                    elif isinstance(lyr, QgsRasterLayer):
                        info["type"] = "raster"
                        info["width"] = int(lyr.width())
                        info["height"] = int(lyr.height())
                    loaded_layers.append(info)
            serialized_outputs[rk] = lyr.name() if isinstance(lyr, QgsMapLayer) else str(rv)

    if auto_order and loaded_layers:
        try:
            reorder_layers_cartographically(mode="auto", iface=iface)
        except Exception:
            pass
    if iface is not None and hasattr(iface, "mapCanvas"):
        try:
            iface.mapCanvas().refresh()
        except Exception:
            pass

    return {
        "success": True,
        "model_name": model.displayName() or model.name(),
        "model_path": resolved_path,
        "outputs": serialized_outputs,
        "loaded_layers": loaded_layers,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }


def export_qgis_model3(
    model_name: str,
    output_path: str = "",
    steps: Optional[list[dict[str, Any]]] = None,
    group_name: str = "AeryQGIS",
    open_in_designer: bool = False,
    iface=None,
) -> dict[str, Any]:
    """Export processing steps (explicit or recorded from this session) as a wired QGIS ``.model3`` file."""
    from qgis.core import (
        QgsProcessingModelAlgorithm,
        QgsProcessingModelChildAlgorithm,
        QgsProcessingModelChildParameterSource,
        QgsProcessingModelOutput,
    )
    from qgis.PyQt.QtCore import QPointF

    steps_used = list(steps) if steps else []
    if not steps_used:
        try:
            from aery_plugin.qgis_executor import get_recorded_processing_steps
            steps_used = get_recorded_processing_steps()
        except Exception:
            steps_used = []
    if not steps_used:
        raise ValueError(
            "No processing steps recorded yet. Pass explicit `steps=[{algorithm_id, parameters}, ...]` "
            "or run at least one processing algorithm first."
        )

    clean_name = str(model_name or "Aery Workflow").strip() or "Aery Workflow"
    out_path = _resolve_model_output_path(clean_name, output_path)

    model = QgsProcessingModelAlgorithm(clean_name, str(group_name or "AeryQGIS"))
    output_producers: dict[str, tuple[str, str]] = {}
    step_ids: list[str] = []
    deps_by_id: dict[str, list[str]] = {}
    built_steps: list[tuple[Any, dict[str, Any]]] = []

    for idx, step in enumerate(steps_used):
        alg_id = str(step.get("algorithm_id") or step.get("algorithm") or "").strip()
        if not alg_id:
            continue
        cid = f"{re.sub(r'[^a-zA-Z0-9_]+', '_', alg_id)}_{idx + 1}"
        child = QgsProcessingModelChildAlgorithm(alg_id)
        child.setChildId(cid)
        child.setDescription(str(step.get("description") or f"Step {idx + 1}: {alg_id}"))
        raw_params = step.get("parameters") or {}
        deps: list[str] = []
        if isinstance(raw_params, dict):
            for pk, pv in raw_params.items():
                if pv is None or str(pk).upper() == "OUTPUT":
                    continue
                if isinstance(pv, str) and pv in output_producers:
                    prev_cid, prev_out = output_producers[pv]
                    src = QgsProcessingModelChildParameterSource.fromChildOutput(prev_cid, prev_out)
                    if prev_cid not in deps:
                        deps.append(prev_cid)
                    child.addParameterSources(str(pk), [src])
                elif isinstance(pv, (str, int, float, bool)):
                    src = QgsProcessingModelChildParameterSource.fromStaticValue(pv)
                    child.addParameterSources(str(pk), [src])
        raw_outs = step.get("outputs") or {}
        if isinstance(raw_outs, dict):
            for out_key, out_val in raw_outs.items():
                if isinstance(out_val, str) and out_val.strip():
                    output_producers[out_val] = (cid, str(out_key))
        step_ids.append(cid)
        deps_by_id[cid] = deps
        built_steps.append((child, step))

    depths = _compute_step_depths(step_ids, deps_by_id)
    row_counts: dict[int, int] = {}
    last_placed: Optional[tuple[Any, float, float]] = None
    for idx, (child, _step) in enumerate(built_steps):
        cid = child.childId()
        depth = depths.get(cid, idx)
        row = row_counts.get(depth, 0)
        row_counts[depth] = row + 1
        sx = 260.0 + depth * 280.0
        sy = 100.0 + row * 120.0
        child.setPosition(QPointF(sx, sy))
        model.addChildAlgorithm(child)
        last_placed = (child, sx, sy)

    if last_placed is not None:
        last_child, lx, ly = last_placed
        out = QgsProcessingModelOutput("output", f"{clean_name} Output")
        out.setChildId(last_child.childId())
        out.setChildOutputName("OUTPUT")
        out.setPosition(QPointF(lx + 260.0, ly))
        last_child.setModelOutputs({"output": out})
        model.setChildAlgorithm(last_child)

    model.updateDestinationParameters()
    ok = model.toFile(out_path)
    if not ok or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError(f"QGIS failed to export .model3 file to '{out_path}'.")

    opened = _open_model_in_designer(out_path, iface=iface) if open_in_designer else False

    return {
        "success": True,
        "model_name": clean_name,
        "path": out_path,
        "step_count": len(model.childAlgorithms()),
        "bytes": os.path.getsize(out_path),
        "opened_in_designer": opened,
    }


def build_ogc_uri(
    url: str,
    service_type: str,
    layer_name: str,
    crs: str = "EPSG:3857",
    img_format: str = "image/png",
    bbox: Optional[list[float]] = None,
    style_url: str = "",
) -> tuple[str, str]:
    """Return ``(provider_key, qgis_uri)`` for WMS, WMTS, WFS, OAPIF, WCS, or vector tiles."""
    svc = str(service_type or "").strip().lower()
    base_url = str(url or "").strip()
    lname = str(layer_name or "").strip()
    srs = str(crs or "EPSG:3857").strip()
    fmt = str(img_format or "image/png").strip()
    if not base_url or (not lname and svc != "vectortile"):
        raise ValueError("Both 'url' and 'layer_name' are required for OGC layers.")

    if svc in ("wms", "wmts"):
        enc_url = urllib.parse.quote(base_url, safe=":/?&=%")
        uri = (
            "IgnoreGetMapUrl=1&IgnoreGetFeatureInfoUrl=1&"
            f"contextualWMSLegend=0&crs={srs}&dpiMode=7&featureCount=10&format={fmt}&layers={lname}&styles=&url={enc_url}"
        )
        return "wms", uri
    if svc == "wfs":
        sep = "&" if "?" in base_url else "?"
        full = f"{base_url}{sep}service=WFS&request=GetFeature&typename={urllib.parse.quote(lname)}"
        return "WFS", f"url='{full}' pagingEnabled='true' srsname='{srs}'"
    if svc in ("oapif", "ogc_api", "ogc_api_features"):
        return "OAPIF", f"url='{base_url}' typename='{lname}'"
    if svc == "wcs":
        from aery_plugin.tool_wave3_gis import build_wcs_getcoverage_url
        return "wcs", build_wcs_getcoverage_url(base_url, lname, bbox=bbox, crs=srs, fmt="image/tiff")
    if svc in ("vectortile", "mvt", "vector_tile"):
        parts = ["type=xyz", f"url={urllib.parse.quote(base_url, safe=':/?&=%{}')}"]
        if style_url:
            parts.append(f"styleUrl={urllib.parse.quote(style_url, safe=':/?&=%')}")
        return "vectortile", "&".join(parts)
    raise ValueError(f"Unsupported OGC service_type '{service_type}'. Use wms, wmts, wfs, oapif, wcs, or vectortile.")


def load_ogc_web_layer(
    url: str,
    service_type: str,
    layer_name: str = "",
    display_name: str = "",
    crs: str = "EPSG:3857",
    img_format: str = "image/png",
    zoom_to_layer: bool = True,
    bbox: Optional[list[float]] = None,
    materialize: bool = False,
    style_url: str = "",
    limit: int = 20000,
    output_path: str = "",
    iface=None,
) -> dict[str, Any]:
    """Load a live or materialized OGC web service layer (WMS/WMTS/WFS/OAPIF/WCS/vector tiles)."""
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.geospatial_tools import auto_order_layers, zoom_canvas_to_layer

    svc = str(service_type or "").strip().lower()
    if svc in ("vectortile", "mvt", "vector_tile"):
        from aery_plugin.tool_wave3_gis import load_vector_tile_layer
        return load_vector_tile_layer(
            url=url,
            display_name=display_name or layer_name,
            style_url=style_url,
            crs=crs,
            zoom_to_layer=zoom_to_layer,
            iface=iface,
        )
    if svc == "wcs":
        from aery_plugin.tool_wave3_gis import materialize_wcs_to_geotiff
        return materialize_wcs_to_geotiff(
            url=url,
            coverage_id=layer_name,
            display_name=display_name or layer_name,
            bbox=bbox,
            crs=crs or "EPSG:4326",
            output_path=output_path,
            iface=iface,
        )
    if materialize and svc == "wfs":
        from aery_plugin.tool_wave3_gis import materialize_wfs_to_gpkg
        return materialize_wfs_to_gpkg(
            url=url,
            typename=layer_name,
            display_name=display_name or layer_name,
            bbox=bbox,
            crs=crs or "EPSG:4326",
            limit=limit,
            output_gpkg=output_path,
            iface=iface,
        )
    if materialize and svc in ("oapif", "ogc_api", "ogc_api_features"):
        from aery_plugin.tool_wave3_gis import materialize_oapif_to_gpkg
        return materialize_oapif_to_gpkg(
            url=url,
            collection_id=layer_name,
            display_name=display_name or layer_name,
            bbox=bbox,
            limit=limit,
            output_gpkg=output_path,
            iface=iface,
        )

    provider, uri = build_ogc_uri(
        url, service_type, layer_name, crs=crs, img_format=img_format, bbox=bbox, style_url=style_url
    )
    title = str(display_name or "").strip() or layer_name
    if provider == "wms":
        layer = QgsRasterLayer(uri, title, "wms")
    else:
        layer = QgsVectorLayer(uri, title, provider)
    if not layer.isValid():
        detail = layer.error().summary() if hasattr(layer, "error") and layer.error() else ""
        raise RuntimeError(f"Failed to load OGC {service_type.upper()} layer '{title}'. {detail}".strip())

    QgsProject.instance().addMapLayer(layer)
    try:
        auto_order_layers(iface=None)
    except Exception:
        pass
    zoomed = False
    if zoom_to_layer and iface is not None:
        z = zoom_canvas_to_layer(layer, iface, padding=1.1, ensure_visible=True)
        zoomed = bool(z.get("success"))
    return {
        "success": True,
        "layer_name": layer.name(),
        "layer_id": layer.id(),
        "service_type": service_type.lower(),
        "provider": provider,
        "crs": layer.crs().authid() if layer.crs() and layer.crs().isValid() else "",
        "zoomed": zoomed,
    }


def register_pro_gis_tools(registry: Any) -> None:
    """Register ``query_features``, ``open_3d_terrain_view``, ``export_processing_model``, and ``load_ogc_layer``."""

    def _run_helper(fn_name: str, params: dict, has_iface: bool = True):
        async def _exec(p: dict) -> str:
            payload = dict(p or {})
            code = (
                "import json\n"
                f"from aery_plugin.tool_pro_gis import {fn_name}\n"
                f"_params = json.loads({json.dumps(json.dumps(payload))})\n"
                + (f"result = {fn_name}(**_params, iface=iface)\n" if has_iface else f"result = {fn_name}(**_params)\n")
            )
            return await registry._execute_qgis_code({"code": code})

        return _exec

    registry.register({
        "name": "query_features",
        "description": (
            "Query/select vector features (attribute expression + spatial predicate), run SpatiaLite SQL "
            "across loaded layers (`sql=...`, with Cartesian-join guard), OR multi-layer identify at a "
            "point (`identify_point=[x, y]`, incl. local rasters and live WMS GetFeatureInfo)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layer_name": {"type": "string", "description": "Target vector layer name or ID (optional for sql / identify_point).", "default": ""},
                "expression": {"type": "string", "description": "Optional QGIS attribute filter expression (e.g. \"area > 10\").", "default": ""},
                "spatial_layer": {"type": "string", "description": "Optional second vector layer for spatial filtering (auto-reprojected).", "default": ""},
                "spatial_predicate": {"type": "string", "enum": ["intersects", "within", "contains", "disjoint"], "default": "intersects"},
                "select_on_map": {"type": "boolean", "default": True},
                "stats_field": {"type": "string", "description": "Optional numeric field for min/max/mean/sum summary.", "default": ""},
                "limit": {"type": "integer", "default": 20},
                "sql": {"type": "string", "description": "Optional SpatiaLite SQL query executed against project layers via virtual provider.", "default": ""},
                "output_layer_name": {"type": "string", "description": "Output layer name for SQL queries.", "default": "SQL Result"},
                "identify_point": {
                    "type": "array",
                    "description": "Optional [x, y] point for multi-layer identify (vector + raster + WMS GetFeatureInfo).",
                    "items": {"type": "number"},
                },
                "tolerance_m": {"type": "number", "description": "Search tolerance in meters for identify_point.", "default": 50.0},
                "crs": {"type": "string", "description": "CRS of identify_point (default EPSG:4326).", "default": "EPSG:4326"},
                "include_wms": {"type": "boolean", "default": True},
            },
        },
        "execute": _run_helper("query_vector_features", {}, has_iface=True),
    })

    registry.register({
        "name": "open_3d_terrain_view",
        "description": (
            "Open a native QGIS 4 3D terrain canvas (qgis._3d) draped with project layers using a local "
            "GDAL GeoTIFF DEM. Rejects XYZ/WMS streams cleanly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dem_layer": {"type": "string", "description": "Local GDAL DEM raster layer name (auto-selected if omitted).", "default": ""},
                "vertical_exaggeration": {"type": "number", "default": 2.0},
                "tile_resolution": {"type": "integer", "default": 16},
                "show_window": {"type": "boolean", "default": True},
            },
        },
        "execute": _run_helper("open_qgis_3d_terrain", {}, has_iface=True),
    })

    registry.register({
        "name": "export_processing_model",
        "description": (
            "Export executed session processing steps (or an explicit steps list) as a reusable, "
            "auto-wired QGIS Model Designer (.model3) file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "model_name": {"type": "string", "description": "Human-readable model name."},
                "output_path": {"type": "string", "description": "Optional .model3 file path (defaults to <project_dir>/models/<slug>.model3).", "default": ""},
                "steps": {
                    "type": "array",
                    "description": "Optional explicit list of {algorithm_id, parameters, description} steps.",
                    "items": {"type": "object"},
                },
                "group_name": {"type": "string", "default": "AeryQGIS"},
                "open_in_designer": {"type": "boolean", "description": "Open the saved .model3 in QGIS's native Model Designer window.", "default": False},
            },
            "required": ["model_name"],
        },
        "execute": _run_helper("export_qgis_model3", {}, has_iface=True),
    })

    registry.register({
        "name": "build_processing_model",
        "description": (
            "Build, validate, lay out, and save a real wired QGIS Model Designer (.model3) workflow "
            "with declared inputs, wired child outputs, and optional open_in_designer=true."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "model_name": {"type": "string", "description": "Human-readable model name."},
                "inputs": {
                    "type": "array",
                    "description": "Declared model inputs: [{name, type: vector|raster|number|int|string|boolean|field|crs|extent, description, default, optional}].",
                    "items": {"type": "object"},
                },
                "steps": {
                    "type": "array",
                    "description": (
                        "Ordered workflow steps: [{id, algorithm_id, description, parameters, dependencies, outputs}]. "
                        "Reference inputs via '$input:<name>' or {model_input: '<name>'}, upstream outputs via "
                        "'$step:<id>.<out>' or {from_step: '<id>', output: '<out>'}, or expressions via {expression: '...'}."
                    ),
                    "items": {"type": "object"},
                },
                "output_path": {"type": "string", "default": ""},
                "group_name": {"type": "string", "default": "AeryQGIS"},
                "open_in_designer": {"type": "boolean", "default": False},
            },
            "required": ["model_name", "steps"],
        },
        "execute": _run_helper("build_qgis_model3", {}, has_iface=True),
    })

    registry.register({
        "name": "run_processing_model",
        "description": (
            "Execute a saved QGIS Model Designer (.model3) file via QGIS Processing, mount its "
            "output layers onto the map canvas, and auto-order layers."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "model_path": {"type": "string", "description": "Path or filename of the .model3 model."},
                "parameters": {
                    "type": "object",
                    "description": "Model input values keyed by parameter name (open layer names/ids resolve automatically).",
                },
                "load_outputs": {"type": "boolean", "default": True},
                "output_dir": {"type": "string", "description": "Optional directory to write outputs (defaults to temporary layers).", "default": ""},
                "auto_order": {"type": "boolean", "default": True},
            },
            "required": ["model_path"],
        },
        "execute": _run_helper("run_qgis_model3", {}, has_iface=True),
    })

    registry.register({
        "name": "run_sarlab_pipeline",
        "description": (
            "Run zero-SNAP native SAR & InSAR processing via optional 'sarlab' Python library (>=0.4.0: "
            "native Level-1 Sentinel-1 IW TOPS S1-TOPS-Interferogram & multi-date S1-TOPS-Stack SBAS time series, "
            "auto ESA AUX_POEORB orbits, IW1+IW2+IW3 multi-subswath merge, optional CUDA float64 GPU acceleration, "
            "calibration, speckle filter, flood mapping, CCD, complex interferogram, Baran-Goldstein, "
            "SNAPHU MCF / Weighted-PCG phase unwrapping, atmospheric correction, LOS decomposition, PS extraction). "
            "Resolves open QGIS layers by name/id, mounts output GeoTIFF/GeoJSON layers onto the canvas, "
            "and can install 'sarlab' on demand into ~/.aery-qgis/packages when auto_install=True (approval-gated)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "description": "Quick preset: 'info', 'sar-calibrate-speckle', 'sar-flood', 'sar-ccd', 'insar-unwrap', 'los-decompose', 'ps-extract'.",
                    "default": "",
                },
                "input_layer": {"type": "string", "description": "Primary QGIS layer name/id or file path/URL.", "default": ""},
                "secondary_layer": {"type": "string", "description": "Optional secondary layer/path (for sar-ccd, los-decompose, 2-scene InSAR).", "default": ""},
                "dem_layer": {"type": "string", "description": "Optional DEM layer/path (for Topo-Phase-Removal or Doin atmospheric correction).", "default": ""},
                "steps": {
                    "type": "array",
                    "description": "Optional custom operator steps: [{id, operator, sources, params}].",
                    "items": {"type": "object"},
                },
                "graph_xml": {"type": "string", "description": "Optional raw GraphXML workflow string.", "default": ""},
                "params": {"type": "object", "description": "Optional parameter overrides for preset nodes."},
                "output_dir": {"type": "string", "description": "Optional output directory.", "default": ""},
                "output_name": {"type": "string", "description": "Optional output filename stem.", "default": ""},
                "load_outputs": {"type": "boolean", "default": True},
                "auto_install": {
                    "type": "boolean",
                    "description": (
                        "When True and 'sarlab' is missing, install it on demand from PyPI into "
                        "the isolated plugin folder (~/.aery-qgis/packages). Requires user approval."
                    ),
                    "default": False,
                },
            },
        },
        "execute": _run_helper("run_sarlab_pipeline", {}, has_iface=True),
    })

    registry.register({
        "name": "load_ogc_layer",
        "description": (
            "Load a live or materialized OGC web service layer (WMS, WMTS, WFS, OGC API Features, "
            "WCS GeoTIFF, or Mapbox GL vector tiles) into QGIS. WMS/WMTS URIs are SSRF-hardened."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Service endpoint URL."},
                "service_type": {"type": "string", "enum": ["wms", "wmts", "wfs", "oapif", "wcs", "vectortile"]},
                "layer_name": {"type": "string", "description": "Remote layer / typename / coverage identifier."},
                "display_name": {"type": "string", "default": ""},
                "crs": {"type": "string", "default": "EPSG:3857"},
                "img_format": {"type": "string", "default": "image/png"},
                "zoom_to_layer": {"type": "boolean", "default": True},
                "bbox": {
                    "type": "array",
                    "description": "Optional [west, south, east, north] bbox for WFS/WCS/OAPIF materialization.",
                    "items": {"type": "number"},
                },
                "materialize": {"type": "boolean", "description": "Download WFS/OAPIF to local GPKG instead of live streaming.", "default": False},
                "style_url": {"type": "string", "description": "Optional Mapbox GL style URL for vector tiles.", "default": ""},
                "limit": {"type": "integer", "description": "Max features for WFS/OAPIF materialization.", "default": 20000},
            },
            "required": ["url", "service_type"],
        },
        "execute": _run_helper("load_ogc_web_layer", {}, has_iface=True),
    })

    registry.register({
        "name": "create_hillshade_layer",
        "description": (
            "Generate a shaded relief (hillshade) GeoTIFF from a local or remote COG DEM using GDAL "
            "DEMProcessing (auto-applying scale=111120 on geographic EPSG:4326 DEMs), style it grayscale "
            "with multiply blend mode, and add it in cartographic order. Set background=true to run "
            "via a non-blocking QGIS QgsTask."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layer_name": {"type": "string", "description": "DEM raster layer name (defaults to active layer).", "default": ""},
                "output_layer_name": {"type": "string", "default": ""},
                "azimuth": {"type": "number", "default": 315.0},
                "altitude": {"type": "number", "default": 45.0},
                "z_factor": {"type": "number", "default": 1.0},
                "output_path": {"type": "string", "default": ""},
                "opacity": {"type": "number", "default": 0.6},
                "blend_mode": {"type": "string", "default": "multiply"},
                "background": {"type": "boolean", "description": "Queue non-blocking QgsTask instead of waiting.", "default": False},
            },
        },
        "execute": _run_helper("create_hillshade_layer", {}, has_iface=True),
    })

    registry.register({
        "name": "fetch_osm_features",
        "description": (
            "Fetch OpenStreetMap vector features (via Overpass with mirror failover) for a preset "
            "category (roads, all_roads, power, water, rivers, buildings, settlements, places, "
            "neighborhoods, hospitals, schools, mining) OR a custom tag_filter (e.g. 'amenity=hospital|clinic'). "
            "Preserves ALL geometry types (Points + Lines + Polygons — never drops linear rivers or "
            "point villages), clips strictly to boundary_layer (zero spill outside study area), and "
            "optionally reprojects to target_crs (e.g. 'EPSG:32630'). Always prefer this over writing "
            "manual Overpass parsers in run_qgis_code."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Preset OSM category.",
                    "enum": [
                        "", "roads", "all_roads", "power", "water", "rivers",
                        "buildings", "settlements", "places", "neighborhoods",
                        "hospitals", "schools", "mining",
                    ],
                    "default": "",
                },
                "boundary_layer": {
                    "type": "string",
                    "description": "Polygon layer name or ID defining the study area (used for bbox and clipping).",
                    "default": "",
                },
                "bbox": {
                    "type": "array",
                    "description": "Optional [west, south, east, north] in EPSG:4326 if no boundary_layer is given.",
                    "items": {"type": "number"},
                },
                "tag_filter": {
                    "type": "string",
                    "description": "Optional custom OSM tag filter (e.g. 'amenity=hospital|clinic' or 'landuse=industrial').",
                    "default": "",
                },
                "layer_name": {"type": "string", "description": "Optional base layer name.", "default": ""},
                "clip_to_boundary": {"type": "boolean", "default": True},
                "target_crs": {"type": "string", "description": "Optional output CRS (e.g. 'EPSG:32630').", "default": ""},
                "timeout": {"type": "integer", "default": 60},
                "source": {
                    "type": "string",
                    "description": "Data source: 'osm' (Overpass, default), 'overture' (Overture Maps GeoParquet), 'microsoft' (Microsoft Global ML buildings), or 'google' (Google Open Buildings via Overture).",
                    "enum": ["osm", "overture", "microsoft", "google"],
                    "default": "osm",
                },
                "max_features": {"type": "integer", "description": "Max features for overture/microsoft/google sources.", "default": 10000},
            },
        },
        "execute": _run_helper("fetch_osm_features", {}, has_iface=True),
    })


_OSM_CATEGORY_CLAUSES: dict[str, list[str]] = {
    "roads": ['way["highway"~"^(motorway|trunk|primary|secondary|tertiary|motorway_link|trunk_link|primary_link)$"]({bb});'],
    "all_roads": ['way["highway"]({bb});'],
    "power": [
        'way["power"~"^(line|minor_line|cable)$"]({bb});',
        'nwr["power"~"^(substation|plant|generator|tower)$"]({bb});',
    ],
    "water": [
        'way["waterway"~"^(river|stream|canal|drain)$"]({bb});',
        'nwr["natural"~"^(water|wetland)$"]({bb});',
        'wr["water"]({bb});',
        'way["landuse"="reservoir"]({bb});',
    ],
    "rivers": ['way["waterway"~"^(river|stream|canal|drain)$"]({bb});'],
    "buildings": ['wr["building"]({bb});'],
    "settlements": [
        'node["place"~"^(city|town|village|hamlet|suburb|neighbourhood|quarter)$"]({bb});',
        'wr["landuse"="residential"]({bb});',
    ],
    "places": ['node["place"~"^(city|town|village|hamlet|suburb|neighbourhood|quarter)$"]({bb});'],
    "neighborhoods": [
        'node["place"~"^(suburb|neighbourhood|quarter|village|town|city|hamlet)$"]({bb});',
        'wr["place"~"^(suburb|neighbourhood|quarter|village|town)$"]({bb});',
    ],
    "hospitals": ['nwr["amenity"~"^(hospital|clinic|doctors|health_post)$"]({bb});'],
    "schools": ['nwr["amenity"~"^(school|college|university|kindergarten)$"]({bb});'],
    "mining": [
        'nwr["landuse"="quarry"]({bb});',
        'nwr["man_made"="mineshaft"]({bb});',
        'nwr["industrial"="mine"]({bb});',
    ],
}


def _build_osm_overpass_ql(
    bbox_swne: tuple[float, float, float, float],
    category: str = "",
    tag_filter: str = "",
    timeout: int = 60,
) -> str:
    """Build an Overpass QL query preserving nodes, ways, and relations."""
    s, w, n, e = bbox_swne
    bb = f"{s:.6f},{w:.6f},{n:.6f},{e:.6f}"
    cat = str(category or "").strip().lower()
    clauses: list[str] = []
    if cat in _OSM_CATEGORY_CLAUSES:
        clauses.extend(tpl.format(bb=bb) for tpl in _OSM_CATEGORY_CLAUSES[cat])
    elif cat:
        raise ValueError(
            f"Unknown OSM category '{category}'. Valid: {sorted(_OSM_CATEGORY_CLAUSES.keys())} or pass tag_filter."
        )

    raw_tf = str(tag_filter or "").strip()
    if raw_tf:
        for part in re.split(r"[;,]+", raw_tf):
            p = part.strip()
            if not p:
                continue
            if "=" in p:
                k, v = p.split("=", 1)
                k = k.strip()
                v = v.strip()
                if not k:
                    continue
                if "|" in v:
                    clauses.append(f'nwr["{k}"~"^({v})$"]({bb});')
                elif v in ("*", ""):
                    clauses.append(f'nwr["{k}"]({bb});')
                else:
                    clauses.append(f'nwr["{k}"="{v}"]({bb});')
            else:
                clauses.append(f'nwr["{p}"]({bb});')

    if not clauses:
        raise ValueError("Provide either 'category' or 'tag_filter' for fetch_osm_features.")

    body = "\n  ".join(clauses)
    to = max(25, min(180, int(timeout or 60)))
    return f"[out:json][timeout:{to}];\n(\n  {body}\n);\nout body;\n>;\nout skel qt;"


def _stitch_relation_outer_rings(member_ways: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Assemble closed outer polygon rings from relation member way coordinate lists."""
    rings: list[list[tuple[float, float]]] = []
    open_segs: list[list[tuple[float, float]]] = []
    for seg in member_ways:
        if len(seg) < 2:
            continue
        if len(seg) >= 4 and seg[0] == seg[-1]:
            rings.append(seg)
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
        if len(cur) >= 4 and cur[0] == cur[-1]:
            rings.append(cur)
    return rings


def _parse_overpass_elements(elements: list[dict[str, Any]], default_category: str = "") -> dict[str, list[dict[str, Any]]]:
    """Parse Overpass JSON into typed point/line/polygon records without dropping any geometry type."""
    nodes: dict[int, tuple[float, float]] = {}
    ways: dict[int, dict[str, Any]] = {}
    for el in elements or []:
        etype = el.get("type")
        eid = el.get("id")
        if etype == "node" and eid is not None and "lon" in el and "lat" in el:
            nodes[int(eid)] = (float(el["lon"]), float(el["lat"]))
        elif etype == "way" and eid is not None:
            ways[int(eid)] = el

    points: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    polygons: list[dict[str, Any]] = []

    def _pick_tag(tags: dict[str, Any]) -> str:
        for k in ("highway", "waterway", "natural", "water", "power", "amenity", "landuse", "building", "place", "man_made", "industrial"):
            if k in tags and tags[k] not in (None, ""):
                return f"{k}={tags[k]}"
        return ""

    for el in elements or []:
        etype = el.get("type")
        tags = el.get("tags") or {}
        if not tags:
            continue
        osm_id = f"{etype}/{el.get('id')}"
        name = str(tags.get("name") or tags.get("name:en") or "").strip()
        osm_tag = _pick_tag(tags)
        meta = {"osm_id": osm_id, "name": name, "category": default_category, "osm_tag": osm_tag}

        if etype == "node" and "lon" in el and "lat" in el:
            points.append({**meta, "coords": (float(el["lon"]), float(el["lat"]))})
        elif etype == "way":
            pts = [nodes[int(nid)] for nid in (el.get("nodes") or []) if int(nid) in nodes]
            if len(pts) < 2:
                continue
            is_closed = len(pts) >= 4 and pts[0] == pts[-1]
            is_linear_only = (
                ("highway" in tags and str(tags.get("area") or "").lower() != "yes")
                or ("waterway" in tags and str(tags.get("area") or "").lower() != "yes")
                or (str(tags.get("power") or "") in ("line", "minor_line", "cable"))
            )
            if is_closed and not is_linear_only:
                polygons.append({**meta, "rings": [pts]})
            else:
                lines.append({**meta, "coords": pts})
        elif etype == "relation" and str(tags.get("type") or "") in ("multipolygon", "boundary"):
            outer_ways: list[list[tuple[float, float]]] = []
            inner_ways: list[list[tuple[float, float]]] = []
            for mem in el.get("members") or []:
                if mem.get("type") == "way":
                    role = str(mem.get("role") or "outer").strip().lower()
                    w_el = ways.get(int(mem.get("ref", -1)))
                    if w_el is not None:
                        w_pts = [nodes[int(nid)] for nid in (w_el.get("nodes") or []) if int(nid) in nodes]
                        if len(w_pts) >= 2:
                            if role == "inner":
                                inner_ways.append(w_pts)
                            elif role in ("outer", ""):
                                outer_ways.append(w_pts)
            from aery_plugin.data_hardening import assemble_multipolygon_rings
            polys = assemble_multipolygon_rings(outer_ways, inner_ways)
            if polys:
                polygons.append({**meta, "rings": [p[0] for p in polys], "polys": polys})

    return {"Point": points, "LineString": lines, "Polygon": polygons}


def _extract_matching_geometry(geom, want_type):
    """Extract only parts matching ``want_type`` (Qgis.GeometryType) after polygon clipping."""
    from qgis.core import Qgis, QgsGeometry

    if geom is None or geom.isNull() or geom.isEmpty():
        return None
    if geom.type() == want_type:
        return geom
    if geom.isMultipart() or geom.wkbType() == 7:  # GeometryCollection = 7
        try:
            parts = geom.asGeometryCollection()
            matched = [p for p in parts if p is not None and not p.isEmpty() and p.type() == want_type]
            if not matched:
                return None
            out = QgsGeometry.collectGeometry(matched)
            if out is not None and not out.isEmpty() and out.type() == want_type:
                return out
        except Exception:
            return None
    return None


def fetch_osm_features(
    category: str = "",
    boundary_layer: str = "",
    bbox: Optional[list[float]] = None,
    tag_filter: str = "",
    layer_name: str = "",
    clip_to_boundary: bool = True,
    target_crs: str = "",
    timeout: int = 60,
    source: str = "osm",
    max_features: int = 10000,
    iface=None,
) -> dict[str, Any]:
    """Fetch OSM vectors (or Overture/Microsoft/Google buildings), clip to boundary, and optionally reproject."""
    src_mode = str(source or "osm").strip().lower()
    if src_mode in ("overture", "microsoft", "google"):
        from aery_plugin.tool_buildings_overture import fetch_buildings_or_overture
        return fetch_buildings_or_overture(
            source=src_mode,
            theme=category or "buildings",
            boundary_layer=boundary_layer,
            bbox=bbox,
            layer_name=layer_name,
            clip_to_boundary=clip_to_boundary,
            target_crs=target_crs,
            max_features=max_features,
            timeout=timeout,
            iface=iface,
        )

    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        Qgis,
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
        QgsVectorLayer,
    )
    from aery_plugin.geospatial_tools import auto_order_layers, query_overpass

    proj = QgsProject.instance()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    boundary_geom_4326 = None

    if boundary_layer:
        bl = _find_layer(boundary_layer, vector_only=True)
        if bl is None:
            raise ValueError(f"Boundary layer '{boundary_layer}' not found.")
        b_crs = bl.crs()
        xf_to_4326 = (
            QgsCoordinateTransform(b_crs, wgs84, proj.transformContext())
            if b_crs.isValid() and b_crs != wgs84
            else None
        )
        geoms = []
        for feat in bl.getFeatures():
            g = QgsGeometry(feat.geometry())
            if g.isNull() or g.isEmpty():
                continue
            if xf_to_4326 is not None:
                g.transform(xf_to_4326)
            geoms.append(g)
        if not geoms:
            raise ValueError(f"Boundary layer '{bl.name()}' has no valid geometries.")
        boundary_geom_4326 = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]
        if not boundary_geom_4326.isGeosValid():
            boundary_geom_4326 = boundary_geom_4326.makeValid()
        rect = boundary_geom_4326.boundingBox()
        west, south, east, north = rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()
    elif bbox and len(bbox) == 4:
        west, south, east, north = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    elif iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
        canvas = iface.mapCanvas()
        ext = canvas.extent()
        c_crs = canvas.mapSettings().destinationCrs()
        if c_crs.isValid() and c_crs != wgs84:
            ext = QgsCoordinateTransform(c_crs, wgs84, proj.transformContext()).transformBoundingBox(ext)
        west, south, east, north = ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()
    else:
        raise ValueError("Provide boundary_layer, bbox=[west, south, east, north], or an active map canvas.")

    if (east - west) > 3.0 or (north - south) > 3.0:
        raise ValueError(
            f"Study bbox ({west:.3f},{south:.3f},{east:.3f},{north:.3f}) exceeds 3.0 degrees; "
            "zoom in or use a smaller boundary layer to avoid Overpass timeouts."
        )

    eff_cat = str(category or "").strip().lower()
    from aery_plugin.data_hardening import repair_overpass_query, split_bbox_tiles
    tiles = split_bbox_tiles(west, south, east, north, max_deg=0.5, max_tiles=16)
    seen_el_keys: set[tuple[Any, Any]] = set()
    elements: list[dict[str, Any]] = []
    overpass_remarks: list[str] = []
    for (tw, ts, te, tn) in tiles:
        if eff_cat:
            ql = _build_osm_overpass_ql((ts, tw, tn, te), category=eff_cat, tag_filter=tag_filter, timeout=timeout)
        else:
            ql = repair_overpass_query(str(tag_filter or ""), bbox_swne=(ts, tw, tn, te))
            if not ql.startswith("[out:json]"):
                ql = f"[out:json][timeout:{int(timeout or 60)}];\n{ql}"
        data = query_overpass(ql, timeout=max(30, int(timeout or 60)))
        if isinstance(data, dict) and data.get("remark"):
            overpass_remarks.append(str(data["remark"]))
        for el in (data or {}).get("elements") or []:
            key = (el.get("type"), el.get("id"))
            if key in seen_el_keys:
                continue
            seen_el_keys.add(key)
            elements.append(el)
    parsed = _parse_overpass_elements(elements, default_category=eff_cat or str(tag_filter or "custom").strip())

    out_crs_str = str(target_crs or "").strip() or "EPSG:4326"
    out_crs = QgsCoordinateReferenceSystem(out_crs_str)
    if not out_crs.isValid():
        raise ValueError(f"Invalid target_crs '{out_crs_str}'.")
    xf_out = (
        QgsCoordinateTransform(wgs84, out_crs, proj.transformContext())
        if out_crs != wgs84
        else None
    )

    clip_on = bool(clip_to_boundary and boundary_geom_4326 is not None and not boundary_geom_4326.isEmpty())

    def _build_qgs_records(gkind: str) -> list[tuple[dict[str, Any], Any]]:
        recs = parsed[gkind]
        out: list[tuple[dict[str, Any], Any]] = []
        want_type = (
            Qgis.GeometryType.Point if gkind == "Point"
            else Qgis.GeometryType.Line if gkind == "LineString"
            else Qgis.GeometryType.Polygon
        )
        for rec in recs:
            if gkind == "Point":
                lon, lat = rec["coords"]
                g = QgsGeometry.fromPointXY(QgsPointXY(lon, lat))
            elif gkind == "LineString":
                g = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in rec["coords"]])
            else:
                polys = rec.get("polys")
                if polys:
                    if len(polys) == 1:
                        g = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in r] for r in polys[0]])
                    else:
                        g = QgsGeometry.fromMultiPolygonXY(
                            [[[QgsPointXY(x, y) for x, y in r] for r in poly] for poly in polys]
                        )
                else:
                    rings = rec["rings"]
                    if len(rings) == 1:
                        g = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in rings[0]]])
                    else:
                        g = QgsGeometry.fromMultiPolygonXY([[[QgsPointXY(x, y) for x, y in r]] for r in rings])
            if g is None or g.isNull() or g.isEmpty():
                continue
            if gkind == "Polygon" and not g.isGeosValid():
                g = g.makeValid()
            if clip_on:
                if not g.intersects(boundary_geom_4326):
                    continue
                if gkind == "Point":
                    clipped = g
                else:
                    clipped = _extract_matching_geometry(g.intersection(boundary_geom_4326), want_type)
                if clipped is None or clipped.isEmpty():
                    continue
                g = clipped
            if xf_out is not None:
                g.transform(xf_out)
            out.append((rec, g))
        return out

    built = {
        "Point": _build_qgs_records("Point"),
        "LineString": _build_qgs_records("LineString"),
        "Polygon": _build_qgs_records("Polygon"),
    }
    non_empty = [k for k in ("Point", "LineString", "Polygon") if built[k]]
    base_name = str(layer_name or "").strip() or (
        f"OSM {eff_cat.replace('_', ' ').title()}" if eff_cat else f"OSM {tag_filter}"
    )
    multi_suffix = {"Point": "Points", "LineString": "Lines", "Polygon": "Polygons"}
    uri_geom = {"Point": "Point", "LineString": "MultiLineString", "Polygon": "MultiPolygon"}

    created_layers: list[dict[str, Any]] = []
    for gkind in non_empty:
        title = base_name if len(non_empty) == 1 else f"{base_name} ({multi_suffix[gkind]})"
        vl = QgsVectorLayer(f"{uri_geom[gkind]}?crs={out_crs.authid()}", title, "memory")
        if not vl.isValid():
            continue
        prov = vl.dataProvider()
        prov.addAttributes([
            QgsField("osm_id", QMetaType.Type.QString),
            QgsField("name", QMetaType.Type.QString),
            QgsField("category", QMetaType.Type.QString),
            QgsField("osm_tag", QMetaType.Type.QString),
        ])
        vl.updateFields()
        feats = []
        for rec, g in built[gkind]:
            f = QgsFeature(vl.fields())
            f.setGeometry(g)
            f.setAttributes([rec["osm_id"], rec["name"], rec["category"], rec["osm_tag"]])
            feats.append(f)
        prov.addFeatures(feats)
        vl.updateExtents()
        proj.addMapLayer(vl)
        created_layers.append({
            "layer_name": vl.name(),
            "layer_id": vl.id(),
            "geometry_type": gkind,
            "feature_count": vl.featureCount(),
            "crs": out_crs.authid(),
        })

    if created_layers:
        try:
            auto_order_layers(iface=None)
        except Exception:
            pass
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()

    total_feats = sum(c["feature_count"] for c in created_layers)
    return {
        "success": True,
        "category": eff_cat or None,
        "tag_filter": tag_filter or None,
        "raw_elements": len(elements),
        "total_features": total_feats,
        "clipped_to_boundary": clip_on,
        "crs": out_crs.authid(),
        "layers": created_layers,
    }


def create_hillshade_layer(
    layer_name: str = "",
    output_layer_name: str = "",
    azimuth: float = 315.0,
    altitude: float = 45.0,
    z_factor: float = 1.0,
    output_path: str = "",
    opacity: float = 0.35,
    blend_mode: str = "multiply",
    background: bool = False,
    iface=None,
) -> dict[str, Any]:
    """Create a hillshade raster from a DEM using GDAL DEMProcessing (optional QgsTask)."""
    from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsProject, QgsRasterLayer, QgsTask
    from aery_plugin.geospatial_tools import _configure_gdal_vsicurl, auto_order_layers

    proj = QgsProject.instance()
    layer = _find_layer(layer_name, raster_only=True) if layer_name else (
        iface.activeLayer() if iface is not None and hasattr(iface, "activeLayer") else None
    )
    if layer is None or not isinstance(layer, QgsRasterLayer):
        raise ValueError(f"Raster DEM layer '{layer_name or '(active)'}' not found.")
    if (layer.providerType() or "").lower() == "wms":
        raise ValueError(
            f"Layer '{layer.name()}' is a live XYZ/WMS tile stream (provider='wms'). "
            "Hillshade requires a local GeoTIFF or GDAL/vsicurl DEM."
        )
    from aery_plugin.gis_guards import HILLSHADE_PROP, check_hillshade_of_hillshade
    _hs_err = check_hillshade_of_hillshade(layer, "create_hillshade_layer")
    if _hs_err:
        raise ValueError(_hs_err)

    src_uri = str(layer.source() or "").strip()
    if not src_uri:
        raise ValueError(f"Layer '{layer.name()}' has no readable source URI.")

    out_name = str(output_layer_name or "").strip() or f"{layer.name()} Hillshade"
    if output_path and str(output_path).strip():
        out_file = str(output_path).strip()
        if not out_file.lower().endswith((".tif", ".tiff")):
            out_file += ".tif"
    else:
        proj_file = proj.fileName()
        base_dir = os.path.join(os.path.dirname(proj_file), "outputs") if proj_file else tempfile.gettempdir()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", out_name).strip("_") or "hillshade"
        out_file = os.path.join(base_dir, f"{slug}.tif")

    parent_dir = os.path.dirname(os.path.abspath(out_file))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    is_geo = bool(layer.crs().isValid() and layer.crs().isGeographic())
    scale_val = 111120.0 if is_geo else 1.0
    if src_uri.startswith(("/vsicurl/", "http://", "https://")):
        _configure_gdal_vsicurl()

    def _run_dem_processing() -> tuple[bool, str]:
        try:
            from osgeo import gdal

            gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
            opts = gdal.DEMProcessingOptions(
                azimuth=float(azimuth),
                altitude=float(altitude),
                zFactor=float(z_factor),
                scale=float(scale_val),
                computeEdges=True,
            )
            ds = gdal.DEMProcessing(out_file, src_uri, "hillshade", options=opts)
            if ds is None:
                return False, gdal.GetLastErrorMsg() or "GDAL DEMProcessing returned None."
            ds = None
            if not os.path.isfile(out_file) or os.path.getsize(out_file) == 0:
                return False, f"Hillshade output file was not created at '{out_file}'."
            return True, ""
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def _mount_and_style() -> dict[str, Any]:
        hs = QgsRasterLayer(out_file, out_name, "gdal")
        if not hs.isValid():
            detail = hs.error().summary() if hs.error() else ""
            raise RuntimeError(f"Hillshade output '{out_file}' failed to load. {detail}".strip())
        hs.setCustomProperty(HILLSHADE_PROP, layer.name())
        proj.addMapLayer(hs)
        apply_pro_layer_style(
            hs.name(),
            mode="pseudocolor",
            colormap="gray",
            min_val=0.0,
            max_val=255.0,
            opacity=opacity,
            blend_mode=blend_mode,
            iface=iface,
        )
        source_dem_hidden = False
        try:
            src_ren = layer.renderer()
            src_type = str(src_ren.type() or "").lower() if src_ren is not None else ""
            if src_type == "singlebandgray":
                root = proj.layerTreeRoot()
                has_visible_basemap = False
                for node in root.findLayers():
                    if not node.isVisible():
                        continue
                    lyr_n = node.layer()
                    if lyr_n is None or lyr_n.id() == layer.id() or lyr_n.id() == hs.id():
                        continue
                    if isinstance(lyr_n, QgsRasterLayer):
                        prov_l = str(lyr_n.providerType() or "").lower()
                        src_l = str(lyr_n.source() or "").lower()
                        if prov_l in ("wms", "xyz", "wmts") or "type=xyz" in src_l:
                            has_visible_basemap = True
                            break
                if has_visible_basemap:
                    src_node = root.findLayer(layer.id())
                    if src_node is not None and src_node.isVisible():
                        src_node.setItemVisibilityChecked(False)
                        source_dem_hidden = True
        except Exception:
            pass
        try:
            auto_order_layers(iface=None)
        except Exception:
            pass
        if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
            iface.mapCanvas().refresh()
        return {
            "success": True,
            "queued": False,
            "layer_name": hs.name(),
            "layer_id": hs.id(),
            "output_path": out_file,
            "scale": scale_val,
            "azimuth": float(azimuth),
            "altitude": float(altitude),
            "z_factor": float(z_factor),
            "opacity": float(opacity),
            "blend_mode": str(blend_mode),
            **({"source_dem_hidden": True} if source_dem_hidden else {}),
        }

    if background:
        class _HillshadeTask(QgsTask):
            def __init__(self) -> None:
                super().__init__(f"Create hillshade: {out_name}")
                self.error = ""

            def run(self) -> bool:
                self.setProgress(10)
                ok, err = _run_dem_processing()
                self.error = err
                self.setProgress(100 if ok else 0)
                return ok

        task = _HillshadeTask()
        callbacks: dict[str, Any] = {}

        def _cleanup() -> None:
            try:
                _ACTIVE_HILLSHADE_TASKS.remove(task)
            except ValueError:
                pass
            callbacks.clear()

        def _on_done() -> None:
            try:
                _mount_and_style()
                QgsMessageLog.logMessage(f"Created hillshade layer '{out_name}': {out_file}", "AeryQGIS", Qgis.MessageLevel.Info)
            except Exception as exc:
                QgsMessageLog.logMessage(f"Failed mounting hillshade '{out_name}': {exc}", "AeryQGIS", Qgis.MessageLevel.Critical)
            finally:
                _cleanup()

        def _on_fail() -> None:
            QgsMessageLog.logMessage(
                f"Hillshade task terminated for '{out_name}': {task.error or 'unknown error'}",
                "AeryQGIS",
                Qgis.MessageLevel.Critical,
            )
            _cleanup()

        callbacks["completed"] = _on_done
        callbacks["terminated"] = _on_fail
        task._aery_callbacks = callbacks  # retain Qt callbacks against GC
        task.taskCompleted.connect(_on_done)
        task.taskTerminated.connect(_on_fail)
        _ACTIVE_HILLSHADE_TASKS.append(task)
        QgsApplication.taskManager().addTask(task)
        return {
            "success": True,
            "queued": True,
            "load_mode": "qgis_task",
            "layer_name": out_name,
            "output_path": out_file,
            "scale": scale_val,
            "message": f"Queued background QgsTask to build hillshade '{out_name}'.",
        }

    ok, err = _run_dem_processing()
    if not ok:
        raise RuntimeError(f"Hillshade generation failed: {err}")
    return _mount_and_style()


def _resolve_qgis_layer_path(ref: str) -> str:
    """Resolve an open QGIS layer name/id to a filesystem/GDAL path, or return ref unchanged."""
    text = str(ref or "").strip()
    if not text:
        return ""
    from qgis.core import QgsProject

    proj = QgsProject.instance()
    if proj is not None:
        by_id = proj.mapLayer(text)
        if by_id is not None:
            return str(by_id.source()).split("|", 1)[0]
        for lyr in proj.mapLayers().values():
            if lyr.name() == text:
                return str(lyr.source()).split("|", 1)[0]
        low = text.lower()
        for lyr in proj.mapLayers().values():
            if lyr.name().lower() == low:
                return str(lyr.source()).split("|", 1)[0]
    return text


def _sarlab_packages_dir() -> str:
    """Return the isolated plugin site-packages directory (never called at import time)."""
    import os

    raw = os.environ.get("AERY_QGIS_PACKAGES_DIR") or os.path.join(
        os.path.expanduser("~"), ".aery-qgis", "packages"
    )
    return os.path.abspath(os.path.expanduser(raw))


def _resolve_python_executable() -> str:
    """Locate a real Python interpreter even when QGIS sets sys.executable to the GUI binary."""
    import os
    import shutil
    import sys

    exe = str(getattr(sys, "executable", "") or "")
    if exe and os.path.exists(exe) and os.path.basename(exe).lower().startswith("python"):
        return exe
    if exe:
        exe_dir = os.path.dirname(exe)
        for name in ("python3", "python", "python3.exe", "python.exe"):
            cand = os.path.join(exe_dir, name)
            if os.path.isfile(cand):
                return cand
    return shutil.which("python3") or shutil.which("python") or ""


def _install_sarlab_on_demand(target_dir: str, include_snaphu: bool = True) -> dict[str, Any]:
    """Install 'sarlab' (and optional 'snaphu' wheel) from PyPI into ``target_dir``."""
    import importlib.util
    import os
    import subprocess
    import sys

    py = _resolve_python_executable()
    if not py:
        return {"ok": False, "error": "Could not locate a Python interpreter to run pip."}

    os.makedirs(target_dir, exist_ok=True)
    core_deps = ("numpy", "scipy", "rasterio", "h5py")
    all_core_present = all(importlib.util.find_spec(dep) is not None for dep in core_deps)

    cmd = [
        py, "-m", "pip", "install",
        "--disable-pip-version-check",
        "--no-input",
        "--upgrade",
        "--target", target_dir,
    ]
    if all_core_present:
        cmd.append("--no-deps")
    cmd.append("sarlab>=0.4.0")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[-800:], "command": cmd}

    if proc.returncode != 0:
        err_text = (proc.stderr or "") + ("\n" + proc.stdout if proc.stdout else "")
        return {"ok": False, "error": err_text.strip()[-800:] or f"pip exited {proc.returncode}", "command": cmd}

    snaphu_ok = False
    if include_snaphu and sys.version_info < (3, 14) and importlib.util.find_spec("snaphu") is None:
        sn_cmd = [
            py, "-m", "pip", "install",
            "--disable-pip-version-check",
            "--no-input",
            "--only-binary=:all:",
            "--target", target_dir,
            "snaphu",
        ]
        try:
            sn_proc = subprocess.run(sn_cmd, capture_output=True, text=True, timeout=90)
            snaphu_ok = sn_proc.returncode == 0
        except Exception:
            snaphu_ok = False

    return {
        "ok": True,
        "target_dir": target_dir,
        "no_deps": all_core_present,
        "snaphu_installed": snaphu_ok,
    }


def _ensure_sarlab_loaded(
    auto_install: bool = False,
) -> tuple[Any, Optional[dict[str, Any]], dict[str, Any]]:
    """Lazily import 'sarlab', checking ~/.aery-qgis/packages and optionally installing on demand."""
    import importlib
    import os
    import sys

    try:
        import sarlab
        return sarlab, None, {"installed_now": False}
    except ImportError:
        pass

    pkg_dir = _sarlab_packages_dir()
    if os.path.isdir(pkg_dir):
        if pkg_dir not in sys.path:
            # Append (never insert at 0) so QGIS's bundled numpy/scipy ABI is never shadowed.
            sys.path.append(pkg_dir)
        importlib.invalidate_caches()
        try:
            import sarlab
            return sarlab, None, {"installed_now": False, "packages_dir": pkg_dir}
        except ImportError:
            pass

    if not auto_install:
        return (
            None,
            {
                "success": False,
                "needs_install": True,
                "package": "sarlab",
                "target_dir": pkg_dir,
                "error": (
                    "Optional dependency 'sarlab' is not installed. "
                    "Call run_sarlab_pipeline(..., auto_install=True) to install it on demand "
                    "into the isolated plugin folder (requires user approval)."
                ),
                "install_hint": f"pip install --target {pkg_dir} sarlab",
            },
            {},
        )

    inst = _install_sarlab_on_demand(pkg_dir)
    if not inst.get("ok"):
        return (
            None,
            {
                "success": False,
                "needs_install": True,
                "package": "sarlab",
                "target_dir": pkg_dir,
                "error": f"On-demand install of 'sarlab' failed: {inst.get('error', 'unknown error')}",
                "install_hint": f"pip install --target {pkg_dir} sarlab",
            },
            {},
        )

    if pkg_dir not in sys.path:
        sys.path.append(pkg_dir)
    if "sarlab" in sys.modules and sys.modules.get("sarlab") is None:
        del sys.modules["sarlab"]
    importlib.invalidate_caches()
    try:
        import sarlab
    except ImportError as exc:
        return (
            None,
            {
                "success": False,
                "needs_install": True,
                "package": "sarlab",
                "target_dir": pkg_dir,
                "error": f"Installed 'sarlab' into {pkg_dir} but failed to import it: {exc}",
                "install_hint": f"pip install --target {pkg_dir} sarlab",
            },
            {},
        )

    return (
        sarlab,
        None,
        {
            "installed_now": True,
            "packages_dir": pkg_dir,
            "snaphu_installed": bool(inst.get("snaphu_installed", False)),
        },
    )


def run_sarlab_pipeline(
    preset: str = "",
    input_layer: str = "",
    secondary_layer: str = "",
    dem_layer: str = "",
    steps: Optional[list[dict[str, Any]]] = None,
    graph_xml: str = "",
    params: Optional[dict[str, Any]] = None,
    output_dir: str = "",
    output_name: str = "",
    load_outputs: bool = True,
    auto_install: bool = False,
    iface: Any = None,
) -> dict[str, Any]:
    """Run zero-SNAP native SAR & InSAR graphs via optional ``sarlab`` and mount outputs in QGIS."""
    sarlab, err, install_meta = _ensure_sarlab_loaded(auto_install=bool(auto_install))
    if err is not None:
        return err

    preset_key = str(preset or "").strip().lower()
    if preset_key == "info":
        payload: dict[str, Any] = {
            "success": True,
            "engine": "sarlab",
            "sarlab_version": getattr(sarlab, "__version__", "unknown"),
            "capabilities": sarlab.capabilities(),
        }
        if install_meta.get("installed_now"):
            payload["installed_on_demand"] = True
            payload["packages_dir"] = install_meta["packages_dir"]
            payload["snaphu_installed"] = install_meta.get("snaphu_installed", False)
        return payload

    import os
    import tempfile
    import time
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    overrides = dict(params or {})
    p_in = _resolve_qgis_layer_path(input_layer)
    s_in = _resolve_qgis_layer_path(secondary_layer)
    d_in = _resolve_qgis_layer_path(dem_layer)

    if graph_xml and graph_xml.strip():
        graph = sarlab.Graph.from_xml(graph_xml)
    elif steps:
        graph = sarlab.Graph("qgis_sarlab_custom")
        prev_id: Optional[str] = None
        for idx, st in enumerate(steps):
            nid = str(st.get("id") or f"n{idx}")
            op = str(st.get("operator") or "").strip()
            if not op:
                raise ValueError(f"Step {idx} is missing 'operator'.")
            srcs = st.get("sources")
            if srcs is None:
                srcs = [prev_id] if prev_id and op.lower() != "read" else []
            st_params = dict(st.get("params") or {})
            if op.lower() == "read":
                for k in ("scenePath", "file", "path", "productPath"):
                    if st_params.get(k):
                        st_params[k] = _resolve_qgis_layer_path(str(st_params[k]))
            graph.add(nid, op, sources=list(srcs), **st_params)
            prev_id = nid
    else:
        if not p_in:
            raise ValueError("input_layer is required when running a sarlab preset.")
        out_stem = str(output_name or preset_key.replace("-", "_") or "sarlab_output")
        graph = sarlab.Graph(f"qgis_{preset_key or 'sarlab'}")
        if preset_key == "sar-calibrate-speckle":
            graph.add("r", "Read", scenePath=p_in)
            graph.add("c", "Calibration", sources=["r"], outputSigmaBand=overrides.get("outputSigmaBand", "dB"))
            graph.add("s", "Speckle-Filter", sources=["c"], filter=overrides.get("filter", "Refined Lee"), windowSize=int(overrides.get("windowSize", 5)))
            graph.add("t", "Terrain-Correction", sources=["s"], outputCrs=overrides.get("outputCrs", "EPSG:4326"))
            graph.add("w", "Write", sources=["t"], fileName=out_stem)
        elif preset_key == "sar-flood":
            graph.add("r", "Read", scenePath=p_in)
            graph.add("c", "Calibration", sources=["r"], outputSigmaBand="dB")
            graph.add("s", "Speckle-Filter", sources=["c"], filter=overrides.get("filter", "Refined Lee"), windowSize=int(overrides.get("windowSize", 5)))
            graph.add(
                "f",
                "SAR-Flood-Detection",
                sources=["s"],
                thresholdMethod=overrides.get("thresholdMethod", "otsu"),
                minSizePx=int(overrides.get("minSizePx", 8)),
                despeckle=bool(overrides.get("despeckle", True)),
            )
            graph.add("w", "Write", sources=["f"], fileName=out_stem)
        elif preset_key == "sar-ccd":
            if not s_in:
                raise ValueError("preset='sar-ccd' requires both input_layer and secondary_layer.")
            graph.add("r1", "Read", scenePath=p_in)
            graph.add("r2", "Read", scenePath=s_in)
            graph.add(
                "ccd",
                "SAR-Coherent-Change",
                sources=["r1", "r2"],
                gammaThreshold=float(overrides.get("gammaThreshold", 0.6)),
                coherenceWindow=int(overrides.get("coherenceWindow", 7)),
                minSizePx=int(overrides.get("minSizePx", 12)),
            )
            graph.add("w", "Write", sources=["ccd"], fileName=out_stem)
        elif preset_key == "insar-unwrap":
            graph.add("r1", "Read", scenePath=p_in)
            ifg_srcs = ["r1"]
            if s_in:
                graph.add("r2", "Read", scenePath=s_in)
                ifg_srcs.append("r2")
            graph.add("ifg", "Interferogram", sources=ifg_srcs, coherenceWindow=int(overrides.get("coherenceWindow", 5)))
            prev = "ifg"
            if d_in:
                graph.add("dem", "Read", scenePath=d_in)
                graph.add(
                    "topo",
                    "Topo-Phase-Removal",
                    sources=[prev, "dem"],
                    perpBaselineM=float(overrides.get("perpBaselineM", 100.0)),
                )
                prev = "topo"
            graph.add(
                "gld",
                "GoldsteinFilter",
                sources=[prev],
                alpha=float(overrides.get("alpha", 0.75)),
                adaptive=bool(overrides.get("adaptive", True)),
                fftSize=int(overrides.get("fftSize", 64)),
            )
            graph.add(
                "unw",
                "Phase-Unwrap",
                sources=["gld"],
                mode=str(overrides.get("mode", "auto")),
                outputUnits=str(overrides.get("outputUnits", "mm")),
            )
            atmo_srcs = ["unw", "dem"] if d_in else ["unw"]
            graph.add("atm", "Atmospheric-Correction", sources=atmo_srcs, method=str(overrides.get("atmoMethod", "auto")))
            graph.add("w", "Write", sources=["atm"], fileName=out_stem)
        elif preset_key == "los-decompose":
            if not s_in:
                raise ValueError("preset='los-decompose' requires both input_layer (ascending) and secondary_layer (descending).")
            graph.add("asc", "Read", scenePath=p_in)
            graph.add("desc", "Read", scenePath=s_in)
            graph.add(
                "los",
                "LOS-Decomposition",
                sources=["asc", "desc"],
                outputComponent=str(overrides.get("outputComponent", "vertical")),
            )
            graph.add("w", "Write", sources=["los"], fileName=out_stem)
        elif preset_key == "ps-extract":
            graph.add("r", "Read", scenePath=p_in)
            graph.add("ifg", "Interferogram", sources=["r"], coherenceWindow=int(overrides.get("coherenceWindow", 5)))
            graph.add("unw", "Phase-Unwrap", sources=["ifg"], mode=str(overrides.get("mode", "auto")), outputUnits=str(overrides.get("outputUnits", "mm")))
            graph.add(
                "ps",
                "PS-Extraction",
                sources=["unw"],
                coherenceThreshold=float(overrides.get("coherenceThreshold", 0.7)),
                maxPoints=int(overrides.get("maxPoints", 5000)),
            )
            graph.add("w", "Write", sources=["ps"], fileName=out_stem)
        else:
            raise ValueError(
                f"Unknown sarlab preset '{preset}'. Choose from: info, sar-calibrate-speckle, sar-flood, sar-ccd, insar-unwrap, los-decompose, ps-extract — or pass steps/graph_xml."
            )

    issues = graph.validate()
    if issues:
        raise ValueError(f"Invalid sarlab graph: {'; '.join(issues)}")

    if output_dir and str(output_dir).strip():
        out_dir = os.path.abspath(str(output_dir).strip())
    else:
        proj_home = QgsProject.instance().homePath() if QgsProject.instance() is not None else ""
        base_dir = proj_home if proj_home and os.path.isdir(proj_home) else tempfile.gettempdir()
        out_dir = os.path.join(base_dir, f"aery_sarlab_{int(time.time())}")
    os.makedirs(out_dir, exist_ok=True)

    res = graph.run(output_dir=out_dir)
    loaded_layers: list[dict[str, Any]] = []
    if load_outputs:
        proj = QgsProject.instance()
        for out in res.get("outputs", []):
            p = str(out.get("path") or "")
            if not p or not os.path.exists(p):
                continue
            lyr_name = os.path.splitext(os.path.basename(p))[0]
            if out.get("output_kind") == "vector":
                vl = QgsVectorLayer(p, lyr_name, "ogr")
                if vl.isValid():
                    proj.addMapLayer(vl)
                    loaded_layers.append({"name": vl.name(), "id": vl.id(), "kind": "vector", "path": p, "feature_count": vl.featureCount()})
            else:
                rl = QgsRasterLayer(p, lyr_name)
                if rl.isValid():
                    proj.addMapLayer(rl)
                    loaded_layers.append({"name": rl.name(), "id": rl.id(), "kind": "raster", "path": p})
        if loaded_layers:
            try:
                auto_order_layers(iface=None)
            except Exception:
                pass
            if iface is not None and hasattr(iface, "mapCanvas") and iface.mapCanvas() is not None:
                iface.mapCanvas().refresh()

    payload = {
        "success": True,
        "engine": "sarlab",
        "sarlab_version": getattr(sarlab, "__version__", "unknown"),
        "nodes_executed": res["nodes_executed"],
        "node_details": res["node_details"],
        "outputs": res["outputs"],
        "loaded_layers": loaded_layers,
        "graph_xml": graph.to_xml(),
    }
    if install_meta.get("installed_now"):
        payload["installed_on_demand"] = True
        payload["packages_dir"] = install_meta["packages_dir"]
        payload["snaphu_installed"] = install_meta.get("snaphu_installed", False)
    return payload
