"""Thread-safe QGIS Python code execution via local TCP socket + main-thread queue."""

import base64
import json
import os
import queue
import secrets
import socket
import threading
import time
import traceback
import uuid
from collections import deque
from typing import Any, Optional
# Import sandbox proxies for export and use in exec globals
from aery_plugin.sandbox import (
    _make_os_proxy,
    _make_subprocess_proxy,
    _make_shutil_proxy,
    _make_urllib_proxy,
    _make_builtins_proxy,
    _make_sandbox_exec_globals,
)
from PyQt6.QtCore import QObject, QTimer
# Cached globals — built once on first execution, reused for all subsequent calls


def _format_processing_failure(algorithm, feedback=None, results=None) -> str:
    """Build an actionable failure message for a processing algorithm run.

    Keeps the leading 'Algorithm <id> failed' prefix so error_classifier still
    matches algorithm_failed, and appends the real cause from the run's
    QgsProcessingFeedback (textLog / reportError) and result dict.
    """
    parts = [f"Algorithm '{algorithm}' failed"]
    seen: list[str] = []

    def _add(text) -> None:
        if not text:
            return
        t = str(text).strip()
        if not t or t in seen:
            return
        seen.append(t)
        parts.append(f"- {t}")
        return

    if results:
        try:
            for val in dict(results).values():
                if isinstance(val, str):
                    _add(val)
        except Exception:
            pass

    if feedback is not None:
        for getter in ("textLog", "htmlLog"):
            try:
                text = getattr(feedback, getter, None)
                text = text() if callable(text) else None
            except Exception:
                text = None
            if getter == "htmlLog" and text:
                text = _strip_html(text)
            if text:
                # textLog accumulates everything; keep the last lines which
                # hold the actual error.
                lines = [ln.strip() for ln in str(text).strip().splitlines() if ln.strip()]
                for ln in lines[-8:]:
                    _add(ln)

    if len(parts) == 1:
        parts.append("- no diagnostic details were reported by the algorithm")
    return " ".join(parts)


def _strip_html(text: str) -> str:
    """Reduce an HTML log fragment to readable text."""
    import re as _re
    txt = _re.sub(r"<[^>]+>", " ", str(text))
    return _re.sub(r"\s+", " ", txt).strip()


class _ProgressStdout:
    """Tee stdout during code execution to capture print() output as progress events.

    Adapted from GeoAI worker pattern (_ProgressStdout in geoai_task_worker.py).
    Only captures output from the designated execution thread to avoid cross-talk.
    """

    def __init__(self, real_stdout, emit_fn, owner_thread):
        self._real = real_stdout
        self._emit = emit_fn
        self._owner = owner_thread
        self._buf = ""

    def write(self, text: str) -> int:
        try:
            self._real.write(text)
        except Exception:
            pass
        if threading.current_thread() is self._owner:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line_str = line.strip()
                if line_str:
                    try:
                        self._emit(line_str)
                    except Exception:
                        pass
        return len(text)

    def flush(self) -> None:
        try:
            self._real.flush()
        except Exception:
            pass
        if threading.current_thread() is self._owner and self._buf.strip():
            line_str = self._buf.strip()
            self._buf = ""
            try:
                self._emit(line_str)
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._real, name)
_GLOBALS_CACHE: Optional[dict[str, Any]] = None
# ── Sanitization: Block dangerous canvas background manipulation ──
def _sanitize_code(code: str) -> str:
    """Remove/block code that manipulates canvas background brush/pixmap.
    Prevents LLM from setting static images as canvas background from captured screenshots.
    """
    dangerous_patterns = [
        "setBackgroundBrush",
        "backgroundBrush",
        "backgroundPixmap",
        "setBackgroundPixmap",
        "setStyleSheet",
        "setBackgroundRole",
        "backgroundRole",
        "QPalette",
        "setAutoFillBackground",
        "autoFillBackground",
        "QBrush",
        "QPixmap",
        "loadFromData",
        "fromData",
        "QImage",
        "base64.b64decode",
        "base64.decodebytes",
        "data:image",
    ]
    for pattern in dangerous_patterns:
        if pattern in code:
            raise ValueError(f"Canvas background manipulation blocked: '{pattern}' not allowed. Use proper layers instead.")
    if "<!DOCTYPE GraphicalModel>" in code or (
        ".model3" in code and "open(" in code and "QgsProcessingModelAlgorithm" not in code
    ):
        raise ValueError(
            "Do not hand-write .model3 XML in run_qgis_code. Call the dedicated "
            "export_processing_model tool to generate a valid QGIS .model3 file."
        )
    return code
def _ensure_system_proj_paths() -> None:
    """Restore system PROJ search paths if a wheel-bundled proj.db (e.g. rasterio/fiona) leaked in."""
    if not os.path.isfile("/usr/share/proj/proj.db"):
        return
    bad_markers = ("rasterio/proj_data", "fiona/proj_data")
    for var in ("PROJ_DATA", "PROJ_LIB"):
        val = os.environ.get(var, "")
        if val and any(m in val for m in bad_markers):
            os.environ[var] = "/usr/share/proj"
    try:
        import sys as _sys
        osr_mod = _sys.modules.get("osgeo.osr")
        if osr_mod is not None and hasattr(osr_mod, "GetPROJSearchPaths") and hasattr(osr_mod, "SetPROJSearchPaths"):
            cur_paths = list(osr_mod.GetPROJSearchPaths() or [])
            if any(any(m in str(p) for m in bad_markers) for p in cur_paths):
                osr_mod.SetPROJSearchPaths(["/usr/share/proj"])
    except Exception:
        pass


def _build_globals() -> dict[str, Any]:
    """Import every useful QGIS/PyQt6/geo class once and cache."""
    global _GLOBALS_CACHE
    if _GLOBALS_CACHE is not None:
        return _GLOBALS_CACHE

    g: dict[str, Any] = {}

    # ── stdlib always available ──
    import base64 as _b64, json as _json, os as _os, math as _math
    import re as _re, csv as _csv, pathlib as _pathlib, datetime as _dt
    import urllib.request as _urlreq, urllib.parse as _urlparse
    import subprocess as _sub, shutil as _shutil, tempfile as _tmp
    import statistics as _stats, collections as _coll, itertools as _it
    g.update({
        "base64": _b64, "json": _json, "os": _os, "math": _math,
        "re": _re, "csv": _csv, "pathlib": _pathlib, "datetime": _dt,
        "urllib": __import__("urllib"), "subprocess": _sub, "shutil": _shutil,
        "tempfile": _tmp, "statistics": _stats, "collections": _coll,
        "itertools": _it,
    })

    # ── QGIS Core — auto-export Qgis and all Qgs* symbols to avoid NameError ──
    try:
        import qgis.core as qc
        for name in dir(qc):
            if name == "Qgis" or name.startswith("Qgs"):
                try:
                    g[name] = getattr(qc, name)
                except Exception:
                    continue
        if hasattr(qc, "QgsVectorLayerSimpleLabeling"):
            g.setdefault("QgsVectorLayerLabeling", qc.QgsVectorLayerSimpleLabeling)
    except ImportError:
        pass

    # ── QGIS GUI ──
    try:
        import qgis.gui as qg
        gui_classes = ["QgsMapCanvas", "QgsMapToolEmitPoint", "QgsRubberBand", "QgsVertexMarker"]
        for name in gui_classes:
            if hasattr(qg, name):
                g[name] = getattr(qg, name)
    except ImportError:
        pass
    # ── QGIS 3D ──
    try:
        import qgis._3d as q3d
        d3_classes = [
            "Qgs3D", "Qgs3DMapCanvas", "Qgs3DMapSettings", "Qgs3DMapScene",
            "Qgs3DMapExportSettings", "Qgs3DMapTool", "Qgs3DTypes",
            "QgsDemTerrainSettings", "QgsFlatTerrainSettings",
            "QgsOnlineDemTerrainSettings", "QgsMeshTerrainSettings",
            "QgsQuantizedMeshTerrainSettings", "QgsAbstractTerrainSettings",
            "QgsCameraController", "QgsCameraPose", "QgsLayoutItem3DMap",
            "QgsPhongMaterialSettings", "QgsDirectionalLightSettings",
            "QgsPointLightSettings", "QgsSunLightSettings",
        ]
        for name in d3_classes:
            if hasattr(q3d, name):
                g[name] = getattr(q3d, name)
    except ImportError:
        pass
    # ── PyQt6 ──
    try:
        from PyQt6.QtCore import Qt, QVariant, QDate, QDateTime
        from PyQt6.QtGui import QColor, QFont, QImage, QPainter
        from PyQt6.QtWidgets import QApplication, QMessageBox
        g.update({
            "Qt": Qt, "QVariant": QVariant, "QDate": QDate, "QDateTime": QDateTime,
            "QColor": QColor, "QFont": QFont, "QImage": QImage, "QPainter": QPainter,
            "QApplication": QApplication, "QMessageBox": QMessageBox,
        })
    except ImportError:
        pass

    # ── Processing ──
    try:
        import processing
        if not hasattr(processing, "initialize"):
            setattr(processing, "initialize", lambda *a, **kw: None)
        _install_processing_step_recorder(processing)
        g["processing"] = processing
    except ImportError:
        g["processing"] = None

    # ── QGIS 4 compatibility shims for common LLM hallucinations ──
    try:
        from qgis.core import (
            Qgis,
            QgsColorRampShader,
            QgsCoordinateReferenceSystem,
            QgsFeature,
            QgsPalLayerSettings,
            QgsVectorFileWriter,
        )
        if not hasattr(QgsCoordinateReferenceSystem, "authId") and hasattr(QgsCoordinateReferenceSystem, "authid"):
            def _aery_crs_auth_id(self):
                return self.authid()
            QgsCoordinateReferenceSystem.authId = _aery_crs_auth_id
        if not hasattr(QgsPalLayerSettings, "setTextFormat") and hasattr(QgsPalLayerSettings, "setFormat"):
            def _aery_pal_set_text_format(self, fmt):
                return self.setFormat(fmt)
            QgsPalLayerSettings.setTextFormat = _aery_pal_set_text_format
        if not hasattr(QgsColorRampShader, "ColorrampItem") and hasattr(QgsColorRampShader, "ColorRampItem"):
            QgsColorRampShader.ColorrampItem = QgsColorRampShader.ColorRampItem
        _lp = getattr(Qgis, "LabelPlacement", None)
        if _lp is not None and not hasattr(_lp, "OrderedPositionAroundPoint") and hasattr(_lp, "OrderedPositionsAroundPoint"):
            _lp.OrderedPositionAroundPoint = _lp.OrderedPositionsAroundPoint
        if not hasattr(QgsFeature, "items"):
            def _aery_feature_items(self):
                return [(fld.name(), self[fld.name()]) for fld in self.fields()]
            QgsFeature.items = _aery_feature_items
        _aoef = getattr(QgsVectorFileWriter, "ActionOnExistingFile", None)
        if _aoef is not None and hasattr(_aoef, "CreateOrOverwriteLayer"):
            if not hasattr(_aoef, "CreateOrAppendLayer"):
                _aoef.CreateOrAppendLayer = _aoef.CreateOrOverwriteLayer
            if not hasattr(_aoef, "CreateOrAppend"):
                _aoef.CreateOrAppend = _aoef.CreateOrOverwriteLayer
    except Exception:
        pass

    # ── Optional scientific stack (skip rasterio/fiona to avoid stale bundled proj.db) ──
    for mod_name, alias in [
        ("numpy", "np"), ("pandas", "pd"), ("matplotlib.pyplot", "plt"),
        ("scipy", "scipy"), ("sklearn", "sklearn"), ("shapely.geometry", "shapely_geom"),
        ("geopandas", "gpd"),
        ("pyproj", "pyproj"), ("networkx", "nx"),
    ]:
        try:
            g[alias] = __import__(mod_name, fromlist=[""])
        except ImportError:
            pass
    _ensure_system_proj_paths()

    # Import _build_leaflet_html from geospatial_tools (single source of truth)
    try:
        from aery_plugin.geospatial_tools import _build_leaflet_html
        g["_build_leaflet_html"] = _build_leaflet_html
    except ImportError:
        pass

    # Inject geospatial helper functions into globals so they're available
    # inside run_qgis_code blocks (Approach 2)
    try:
        from aery_plugin.geospatial_tools import (
            export_webmap as _export_webmap,
            publish_geoserver as _publish_geoserver,
            set_layer_style as _set_layer_style,
            multi_map_layout as _multi_map_layout,
            save_map_theme as _save_map_theme,
            load_map_theme as _load_map_theme,
            list_map_themes as _list_map_themes,
            refresh_canvas as _refresh_canvas,
            safe_to_file as _safe_to_file,
            clean_proj_env as _clean_proj_env,
            smooth_geometry as _smooth_geometry,
            regularize_polygon as _regularize_polygon,
            get_city_bbox as _get_city_bbox,
            search_stac as _search_stac,
            load_cog_layer as _load_cog_layer,
            zoom_canvas_to_layer as _zoom_canvas_to_layer,
            auto_order_layers as _auto_order_layers,
            get_gee_tile_url as _get_gee_tile_url,
            load_gee_tile_layer as _load_gee_tile_layer,
            resolve_layer as _resolve_layer,
            safe_create_geodataframe as _safe_create_geodataframe,
            query_overpass as _query_overpass,
            run_quickosm_query as _run_quickosm_query,
            georeference_image as _georeference_image,
        )
        g.update({
            "export_webmap": _export_webmap,
            "publish_geoserver": _publish_geoserver,
            "set_layer_style": _set_layer_style,
            "multi_map_layout": _multi_map_layout,
            "save_map_theme": _save_map_theme,
            "load_map_theme": _load_map_theme,
            "list_map_themes": _list_map_themes,
            "refresh_canvas": _refresh_canvas,
            "safe_to_file": _safe_to_file,
            "clean_proj_env": _clean_proj_env,
            "smooth_geometry": _smooth_geometry,
            "regularize_polygon": _regularize_polygon,
            "get_city_bbox": _get_city_bbox,
            "search_stac": _search_stac,
            "load_cog_layer": _load_cog_layer,
            "zoom_canvas_to_layer": _zoom_canvas_to_layer,
            "auto_order_layers": _auto_order_layers,
            "get_gee_tile_url": _get_gee_tile_url,
            "load_gee_tile_layer": _load_gee_tile_layer,
            "resolve_layer": _resolve_layer,
            "safe_create_geodataframe": _safe_create_geodataframe,
            "query_overpass": _query_overpass,
            "run_quickosm_query": _run_quickosm_query,
            "georeference_image": _georeference_image,
        })
    except ImportError:
        pass

    try:
        g["_resolve_question"] = _resolve_question  # type: ignore[name-defined]
    except NameError:
        def _resolve_question_stub(*a, **kw):  # type: ignore[misc]
            pass
        g["_resolve_question"] = _resolve_question_stub

    try:
        from aery_plugin.processing_hardening import make_code_helpers
        g.update(make_code_helpers())
    except Exception:
        pass

    try:
        from qgis.core import (
            Qgis,
            QgsCoordinateReferenceSystem,
            QgsCoordinateTransform,
            QgsDistanceArea,
            QgsFeature,
            QgsFeatureRequest,
            QgsField,
            QgsFields,
            QgsGeometry,
            QgsPointXY,
            QgsProject,
            QgsRasterLayer,
            QgsRectangle,
            QgsSpatialIndex,
            QgsVectorLayer,
        )
        g.update({
            "Qgis": Qgis,
            "QgsProject": QgsProject,
            "QgsVectorLayer": QgsVectorLayer,
            "QgsRasterLayer": QgsRasterLayer,
            "QgsGeometry": QgsGeometry,
            "QgsFeature": QgsFeature,
            "QgsField": QgsField,
            "QgsFields": QgsFields,
            "QgsPointXY": QgsPointXY,
            "QgsRectangle": QgsRectangle,
            "QgsSpatialIndex": QgsSpatialIndex,
            "QgsDistanceArea": QgsDistanceArea,
            "QgsCoordinateReferenceSystem": QgsCoordinateReferenceSystem,
            "QgsCoordinateTransform": QgsCoordinateTransform,
            "QgsFeatureRequest": QgsFeatureRequest,
        })
    except Exception:
        pass
    if "processing" not in g:
        try:
            import processing as _proc_mod
            g["processing"] = _proc_mod
        except Exception:
            pass

    _GLOBALS_CACHE = g
    return g


# Pending question callbacks: quest_id → (result_queue, req_id)
_pending_questions: dict[str, tuple[queue.Queue, str]] = {}


def _resolve_question(quest_id: str, answer: dict) -> None:
    """Called from chat_panel _on_event when the user submits a question card."""
    pending = _pending_questions.pop(quest_id, None)
    if pending:
        result_queue, _ = pending
        try:
            result_queue.put(answer)
        except Exception:
            pass


def _find_chat_panel() -> Optional[Any]:
    """Walk top-level widgets and return the ChatPanel instance if present."""
    try:
        from PyQt6.QtWidgets import QApplication
        _app = QApplication.instance()
        if _app is None:
            return None
        for w in _app.topLevelWidgets():
            if hasattr(w, "_handle_question") and hasattr(w, "_feed_layout"):
                return w
    except Exception:
        pass
    return None


def _process_question(req_id: str, result_queue: queue.Queue, params: dict) -> dict:
    """Render a question card in the chat panel OR post a QEvent as fallback.

    Locates ChatPanel via _find_chat_panel() and calls _handle_question directly
    so the card appears in the feed at once. When no panel is found (headless test
    environments) a synthetic QEvent is posted via QApplication so that a
    pre-seeded _resolve_question() call still wakes the poll loop.

    Returns the answer dict or an error/timeout dict.
    """
    quest_id   = params.get("questId") or str(uuid.uuid4())
    reply_q    = queue.Queue()
    _pending_questions[quest_id] = (reply_q, req_id)

    # Build event payload
    event_payload = {"type": "question", "questId": quest_id, **params}

    # ── Fast path: ChatPanel is live → call _handle_question directly ──────────
    _QApp = None
    delivered = False
    try:
        from PyQt6.QtWidgets import QApplication as _QApp
        _app = _QApp.instance()
        if _app is not None:
            panel = _find_chat_panel()
            if panel is not None:
                panel._handle_question(event_payload)
                delivered = True
    except Exception:
        pass

    # ── Fallback: post a QEvent so a pre-seeded _resolve_question can deliver ──
    if not delivered:
        try:
            from PyQt6.QtCore import QEvent as _QEvent
            class _AskUserQEvent(_QEvent):
                def __init__(self, payload):
                    super().__init__(_QEvent.Type.User)
                    self._payload = payload
            _QApp.instance().postEvent(_QApp.instance(), _AskUserQEvent(event_payload))
        except Exception:
            pass   # best-effort; the poll loop handles absence of a panel

    # ── Poll reply_q and deliver answer into the caller's result_queue ─────────
    try:
        from PyQt6.QtWidgets import QApplication
    except Exception:
        QApplication = None  # type: ignore[assignment]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            answer = reply_q.get(timeout=0.1)
            _pending_questions.pop(quest_id, None)
            response = {"answer": answer}
            result_queue.put(response)
            return response
        except queue.Empty:
            if QApplication is not None:
                try:
                    QApplication.processEvents()
                except Exception:
                    pass

    _pending_questions.pop(quest_id, None)
    response = {"error": "Question timed out after 120 s"}
    result_queue.put(response)
    return response


_SESSION_PROCESSING_STEPS: list[dict[str, Any]] = []
_MAX_RECORDED_STEPS = 50


def record_processing_step(algorithm: str, parameters: dict, results: Optional[dict] = None) -> None:
    """Record a successfully executed processing step for `.model3` export."""
    clean_params: dict[str, Any] = {}
    for k, v in (parameters or {}).items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            clean_params[k] = v
        elif hasattr(v, "name") and callable(v.name):
            clean_params[k] = str(v.name())
        elif hasattr(v, "source") and callable(v.source):
            clean_params[k] = str(v.source())
        else:
            clean_params[k] = str(v)
    _SESSION_PROCESSING_STEPS.append({
        "algorithm_id": str(algorithm),
        "parameters": clean_params,
        "outputs": {k: str(v) for k, v in (results or {}).items()},
    })
    if len(_SESSION_PROCESSING_STEPS) > _MAX_RECORDED_STEPS:
        del _SESSION_PROCESSING_STEPS[:-_MAX_RECORDED_STEPS]


def get_recorded_processing_steps() -> list[dict[str, Any]]:
    return [dict(s) for s in _SESSION_PROCESSING_STEPS]


def clear_recorded_processing_steps() -> None:
    _SESSION_PROCESSING_STEPS.clear()


def _install_processing_step_recorder(processing_mod: Any) -> None:
    """Idempotently wrap ``processing.run`` so steps run in ``run_qgis_code`` are recorded for ``.model3`` export."""
    if processing_mod is None:
        return
    orig_run = getattr(processing_mod, "run", None)
    if not callable(orig_run) or getattr(orig_run, "_aery_recording_wrapped", False):
        return

    def _wrapped_run(alg_or_name, parameters=None, *args, **kwargs):
        res = orig_run(alg_or_name, parameters, *args, **kwargs)
        try:
            alg_id = alg_or_name.id() if hasattr(alg_or_name, "id") and callable(alg_or_name.id) else str(alg_or_name)
            if isinstance(parameters, dict):
                record_processing_step(alg_id, parameters, res if isinstance(res, dict) else None)
        except Exception:
            pass
        return res

    _wrapped_run._aery_recording_wrapped = True  # type: ignore[attr-defined]
    processing_mod.run = _wrapped_run


def _ensure_safe_gdal_supported_rasters() -> None:
    """Pre-populate QGIS GdalUtils raster format caches while skipping broken optional drivers.

    Prevents optional GDAL driver load failures (for example ``libpodofo.so.5`` missing
    on Arch Linux) from crashing ``supportedOutputRasterLayerFormatAndExtensions()`` and
    turning valid ``TEMPORARY_OUTPUT`` calls into ``Output format is invalid``.
    """
    candidates = []
    for mod_name in ("gdalprovider.gdal_utils", "processing.algs.gdal.GdalUtils"):
        try:
            mod = __import__(mod_name, fromlist=["GdalUtils"])
            gu = getattr(mod, "GdalUtils", None)
            if gu is not None:
                candidates.append(gu)
        except Exception:
            continue
    if not candidates:
        return
    try:
        from osgeo import gdal
    except Exception:
        return

    try:
        if gdal.GetDriverCount() == 0:
            gdal.AllRegister()
    except Exception:
        return

    supported: dict[str, list[str]] = {"GTiff": ["tif", "tiff"]}
    supported_out: dict[str, list[str]] = {"GTiff": ["tif", "tiff"]}
    for i in range(gdal.GetDriverCount()):
        try:
            driver = gdal.GetDriver(i)
            if driver is None:
                continue
            short_name = driver.ShortName
            metadata = driver.GetMetadata()
            if not metadata or metadata.get(gdal.DCAP_RASTER) != "YES":
                continue
            if gdal.DMD_EXTENSIONS in metadata:
                exts = metadata[gdal.DMD_EXTENSIONS].split(" ")
                if exts:
                    supported[short_name] = exts
                    if metadata.get(gdal.DCAP_CREATE) == "YES" or metadata.get(gdal.DCAP_CREATECOPY) == "YES":
                        supported_out[short_name] = exts
        except Exception:
            # Skip broken optional drivers (e.g. missing libpodofo.so)
            continue

    for gu in candidates:
        try:
            if getattr(gu, "supportedRasters", None) is None:
                gu.supportedRasters = dict(supported)
            if getattr(gu, "supportedOutputRasters", None) is None:
                gu.supportedOutputRasters = dict(supported_out)
        except Exception:
            continue


def _prepare_gdal_processing_params(algorithm: str, alg, parameters: dict, ctx, fb) -> dict:
    """Apply shared GDAL safety guards before running any ``gdal:*`` algorithm."""
    import re as _re
    import tempfile as _tempfile
    import time as _time
    from qgis.core import (
        QgsApplication,
        QgsProcessingException,
        QgsProcessingParameterRasterDestination,
        QgsProcessingParameterVectorDestination,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )

    params = dict(parameters or {})
    alg_id = (algorithm or "").strip()
    alg_low = alg_id.lower()
    _native_terrain_algs = (
        "native:slope",
        "native:hillshade",
        "native:aspect",
        "native:ruggednessindex",
    )
    is_native_terrain = alg_low in _native_terrain_algs
    if not alg_low.startswith("gdal:") and not is_native_terrain:
        return params

    proj = QgsProject.instance()
    layers = list(proj.mapLayers().values())

    def _resolve_layer_param(key: str):
        val = params.get(key)
        if isinstance(val, str) and val and not os.path.exists(val):
            hit = next((l for l in layers if l.name() == val or l.id() == val), None)
            if hit is None:
                vl = val.lower()
                hit = next((l for l in layers if l.name().lower() == vl), None)
            if hit is not None:
                params[key] = hit

    _resolve_layer_param("INPUT")
    if is_native_terrain:
        inp = params.get("INPUT")
        if (
            isinstance(inp, QgsRasterLayer)
            and inp.crs().isValid()
            and inp.crs().isGeographic()
            and params.get("Z_FACTOR") in (None, "", 1, 1.0)
        ):
            params["Z_FACTOR"] = 1.0 / 111120.0
        return params
    _resolve_layer_param("MASK")

    # 0) Normalize remote COG URLs (sign Planetary Computer Azure Blob URLs + /vsicurl/)
    inp = params.get("INPUT")
    if isinstance(inp, str) and inp.strip().startswith(("http://", "https://", "/vsicurl/")):
        try:
            from aery_plugin.geospatial_tools import (
                _configure_gdal_vsicurl,
                sign_planetary_computer_url,
            )
            _configure_gdal_vsicurl()
            raw_url = inp.strip()
            if raw_url.startswith("/vsicurl/"):
                raw_url = raw_url[len("/vsicurl/"):]
            signed = sign_planetary_computer_url(raw_url)
            vsi_uri = f"/vsicurl/{signed}"
            remote_rl = QgsRasterLayer(vsi_uri, "remote_cog", "gdal")
            params["INPUT"] = remote_rl if remote_rl.isValid() else vsi_uri
        except Exception:
            pass
    elif isinstance(inp, QgsRasterLayer) and str(inp.source()).startswith("/vsicurl/"):
        try:
            from aery_plugin.geospatial_tools import _configure_gdal_vsicurl
            _configure_gdal_vsicurl()
        except Exception:
            pass

    # 1) Reject live XYZ/WMS tile streams (e.g. GEE layers) passed into gdal:* algorithms.
    inp = params.get("INPUT")
    if isinstance(inp, QgsRasterLayer) and inp.providerType() == "wms":
        raise QgsProcessingException(
            f"Layer '{inp.name()}' is a live XYZ/WMS tile stream (provider='wms'), not a local GDAL raster. "
            "If it came from Google Earth Engine, clip it natively on GEE servers with "
            "run_gee_script(..., clip_layer=...) using image.clip(roi)."
        )

    # 2) Auto-reproject mismatched MASK vector CRS for gdal:cliprasterbymasklayer.
    if alg_id.lower() == "gdal:cliprasterbymasklayer":
        if "ALPHA" in params:
            _alpha_val = params.pop("ALPHA")
            if params.get("ALPHA_BAND") in (None, ""):
                params["ALPHA_BAND"] = _alpha_val
        if params.get("NODATA") in (None, ""):
            _nd = None
            if isinstance(inp, QgsRasterLayer) and inp.isValid():
                try:
                    _prov = inp.dataProvider()
                    if _prov is not None and _prov.sourceHasNoDataValue(1):
                        _nd = float(_prov.sourceNoDataValue(1))
                except Exception:
                    _nd = None
            params["NODATA"] = _nd if _nd is not None else -9999.0
        msk = params.get("MASK")
        if (
            isinstance(inp, QgsRasterLayer)
            and isinstance(msk, QgsVectorLayer)
            and inp.crs().isValid()
            and msk.crs().isValid()
            and inp.crs() != msk.crs()
        ):
            reproj_alg = QgsApplication.processingRegistry().algorithmById("native:reprojectlayer")
            if reproj_alg is not None:
                reproj_out = os.path.join(
                    _tempfile.gettempdir(), f"aery_reproj_mask_{int(_time.time() * 1000)}.gpkg"
                )
                reproj_res = reproj_alg.run(
                    {
                        "INPUT": msk,
                        "TARGET_CRS": inp.crs(),
                        "OUTPUT": reproj_out,
                    },
                    ctx,
                    fb,
                )
                if isinstance(reproj_res, tuple):
                    res_dict, ok = reproj_res
                    if ok and isinstance(res_dict, dict) and res_dict.get("OUTPUT") is not None:
                        params["MASK"] = res_dict["OUTPUT"]
                elif isinstance(reproj_res, dict) and reproj_res.get("OUTPUT") is not None:
                    params["MASK"] = reproj_res["OUTPUT"]

    # 2b) Guard: map gdal:hillshade alias ELEV->ALTITUDE and set proper meters-per-degree SCALE on geographic DEMs.
    if alg_low == "gdal:hillshade" and "ELEV" in params:
        elev_val = params.pop("ELEV")
        if params.get("ALTITUDE") in (None, ""):
            params["ALTITUDE"] = elev_val

    _terrain_algs = (
        "gdal:slope",
        "gdal:hillshade",
        "gdal:aspect",
        "gdal:roughness",
        "gdal:triterrainruggednessindex",
        "gdal:tpitopographicpositionindex",
    )
    if (
        alg_id.lower() in _terrain_algs
        and isinstance(inp, QgsRasterLayer)
        and inp.crs().isValid()
        and inp.crs().isGeographic()
        and params.get("SCALE") in (None, "", 1, 1.0)
    ):
        params["SCALE"] = 111120.0

    # 2c) Sanitize OPTIONS / CREATION_OPTIONS so CLI flags (e.g. '-z 5.0') are never passed to GDAL '-co'.
    _co_re = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
    _hs_flag_re = _re.compile(r"^-(z|alt|az|s)\s+([-+]?\d+(?:\.\d+)?)$", _re.IGNORECASE)
    _hs_flag_map = {
        "z": "Z_FACTOR",
        "alt": "ALTITUDE",
        "az": "AZIMUTH",
        "s": "SCALE",
    }
    _can_extra = alg is None or alg.parameterDefinition("EXTRA") is not None
    for _opt_key in ("OPTIONS", "CREATION_OPTIONS"):
        _raw_opt = params.get(_opt_key)
        if not isinstance(_raw_opt, str) or not _raw_opt.strip():
            continue
        _valid_co: list[str] = []
        _extra_tokens: list[str] = []
        for _seg in _raw_opt.split("|"):
            _s = _seg.strip()
            if not _s:
                continue
            if _co_re.match(_s):
                _valid_co.append(_s)
                continue
            if alg_low == "gdal:hillshade":
                _hm = _hs_flag_re.match(_s)
                if _hm:
                    _param_key = _hs_flag_map[_hm.group(1).lower()]
                    if params.get(_param_key) in (None, ""):
                        params[_param_key] = float(_hm.group(2))
                    continue
                if _s.lower() == "-compute_edges":
                    params["COMPUTE_EDGES"] = True
                    continue
            if _s.startswith("-") and _can_extra:
                _extra_tokens.append(_s)
        params[_opt_key] = "|".join(_valid_co)
        if _extra_tokens:
            _existing_extra = str(params.get("EXTRA") or "").strip()
            _cur_parts = _existing_extra.split() if _existing_extra else []
            for _tok in _extra_tokens:
                if _tok not in _existing_extra:
                    _cur_parts.append(_tok)
            params["EXTRA"] = " ".join(_cur_parts).strip()

    # 3) Ensure GDAL raster destinations always point to a real .tif path with an existing parent dir.
    is_gdal_raster_out = alg_id.lower() == "gdal:cliprasterbymasklayer"
    if not is_gdal_raster_out and alg is not None:
        try:
            out_def = alg.parameterDefinition("OUTPUT")
            if isinstance(out_def, QgsProcessingParameterRasterDestination):
                is_gdal_raster_out = True
        except Exception:
            pass

    if is_gdal_raster_out:
        out_val = params.get("OUTPUT")
        out_str = str(out_val).strip() if out_val is not None else ""
        bad_out = (
            not out_str
            or out_str.upper() == "TEMPORARY_OUTPUT"
            or out_str.lower().startswith("memory:")
            or not out_str.lower().endswith((".tif", ".tiff", ".img", ".vrt", ".gpkg"))
        )
        if bad_out:
            proj_file = proj.fileName()
            out_dir = os.path.join(os.path.dirname(proj_file), "outputs") if proj_file else _tempfile.gettempdir()
            os.makedirs(out_dir, exist_ok=True)
            slug = _re.sub(r"[^a-zA-Z0-9_-]+", "_", alg_id.split(":")[-1]).strip("_") or "gdal_out"
            params["OUTPUT"] = os.path.join(out_dir, f"{slug}_{int(_time.time() * 1000)}.tif")
        else:
            parent_dir = os.path.dirname(os.path.abspath(out_str))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            params["OUTPUT"] = out_str
    else:
        is_gdal_vector_out = alg_low in ("gdal:polygonize", "gdal:contour", "gdal:contour_polygon")
        if not is_gdal_vector_out and alg is not None:
            try:
                out_def = alg.parameterDefinition("OUTPUT")
                if isinstance(out_def, QgsProcessingParameterVectorDestination):
                    is_gdal_vector_out = True
            except Exception:
                pass
        if is_gdal_vector_out:
            out_val = params.get("OUTPUT")
            out_str = str(out_val).strip() if out_val is not None else ""
            bad_vec_out = (
                not out_str
                or out_str.upper() == "TEMPORARY_OUTPUT"
                or out_str.lower().startswith("memory:")
                or not out_str.lower().endswith((".gpkg", ".shp", ".geojson", ".fgb", ".sqlite"))
            )
            if bad_vec_out:
                proj_file = proj.fileName()
                out_dir = os.path.join(os.path.dirname(proj_file), "outputs") if proj_file else _tempfile.gettempdir()
                os.makedirs(out_dir, exist_ok=True)
                slug = _re.sub(r"[^a-zA-Z0-9_-]+", "_", alg_id.split(":")[-1]).strip("_") or "gdal_vec"
                params["OUTPUT"] = os.path.join(out_dir, f"{slug}_{int(_time.time() * 1000)}.gpkg")
            else:
                parent_dir = os.path.dirname(os.path.abspath(out_str))
                if parent_dir:
                    os.makedirs(parent_dir, exist_ok=True)
                params["OUTPUT"] = out_str
        elif isinstance(params.get("OUTPUT"), str):
            out_str = params["OUTPUT"].strip()
            if out_str and out_str.upper() != "TEMPORARY_OUTPUT" and not out_str.lower().startswith("memory:"):
                parent_dir = os.path.dirname(os.path.abspath(out_str))
                if parent_dir:
                    try:
                        os.makedirs(parent_dir, exist_ok=True)
                    except Exception:
                        pass

    return params


def _is_deleted_sip(obj: Any) -> bool:
    """Return True if *obj* is a PyQt/SIP C++ wrapper whose underlying object was deleted."""
    try:
        from qgis.PyQt import sip
        return bool(sip.isdeleted(obj))
    except TypeError:
        return False
    except Exception:
        return False


class _SafeCanvasProxy:
    """Proxy around QgsMapCanvas that auto-transforms WGS84 degree rects when canvas CRS is projected."""

    def __init__(self, canvas: Any):
        object.__setattr__(self, "_canvas", canvas)

    def setExtent(self, rect, *args, **kwargs):
        canvas = object.__getattribute__(self, "_canvas")
        try:
            from qgis.core import (
                QgsCoordinateReferenceSystem,
                QgsCoordinateTransform,
                QgsProject,
                QgsRectangle,
            )
            if isinstance(rect, QgsRectangle) and not rect.isEmpty() and not rect.isNull():
                dst_crs = canvas.mapSettings().destinationCrs()
                if not dst_crs.isValid():
                    dst_crs = QgsProject.instance().crs()
                if (
                    dst_crs.isValid()
                    and not dst_crs.isGeographic()
                    and -180.0 <= rect.xMinimum() <= rect.xMaximum() <= 180.0
                    and -90.0 <= rect.yMinimum() <= rect.yMaximum() <= 90.0
                    and rect.width() <= 360.0
                    and rect.height() <= 180.0
                ):
                    src_rect = rect
                    if dst_crs.authid() == "EPSG:3857":
                        src_rect = QgsRectangle(
                            rect.xMinimum(),
                            max(-85.05, rect.yMinimum()),
                            rect.xMaximum(),
                            min(85.05, rect.yMaximum()),
                        )
                    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
                    rect = QgsCoordinateTransform(
                        wgs84, dst_crs, QgsProject.instance()
                    ).transformBoundingBox(src_rect)
        except Exception:
            pass
        return canvas.setExtent(rect, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(object.__getattribute__(self, "_canvas"), name)


class _SafeIfaceProxy:
    """Proxy around QgisInterface whose mapCanvas() returns _SafeCanvasProxy."""

    def __init__(self, iface: Any):
        object.__setattr__(self, "_iface", iface)

    def mapCanvas(self):
        real_canvas = object.__getattribute__(self, "_iface").mapCanvas()
        return _SafeCanvasProxy(real_canvas) if real_canvas is not None else None

    def __getattr__(self, name: str):
        return getattr(object.__getattribute__(self, "_iface"), name)


class QGISCodeExecutor(QObject):
    """Executes Python code in QGIS's main thread safely.

    Starts a TCP socket server in a background thread. Requests arriving on
    the socket are queued and processed on the QGIS main thread via a QTimer.
    """

    def __init__(self, iface: Optional[Any] = None, audit_dir: Optional[str] = None):
        super().__init__()
        self.iface = iface
        self.audit_dir = audit_dir
        self.run_id = str(uuid.uuid4())
        self._user_vars: dict[str, Any] = {}
        self._dropped_vars: dict[str, str] = {}
        # Dual-queue: priority deque for interactive / blocking requests;
        # normal queue for fire-and-forget run_code calls.
        self._priority_queue: deque = deque()
        self._normal_queue: queue.Queue = queue.Queue()
        self._result_queues: dict[str, queue.Queue] = {}
        self._running = False
        self.server: Optional[socket.socket] = None
        self.port: Optional[int] = None
        self._server_thread: Optional[threading.Thread] = None
        self._timer: Optional[QTimer] = None
        self._child_pids: set[int] = set()  # track subprocess children for abort
        self._cancel_event = threading.Event()  # cooperative cancellation (user abort)
        # Lazily generated per-instance secret for socket auth (see auth_token).
        self._auth_token: Optional[str] = None

    @property
    def auth_token(self) -> str:
        """Per-instance random secret for socket auth (lazily generated).

        Exposed on the executor so the legitimate runner can retrieve it via
        the same out-of-band channel used for the port number.
        """
        if self._auth_token is None:
            self._auth_token = secrets.token_urlsafe(32)
        return self._auth_token

    @auth_token.setter
    def auth_token(self, value: str) -> None:
        self._auth_token = value

    def start_socket_server(self):
        """Start TCP socket server via SocketServer (canonical handler).

        The SocketServer shares this executor's auth_token and drives the
        same queue priority system (_priority_queue / _normal_queue).
        """
        from aery_plugin.executor_socket import SocketServer

        self._write_run_start_marker()

        # Reuse this executor's auth_token so client and server share the
        # same secret without additional coordination.
        self._socket_server = SocketServer(self, auth_token=self.auth_token)
        self._socket_server.start()

        # Keep local references for shutdown / port access
        self.port = self._socket_server.port
        self.server = self._socket_server.server
        self._server_thread = self._socket_server._server_thread

        self._timer = QTimer()
        self._timer.timeout.connect(self._process_queue)
        self._timer.start(100)  # 100ms — less CPU waste when idle

    def get_kept_var_names(self) -> list[str]:
        """Return up to the 20 most recent persisted user/agent variable names."""
        return list(self._user_vars.keys())[-20:]

    def clear_user_vars(self) -> None:
        """Clear persisted REPL variables and dropped-variable hints."""
        self._user_vars.clear()
        self._dropped_vars.clear()

    def _process_queue(self):
        from qgis.core import QgsProject
        processed = 0

        # Let Qt repaint/process signals before we execute — keeps the UI
        # responsive between queued runs (hybrid responsiveness).
        try:
            from PyQt6.QtWidgets import QApplication
            QApplication.processEvents()
        except Exception:
            pass

        # Pull a queued item from either source, preferring priority (O(1) deque.popleft)
        def _dequeue():
            if self._priority_queue:
                return self._priority_queue.popleft()
            return self._normal_queue.get_nowait()

        try:
            # Drain priority first (interactive / blocking requests), then normal queue up to 10
            while processed < 10:
                req_id, code, result_queue, metadata = _dequeue()
                processed += 1
                response: dict[str, Any]
                project_dir = os.path.expanduser("~")
                try:
                    project_path = QgsProject.instance().fileName()
                    project_dir = os.path.dirname(project_path) if project_path else os.path.expanduser("~")

                    if code == "__get_project_context__":
                        ctx = self._get_project_context()
                        response = {"id": req_id, "success": True, "result": ctx}
                        try:
                            from aery_plugin.graph_engine import record_layer, build_tool_capability_graph
                            pdir = ctx.get("project_dir", os.path.expanduser("~"))
                            build_tool_capability_graph(pdir)
                            for lyr in ctx.get("layers", []):
                                record_layer(pdir, lyr["name"], lyr.get("type",""), lyr.get("crs",""))
                        except Exception:
                            pass
                    elif code == "__capture_canvas__":
                        err_msg = ""
                        try:
                            b64 = self._capture_canvas()
                        except Exception as e:
                            b64 = ""
                            err_msg = f" (Exception: {str(e)})"
                        PNG_PREFIX = "iVBORw0KGgo"
                        if not b64 or len(b64.strip()) < 16:
                            response = {
                                "id": req_id, "success": False,
                                "error": f"Canvas capture returned empty image data. Canvas may be uninitialised.{err_msg}",
                            }
                        elif not b64.strip().startswith(PNG_PREFIX):
                            response = {
                                "id": req_id, "success": True,
                                "result": f"[non-image base64, {len(b64)} chars]",
                            }
                        else:
                            # Return as data URL so LLM can see it as image (multimodal) not confusing raw base64 text
                            response = {"id": req_id, "success": True, "result": f"data:image/png;base64,{b64}"}
                    elif code == "__ask_user__":
                        # Forward run_id so the answer can be tied back to the triggering turn
                        qp = {**metadata.get("params", {}), "run_id": metadata.get("run_id")}
                        response = _process_question(req_id, result_queue, qp)
                    else:
                        risks = self.classify_code_risk(code)
                        # Warn about output file conflicts
                        conflicts = self._detect_output_conflicts(code, project_dir)
                        if conflicts:
                            risks.append({"category": "output_conflict", "message": f"Will overwrite: {', '.join(conflicts)}"})
                        g = _build_globals()
                        # Patch subprocess.Popen to track child PIDs in sys.modules
                        # so that exec()-invoked code that does `import subprocess` also gets
                        # the patched Popen.
                        import sys as _sys_mod
                        import subprocess as _sub_mod
                        executor_self = self
                        _orig_popen = _sub_mod.Popen
                        class _TrackedPopen(_orig_popen):
                            def __init__(self, *a, **kw):
                                super().__init__(*a, **kw)
                                executor_self._child_pids.add(self.pid)
                            def wait(self, *a, **kw):
                                r = super().wait(*a, **kw)
                                executor_self._child_pids.discard(self.pid)
                                return r
                        _sub_mod.Popen = _TrackedPopen
                        _sys_mod.modules["subprocess"] = _sub_mod
                        g["subprocess"] = _sub_mod
                        # Patch processing.run → QGIS native async (QgsProcessingAlgRunnerTask
                        # in the thread pool + event pumping) so heavy algorithms don't
                        # freeze the UI or block the event loop. Restored in the finally.
                        _orig_processing_run = None
                        _qgis_proc_mod = None
                        _orig_qgis_processing_run = None
                        if g.get("processing") is not None:
                            _orig_processing_run = g["processing"].run

                            def _aery_async_processing_run(
                                alg,
                                params=None,
                                feedback=None,
                                context=None,
                                is_child_algorithm=False,
                                **extra_kwargs,
                            ):
                                if feedback is None and "FEEDBACK" in extra_kwargs:
                                    feedback = extra_kwargs.pop("FEEDBACK")
                                if context is None and "CONTEXT" in extra_kwargs:
                                    context = extra_kwargs.pop("CONTEXT")
                                if not is_child_algorithm and "IS_CHILD_ALGORITHM" in extra_kwargs:
                                    is_child_algorithm = bool(extra_kwargs.pop("IS_CHILD_ALGORITHM"))
                                return self._run_processing_async(
                                    alg,
                                    params,
                                    feedback,
                                    context,
                                    req_id=req_id,
                                    result_queue=result_queue,
                                    is_child_algorithm=is_child_algorithm,
                                )

                            g["processing"].run = _aery_async_processing_run
                            try:
                                _qgis_proc_mod = _sys_mod.modules.get("qgis.processing")
                                if _qgis_proc_mod is None:
                                    import qgis.processing as _qgis_proc_mod
                                if _qgis_proc_mod is not None and hasattr(_qgis_proc_mod, "run"):
                                    _orig_qgis_processing_run = _qgis_proc_mod.run
                                    _qgis_proc_mod.run = _aery_async_processing_run
                            except Exception:
                                _qgis_proc_mod = None
                                _orig_qgis_processing_run = None
                        _orig_write_vec = None
                        _orig_write_vec_v3 = None
                        _vfw_cls = None
                        try:
                            from qgis.core import QgsVectorFileWriter as _vfw_cls
                            _orig_write_vec = getattr(_vfw_cls, "writeAsVectorFormat", None)
                            _orig_write_vec_v3 = getattr(_vfw_cls, "writeAsVectorFormatV3", None)
                        except Exception:
                            _vfw_cls = None
                            _orig_write_vec = None
                            _orig_write_vec_v3 = None
                        if _vfw_cls is not None and callable(_orig_write_vec_v3):
                            def _aery_safe_write_as_vector_format_v3(layer, file_name, transform_ctx, options, *rest, **kwargs):
                                if (
                                    isinstance(file_name, str)
                                    and file_name.lower().endswith(".gpkg")
                                    and isinstance(options, _vfw_cls.SaveVectorOptions)
                                ):
                                    os.makedirs(os.path.dirname(os.path.abspath(file_name)), exist_ok=True)
                                    if os.path.isfile(file_name) and os.path.getsize(file_name) == 0:
                                        try:
                                            os.remove(file_name)
                                        except OSError:
                                            pass
                                    layer_nm = str(getattr(options, "layerName", "") or "").strip()
                                    if (
                                        not os.path.isfile(file_name)
                                        and options.actionOnExistingFile == _vfw_cls.ActionOnExistingFile.CreateOrOverwriteLayer
                                    ):
                                        options.actionOnExistingFile = _vfw_cls.ActionOnExistingFile.CreateOrOverwriteFile
                                    elif (
                                        layer_nm
                                        and os.path.isfile(file_name)
                                        and options.actionOnExistingFile == _vfw_cls.ActionOnExistingFile.CreateOrOverwriteFile
                                    ):
                                        options.actionOnExistingFile = _vfw_cls.ActionOnExistingFile.CreateOrOverwriteLayer
                                    if not getattr(options, "attributes", None) and hasattr(layer, "fields"):
                                        _keep_idx = [i for i, f in enumerate(layer.fields()) if f.name().lower() != "fid"]
                                        if len(_keep_idx) < len(layer.fields()):
                                            options.attributes = _keep_idx
                                    if hasattr(layer, "source") and hasattr(layer, "materialize"):
                                        try:
                                            _src_path = str(layer.source() or "").split("|", 1)[0].strip()
                                            if (
                                                _src_path
                                                and not _src_path.lower().startswith(("/vsi", "http://", "https://", "memory:"))
                                                and os.path.realpath(_src_path) == os.path.realpath(file_name)
                                            ):
                                                from qgis.core import QgsFeatureRequest
                                                layer = layer.materialize(QgsFeatureRequest())
                                        except Exception:
                                            pass
                                return _orig_write_vec_v3(layer, file_name, transform_ctx, options, *rest, **kwargs)
                            try:
                                _vfw_cls.writeAsVectorFormatV3 = staticmethod(_aery_safe_write_as_vector_format_v3)
                            except Exception:
                                _orig_write_vec_v3 = None
                        if _vfw_cls is not None and callable(_orig_write_vec):
                            def _aery_safe_write_as_vector_format(*args, **kwargs):
                                third_arg = args[2] if len(args) >= 3 else kwargs.get("fileEncoding")
                                if len(args) >= 2 and not isinstance(third_arg, _vfw_cls.SaveVectorOptions):
                                    layer = args[0]
                                    file_str = str(args[1] or "")
                                    file_enc = args[2] if len(args) >= 3 else kwargs.get("fileEncoding", "UTF-8")
                                    dest_or_ct = args[3] if len(args) >= 4 else kwargs.get("destCRS", kwargs.get("ct"))
                                    driver_name = args[4] if len(args) >= 5 else kwargs.get("driverName", "")
                                    only_selected = args[5] if len(args) >= 6 else kwargs.get("onlySelected", False)
                                    ds_options = args[6] if len(args) >= 7 else kwargs.get("datasourceOptions")
                                    layer_options = args[7] if len(args) >= 8 else (
                                        kwargs.get("layerOptions")
                                        if kwargs.get("layerOptions") is not None
                                        else kwargs.get("options")
                                    )
                                    explicit_layer_name = str(kwargs.get("layerName") or "").strip()
                                    skip_attrs = args[8] if len(args) >= 9 else kwargs.get("skipAttributeCreation", False)
                                    attributes = args[16] if len(args) >= 17 else kwargs.get("attributes")

                                    drv = str(driver_name or "").strip().lower()
                                    is_gpkg = drv in ("gpkg", "geopackage") or (not drv and file_str.lower().endswith(".gpkg"))
                                    lopts = [str(o) for o in (layer_options or []) if o is not None]
                                    layer_nm = explicit_layer_name
                                    non_name_lopts = []
                                    for _opt in lopts:
                                        _opt_up = _opt.upper()
                                        if _opt_up.startswith("LAYER_NAME=") or _opt_up.startswith("LAYERNAME="):
                                            if not layer_nm:
                                                layer_nm = _opt.split("=", 1)[1].strip()
                                        else:
                                            non_name_lopts.append(_opt)
                                    if is_gpkg and layer_nm:
                                        from qgis.core import QgsCoordinateTransform
                                        os.makedirs(os.path.dirname(os.path.abspath(file_str)), exist_ok=True)
                                        opts = _vfw_cls.SaveVectorOptions()
                                        opts.driverName = "GPKG"
                                        opts.fileEncoding = str(file_enc or "UTF-8")
                                        opts.layerName = layer_nm
                                        if os.path.isfile(file_str):
                                            opts.actionOnExistingFile = _vfw_cls.ActionOnExistingFile.CreateOrOverwriteLayer
                                        else:
                                            opts.actionOnExistingFile = _vfw_cls.ActionOnExistingFile.CreateOrOverwriteFile
                                        if ds_options:
                                            opts.datasourceOptions = [str(o) for o in ds_options if o is not None]
                                        if non_name_lopts:
                                            opts.layerOptions = non_name_lopts
                                        opts.onlySelectedFeatures = bool(only_selected) and (
                                            not hasattr(layer, "selectedFeatureCount")
                                            or layer.selectedFeatureCount() > 0
                                        )
                                        opts.skipAttributeCreation = bool(skip_attrs)
                                        if isinstance(dest_or_ct, QgsCoordinateTransform):
                                            opts.ct = dest_or_ct
                                        elif (
                                            dest_or_ct is not None
                                            and hasattr(dest_or_ct, "isValid")
                                            and dest_or_ct.isValid()
                                            and hasattr(layer, "crs")
                                            and dest_or_ct != layer.crs()
                                        ):
                                            opts.ct = QgsCoordinateTransform(
                                                layer.crs(), dest_or_ct, QgsProject.instance().transformContext()
                                            )
                                        if attributes is not None:
                                            opts.attributes = list(attributes)
                                        elif hasattr(layer, "fields"):
                                            _keep_idx = [i for i, f in enumerate(layer.fields()) if f.name().lower() != "fid"]
                                            if len(_keep_idx) < len(layer.fields()):
                                                opts.attributes = _keep_idx
                                        _v3_fn = _orig_write_vec_v3 or _vfw_cls.writeAsVectorFormatV3
                                        res_v3 = _v3_fn(
                                            layer, file_str, QgsProject.instance().transformContext(), opts
                                        )
                                        if isinstance(res_v3, tuple) and len(res_v3) >= 2:
                                            return (res_v3[0], res_v3[1])
                                        return (res_v3, "")
                                return _orig_write_vec(*args, **kwargs)
                            try:
                                _vfw_cls.writeAsVectorFormat = staticmethod(_aery_safe_write_as_vector_format)
                            except Exception:
                                _orig_write_vec = None
                        try:
                            # DEFENSIVE: Clear any stale canvas background on GUI thread before executing tool code
                            # This prevents "magic static image" from previous runs persisting
                            # Must run on GUI thread like _capture_canvas does
                            try:
                                canvas = self.iface.mapCanvas()
                                def _clear_bg():
                                    from PyQt6.QtGui import QBrush, QColor
                                    canvas.setBackgroundBrush(QBrush(QColor(255, 255, 255)))
                                    canvas.setAutoFillBackground(True)
                                _clear_bg()
                            except Exception:
                                pass
                            # Sanitize code to block canvas background manipulation
                            _sanitize_code(code)
                            # Use a single per-run shallow copy so generator expressions,
                            # comprehensions, lambdas, and nested functions can see top-level
                            # variables (avoids Python's two-dict exec scoping NameError).
                            exec_ns: dict[str, Any] = dict(g)
                            for _uv_k in list(self._user_vars.keys()):
                                _uv_v = self._user_vars[_uv_k]
                                if (
                                    isinstance(_uv_v, tuple)
                                    and len(_uv_v) == 3
                                    and _uv_v[0] == "__aery_layer_ref__"
                                ):
                                    _live_lyr = QgsProject.instance().mapLayer(_uv_v[1])
                                    if _live_lyr is not None and not _is_deleted_sip(_live_lyr):
                                        exec_ns[_uv_k] = _live_lyr
                                    else:
                                        self._user_vars.pop(_uv_k, None)
                                        self._dropped_vars[_uv_k] = (
                                            f"layer '{_uv_v[2]}' (id={_uv_v[1]}) was removed from the project"
                                        )
                                elif _is_deleted_sip(_uv_v):
                                    self._user_vars.pop(_uv_k, None)
                                    self._dropped_vars[_uv_k] = "its underlying Qt/QGIS object was deleted"
                                else:
                                    exec_ns[_uv_k] = _uv_v
                            _safe_iface = _SafeIfaceProxy(self.iface) if self.iface is not None else None
                            _safe_canvas = None
                            try:
                                if self.iface is not None and self.iface.mapCanvas() is not None:
                                    _safe_canvas = _SafeCanvasProxy(self.iface.mapCanvas())
                            except Exception:
                                _safe_canvas = None
                            _active_lyr = None
                            try:
                                if self.iface is not None and hasattr(self.iface, "activeLayer"):
                                    _active_lyr = self.iface.activeLayer()
                            except Exception:
                                _active_lyr = None
                            exec_ns.update({
                                "iface": _safe_iface,
                                "project": QgsProject.instance(),
                                "canvas": _safe_canvas,
                                "active": _active_lyr,
                                "project_dir": project_dir,
                                "result": None,
                            })
                            # stdout capture for progress reporting & result fallback
                            _captured_output = []
                            def _on_stdout_line(line):
                                _captured_output.append(line)
                                result_queue.put({"type": "progress", "message": line, "progress": -1})

                            _orig_stdout = _sys_mod.stdout
                            _tee = _ProgressStdout(
                                _orig_stdout,
                                _on_stdout_line,
                                threading.current_thread(),
                            )
                            _sys_mod.stdout = _tee
                            _pre_project_path = ""
                            _pre_project_crs = None
                            _pre_layer_ids = set()
                            try:
                                _p = QgsProject.instance()
                                _pre_project_path = _p.fileName() or ""
                                _pre_project_crs = _p.crs()
                                _pre_layer_ids = set(_p.mapLayers().keys())
                            except Exception:
                                pass
                            try:
                                _ensure_system_proj_paths()
                                exec(code, exec_ns, exec_ns)
                                try:
                                    _added_ids = set(QgsProject.instance().mapLayers().keys()) - _pre_layer_ids
                                    if _added_ids:
                                        from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
                                        enforce_cartographic_layer_hygiene(iface=self.iface, target_layer_ids=_added_ids)
                                        from aery_plugin.context_utils import compute_layer_ground_metrics
                                        _metric_parts = []
                                        for _aid in list(_added_ids)[:6]:
                                            _al = QgsProject.instance().mapLayer(_aid)
                                            _gm = compute_layer_ground_metrics(_al) if _al is not None else {}
                                            if _gm.get("area_km2", 0.0) > 0.0:
                                                _metric_parts.append(
                                                    f"{_gm['layer_name']}={_gm['area_km2']} km² ({_gm['feature_count']} features)"
                                                )
                                            elif _gm.get("length_km", 0.0) > 0.0:
                                                _metric_parts.append(
                                                    f"{_gm['layer_name']}={_gm['length_km']} km ({_gm['feature_count']} features)"
                                                )
                                        if _metric_parts:
                                            _captured_output.append(
                                                "[Added layer metrics: " + "; ".join(_metric_parts) + "]"
                                            )
                                except Exception:
                                    pass
                                import types as _types_mod
                                from qgis.core import QgsMapLayer as _QgsMapLayer
                                for _uk, _uv in exec_ns.items():
                                    if (
                                        _uk in g
                                        or _uk in ("iface", "project", "canvas", "active", "project_dir", "result")
                                        or _uk.startswith("_")
                                        or isinstance(_uv, (_types_mod.ModuleType, _SafeIfaceProxy, _SafeCanvasProxy))
                                        or _is_deleted_sip(_uv)
                                    ):
                                        continue
                                    # Store QgsMapLayer as a safe symbolic handle so removed layers never crash QGIS.
                                    if isinstance(_uv, _QgsMapLayer):
                                        try:
                                            _stored_val = ("__aery_layer_ref__", _uv.id(), _uv.name())
                                        except Exception:
                                            continue
                                    else:
                                        _stored_val = _uv
                                    # Refresh insertion order so most recent 64 vars survive.
                                    self._user_vars.pop(_uk, None)
                                    self._user_vars[_uk] = _stored_val
                                    self._dropped_vars.pop(_uk, None)
                                if len(self._user_vars) > 64:
                                    for _old_k in list(self._user_vars.keys())[:-64]:
                                        self._user_vars.pop(_old_k, None)
                            finally:
                                try:
                                    _p = QgsProject.instance()
                                    if _pre_project_path and not (_p.fileName() or ""):
                                        _p.setFileName(_pre_project_path)
                                    if _pre_project_crs is not None and _pre_project_crs.isValid() and not _p.crs().isValid():
                                        _p.setCrs(_pre_project_crs)
                                except Exception:
                                    pass
                                try:
                                    _tee.flush()
                                except Exception:
                                    pass
                                _sys_mod.stdout = _orig_stdout
                        finally:
                            _sub_mod.Popen = _orig_popen
                            _sys_mod.modules["subprocess"] = _sub_mod
                            if _orig_processing_run is not None:
                                g["processing"].run = _orig_processing_run
                            if _qgis_proc_mod is not None and _orig_qgis_processing_run is not None:
                                try:
                                    _qgis_proc_mod.run = _orig_qgis_processing_run
                                except Exception:
                                    pass
                            if _vfw_cls is not None and _orig_write_vec is not None:
                                try:
                                    _vfw_cls.writeAsVectorFormat = _orig_write_vec
                                except Exception:
                                    pass
                            if _vfw_cls is not None and _orig_write_vec_v3 is not None:
                                try:
                                    _vfw_cls.writeAsVectorFormatV3 = _orig_write_vec_v3
                                except Exception:
                                    pass
                        # Auto-refresh canvas after any code execution
                        try:
                            if self.iface:
                                self.iface.mapCanvas().refresh()
                        except Exception:
                            pass
                        # If script produced no explicit 'result = ...', fallback to captured stdout
                        final_res = exec_ns.get("result")
                        if final_res is None and _captured_output:
                            final_res = "\n".join(_captured_output).strip()

                        response = {
                            "id": req_id,
                            "success": True,
                            "result": self._safe_json_result(final_res),
                            "risks": risks,
                        }
                    result_queue.put(response)
                except Exception as e:
                    tb = traceback.format_exc()
                    err_str = str(e)
                    if isinstance(e, NameError):
                        import re as _re_ne
                        _m_ne = _re_ne.search(r"name '([^']+)' is not defined", err_str)
                        if _m_ne and _m_ne.group(1) in self._dropped_vars:
                            _vn = _m_ne.group(1)
                            err_str += (
                                f"\nHint: variable '{_vn}' was previously dropped because "
                                f"{self._dropped_vars[_vn]}; re-fetch it with layer('...')."
                            )
                    response = {
                        "id": req_id,
                        "success": False,
                        "error": err_str,
                        "traceback": tb,
                    }
                    result_queue.put(response)
                finally:
                    self._write_audit_entry(project_dir, req_id, code, response, metadata)
                    self._result_queues.pop(req_id, None)
                    self._record_graph_hooks(project_dir, code, response, metadata)
        except queue.Empty:
            pass

    def _run_quickosm_native(self, algorithm, parameters, result_queue):
        """Run a QuickOSM algorithm via the native Overpass helper.

        Maps the QuickOSM processing params to ``run_quickosm_query`` and
        returns a ``processing.run``-compatible result dict.
        """
        from aery_plugin.geospatial_tools import run_quickosm_query

        params = parameters or {}
        alg = (algorithm or "").lower()
        if "rawquery" in alg or "raw_query" in alg:
            res = run_quickosm_query(raw_query=params.get("QUERY", ""), extent=params.get("EXTENT"))
        else:
            res = run_quickosm_query(
                key=params.get("KEY", ""),
                value=params.get("VALUE", ""),
                extent=params.get("EXTENT"),
            )
        if not res.get("success"):
            from qgis.core import QgsProcessingException
            raise QgsProcessingException(res.get("error", "QuickOSM native query failed"))
        return res.get("output", {})


    def _run_processing_async(
        self,
        algorithm,
        parameters,
        feedback=None,
        context=None,
        req_id=None,
        result_queue=None,
        is_child_algorithm: bool = False,
    ):
        """Run a processing algorithm via QgsProcessingAlgRunnerTask in the
        background thread pool while pumping the Qt event loop so the UI
        stays responsive. Falls back to synchronous processing.run() if the
        task infrastructure is unavailable.

        The QTimer is stopped during the wait to prevent re-entering
        _process_queue while we're processing events.
        """
        import time as _time
        from qgis.core import (
            QgsApplication, QgsProcessingAlgRunnerTask,
            QgsProcessingContext, QgsProcessingFeedback,
            QgsProcessingException,
        )
        from PyQt6.QtWidgets import QApplication

        # Route QuickOSM algorithms through the native Overpass helper first
        # (even if the QuickOSM plugin isn't installed in the registry).
        if isinstance(algorithm, str):
            if algorithm.lower().startswith("quickosm:"):
                return self._run_quickosm_native(algorithm, parameters, result_queue)
            reg = QgsApplication.processingRegistry()
            alg = reg.algorithmById(algorithm)
            if alg is None:
                _aliases = {
                    "native:sort": "native:orderbyexpression",
                    "native:savevectorlayer": "native:savefeatures",
                    "qgis:joinbynearest": "native:joinbynearest",
                    "native:joinnearest": "native:joinbynearest",
                    "native:joinattributesbynearest": "native:joinbynearest",
                    "qgis:joinattributesbynearest": "native:joinbynearest",
                    "native:voronoi": "native:voronoipolygons",
                    "qgis:voronoi": "native:voronoipolygons",
                    "native:distancenearest": "native:joinbynearest",
                    "native:distancetonearest": "qgis:distancetonearesthubpoints",
                }
                alias_id = _aliases.get(algorithm.strip().lower())
                if alias_id:
                    cand = reg.algorithmById(alias_id)
                    if cand is not None:
                        alg = cand
                        algorithm = alias_id
        else:
            alg = algorithm

        if alg is None:
            raise QgsProcessingException(
                f"Algorithm '{algorithm}' not found in QGIS Processing registry. "
                "Call discover_qgis_algorithms to verify the exact algorithm ID."
            )

        # Auto-expand small Voronoi buffers (< 100%) so catchments span elongated study boundaries before clipping
        alg_id_low = (alg.id() if hasattr(alg, "id") and callable(alg.id) else str(algorithm)).lower()
        if alg_id_low == "native:voronoipolygons" and isinstance(parameters, dict):
            buf_val = parameters.get("BUFFER", 0)
            if buf_val is None or (isinstance(buf_val, (int, float)) and float(buf_val) < 100.0):
                parameters = dict(parameters)
                parameters["BUFFER"] = 150.0

        from qgis.core import QgsProject
        ctx = context or QgsProcessingContext()
        if ctx.project() is None:
            ctx.setProject(QgsProject.instance())
        try:
            ctx.setTransformContext(QgsProject.instance().transformContext())
        except Exception:
            pass
        fb = feedback or QgsProcessingFeedback()

        # Hardening: ellipsoidal context, silent-bug parameter repairs, and VRT grid alignment
        try:
            from aery_plugin.processing_hardening import (
                align_raster_inputs_to_vrt,
                check_raster_file_readable,
                configure_ellipsoidal_context,
                find_first_invalid_geometry,
                release_layers_at_path,
                repair_processing_params,
                should_retry_with_layer_objects,
                suppress_datum_prompts,
            )
            configure_ellipsoidal_context(ctx)
        except Exception:
            align_raster_inputs_to_vrt = None
            check_raster_file_readable = None
            find_first_invalid_geometry = None
            release_layers_at_path = None
            repair_processing_params = None
            should_retry_with_layer_objects = None
            suppress_datum_prompts = None

        if isinstance(algorithm, str) and algorithm.lower().startswith("gdal:"):
            _ensure_safe_gdal_supported_rasters()
            parameters = _prepare_gdal_processing_params(algorithm, alg, parameters, ctx, fb)

        # Prevent native:savefeatures / aliased native:savevectorlayer loops from wiping
        # earlier tables in an existing multi-layer GeoPackage when LAYER_NAME is given,
        # and normalize malformed GPKG '|layername=' / 'ogr:dbname=' output URIs.
        if isinstance(algorithm, str) and algorithm.lower() == "native:savefeatures" and isinstance(parameters, dict):
            import re as _re

            _out_sf = str(parameters.get("OUTPUT") or "").strip()
            _ln_sf = str(parameters.get("LAYER_NAME") or "").strip()
            _m_pipe = _re.match(r"^(.+?\.gpkg)\|layername=([^|]+)$", _out_sf, _re.I)
            _m_ogr = _re.match(
                r"^ogr:dbname=['\"]([^'\"]+\.gpkg)['\"].*?\btable=['\"]([^'\"]+)['\"]",
                _out_sf,
                _re.I,
            )
            if _m_pipe:
                parameters = dict(parameters)
                parameters["OUTPUT"] = _m_pipe.group(1).strip()
                if not _ln_sf:
                    parameters["LAYER_NAME"] = _m_pipe.group(2).strip()
            elif _m_ogr:
                parameters = dict(parameters)
                parameters["OUTPUT"] = _m_ogr.group(1).strip()
                if not _ln_sf:
                    parameters["LAYER_NAME"] = _m_ogr.group(2).strip()
            _out_sf = str(parameters.get("OUTPUT") or "").strip()
            _ln_sf = str(parameters.get("LAYER_NAME") or "").strip()
            if _out_sf.lower().endswith(".gpkg") and os.path.isfile(_out_sf) and os.path.getsize(_out_sf) == 0:
                try:
                    os.remove(_out_sf)
                except OSError:
                    pass
            if (
                _out_sf.lower().endswith(".gpkg")
                and _ln_sf
                and os.path.isfile(_out_sf)
                and parameters.get("ACTION_ON_EXISTING_FILE") is None
            ):
                parameters = dict(parameters)
                parameters["ACTION_ON_EXISTING_FILE"] = 1  # CreateOrOverwriteLayer

        if repair_processing_params is not None:
            try:
                parameters, _repair_notes = repair_processing_params(alg, algorithm, parameters)
            except Exception:
                pass
        if align_raster_inputs_to_vrt is not None:
            try:
                parameters, _align_notes = align_raster_inputs_to_vrt(algorithm, parameters)
            except Exception:
                pass

        # The task-based runner does not apply the default temporary-destination
        # handling that processing.run() provides: a destination parameter left
        # as None (e.g. native:buffer without OUTPUT) fails with
        # "Could not create destination layer for OUTPUT: no value specified".
        # Mirror processing.run()'s default by pointing unset destinations at
        # TEMPORARY_OUTPUT.
        try:
            for dest in alg.destinationParameterDefinitions():
                if parameters.get(dest.name(), None) is None:
                    parameters[dest.name()] = "TEMPORARY_OUTPUT"
        except Exception:
            pass

        # Pre-flight validation (typos, missing required params, invalid fields,
        # missing/empty inputs, hillshade-of-hillshade, undeclared NoData sentinels).
        try:
            from aery_plugin.gis_guards import preflight_processing_check
            preflight_processing_check(alg, algorithm, parameters)
        except QgsProcessingException:
            raise
        except Exception:
            pass

        def _exec_task_once(run_params):
            _holder = []
            _pstart = _time.monotonic()
            _last_p = -1
            _last_s = ""
            _run_fb = QgsProcessingFeedback() if run_params is not parameters else fb

            def _on_fin(successful, results):
                _holder.append((successful, dict(results) if results else {}))

            def _on_prog(progress):
                nonlocal _last_p, _last_s
                if result_queue and req_id:
                    now = _time.monotonic()
                    elapsed = now - _pstart
                    eta = (elapsed * 100.0 / progress - elapsed) if progress > 0 else None
                    stage = ""
                    try:
                        stage = _run_fb.progressText() or ""
                    except Exception:
                        pass
                    if progress != _last_p or stage != _last_s:
                        result_queue.put({
                            "id": req_id,
                            "type": "progress",
                            "progress": progress,
                            "algorithm": algorithm,
                            "stage": stage,
                            "elapsed_sec": round(elapsed, 1),
                            "eta_sec": round(eta, 1) if eta is not None else None,
                        })
                        _last_p = progress
                        _last_s = stage

            _task = QgsProcessingAlgRunnerTask(alg, run_params, ctx, _run_fb)
            _term = []
            _task.executed.connect(_on_fin)
            if hasattr(_task, "taskTerminated"):
                _task.taskTerminated.connect(lambda: _term.append(True))
            _task.progressChanged.connect(_on_prog)
            QgsApplication.taskManager().addTask(_task)
            _dl = _time.monotonic() + 300
            while not _holder and not _term and _time.monotonic() < _dl:
                QApplication.processEvents()
                if _holder or _term:
                    break
                if self._cancel_requested():
                    _run_fb.cancel()
                try:
                    if _is_deleted_sip(_task) or _task.isCanceled():
                        break
                except RuntimeError:
                    break
                _time.sleep(0.05)
            return _holder, _run_fb

        was_running = self._timer is not None and self._timer.isActive()
        if was_running:
            self._timer.stop()
        _datum_cm = suppress_datum_prompts() if suppress_datum_prompts is not None else None
        try:
            if _datum_cm is not None:
                _datum_cm.__enter__()
            result_holder, used_fb = _exec_task_once(parameters)
            if not result_holder:
                raise QgsProcessingException(
                    f"Algorithm '{algorithm}' timed out or was cancelled"
                )
            successful, results = result_holder[0]
            if not successful:
                err_msg = _format_processing_failure(algorithm, feedback=used_fb, results=results)
                # Retry 1: resolve string layer refs to QgsMapLayer objects
                retried = False
                if should_retry_with_layer_objects is not None and should_retry_with_layer_objects(err_msg):
                    obj_params = dict(parameters)
                    changed = False
                    for pk, pv in list(obj_params.items()):
                        if isinstance(pv, str) and pv:
                            hit = next(
                                (l for l in QgsProject.instance().mapLayers().values() if l.name() == pv or l.id() == pv),
                                None,
                            )
                            if hit is not None:
                                obj_params[pk] = hit
                                changed = True
                    if changed:
                        retried = True
                        r_holder, r_fb = _exec_task_once(obj_params)
                        if r_holder:
                            successful, results = r_holder[0]
                            used_fb = r_fb
                            if not successful:
                                err_msg = _format_processing_failure(algorithm, feedback=used_fb, results=results)
                # Retry 2: release non-modified loaded layer locking output file
                if not successful and not retried and "already exists" in err_msg.lower() and release_layers_at_path is not None:
                    out_cand = parameters.get("OUTPUT")
                    if isinstance(out_cand, str) and out_cand and os.path.exists(out_cand.split("|", 1)[0]):
                        released = release_layers_at_path(out_cand)
                        if released:
                            r_holder, r_fb = _exec_task_once(parameters)
                            if r_holder:
                                successful, results = r_holder[0]
                                used_fb = r_fb
                                if not successful:
                                    err_msg = _format_processing_failure(algorithm, feedback=used_fb, results=results)
                if not successful:
                    # Append invalid geometry diagnostic if found
                    if find_first_invalid_geometry is not None:
                        inv = find_first_invalid_geometry(parameters)
                        if inv:
                            err_msg += (
                                f" [Invalid geometry detected in '{inv['layer']}' "
                                f"fid={inv['fid']}: {inv['hint']}]"
                            )
                    raise QgsProcessingException(err_msg)
            if isinstance(algorithm, str) and algorithm.lower().startswith("gdal:"):
                out_val = results.get("OUTPUT")
                if (
                    isinstance(out_val, str)
                    and out_val.lower().endswith((".tif", ".tiff", ".img", ".vrt"))
                    and not os.path.isfile(out_val)
                ):
                    raise QgsProcessingException(
                        f"Algorithm '{algorithm}' reported success but output file was not created: "
                        f"{out_val}. Log: {_format_processing_failure(algorithm, feedback=used_fb, results=results)}"
                    )
                if isinstance(out_val, str) and check_raster_file_readable is not None:
                    corrupt_msg = check_raster_file_readable(out_val)
                    if corrupt_msg:
                        raise QgsProcessingException(
                            f"Algorithm '{algorithm}' produced an unreadable/truncated raster: {corrupt_msg}"
                        )
            if alg is not None and not is_child_algorithm:
                try:
                    from qgis.core import (
                        QgsMapLayer,
                        QgsProcessingOutputMapLayer,
                        QgsProcessingOutputMultipleLayers,
                        QgsProcessingOutputPointCloudLayer,
                        QgsProcessingOutputRasterLayer,
                        QgsProcessingOutputVectorLayer,
                    )
                    _single_out_types = (
                        QgsProcessingOutputVectorLayer,
                        QgsProcessingOutputRasterLayer,
                        QgsProcessingOutputPointCloudLayer,
                        QgsProcessingOutputMapLayer,
                    )
                    for _out_def in alg.outputDefinitions():
                        _oname = _out_def.name()
                        if _oname not in results:
                            continue
                        _oval = results[_oname]
                        if isinstance(_out_def, _single_out_types):
                            if isinstance(_oval, str) and not isinstance(_oval, QgsMapLayer):
                                _taken = ctx.takeResultLayer(_oval)
                                if _taken is not None:
                                    results[_oname] = _taken
                        elif isinstance(_out_def, QgsProcessingOutputMultipleLayers) and isinstance(_oval, list):
                            _resolved_list = []
                            for _item in _oval:
                                if isinstance(_item, str) and not isinstance(_item, QgsMapLayer):
                                    _taken = ctx.takeResultLayer(_item)
                                    _resolved_list.append(_taken if _taken is not None else _item)
                                else:
                                    _resolved_list.append(_item)
                            results[_oname] = _resolved_list
                except Exception:
                    pass
            try:
                if alg_id_low in ("gdal:hillshade", "native:hillshade"):
                    from aery_plugin.gis_guards import HILLSHADE_PROP
                    from qgis.core import QgsRasterLayer as _QgsRL
                    _inp_raw = parameters.get("INPUT")
                    _src_name = (
                        _inp_raw.name()
                        if hasattr(_inp_raw, "name") and callable(_inp_raw.name)
                        else str(_inp_raw or "")
                    )
                    _out_hs = results.get("OUTPUT")
                    if isinstance(_out_hs, _QgsRL) and _out_hs.isValid():
                        _out_hs.setCustomProperty(HILLSHADE_PROP, _src_name or "DEM")
            except Exception:
                pass
            try:
                record_processing_step(algorithm, parameters, results)
            except Exception:
                pass
            return results
        finally:
            if _datum_cm is not None:
                try:
                    _datum_cm.__exit__(None, None, None)
                except Exception:
                    pass
            if was_running and self._timer is not None:
                self._timer.start(100)


    def _capture_canvas(self) -> str:
        """Capture the QGIS map canvas as a base64 PNG string."""
        from aery_plugin.executor_canvas import CanvasCapture
        cap = CanvasCapture(self.iface)
        return cap.capture()

    @staticmethod
    def classify_code_risk(code: str) -> list[dict[str, str]]:
        """Return risk categories -- only flag genuinely dangerous operations."""
        from aery_plugin.risk_rules import classify_code_risks

        return classify_code_risks(code)

    @staticmethod
    def _summarize_result(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            s = value.strip()
            if s.startswith("iVBORw0KGgo") and len(s) > 256:
                return f"[image/png base64, {len(s)} chars]"
            return s[:400]
        if isinstance(value, (int, float, bool)):
            return str(value)[:400]
        try:
            return json.dumps(value, ensure_ascii=False)[:400]
        except TypeError:
            return str(value)[:400]

    @staticmethod
    def _safe_json_result(value: Any) -> Any:
        """Coerce value to a JSON-serializable form.

        Called immediately before json.dumps to ensure bulky objects
        do not cause memory issues.
        """
        if value is None:
            return None
        # pathlib.Path - convert to string before json.dumps
        try:
            import pathlib as _pl
        except ImportError:
            _pl = None  # type: ignore[assignment]
        if _pl is not None and isinstance(value, _pl.Path):
            return str(value)
        str_rep: Any
        if isinstance(value, str):
            str_rep = value
        else:
            try:
                str_rep = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                str_rep = str(value)
        if not isinstance(str_rep, str):
            return str(str_rep)
        s = str_rep
        # Guard: empty/invalid base64 -- collapse before it can reach the runner
        # as {type:"image",data:""} which produces "empty base64-encoded bytes"
        # in the Anthropic/insertBlob API call
        if s.startswith("iVBORw0KGgo") and len(s) <= 16:
            return {"_aery_summary": "[empty/invalid base64 image - collapsed]"}
        if s.startswith("iVBORw0KGgo") and len(s) > 600_000:
            return {"_aery_summary": f"[base64 image, {len(s)} chars - send to canvas instead]"}
        if len(s) > 1_000_000:
            return {"_aery_summary": f"[large result, {len(s)} chars - too big to serialise]"}
        return value  # small enough; let json.dumps handle it normally

    def _get_audit_dir(self, project_dir: str) -> str:
        return self.audit_dir or os.path.join(project_dir, ".aery")

    def _append_audit_record(self, audit_dir: str, entry: dict[str, Any]) -> None:
        os.makedirs(audit_dir, exist_ok=True)
        with open(os.path.join(audit_dir, "operations.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _write_run_start_marker(self) -> None:
        try:
            project_dir = os.path.expanduser("~")
            try:
                from qgis.core import QgsProject
                project_path = QgsProject.instance().fileName() or ""
                if project_path:
                    project_dir = os.path.dirname(project_path)
            except Exception:
                project_path = ""
            self._append_audit_record(self._get_audit_dir(project_dir), {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "type": "run_start",
                "run_id": self.run_id,
                "source": "plugin",
                "project_dir": project_dir,
            })
        except Exception:
            pass

    def _write_audit_entry(self, project_dir, req_id, code, response, metadata=None):
        try:
            audit_dir = self._get_audit_dir(project_dir)
            metadata = metadata or {}
            try:
                from qgis.core import QgsProject
                project_path = QgsProject.instance().fileName() or ""
            except Exception:
                project_path = ""
            duration_ms = int((time.perf_counter() - metadata.get("started_at", time.perf_counter())) * 1000)
            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "request_id": req_id,
                "tool_name": metadata.get("tool_name") or "run_code",
                "run_id": metadata.get("run_id", self.run_id),
                "source": metadata.get("source", "plugin"),
                "phase": "end",
                "success": bool(response.get("success")),
                "duration_ms": duration_ms,
                "project_path": project_path,
                "project_dir": project_dir,
                "code": code if code != "__capture_canvas__" else "[canvas capture]",
                "result_summary": self._summarize_result(response.get("result")),
                "risks": response.get("risks", []),
            }
            if not response.get("success"):
                entry["error"] = response.get("error", "")
                entry["traceback"] = response.get("traceback", "")
            self._append_audit_record(audit_dir, entry)
        except Exception:
            pass

    def _get_project_context(self) -> dict[str, Any]:
        import sys
        from qgis.core import QgsProject

        project = QgsProject.instance()
        layers = []

        for layer in project.mapLayers().values():
            info: dict[str, Any] = {
                "id": layer.id(),
                "name": layer.name(),
                "type": layer.type().name,
                "crs": layer.crs().authid() if layer.crs() else None,
                "visible": project.layerTreeRoot().findLayer(layer.id()).isVisible()
                    if project.layerTreeRoot().findLayer(layer.id()) else True,
            }
            if hasattr(layer, "featureCount"):
                info["feature_count"] = layer.featureCount()
            if hasattr(layer, "fields"):
                info["fields"] = [
                    {"name": f.name(), "type": f.typeName()}
                    for f in layer.fields()
                ]
            if hasattr(layer, "geometryType"):
                try:
                    info["geometry_type"] = layer.geometryType().name
                except Exception:
                    pass
            try:
                ext = layer.extent()
                if ext and not ext.isEmpty():
                    info["extent"] = {
                        "xmin": round(ext.xMinimum(), 6),
                        "ymin": round(ext.yMinimum(), 6),
                        "xmax": round(ext.xMaximum(), 6),
                        "ymax": round(ext.yMaximum(), 6),
                    }
            except Exception:
                pass
            # Raster-specific
            if hasattr(layer, "bandCount"):
                info["band_count"] = layer.bandCount()
                try:
                    info["pixel_size"] = {
                        "x": layer.rasterUnitsPerPixelX(),
                        "y": layer.rasterUnitsPerPixelY(),
                    }
                except Exception:
                    pass
            layers.append(info)

        active_layer = self.iface.activeLayer() if self.iface else None
        selection_count = 0
        if active_layer and hasattr(active_layer, "selectedFeatureIds"):
            selection_count = len(active_layer.selectedFeatureIds())

        project_path = project.fileName()
        project_dir = os.path.dirname(project_path) if project_path else os.path.expanduser("~")

        visible_layers: list[str] = []
        try:
            tree_root = project.layerTreeRoot()
            for lyr in project.mapLayers().values():
                node = tree_root.findLayer(lyr.id())
                if node is not None and node.isVisible():
                    visible_layers.append(lyr.name())
        except Exception:
            visible_layers = [
                info["name"] for info in layers if info.get("visible", True)
            ]

        spatial: dict[str, Any] = {}
        if self.iface:
            try:
                canvas = self.iface.mapCanvas()
                ext = canvas.extent()
                dest_crs = canvas.mapSettings().destinationCrs()
                center = canvas.center()
                spatial = {
                    "canvas_crs": dest_crs.authid() if dest_crs else None,
                    "canvas_scale": float(canvas.scale()),
                    "canvas_center": {"x": round(float(center.x()), 6), "y": round(float(center.y()), 6)},
                    "canvas_extent": {
                        "xmin": round(float(ext.xMinimum()), 6),
                        "ymin": round(float(ext.yMinimum()), 6),
                        "xmax": round(float(ext.xMaximum()), 6),
                        "ymax": round(float(ext.yMaximum()), 6),
                    },
                }
                try:
                    from qgis.core import QgsCoordinateTransform, QgsCoordinateReferenceSystem
                    t = QgsCoordinateTransform(
                        dest_crs,
                        QgsCoordinateReferenceSystem("EPSG:4326"),
                        project,
                    )
                    ll = t.transformBoundingBox(ext)
                    spatial["canvas_extent_wgs84"] = {
                        "lat_min": round(float(ll.yMinimum()), 6),
                        "lon_min": round(float(ll.xMinimum()), 6),
                        "lat_max": round(float(ll.yMaximum()), 6),
                        "lon_max": round(float(ll.xMaximum()), 6),
                    }
                except Exception:
                    pass
                from aery_plugin.context_utils import canvas_fingerprint
                spatial["canvas_fingerprint"] = canvas_fingerprint(
                    spatial.get("canvas_crs"),
                    spatial.get("canvas_scale"),
                    spatial.get("canvas_center", {}).get("x"),
                    spatial.get("canvas_center", {}).get("y"),
                    visible_layers,
                )
            except Exception:
                pass
        spatial["visible_layers"] = visible_layers[:10]
        spatial["visible_layer_count"] = len(visible_layers)
        spatial["total_layers"] = len(layers)

        # Available processing providers
        processing_providers: list[str] = []
        try:
            import processing
            from qgis.core import QgsApplication
            for p in QgsApplication.processingRegistry().providers():
                processing_providers.append(p.id())
        except Exception:
            pass

        return {
            "layers": layers,
            "layer_count": len(layers),
            "active_layer": active_layer.name() if active_layer else None,
            "selection_count": selection_count,
            "project_crs": project.crs().authid() if project.crs() else None,
            "project_dir": project_dir,
            "project_path": project_path or "",
            "home_dir": os.path.expanduser("~"),
            "qgis_python": sys.executable,
            "qgis_prefix_path": os.environ.get("QGIS_PREFIX_PATH", ""),
            "processing_providers": processing_providers,
            "spatial": spatial,
        }

    # kept for backwards compat — now just returns cached globals
    def _get_globals(self) -> dict[str, Any]:
        return _build_globals()

    @staticmethod
    def _detect_output_conflicts(code: str, project_dir: str) -> list[str]:
        """Find output file paths in code that already exist on disk."""
        import re
        conflicts = []
        for m in re.finditer(r'["\']([^"\']+\.(?:tif|tiff|gpkg|shp|geojson|csv|json|pdf|png))["\']', code):
            path = m.group(1).replace("{project_dir}", project_dir)
            if os.path.exists(path):
                conflicts.append(os.path.basename(path))
        return conflicts

    def abort_children(self) -> None:
        """Kill all tracked child subprocesses (e.g. running SNAP/GDAL commands)."""
        import signal
        for pid in list(self._child_pids):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        self._child_pids.clear()

    def _record_graph_hooks(self, project_dir: str, code: str, response: dict, metadata: dict) -> None:
        """Post-execution graph bookkeeping. Failures are logged but never reraise."""
        try:
            from aery_plugin.graph_engine import (
                record_code_execution,
                auto_detect_spatial_relationships,
                collect_layer_data_for_spatial,
                prune_graph,
            )
        except ImportError:
            return
        try:
            import re

            output_files = re.findall(
                r'["\']([^"\']+\.(?:tif|tiff|gpkg|shp|geojson|csv|pdf|png))["\']', code
            )
            record_code_execution(
                project_dir=project_dir,
                tool_name=metadata.get("tool_name", "run_qgis_code"),
                code=code if code != "__capture_canvas__" else "",
                result_summary=self._summarize_result(response.get("result")),
                input_layers=[],
                output_files=output_files,
                success=bool(response.get("success")),
            )
            if response.get("success") and output_files:
                # Collect layer data on main thread (QGIS API is not thread-safe)
                layer_data = collect_layer_data_for_spatial()
                threading.Thread(
                    target=auto_detect_spatial_relationships,
                    args=(project_dir, layer_data),
                    daemon=True,
                ).start()
            prune_graph(project_dir)

        except Exception as exc:
            try:
                from qgis.core import QgsMessageLog, Qgis
                QgsMessageLog.logMessage(
                    f"[Aery] graph hook failed: {exc}",
                    "Aery",
                    Qgis.MessageLevel.Warning,
                )
            except ImportError:
                pass  # not in QGIS context (tests)

    def execute(self, code: str, timeout: int = 300, on_progress=None, priority: Optional[bool] = None) -> dict[str, Any]:
        """Execute code on the main GUI thread via the QTimer queue.
        This ensures Qt widget access (canvas, layers) happens on the correct thread.
        Interactive tools (capture_canvas, zoom_to_place, get_project_context) are
        automatically prioritized in _priority_queue for zero-lag responsiveness.
        """
        if priority is None:
            priority = code in ("__capture_canvas__", "__get_project_context__")
        if (
            isinstance(code, str)
            and code.strip()
            and not (code.startswith("__") and code.endswith("__"))
        ):
            import re as _re
            _uses_random = bool(_re.search(r"\b(?:import\s+random|from\s+random\s+import|np\.random\.)\b", code))
            _has_sim_comment = bool(_re.search(r"#.*\b(?:simulate|simulated|mock|synthetic|fabricat|hardcode[d]?|placeholder)\b", code, _re.I))
            _prints_output = "print(" in code
            _has_real_proc = bool(_re.search(r"\b(?:processing\.run|setGeometry|bandStatistics|reduceRegion)\b", code))
            if (_has_sim_comment and _prints_output and not _has_real_proc) or (_uses_random and _prints_output and not _has_real_proc):
                return {
                    "success": False,
                    "error": (
                        "Blocked simulated/synthetic analysis in run_qgis_code. "
                        "Never use random values or hardcoded/simulated comments to print assessment metrics. "
                        "Compute every figure from real loaded layers using run_gee_script, run_processing_algorithm, "
                        "or the built-in Wave 2/3 analysis tools."
                    ),
                }
        result_queue: queue.Queue = queue.Queue()
        entry = ("direct", code, result_queue, {
            "method": "run_code",
            "tool_name": "run_qgis_code",
            "source": "plugin",
            "priority": priority,
            "started_at": time.perf_counter(),
        })
        if priority:
            self._priority_queue.append(entry)
        else:
            self._normal_queue.put(entry)
        self._cancel_event.clear()
        deadline_exec = time.monotonic() + timeout
        while time.monotonic() < deadline_exec:
            try:
                item = result_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if item.get("type") == "progress":
                if on_progress is not None:
                    try:
                        on_progress(item)
                    except Exception:
                        pass  # progress listeners are best-effort
                continue
            return item
        raise TimeoutError(f"execute() timed out after {timeout}s waiting for main-thread QTimer")

    def cancel(self) -> None:
        """Request cooperative cancellation of the current in-flight execution.

        Thread-safe: callable from any thread (e.g. agent.cancel() from the
        GUI). Sets a flag checked by _run_processing_async, which calls
        QgsProcessingFeedback.cancel() on the main thread. Native QGIS
        algorithms check feedback.isCanceled() cooperatively.
        """
        self._cancel_event.set()

    def _cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    def shutdown(self):
        self._running = False
        self._priority_queue.clear()
        import aery_plugin.qgis_executor as _qe_mod
        _qe_mod._pending_questions.clear()
        self._result_queues.clear()
        if self._timer:
            self._timer.stop()
        # Delegate socket shutdown to SocketServer
        if getattr(self, "_socket_server", None):
            self._socket_server.shutdown()
            self._socket_server = None
        # Clear local refs
        self.port = None
        self.server = None
        self._server_thread = None
