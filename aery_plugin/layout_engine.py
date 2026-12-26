"""Print layout intelligence, legend curation, 96-DPI parity, and visual look-back engine.

Ports TerraLab AI Agent's layout & visual self-inspection patterns:
- Auto page orientation from subject extent aspect ratio.
- Legend hygiene (drop basemaps, de-snake titles, round raster ramp labels, auto multi-column).
- Two-layer anti-overlap overlay collision solver.
- PixelSizeHold 96-DPI screen-to-print parity context manager.
- Layout furniture completeness audit.
- Unified `render_look()` across canvas, layout (w/ crop zoom & QA), and file (PNG/SVG/PDF).
"""

from __future__ import annotations

import base64
import math
import os
import re
import subprocess
import tempfile
from typing import Any, Optional


def choose_page_orientation(extent, requested: str = "landscape") -> str:
    """Return 'portrait' or 'landscape'; resolves 'auto' from extent aspect ratio."""
    req = str(requested or "landscape").strip().lower()
    if req in ("portrait", "landscape"):
        return req
    try:
        if extent is not None and not extent.isEmpty() and extent.isFinite():
            w = float(extent.width())
            h = float(extent.height())
            if h > 0.0 and (w / h) < 0.92:
                return "portrait"
    except Exception:
        pass
    return "landscape"


def _humanize_layer_name(name: str) -> str:
    """Convert snake_case / kebab-case layer names to readable Title Case for legends only."""
    raw = str(name or "").strip()
    if not raw or (" " in raw and "_" not in raw):
        return raw
    words = [w for w in re.split(r"[_-]+", raw) if w]
    if not words:
        return raw
    acronyms = {"dem", "osm", "sar", "ndvi", "ndwi", "ndbi", "lst", "lulc", "aoi", "crs", "utm", "gps", "gis", "gpkg", "stac", "gee", "l2a", "rtc"}
    out = []
    for w in words:
        wl = w.lower()
        out.append(wl.upper() if wl in acronyms else w.capitalize())
    return " ".join(out)


def _round_ramp_label(text: str) -> str:
    """Round ugly 6-decimal QGIS default ramp labels like '123.456789' -> '123.5'."""
    s = str(text or "").strip()
    if not re.match(r"^-?\d+\.\d{4,}$", s):
        return s
    try:
        v = float(s)
        if abs(v) >= 100:
            return f"{v:.0f}"
        if abs(v) >= 10:
            return f"{v:.1f}"
        if abs(v) >= 1:
            return f"{v:.2f}"
        return f"{v:.3f}".rstrip("0").rstrip(".") or "0"
    except ValueError:
        return s


def curate_layout_legend(legend, layout, panel_layers: list) -> dict[str, Any]:
    """Apply legend hygiene: humanize titles, round raster ramp labels, auto multi-column."""
    renamed = 0
    rounded = 0
    cols = 1
    try:
        from qgis.core import QgsLayerTreeLayer, QgsMapLayerLegendUtils
        rg = legend.model().rootGroup()
        model = legend.model()
        total_rows = 0

        for child in rg.children():
            if not isinstance(child, QgsLayerTreeLayer):
                total_rows += 1
                continue
            lyr = child.layer()
            if lyr is None:
                continue
            nice = _humanize_layer_name(lyr.name())
            if nice and nice != lyr.name():
                child.setCustomProperty("legend/title-label", nice)
                renamed += 1
            nodes = model.layerLegendNodes(child)
            total_rows += 1 + len(nodes)
            for idx, ln in enumerate(nodes):
                lbl = ""
                try:
                    lbl = str(ln.data(0) or "")
                except Exception:
                    continue
                if lbl.lower() in ("band 1 (gray)", "band 1 (palette)", "band 1"):
                    try:
                        QgsMapLayerLegendUtils.setLegendNodeUserLabel(child, idx, "")
                    except Exception:
                        pass
                    continue
                new_lbl = _round_ramp_label(lbl)
                if new_lbl != lbl:
                    try:
                        QgsMapLayerLegendUtils.setLegendNodeUserLabel(child, idx, new_lbl)
                        rounded += 1
                    except Exception:
                        pass

        # Auto multi-column layout for tall legends
        if total_rows > 26:
            cols = 3
        elif total_rows > 12:
            cols = 2
        if cols > 1:
            legend.setColumnCount(cols)
            legend.setSplitLayer(False)

        # Smart legend filter by map: enable only if a non-empty feature intersects the linked map
        map_itm = legend.linkedMap()
        if map_itm is not None and panel_layers:
            try:
                m_ext = map_itm.extent()
                has_overlap = any(
                    l.extent() is not None and not l.extent().isEmpty() and l.extent().intersects(m_ext)
                    for l in panel_layers
                    if hasattr(l, "extent")
                )
                if not has_overlap:
                    legend.setLegendFilterByMapEnabled(False)
            except Exception:
                pass
    except Exception:
        pass
    return {"renamed": renamed, "rounded_labels": rounded, "columns": cols}


def resolve_overlay_collisions(layout, gap_mm: float = 3.0) -> list[dict[str, Any]]:
    """Separate overlapping decorative layout overlay items inside page bounds."""
    adjustments: list[dict[str, Any]] = []
    try:
        from qgis.core import (
            QgsLayoutItemLegend,
            QgsLayoutItemPage,
            QgsLayoutItemPicture,
            QgsLayoutItemScaleBar,
            QgsLayoutItemLabel,
            QgsLayoutPoint,
            QgsUnitTypes,
        )
        MM = QgsUnitTypes.LayoutUnit.LayoutMillimeters
        pages = layout.pageCollection()
        if pages.pageCount() == 0:
            return []
        p0 = pages.page(0)
        pr = p0.mapRectToScene(p0.rect())
        pw, ph = float(pr.width()), float(pr.height())
        edge = 8.0

        overlay_types = (
            QgsLayoutItemLegend,
            QgsLayoutItemScaleBar,
            QgsLayoutItemPicture,
            QgsLayoutItemLabel,
        )

        def _is_decorative_overlay(it) -> bool:
            if isinstance(it, QgsLayoutItemPage) or not isinstance(it, overlay_types):
                return False
            if not it.isVisible() or it.excludeFromExports():
                return False
            r = it.sceneBoundingRect()
            if r.width() <= 0 or r.height() <= 0 or min(r.width(), r.height()) < 1.5:
                return False
            # Exclude wide header title/subtitle/footer bars spanning >65% of page width
            if isinstance(it, QgsLayoutItemLabel) and r.width() > pw * 0.65:
                return False
            return True

        items = [it for it in layout.items() if _is_decorative_overlay(it)]
        # Keep larger/earlier items fixed, nudge smaller/later colliding items
        placed: list[tuple[Any, tuple[float, float, float, float]]] = []
        for it in items:
            r = it.sceneBoundingRect()
            box = (float(r.x()), float(r.y()), float(r.width()), float(r.height()))
            collides = False
            for _other, (ox, oy, ow, oh) in placed:
                ix0, iy0 = max(box[0], ox), max(box[1], oy)
                ix1, iy1 = min(box[0] + box[2], ox + ow), min(box[1] + box[3], oy + oh)
                if ix1 > ix0 and iy1 > iy0:
                    inter = (ix1 - ix0) * (iy1 - iy0)
                    smaller = min(box[2] * box[3], ow * oh)
                    if smaller > 0 and (inter / smaller) > 0.10:
                        collides = True
                        break
            if not collides:
                placed.append((it, box))
                continue

            # Search candidate positions around existing obstacles & page edges
            xs = {edge, pw - edge - box[2]}
            ys = {edge, ph - edge - box[3]}
            for _o, (ox, oy, ow, oh) in placed:
                xs.update([ox - box[2] - gap_mm, ox + ow + gap_mm])
                ys.update([oy - box[3] - gap_mm, oy + oh + gap_mm])
            best = None
            best_d = float("inf")
            for cx in xs:
                for cy in ys:
                    if cx < edge or cy < edge or cx + box[2] > pw - edge or cy + box[3] > ph - edge:
                        continue
                    ok = True
                    for _o, (ox, oy, ow, oh) in placed:
                        if not (cx + box[2] + 0.5 <= ox or ox + ow + 0.5 <= cx or cy + box[3] + 0.5 <= oy or oy + oh + 0.5 <= cy):
                            ok = False
                            break
                    if ok:
                        d = math.hypot(cx - box[0], cy - box[1])
                        if d < best_d:
                            best_d = d
                            best = (cx, cy)
            if best is not None:
                it.attemptMove(QgsLayoutPoint(best[0], best[1], MM))
                nr = it.sceneBoundingRect()
                new_box = (float(nr.x()), float(nr.y()), float(nr.width()), float(nr.height()))
                placed.append((it, new_box))
                adjustments.append({
                    "item": str(it.id() or type(it).__name__),
                    "from_mm": [round(box[0], 1), round(box[1], 1)],
                    "to_mm": [round(best[0], 1), round(best[1], 1)],
                })
            else:
                placed.append((it, box))
    except Exception:
        return adjustments
    return adjustments


class PixelSizeHold:
    """Temporarily convert pixel-sized vector symbols to mm for 96-DPI print parity."""

    def __init__(self, project, target_dpi: int = 300):
        self._project = project
        self._target_dpi = int(target_dpi or 96)
        self._saved: list[tuple[Any, Any, float, Any]] = []
        self._was_dirty = False

    def __enter__(self):
        if self._target_dpi == 96 or self._project is None:
            return self
        try:
            from qgis.core import Qgis, QgsRenderContext, QgsVectorLayer
            self._was_dirty = bool(self._project.isDirty())
            px_unit = getattr(getattr(Qgis, "RenderUnit", Qgis), "Pixels", None)
            mm_unit = getattr(getattr(Qgis, "RenderUnit", Qgis), "Millimeters", None)
            if px_unit is None or mm_unit is None:
                return self
            factor = 25.4 / 96.0
            for lyr in self._project.mapLayers().values():
                if not isinstance(lyr, QgsVectorLayer):
                    continue
                ren = lyr.renderer()
                if ren is None:
                    continue
                for sym in ren.symbols(QgsRenderContext()):
                    for sl in sym.symbolLayers():
                        if hasattr(sl, "sizeUnit") and hasattr(sl, "setSize") and sl.sizeUnit() == px_unit:
                            orig_sz = float(sl.size())
                            self._saved.append((sl, "size", orig_sz, px_unit))
                            sl.setSize(orig_sz * factor)
                            sl.setSizeUnit(mm_unit)
                        if hasattr(sl, "widthUnit") and hasattr(sl, "setWidth") and sl.widthUnit() == px_unit:
                            orig_w = float(sl.width())
                            self._saved.append((sl, "width", orig_w, px_unit))
                            sl.setWidth(orig_w * factor)
                            sl.setWidthUnit(mm_unit)
        except Exception:
            pass
        return self

    def __exit__(self, exc_type, exc, tb):
        for sl, kind, orig_val, orig_unit in reversed(self._saved):
            try:
                if kind == "size":
                    sl.setSize(orig_val)
                    sl.setSizeUnit(orig_unit)
                elif kind == "width":
                    sl.setWidth(orig_val)
                    sl.setWidthUnit(orig_unit)
            except Exception:
                pass
        if self._saved and self._project is not None:
            try:
                self._project.setDirty(self._was_dirty)
            except Exception:
                pass
        self._saved.clear()


def furniture_check(layout) -> dict[str, Any]:
    """Verify presence of required map furniture: title, legend, scale bar, north arrow, credits."""
    from qgis.core import (
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemPicture,
        QgsLayoutItemScaleBar,
    )

    has_title = False
    has_legend = False
    has_scalebar = False
    has_north_arrow = False
    has_credits = False

    for it in layout.items():
        if isinstance(it, QgsLayoutItemLegend):
            has_legend = True
        elif isinstance(it, QgsLayoutItemScaleBar):
            has_scalebar = True
        elif isinstance(it, QgsLayoutItemPicture):
            has_north_arrow = True
        elif isinstance(it, QgsLayoutItemLabel):
            txt = (it.text() or "").strip()
            tl = txt.lower()
            try:
                sz = float(it.textFormat().size())
            except Exception:
                sz = 0.0
            if sz >= 10.0 and txt:
                has_title = True
            if "▲" in txt and ("n" in tl):
                has_north_arrow = True
            if any(k in tl for k in ("source:", "crs:", "openstreetmap", "copernicus", "sentinel", "date:")):
                has_credits = True

    missing = []
    if not has_title:
        missing.append("title")
    if not has_legend:
        missing.append("legend")
    if not has_scalebar:
        missing.append("scale_bar")
    if not has_north_arrow:
        missing.append("north_arrow")

    return {
        "complete": len(missing) == 0,
        "missing": missing,
        "has_credits": has_credits,
    }


def _crop_qimage(img, crop: Optional[list[float]]):
    if not crop or len(crop) != 4:
        return img
    x0, y0, wf, hf = (max(0.0, min(1.0, float(v))) for v in crop)
    if wf <= 0.0 or hf <= 0.0:
        return img
    rx = int(round(x0 * img.width()))
    ry = int(round(y0 * img.height()))
    rw = max(1, min(img.width() - rx, int(round(wf * img.width()))))
    rh = max(1, min(img.height() - ry, int(round(hf * img.height()))))
    return img.copy(rx, ry, rw, rh)


def _encode_qimage_png(img) -> str:
    from PyQt6.QtCore import QBuffer, QByteArray
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QBuffer.OpenModeFlag.WriteOnly)
    img.save(buf, format="PNG")
    buf.close()
    return base64.b64encode(bytes(ba)).decode("ascii")


def render_look(
    iface=None,
    target: str = "canvas",
    layout_name: str = "",
    file_path: str = "",
    crop: Optional[list[float]] = None,
    max_dim: int = 1024,
) -> dict[str, Any]:
    """Unified visual self-inspection across canvas, print layout, and exported files."""
    from PyQt6.QtCore import QSize, Qt
    from PyQt6.QtGui import QImage
    from qgis.core import QgsLayoutExporter, QgsProject

    tgt = str(target or "canvas").strip().lower()

    if tgt == "canvas":
        from aery_plugin.executor_canvas import CanvasCapture
        cap = CanvasCapture(iface)
        return cap.capture_with_diagnostics(crop=crop, max_dim=max_dim)

    if tgt == "layout":
        proj = QgsProject.instance()
        mgr = proj.layoutManager()
        layout = mgr.layoutByName(layout_name) if layout_name else None
        if layout is None and mgr.printLayouts():
            layout = mgr.printLayouts()[0]
        if layout is None:
            raise ValueError(f"Print layout '{layout_name or '(any)'}' not found.")

        pages = layout.pageCollection()
        p0 = pages.page(0)
        pr = p0.mapRectToScene(p0.rect())
        pw, ph = max(1.0, float(pr.width())), max(1.0, float(pr.height()))
        zoom = 1.0
        if crop and len(crop) == 4:
            wf, hf = max(0.05, float(crop[2])), max(0.05, float(crop[3]))
            zoom = min(8.0, max(1.0, 1.0 / max(wf, hf)))
        long_side = max(pw, ph)
        target_px = min(4096.0, float(max_dim) * zoom)
        scale = target_px / long_side
        img_w = max(1, int(round(pw * scale)))
        img_h = max(1, int(round(ph * scale)))

        exporter = QgsLayoutExporter(layout)
        qimg = exporter.renderPageToImage(0, QSize(img_w, img_h))
        if qimg is None or qimg.isNull():
            raise RuntimeError(f"Failed to render layout '{layout.name()}'.")
        qimg = _crop_qimage(qimg, crop)
        if max(qimg.width(), qimg.height()) > max_dim:
            qimg = qimg.scaled(
                max_dim,
                max_dim,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        from aery_plugin.gis_guards import assess_layout_quality
        lqa = assess_layout_quality(layout, auto_clamp_offpage=False)
        return {
            "image_base64": _encode_qimage_png(qimg),
            "width": qimg.width(),
            "height": qimg.height(),
            "diagnostics": {
                "target": "layout",
                "layout_name": layout.name(),
                "layout_qa": lqa,
                "furniture": furniture_check(layout),
            },
        }

    if tgt == "file":
        fp = str(file_path or "").strip()
        if not fp or not os.path.isfile(fp):
            raise FileNotFoundError(f"File not found: {fp}")
        ext = os.path.splitext(fp.lower())[1]
        if ext == ".pdf":
            tmp_prefix = os.path.join(tempfile.gettempdir(), "aery_pdf_look")
            out_png = tmp_prefix + "-1.png"
            try:
                if os.path.exists(out_png):
                    os.remove(out_png)
            except OSError:
                pass
            subprocess.run(
                ["pdftoppm", "-png", "-r", "150", "-f", "1", "-l", "1", fp, tmp_prefix],
                check=True,
                capture_output=True,
                timeout=30,
            )
            qimg = QImage(out_png)
        else:
            qimg = QImage(fp)
        if qimg.isNull():
            raise RuntimeError(f"Could not decode image from '{fp}'.")
        qimg = _crop_qimage(qimg, crop)
        if max(qimg.width(), qimg.height()) > max_dim:
            qimg = qimg.scaled(
                max_dim,
                max_dim,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return {
            "image_base64": _encode_qimage_png(qimg),
            "width": qimg.width(),
            "height": qimg.height(),
            "diagnostics": {"target": "file", "file_path": fp},
        }

    raise ValueError(f"Unsupported render_look target: '{target}'. Use 'canvas', 'layout', or 'file'.")
