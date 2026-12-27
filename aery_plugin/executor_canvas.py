import base64
import hashlib
import time
from aery_plugin.logger import logger

_LAST_RENDER_FP: tuple[str, float] = ("", 0.0)
_RENDER_FP_TTL_S = 240.0


def compute_dark_background_pct(qimg) -> float:
    """Return percentage of non-transparent sampled pixels that are near-black (RGB < 30)."""
    if qimg is None or qimg.isNull() or qimg.width() <= 0 or qimg.height() <= 0:
        return 0.0
    from PyQt6.QtGui import QColor

    step_x = max(1, qimg.width() // 24)
    step_y = max(1, qimg.height() // 24)
    total = 0
    dark = 0
    for yy in range(0, qimg.height(), step_y):
        for xx in range(0, qimg.width(), step_x):
            c = QColor.fromRgba(qimg.pixel(xx, yy))
            if c.alpha() == 0:
                continue
            total += 1
            if c.red() < 30 and c.green() < 30 and c.blue() < 30:
                dark += 1
    return round(100.0 * dark / total, 1) if total > 0 else 0.0


def encode_qimage_under_cap(
    qimg,
    max_bytes: int = 1_500_000,
    prefer_jpeg: bool = True,
) -> tuple[str, str]:
    """Encode a QImage under a byte cap, preferring JPEG (q=75) with PNG fallback."""
    from PyQt6.QtCore import QBuffer, QByteArray, Qt
    from PyQt6.QtGui import QImage

    def _save(img, fmt: str, quality: int = -1) -> bytes:
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QBuffer.OpenModeFlag.WriteOnly)
        ok = img.save(buf, format=fmt, quality=quality) if quality >= 0 else img.save(buf, format=fmt)
        buf.close()
        return bytes(ba) if ok else b""

    img = qimg
    if prefer_jpeg:
        # Flatten alpha onto white so JPEG never renders transparent areas black
        try:
            if img.hasAlphaChannel():
                flat = img.convertToFormat(QImage.Format.Format_RGB32)
                img = flat
        except Exception:
            pass
        for _attempt in range(6):
            raw = _save(img, "JPEG", 75)
            if raw and len(raw) <= max_bytes:
                return base64.b64encode(raw).decode("ascii"), "image/jpeg"
            if not raw:
                break
            nw = max(64, int(round(img.width() * 0.85)))
            nh = max(64, int(round(img.height() * 0.85)))
            if nw == img.width() and nh == img.height():
                return base64.b64encode(raw).decode("ascii"), "image/jpeg"
            img = img.scaled(
                nw,
                nh,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

    raw_png = _save(qimg, "PNG")
    return base64.b64encode(raw_png).decode("ascii"), "image/png"


def _is_basemap_layer(layer) -> bool:
    try:
        prov = str(layer.providerType() or "").lower()
        src = str(layer.source() or "").lower()
        name = str(layer.name() or "").lower()
        if prov == "wms" and "type=xyz" in src:
            return True
        if prov in ("xyz", "arcgismapserver", "wms", "wmts") and any(
            k in name for k in ("osm", "openstreetmap", "basemap", "satellite", "carto", "esri", "google", "tile", "streets")
        ):
            return True
    except Exception:
        pass
    return False


def _layer_opacity(layer) -> float:
    layer_op = 1.0
    rend_op = 1.0
    try:
        if hasattr(layer, "opacity"):
            layer_op = float(layer.opacity())
    except Exception:
        pass
    try:
        r = layer.renderer()
        if r is not None and hasattr(r, "opacity"):
            rend_op = float(r.opacity())
    except Exception:
        pass
    return max(0.0, min(1.0, min(layer_op, rend_op)))


def _polygon_symbol_is_opaque(sym) -> bool:
    """Return True only when a polygon symbol has a non-hollow opaque fill."""
    from PyQt6.QtCore import Qt

    if sym is None:
        return False
    try:
        n_layers = int(sym.symbolLayerCount()) if hasattr(sym, "symbolLayerCount") else 0
    except Exception:
        n_layers = 0
    if n_layers <= 0:
        try:
            col = sym.color()
            return col is not None and int(col.alpha()) >= 200
        except Exception:
            return False
    for idx in range(n_layers):
        try:
            sl = sym.symbolLayer(idx)
            if sl is None:
                continue
            brush = sl.brushStyle() if hasattr(sl, "brushStyle") else Qt.BrushStyle.SolidPattern
            if brush == Qt.BrushStyle.NoBrush:
                continue
            # Line-only or outline symbol layers do not fill polygon interiors
            sl_type = str(sl.layerType() if hasattr(sl, "layerType") else "").lower()
            if "line" in sl_type or "outline" in sl_type:
                continue
            col = sl.fillColor() if hasattr(sl, "fillColor") else (sl.color() if hasattr(sl, "color") else None)
            if col is not None and int(col.alpha()) >= 200:
                return True
        except Exception:
            continue
    return False


def _is_opaque_cover_layer(layer) -> bool:
    from qgis.core import QgsRasterLayer, QgsVectorLayer, QgsWkbTypes

    if _layer_opacity(layer) < 0.9:
        return False
    if isinstance(layer, QgsRasterLayer):
        return True
    if isinstance(layer, QgsVectorLayer):
        try:
            if layer.geometryType() != QgsWkbTypes.GeometryType.PolygonGeometry:
                return False
            renderer = layer.renderer()
            if renderer is None:
                return False
            symbols = []
            if hasattr(renderer, "symbol") and renderer.symbol() is not None:
                symbols = [renderer.symbol()]
            elif hasattr(renderer, "categories"):
                symbols = [c.symbol() for c in renderer.categories() if c.symbol() is not None][:5]
            elif hasattr(renderer, "ranges"):
                symbols = [rg.symbol() for rg in renderer.ranges() if rg.symbol() is not None][:5]
            if not symbols:
                return False
            return any(_polygon_symbol_is_opaque(s) for s in symbols)
        except Exception:
            return False
    return False


def _transform_extent(layer, target_crs):
    from qgis.core import QgsCoordinateTransform, QgsProject

    ext = layer.extent()
    if ext is None or ext.isNull() or not ext.isFinite():
        return None
    lcrs = layer.crs()
    if lcrs is not None and lcrs.isValid() and target_crs is not None and target_crs.isValid() and lcrs != target_crs:
        xform = QgsCoordinateTransform(lcrs, target_crs, QgsProject.instance())
        ext = xform.transformBoundingBox(ext)
    if ext is None or ext.isNull() or not ext.isFinite():
        return None
    return ext


def _detect_occluded_layers(vis_layers, canvas_crs) -> list[dict]:
    """Detect visible vector layers >=50% covered by an opaque raster/polygon layer drawn above them."""
    from qgis.core import QgsPointXY, QgsVectorLayer

    occluded: list[dict] = []
    if not vis_layers or len(vis_layers) < 2:
        return occluded

    opaque_above: list[tuple[object, object]] = []
    for layer in vis_layers:
        if layer is None or not layer.isValid():
            continue
        try:
            lext = _transform_extent(layer, canvas_crs)
        except Exception:
            lext = None

        if isinstance(layer, QgsVectorLayer) and lext is not None:
            below_area = max(0.0, float(lext.width()) * float(lext.height()))
            for above_layer, above_ext in opaque_above:
                if above_layer.id() == layer.id() or above_ext is None:
                    continue
                if below_area <= 0.0:
                    pt = QgsPointXY(lext.xMinimum(), lext.yMinimum())
                    if not above_ext.intersects(lext) and not above_ext.contains(pt):
                        continue
                    pct = 100.0
                else:
                    if not above_ext.intersects(lext):
                        continue
                    inter = above_ext.intersect(lext)
                    inter_area = max(0.0, float(inter.width()) * float(inter.height()))
                    pct = (100.0 * inter_area) / below_area
                if pct >= 50.0:
                    occluded.append({
                        "covered": layer.name(),
                        "covered_by": above_layer.name(),
                        "overlap_pct": round(min(100.0, pct), 1),
                    })
                    if len(occluded) >= 8:
                        return occluded
                    break

        if _is_opaque_cover_layer(layer) and lext is not None:
            opaque_above.append((layer, lext))
    return occluded


_STUDY_BOUNDARY_KEYWORDS = (
    "boundary", "district", "aoi", "study", "region", "municipality",
    "basin", "catchment", "county", "state", "province", "watershed",
)


def _detect_partial_raster_coverage(vis_layers, canvas_crs) -> list[dict]:
    """Detect visible non-basemap rasters that cover < 95% of a visible study-area polygon."""
    from qgis.core import Qgis, QgsRasterLayer, QgsVectorLayer

    if not vis_layers or len(vis_layers) < 2:
        return []
    rasters = []
    poly_candidates = []
    all_single_polys = []
    for lyr in vis_layers:
        if lyr is None or not lyr.isValid():
            continue
        try:
            if isinstance(lyr, QgsRasterLayer):
                if _is_basemap_layer(lyr):
                    continue
                if str(lyr.providerType() or "").lower() in ("wms", "xyz", "wmts"):
                    continue
                if int(lyr.width()) <= 0:
                    continue
                rasters.append(lyr)
            elif isinstance(lyr, QgsVectorLayer) and lyr.geometryType() == Qgis.GeometryType.Polygon:
                fc = int(lyr.featureCount())
                if 1 <= fc <= 5:
                    nm_low = str(lyr.name() or "").lower()
                    if any(kw in nm_low for kw in _STUDY_BOUNDARY_KEYWORDS):
                        poly_candidates.append(lyr)
                    if fc == 1:
                        all_single_polys.append(lyr)
        except Exception:
            continue
    boundaries = poly_candidates if poly_candidates else (all_single_polys if len(all_single_polys) == 1 else [])
    if not rasters or not boundaries:
        return []

    hits: list[dict] = []
    for r_lyr in rasters:
        try:
            r_ext = _transform_extent(r_lyr, canvas_crs)
        except Exception:
            continue
        if r_ext is None:
            continue
        for b_lyr in boundaries:
            try:
                b_ext = _transform_extent(b_lyr, canvas_crs)
            except Exception:
                continue
            if b_ext is None:
                continue
            b_area = max(0.0, float(b_ext.width()) * float(b_ext.height()))
            if b_area <= 0.0 or not r_ext.intersects(b_ext):
                continue
            inter = r_ext.intersect(b_ext)
            i_area = max(0.0, float(inter.width()) * float(inter.height()))
            pct = (100.0 * i_area) / b_area
            if 0.0 < pct < 95.0:
                hits.append({
                    "raster": r_lyr.name(),
                    "boundary": b_lyr.name(),
                    "coverage_pct": round(pct, 1),
                    "warning": (
                        f"PARTIAL_RASTER_COVERAGE: '{r_lyr.name()}' only covers {round(pct, 1)}% "
                        f"of '{b_lyr.name()}'. Load ALL intersecting tiles via load_cog_layer(urls=[...]) "
                        "BEFORE clipping or running analysis!"
                    ),
                })
                if len(hits) >= 5:
                    return hits
    return hits


def _detect_stroke_color_collisions(vis_layers) -> list[str]:
    """Flag distinct visible line/hollow-polygon layers that share an identical stroke color."""
    from PyQt6.QtGui import QColor
    from qgis.core import Qgis, QgsSingleSymbolRenderer, QgsVectorLayer

    by_hex: dict[str, list[str]] = {}
    for layer in vis_layers or []:
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            continue
        try:
            rnd = layer.renderer()
            if not isinstance(rnd, QgsSingleSymbolRenderer):
                continue
            sym = rnd.symbol()
            if sym is None:
                continue
            gt = layer.geometryType()
            hex_col = ""
            if gt == Qgis.GeometryType.Line:
                qc = sym.color()
                if qc is not None and qc.isValid():
                    hex_col = qc.name().lower()
            elif gt == Qgis.GeometryType.Polygon and not _polygon_symbol_is_opaque(sym):
                if sym.symbolLayerCount() > 0:
                    props = sym.symbolLayer(0).properties() or {}
                    raw = str(props.get("outline_color") or "").strip()
                    if raw:
                        qc = QColor(raw)
                        if not qc.isValid() and "," in raw:
                            parts = [int(p.strip()) for p in raw.split(",")[:4] if p.strip().isdigit()]
                            if len(parts) >= 3:
                                qc = QColor(parts[0], parts[1], parts[2])
                        if qc.isValid():
                            hex_col = qc.name().lower()
            if hex_col:
                by_hex.setdefault(hex_col, []).append(layer.name())
        except Exception:
            continue

    warnings: list[str] = []
    for hex_col, names in by_hex.items():
        if len(names) >= 2:
            warnings.append(
                f"Color collision: layers {names} share identical stroke color {hex_col} — "
                "style each thematic layer with a distinct cartographic color "
                "(e.g., blue rivers, amber/red roads, dark charcoal boundary)."
            )
    return warnings


def _diagnose_visibility_issues(
    vis_layers,
    canvas_ext,
    canvas_crs,
    canvas_scale: float,
) -> tuple[list[str], list[str]]:
    """Return (off_extent_layers, out_of_scale_layers) for visible non-basemap layers."""
    off_extent: list[str] = []
    out_of_scale: list[str] = []
    for layer in vis_layers:
        if layer is None or not layer.isValid():
            continue
        try:
            if layer.hasScaleBasedVisibility() and canvas_scale > 0.0:
                min_s = float(layer.minimumScale())  # zoomed-out denominator (larger)
                max_s = float(layer.maximumScale())  # zoomed-in denominator (smaller)
                if (max_s > 0.0 and canvas_scale < max_s) or (min_s > 0.0 and canvas_scale > min_s):
                    out_of_scale.append(layer.name())
        except Exception:
            pass
        if _is_basemap_layer(layer):
            continue
        try:
            if canvas_ext is not None and not canvas_ext.isEmpty() and canvas_ext.isFinite():
                lext = _transform_extent(layer, canvas_crs)
                if lext is not None and not canvas_ext.intersects(lext):
                    off_extent.append(layer.name())
        except Exception:
            pass
    return off_extent, out_of_scale


def _serialize_renderer_sig(lyr) -> str:
    from PyQt6.QtXml import QDomDocument
    from qgis.core import QgsReadWriteContext

    try:
        r = lyr.renderer() if hasattr(lyr, "renderer") else None
        if r is None:
            return ""
        doc = QDomDocument()
        if hasattr(r, "save"):
            el = r.save(doc, QgsReadWriteContext())
            doc.appendChild(el)
            return hashlib.sha1(doc.toString().encode("utf-8", errors="ignore")).hexdigest()[:16]
        if hasattr(r, "writeXml"):
            el = doc.createElement("renderer")
            r.writeXml(doc, el)
            doc.appendChild(el)
            return hashlib.sha1(doc.toString().encode("utf-8", errors="ignore")).hexdigest()[:16]
        return str(r.dump() or "")
    except Exception:
        try:
            return str(lyr.renderer().dump() or "")
        except Exception:
            return ""


def _serialize_labeling_sig(lyr) -> str:
    from PyQt6.QtXml import QDomDocument
    from qgis.core import QgsReadWriteContext

    try:
        if not (hasattr(lyr, "labelsEnabled") and lyr.labelsEnabled()):
            return ""
        labeling = lyr.labeling() if hasattr(lyr, "labeling") else None
        if labeling is None:
            return ""
        if hasattr(labeling, "save"):
            doc = QDomDocument()
            el = labeling.save(doc, QgsReadWriteContext())
            doc.appendChild(el)
            return hashlib.sha1(doc.toString().encode("utf-8", errors="ignore")).hexdigest()[:16]
        return hashlib.sha1(str(labeling).encode("utf-8", errors="ignore")).hexdigest()[:16]
    except Exception:
        return ""


def _compute_render_fingerprint(canvas_ext, canvas_crs, crop, vis_layers) -> str:
    ext_key = (
        (
            round(float(canvas_ext.xMinimum()), 5),
            round(float(canvas_ext.yMinimum()), 5),
            round(float(canvas_ext.xMaximum()), 5),
            round(float(canvas_ext.yMaximum()), 5),
        )
        if canvas_ext is not None and not canvas_ext.isEmpty() and canvas_ext.isFinite()
        else None
    )
    crs_key = canvas_crs.authid() if canvas_crs is not None and canvas_crs.isValid() else ""
    crop_key = tuple(round(float(v), 4) for v in crop) if crop and len(crop) == 4 else None
    layers_key = []
    for lyr in vis_layers:
        try:
            lbl_on = bool(lyr.labelsEnabled()) if hasattr(lyr, "labelsEnabled") else False
            blend_val = getattr(lyr.blendMode(), "value", lyr.blendMode()) if hasattr(lyr, "blendMode") else 0
            layers_key.append((
                lyr.id(),
                round(_layer_opacity(lyr), 3),
                blend_val,
                lbl_on,
                _serialize_labeling_sig(lyr),
                _serialize_renderer_sig(lyr),
            ))
        except Exception:
            layers_key.append((str(lyr), 1.0, 0, False, "", ""))
    payload = repr((ext_key, crs_key, crop_key, layers_key)).encode("utf-8", errors="ignore")
    return hashlib.sha256(payload).hexdigest()

class CanvasCapture:
    """Handles capturing the QGIS map canvas as a base64 PNG image."""

    def __init__(self, iface):
        self.iface = iface

    def capture(self) -> str:
        """Capture the QGIS map canvas as a base64 PNG string.

        Renders at 0.75x for a good balance of clarity and speed.
        Waits for async tile loading (WMS/WMTS) before capturing.
        Falls back to full-resolution if the scaled render fails.
        Uses default size if canvas is not yet initialized.
        """
        from PyQt6.QtGui import QImage, QPainter
        from PyQt6.QtCore import QSize, Qt, QByteArray, QBuffer
        canvas = self.iface.mapCanvas()

        # Force a refresh so the latest extent/layer changes are rendered
        # before we capture. run_qgis_code only schedules refresh lazily.
        canvas.refresh()
        sw = canvas.width()
        sh = canvas.height()
        if sw < 1 or sh < 1:
            sw, sh = 800, 600

        # Wait for ongoing async rendering (WMS / remote COG tiles) with a bounded 8s timeout
        import time as _time
        from PyQt6.QtWidgets import QApplication
        try:
            if hasattr(canvas, "isDrawing"):
                _deadline = _time.monotonic() + 8.0
                while canvas.isDrawing() and _time.monotonic() < _deadline:
                    QApplication.processEvents()
                    _time.sleep(0.05)
            elif hasattr(canvas, "waitWhileRendering"):
                canvas.waitWhileRendering()
        except Exception as e:
            logger.debug("executor_canvas: bounded render wait failed: %s", e)

        # Aggressively scale down to prevent massive payload sizes (HTTP 413/400)
        # Max dimension 1024px is plenty for LLM vision models and keeps base64 under ~1MB
        max_dim = max(sw, sh)
        scale = 1024.0 / max_dim if max_dim > 1024 else 0.75

        def _is_nearly_blank(qimg: QImage) -> bool:
            if qimg.isNull() or qimg.width() == 0 or qimg.height() == 0:
                return True
            step_x = max(1, qimg.width() // 24)
            step_y = max(1, qimg.height() // 24)
            first = qimg.pixel(0, 0)
            diffs = 0
            total = 0
            for yy in range(0, qimg.height(), step_y):
                for xx in range(0, qimg.width(), step_x):
                    total += 1
                    if qimg.pixel(xx, yy) != first:
                        diffs += 1
                        if diffs >= 3:
                            return False
            return True

        def _encode_png(qimg: QImage) -> bytes:
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QBuffer.OpenModeFlag.WriteOnly)
            qimg.save(buf, format="PNG")
            buf.close()
            return bytes(ba)

        def _render_sequential(scale_factor: float) -> QImage:
            from qgis.core import (
                QgsCoordinateReferenceSystem,
                QgsMapRendererSequentialJob,
                QgsMapSettings,
                QgsProject,
            )
            from PyQt6.QtGui import QColor

            w = max(1, int(sw * scale_factor))
            h = max(1, int(sh * scale_factor))
            proj = QgsProject.instance()
            ms = QgsMapSettings(canvas.mapSettings())
            ms.setOutputSize(QSize(w, h))
            ms.setBackgroundColor(QColor(255, 255, 255))
            root = proj.layerTreeRoot()
            vis_layers = [
                n.layer()
                for n in root.findLayers()
                if n.isVisible() and n.layer() is not None and n.layer().isValid()
            ]
            if vis_layers:
                ms.setLayers(vis_layers)
            if not ms.destinationCrs().isValid():
                ms.setDestinationCrs(
                    proj.crs() if proj.crs().isValid() else QgsCoordinateReferenceSystem("EPSG:3857")
                )
            ext = canvas.extent()
            if not ext.isEmpty() and ext.width() > 0 and ext.height() > 0:
                ms.setExtent(ext)
            job = QgsMapRendererSequentialJob(ms)
            job.start()
            job.waitForFinished()
            return job.renderedImage()

        def _has_visible_layers() -> bool:
            try:
                from qgis.core import QgsProject
                return any(
                    n.isVisible() and n.layer() is not None and n.layer().isValid()
                    for n in QgsProject.instance().layerTreeRoot().findLayers()
                )
            except Exception:
                return False

        def _render_at(scale_factor: float) -> bytes:
            w = max(1, int(sw * scale_factor))
            h = max(1, int(sh * scale_factor))
            canvas_visible = False
            try:
                canvas_visible = bool(canvas.isVisible())
            except Exception:
                canvas_visible = False

            img = None
            if canvas_visible:
                img = QImage(QSize(w, h), QImage.Format.Format_ARGB32)
                img.fill(0xFFFFFFFF)
                painter = QPainter(img)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                if scale_factor < 1.0:
                    painter.scale(scale_factor, scale_factor)
                canvas.render(painter)
                painter.end()

            if img is None or (_is_nearly_blank(img) and _has_visible_layers()):
                try:
                    seq_img = _render_sequential(scale_factor)
                    if seq_img is not None and not seq_img.isNull():
                        img = seq_img
                except Exception as e:
                    logger.debug("executor_canvas: sequential render fallback failed: %s", e)

            if img is None:
                return b""
            return _encode_png(img)

        raw = _render_at(scale)
        if raw and len(raw) >= 8:
            return base64.b64encode(raw).decode()

        raw = _render_at(1.0)
        if not raw or len(raw) < 8:
            return ""
        return base64.b64encode(raw).decode()

    def capture_with_diagnostics(self, crop=None, max_dim: int = 1024) -> dict:
        """Render the canvas with antialiasing/labels and return pixel + label diagnostics."""
        from PyQt6.QtCore import QBuffer, QByteArray, QSize, Qt
        from PyQt6.QtGui import QColor
        from qgis.core import (
            QgsCoordinateReferenceSystem,
            QgsMapRendererSequentialJob,
            QgsMapSettings,
            QgsProject,
        )

        canvas = self.iface.mapCanvas()
        sw = canvas.width()
        sh = canvas.height()
        if sw < 1 or sh < 1:
            sw, sh = 800, 600

        zoom = 1.0
        if crop and len(crop) == 4:
            wf = max(0.05, float(crop[2]))
            hf = max(0.05, float(crop[3]))
            zoom = min(8.0, max(1.0, 1.0 / max(wf, hf)))
        target_max = min(4096.0, float(max_dim) * zoom)
        scale = target_max / max(sw, sh)
        w = max(1, int(round(sw * scale)))
        h = max(1, int(round(sh * scale)))

        proj = QgsProject.instance()
        ms = QgsMapSettings(canvas.mapSettings())
        ms.setOutputSize(QSize(w, h))
        ms.setBackgroundColor(QColor(255, 255, 255))
        for flag_name in ("Antialiasing", "UseAdvancedEffects", "HighQualityImageTransforms", "DrawLabels"):
            flag = getattr(QgsMapSettings.Flag, flag_name, None)
            if flag is not None:
                ms.setFlag(flag, True)
        root = proj.layerTreeRoot()
        vis_layers = [
            n.layer()
            for n in root.findLayers()
            if n.isVisible() and n.layer() is not None and n.layer().isValid()
        ]
        if vis_layers:
            ms.setLayers(vis_layers)
        if not ms.destinationCrs().isValid():
            ms.setDestinationCrs(
                proj.crs() if proj.crs().isValid() else QgsCoordinateReferenceSystem("EPSG:3857")
            )
        ext = canvas.extent()
        if not ext.isEmpty() and ext.width() > 0 and ext.height() > 0:
            ms.setExtent(ext)

        job = QgsMapRendererSequentialJob(ms)
        job.start()
        job.waitForFinished()
        qimg = job.renderedImage()

        labels_placed = 0
        labels_overlapping = 0
        try:
            lr = job.takeLabelingResults()
            if lr is not None:
                all_lbls = lr.allLabels()
                labels_placed = len(all_lbls)
                # Count bounding-box overlaps across placed labels (capped)
                rects = [lb.labelRect for lb in all_lbls[:200]]
                for i in range(len(rects)):
                    for j in range(i + 1, len(rects)):
                        if rects[i].intersects(rects[j]):
                            labels_overlapping += 1
        except Exception:
            pass

        if crop and len(crop) == 4:
            x0, y0, wf, hf = (max(0.0, min(1.0, float(v))) for v in crop)
            rx = int(round(x0 * qimg.width()))
            ry = int(round(y0 * qimg.height()))
            rw = max(1, min(qimg.width() - rx, int(round(wf * qimg.width()))))
            rh = max(1, min(qimg.height() - ry, int(round(hf * qimg.height()))))
            qimg = qimg.copy(rx, ry, rw, rh)
        if max(qimg.width(), qimg.height()) > max_dim:
            qimg = qimg.scaled(
                max_dim,
                max_dim,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        # Sample non-white coverage across a 24x24 grid
        total = 0
        non_bg = 0
        step_x = max(1, qimg.width() // 24)
        step_y = max(1, qimg.height() // 24)
        bg = qimg.pixel(0, 0)
        for yy in range(0, qimg.height(), step_y):
            for xx in range(0, qimg.width(), step_x):
                total += 1
                if qimg.pixel(xx, yy) != bg:
                    non_bg += 1
        drawn_pct = round(100.0 * non_bg / total, 1) if total > 0 else 0.0

        canvas_crs = ms.destinationCrs()
        canvas_scale = 0.0
        try:
            canvas_scale = float(ms.scale() or 0.0)
            if canvas_scale <= 0.0 and hasattr(canvas, "scale"):
                canvas_scale = float(canvas.scale() or 0.0)
        except Exception:
            canvas_scale = 0.0

        occluded_layers = _detect_occluded_layers(vis_layers, canvas_crs)
        color_collisions = _detect_stroke_color_collisions(vis_layers)
        partial_cov = _detect_partial_raster_coverage(vis_layers, canvas_crs)
        off_extent_layers, out_of_scale_layers = _diagnose_visibility_issues(
            vis_layers, ext, canvas_crs, canvas_scale
        )

        global _LAST_RENDER_FP
        fp = _compute_render_fingerprint(ext, canvas_crs, crop, vis_layers)
        now = time.monotonic()
        unchanged = bool(_LAST_RENDER_FP[0] == fp and (now - _LAST_RENDER_FP[1]) <= _RENDER_FP_TTL_S)
        _LAST_RENDER_FP = (fp, now)

        blank_reason = ""
        if drawn_pct < 2.0:
            if not vis_layers:
                blank_reason = "no_visible_layers"
            elif out_of_scale_layers:
                blank_reason = "out_of_scale"
            elif off_extent_layers:
                blank_reason = "off_extent"
            else:
                blank_reason = "sparse_or_blank"

        b64, mime_type = encode_qimage_under_cap(qimg, max_bytes=1_500_000, prefer_jpeg=True)
        dark_pct = compute_dark_background_pct(qimg)
        diag = {
            "target": "canvas",
            "drawn_pct": drawn_pct,
            "is_blank": drawn_pct < 0.5,
            "dark_background_pct": dark_pct,
            "labels_placed": labels_placed,
            "labels_overlapping": labels_overlapping,
            "occluded_layers": occluded_layers,
            "off_extent_layers": off_extent_layers,
            "out_of_scale_layers": out_of_scale_layers,
            "unchanged": unchanged,
        }
        if dark_pct >= 60.0:
            diag["dark_opaque_raster_cover"] = True
            diag["dark_background_warning"] = (
                f"Over {dark_pct}% of the map is near-black. An unstyled high-range grayscale "
                "DEM/raster is likely covering the basemap — hide the raw DEM or style it with a terrain ramp."
            )
        if color_collisions:
            diag["color_collisions"] = color_collisions
        if partial_cov:
            diag["partial_raster_coverage"] = partial_cov
        if blank_reason:
            diag["blank_reason"] = blank_reason
        return {
            "image_base64": b64,
            "mime_type": mime_type,
            "width": qimg.width(),
            "height": qimg.height(),
            "diagnostics": diag,
        }
