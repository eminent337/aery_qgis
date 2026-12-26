"""Perceptual cartography (OKLab), diverging ramps, auto-paletted rasters, and labeling.

Ports TerraLab AI Agent's cartographic intelligence:
- Exact OKLab color math & ramp stop densification (no muddy grey midpoints).
- Greedy max-min OKLab categorical palette expansion (>12 classes).
- Automatic diverging zero-centered ColorBrewer ramps for signed datasets.
- Stratified Jenks subsampling, span-aware range labels, duplicate merging, NULL rules.
- Auto-paletted integer single-band raster detection (Dynamic World / WorldCover).
- Geometry-aware cartographer's labeling (mergeLines, centroidInside, adaptive halo, PreventOverlap).
"""

from __future__ import annotations

import math
from typing import Any, Optional

from aery_plugin.gis_guards import HIGH_CONTRAST_PALETTE

_OTHER_GREY = "#9e9e9e"

_DIVERGING_RAMP_STOPS = {
    "rdbu": ["#b2182b", "#d6604d", "#f4a582", "#f7f7f7", "#92c5de", "#4393c3", "#2166ac"],
    "rdylgn": ["#a50026", "#d73027", "#f46d43", "#ffffbf", "#66bd63", "#1a9850", "#006837"],
    "rdylbu": ["#a50026", "#d73027", "#f46d43", "#ffffbf", "#74add1", "#4575b4", "#313695"],
    "brbg": ["#8c510a", "#bf812d", "#dfc27d", "#f5f5f5", "#80cdc1", "#35978f", "#01665e"],
    "piyg": ["#c51b7d", "#de77ae", "#f1b6da", "#f7f7f7", "#b8e186", "#7fbc41", "#4d9221"],
    "puor": ["#b35806", "#e08214", "#fdb863", "#f7f7f7", "#b2abd2", "#8073ac", "#542788"],
    "spectral": ["#d53e4f", "#f46d43", "#fdae61", "#ffffbf", "#abdda4", "#66c2a5", "#3288bd"],
}


# ---------------------------------------------------------------------------
# Exact OKLab Color Space (Björn Ottosson)
# ---------------------------------------------------------------------------

def _srgb_to_lin(c: float) -> float:
    x = c / 255.0
    return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4


def _lin_to_srgb(x: float) -> int:
    x = max(0.0, min(1.0, x))
    s = 12.92 * x if x <= 0.0031308 else 1.055 * (x ** (1.0 / 2.4)) - 0.055
    return max(0, min(255, int(round(s * 255.0))))


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = str(hex_color or "#000000").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) != 6:
        return (0, 0, 0)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, int(r))):02x}{max(0, min(255, int(g))):02x}{max(0, min(255, int(b))):02x}"


def srgb_to_oklab(r: int, g: int, b: int) -> tuple[float, float, float]:
    """Convert 0-255 sRGB to OKLab (L, a, b)."""
    rl, gl, bl = _srgb_to_lin(r), _srgb_to_lin(g), _srgb_to_lin(b)
    l_ = (0.4122214708 * rl + 0.5363325363 * gl + 0.0514459929 * bl) ** (1.0 / 3.0)
    m_ = (0.2119034982 * rl + 0.6806995451 * gl + 0.1073969566 * bl) ** (1.0 / 3.0)
    s_ = (0.0883024619 * rl + 0.2817188376 * gl + 0.6299787005 * bl) ** (1.0 / 3.0)
    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return (L, a, b_)


def oklab_to_srgb(L: float, a: float, b_: float) -> tuple[int, int, int]:
    """Convert OKLab (L, a, b) to clamped 0-255 sRGB."""
    l_ = (L + 0.3963377774 * a + 0.2158037573 * b_) ** 3
    m_ = (L - 0.1055613458 * a - 0.0638541728 * b_) ** 3
    s_ = (L - 0.0894841775 * a - 1.2914855480 * b_) ** 3
    rl = +4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_
    gl = -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_
    bl = -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_
    return (_lin_to_srgb(rl), _lin_to_srgb(gl), _lin_to_srgb(bl))


def _oklab_dist(c1: tuple[float, float, float], c2: tuple[float, float, float]) -> float:
    return math.sqrt((c1[0] - c2[0]) ** 2 + (c1[1] - c2[1]) ** 2 + (c1[2] - c2[2]) ** 2)


def densify_ramp_oklab(color_hexes: list[str], steps_per_segment: int = 8):
    """Build a ``QgsGradientColorRamp`` with stops interpolated smoothly in OKLab."""
    from PyQt6.QtGui import QColor
    from qgis.core import QgsGradientColorRamp, QgsGradientStop

    if not color_hexes:
        color_hexes = ["#440154", "#21918c", "#fde725"]
    if len(color_hexes) == 1:
        c = QColor(color_hexes[0])
        return QgsGradientColorRamp(c, c)

    steps = max(2, int(steps_per_segment))
    n_seg = len(color_hexes) - 1
    labs = [srgb_to_oklab(*_hex_to_rgb(h)) for h in color_hexes]
    stops = []
    for seg in range(n_seg):
        c0 = labs[seg]
        c1 = labs[seg + 1]
        for s in range(1, steps):
            t = s / float(steps)
            offset = (seg + t) / float(n_seg)
            if 0.0 < offset < 1.0:
                rgb = oklab_to_srgb(
                    c0[0] + (c1[0] - c0[0]) * t,
                    c0[1] + (c1[1] - c0[1]) * t,
                    c0[2] + (c1[2] - c0[2]) * t,
                )
                stops.append(QgsGradientStop(offset, QColor(*rgb)))

    return QgsGradientColorRamp(QColor(color_hexes[0]), QColor(color_hexes[-1]), False, stops)


def generate_oklab_categorical_palette(
    n: int,
    seed_hexes: Optional[list[str]] = None,
) -> list[str]:
    """Return ``n`` perceptually distinct hex colors using greedy max-min OKLab spacing."""
    count = max(0, int(n))
    if count == 0:
        return []
    base = list(seed_hexes) if seed_hexes else list(HIGH_CONTRAST_PALETTE)
    if count <= len(base):
        return base[:count]

    chosen = list(base)
    chosen_labs = [srgb_to_oklab(*_hex_to_rgb(h)) for h in chosen]
    # Anchor away from neutral grey used for "Other"
    anchor_labs = chosen_labs + [srgb_to_oklab(*_hex_to_rgb(_OTHER_GREY))]

    # Build deterministic OKLab candidate grid (36 hues x 3 chromas x 3 lightnesses)
    candidates: list[tuple[str, tuple[float, float, float]]] = []
    for L in (0.50, 0.66, 0.80):
        for C in (0.10, 0.15, 0.20):
            for h_deg in range(0, 360, 10):
                hr = math.radians(h_deg)
                a = C * math.cos(hr)
                b_ = C * math.sin(hr)
                rgb = oklab_to_srgb(L, a, b_)
                hx = _rgb_to_hex(*rgb)
                # Compute actual realized OKLab after sRGB gamut clamping
                candidates.append((hx, srgb_to_oklab(*rgb)))

    while len(chosen) < count:
        best_hx = None
        best_lab = None
        best_min_d = -1.0
        for hx, lab in candidates:
            min_d = min(_oklab_dist(lab, existing) for existing in anchor_labs)
            if min_d > best_min_d:
                best_min_d = min_d
                best_hx = hx
                best_lab = lab
        if best_hx is None or best_lab is None:
            break
        chosen.append(best_hx)
        anchor_labs.append(best_lab)

    return chosen[:count]


def is_diverging_data(values: list[float], min_side_share: float = 0.05) -> bool:
    """Return True if signed data has both negative and positive sides >= ``min_side_share``."""
    clean = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v))]
    n = len(clean)
    if n < 4:
        return False
    neg = sum(1 for v in clean if v < 0.0)
    pos = sum(1 for v in clean if v > 0.0)
    return (neg > 0 and pos > 0) and (min(neg, pos) / n >= min_side_share)


def build_diverging_ramp(low: float, high: float, palette: str = "RdBu"):
    """Build a zero-centered diverging ``QgsGradientColorRamp`` in OKLab."""
    from PyQt6.QtGui import QColor
    from qgis.core import QgsGradientColorRamp, QgsGradientStop

    stops_hex = _DIVERGING_RAMP_STOPS.get(str(palette or "rdbu").lower(), _DIVERGING_RAMP_STOPS["rdbu"])
    if high <= low or low >= 0.0 or high <= 0.0:
        return densify_ramp_oklab(stops_hex, steps_per_segment=6)

    zero_pos = max(0.05, min(0.95, (0.0 - low) / (high - low)))
    mid_idx = len(stops_hex) // 2
    left_hex = stops_hex[: mid_idx + 1]
    right_hex = stops_hex[mid_idx:]

    def _interp_stops(hexes: list[str], t_start: float, t_end: float) -> list[tuple[float, tuple[int, int, int]]]:
        out = []
        labs = [srgb_to_oklab(*_hex_to_rgb(h)) for h in hexes]
        n_seg = len(labs) - 1
        for seg in range(n_seg):
            c0, c1 = labs[seg], labs[seg + 1]
            for s in range(0, 4):
                u = s / 4.0
                if seg == 0 and s == 0:
                    continue
                pos = t_start + (t_end - t_start) * ((seg + u) / n_seg)
                rgb = oklab_to_srgb(
                    c0[0] + (c1[0] - c0[0]) * u,
                    c0[1] + (c1[1] - c0[1]) * u,
                    c0[2] + (c1[2] - c0[2]) * u,
                )
                out.append((pos, rgb))
        return out

    pts = _interp_stops(left_hex, 0.0, zero_pos)
    pts.append((zero_pos, _hex_to_rgb(stops_hex[mid_idx])))
    pts.extend(_interp_stops(right_hex, zero_pos, 1.0))

    qstops = [QgsGradientStop(p, QColor(*rgb)) for p, rgb in pts if 0.0 < p < 1.0]
    return QgsGradientColorRamp(QColor(stops_hex[0]), QColor(stops_hex[-1]), False, qstops)


# ---------------------------------------------------------------------------
# Smart Classification, Labels, Duplicate Merging & NULL Rule
# ---------------------------------------------------------------------------

def stratified_jenks_sample(values: list[float], max_n: int = 3000) -> list[float]:
    """Subsample sorted values while preserving min, max, and evenly spaced ranks."""
    clean = sorted(float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v)))
    n = len(clean)
    if n <= max_n or max_n < 3:
        return clean
    step = (n - 1) / float(max_n - 1)
    return [clean[int(round(i * step))] for i in range(max_n)]


def format_range_label(lo: float, hi: float, span: float, unit: str = "") -> str:
    """Format a graduated class range label with span-appropriate decimals."""
    abs_span = abs(float(span))
    if abs_span >= 50.0:
        dec = 0
    elif abs_span >= 5.0:
        dec = 1
    elif abs_span >= 0.5:
        dec = 2
    else:
        dec = 4
    fmt = f"{{:,.{dec}f}}"
    u = f" {unit.strip()}" if unit and unit.strip() else ""
    return f"{fmt.format(lo)} – {fmt.format(hi)}{u}"


def merge_duplicate_graduated_ranges(renderer) -> int:
    """Merge graduated ranges that collapsed to identical rounded labels; returns merged count."""
    merged = 0
    try:
        ranges = list(renderer.ranges())
        if len(ranges) <= 1:
            return 0
        kept = [ranges[0]]
        for r in ranges[1:]:
            prev = kept[-1]
            if prev.label() == r.label() or (
                prev.lowerValue() == r.lowerValue() and prev.upperValue() == r.upperValue()
            ):
                prev.setUpperValue(r.upperValue())
                merged += 1
            else:
                kept.append(r)
        if merged > 0:
            renderer.deleteAllClasses()
            for r in kept:
                renderer.addClassRange(r)
    except Exception:
        return 0
    return merged


def append_null_rule_if_needed(
    layer,
    renderer,
    field: str,
    null_color: str = "#d1d5db",
    null_label: str = "No data",
):
    """Convert graduated renderer to rule-based and add an IS NULL rule when nulls exist."""
    try:
        from qgis.core import QgsFillSymbol, QgsLineSymbol, QgsMarkerSymbol, QgsRuleBasedRenderer, Qgis
        has_null = False
        for idx, feat in enumerate(layer.getFeatures()):
            if idx >= 5000:
                break
            v = feat[field]
            if v is None or str(v) == "NULL":
                has_null = True
                break
        if not has_null:
            return renderer
        rb = QgsRuleBasedRenderer.convertFromRenderer(renderer)
        if rb is None:
            return renderer
        gt = layer.geometryType()
        if gt == Qgis.GeometryType.Point:
            sym = QgsMarkerSymbol.createSimple({"color": null_color, "outline_color": "#6b7280", "size": "2.6"})
        elif gt == Qgis.GeometryType.Line:
            sym = QgsLineSymbol.createSimple({"line_color": null_color, "line_width": "0.6"})
        else:
            sym = QgsFillSymbol.createSimple({"color": null_color, "outline_color": "#9ca3af", "outline_width": "0.2"})
        rule = QgsRuleBasedRenderer.Rule(sym)
        rule.setFilterExpression(f'"{field}" IS NULL')
        rule.setLabel(str(null_label or "No data"))
        rb.rootRule().appendChild(rule)
        return rb
    except Exception:
        return renderer


# ---------------------------------------------------------------------------
# Auto-Paletted Discrete Single-Band Rasters
# ---------------------------------------------------------------------------

def detect_discrete_raster_codes(
    layer,
    band: int = 1,
    max_codes: int = 32,
) -> Optional[list[int]]:
    """Detect whether a local single-band raster holds discrete integer class codes."""
    try:
        from qgis.core import QgsRasterLayer
        if not isinstance(layer, QgsRasterLayer) or layer.bandCount() < band:
            return None
        if (layer.providerType() or "").lower() != "gdal":
            return None
        src = str(layer.source() or "").strip().lower()
        if not src or src.startswith(("/vsi", "http://", "https://", "ftp://")):
            return None
        prov = layer.dataProvider()
        w = min(256, max(1, layer.width()))
        h = min(256, max(1, layer.height()))
        block = prov.block(band, layer.extent(), w, h)
        if block is None or not block.isValid():
            return None
        codes: set[int] = set()
        valid_count = 0
        for row in range(block.height()):
            for col in range(block.width()):
                if block.isNoData(row, col):
                    continue
                val = float(block.value(row, col))
                if not math.isfinite(val):
                    continue
                valid_count += 1
                if abs(val - round(val)) > 1e-6:
                    return None
                codes.add(int(round(val)))
                if len(codes) > max_codes:
                    return None
        if valid_count < 4 or len(codes) < 2:
            return None
        return sorted(codes)
    except Exception:
        return None


def build_paletted_raster_renderer(layer, codes: list[int], band: int = 1):
    """Build a ``QgsPalettedRasterRenderer`` with OKLab-distinct colors."""
    from PyQt6.QtGui import QColor
    from qgis.core import QgsPalettedRasterRenderer

    pal = generate_oklab_categorical_palette(len(codes))
    classes = [
        QgsPalettedRasterRenderer.Class(int(code), QColor(pal[i]), f"Class {code}")
        for i, code in enumerate(codes)
    ]
    return QgsPalettedRasterRenderer(layer.dataProvider(), band, classes)


# ---------------------------------------------------------------------------
# Cartographer's Labeling Engine
# ---------------------------------------------------------------------------

def apply_cartographic_labels(
    layer,
    label_field: str,
    *,
    font_size: float = 9.0,
    ink_color: str = "#111827",
    halo_width: float = 1.0,
    halo_opacity: float = 0.85,
    reset: bool = False,
) -> Optional[str]:
    """Apply geometry-aware, haloed, anti-overlap labeling to a vector layer.

    Returns ``None`` on success, or a warning note if the field/expression was invalid.
    """
    from PyQt6.QtGui import QColor, QFont
    from qgis.core import (
        Qgis,
        QgsPalLayerSettings,
        QgsTextBufferSettings,
        QgsTextFormat,
        QgsVectorLayerSimpleLabeling,
    )

    lf_raw = str(label_field or "").strip()
    if not lf_raw:
        return None
    field_names = layer.fields().names()

    # Incremental edit: preserve existing labeling settings unless reset=True
    existing = layer.labeling()
    if not reset and existing is not None and isinstance(existing, QgsVectorLayerSimpleLabeling):
        pls = QgsPalLayerSettings(existing.settings())
    else:
        pls = QgsPalLayerSettings()

    if lf_raw in field_names:
        fld = layer.fields().field(lf_raw)
        ftype = (fld.typeName() or "").lower()
        if ftype in ("double", "real", "float", "numeric", "decimal"):
            pls.isExpression = True
            lf_low = lf_raw.lower()
            if lf_low.endswith("_ha"):
                pls.fieldName = f'format_number("{lf_raw}", 1) || \' ha\''
            elif lf_low.endswith("_km"):
                pls.fieldName = f'format_number("{lf_raw}", 1) || \' km\''
            elif lf_low.endswith("_m"):
                pls.fieldName = f'format_number("{lf_raw}", 1) || \' m\''
            else:
                pls.fieldName = f'format_number("{lf_raw}", 1)'
        else:
            pls.isExpression = False
            pls.fieldName = lf_raw
    elif any(tok in lf_raw for tok in ("(", "||", '"', "'")):
        pls.isExpression = True
        pls.fieldName = lf_raw
    else:
        return f"Label field '{label_field}' not found."

    # Geometry-aware placement defaults
    gt = layer.geometryType()
    if gt == Qgis.GeometryType.Point:
        pls.placement = getattr(
            Qgis.LabelPlacement, "OrderedPositionsAroundPoint", Qgis.LabelPlacement.AroundPoint
        )
        pls.dist = 1.0
    elif gt == Qgis.GeometryType.Line:
        pls.placement = getattr(
            Qgis.LabelPlacement, "Curved", getattr(Qgis.LabelPlacement, "Line", Qgis.LabelPlacement.AroundPoint)
        )
        pls.mergeLines = True
    elif gt == Qgis.GeometryType.Polygon:
        pls.placement = getattr(Qgis.LabelPlacement, "AroundPoint", Qgis.LabelPlacement.OverPoint)
        pls.centroidInside = True

    # Anti-overlap & edge suppression
    pls.displayAll = False
    try:
        ps = pls.placementSettings()
        if hasattr(ps, "setOverlapHandling") and hasattr(Qgis, "LabelOverlapHandling"):
            ps.setOverlapHandling(Qgis.LabelOverlapHandling.PreventOverlap)
        if hasattr(ps, "setAllowDegradedPlacement"):
            ps.setAllowDegradedPlacement(False)
        pls.setPlacementSettings(ps)
    except Exception:
        pass
    try:
        pls.allowDegradedPlacement = False
    except Exception:
        pass

    # Adaptive ink-contrast halo
    ink = QColor(ink_color)
    halo_hex = "#ffffff" if ink.lightnessF() < 0.5 else "#0f172a"
    tf = QgsTextFormat()
    tf.setFont(QFont("Sans Serif", max(6, int(round(font_size)))))
    tf.setSize(float(font_size))
    tf.setColor(ink)
    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(float(halo_width))
    buf.setColor(QColor(halo_hex))
    try:
        buf.setOpacity(max(0.0, min(1.0, float(halo_opacity))))
    except Exception:
        pass
    tf.setBuffer(buf)
    pls.setFormat(tf)
    pls.enabled = True

    layer.setLabeling(QgsVectorLayerSimpleLabeling(pls))
    layer.setLabelsEnabled(True)
    return None
