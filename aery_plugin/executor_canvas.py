import base64
from aery_plugin.logger import logger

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

        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QBuffer.OpenModeFlag.WriteOnly)
        qimg.save(buf, format="PNG")
        buf.close()
        return {
            "image_base64": base64.b64encode(bytes(ba)).decode("ascii"),
            "width": qimg.width(),
            "height": qimg.height(),
            "diagnostics": {
                "target": "canvas",
                "drawn_pct": drawn_pct,
                "is_blank": drawn_pct < 0.5,
                "labels_placed": labels_placed,
                "labels_overlapping": labels_overlapping,
            },
        }
