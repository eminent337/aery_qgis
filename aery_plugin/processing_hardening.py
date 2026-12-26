"""Geoprocessing execution hardening, CRS/ellipsoidal safeguards, and code helpers.

Ports TerraLab AI Agent's deterministic execution-pipeline reliability tricks:
- Ref-counted datum-transform modal dialog suppression (with crash sentinel).
- Automatic WGS84 ellipsoidal context setup when project ellipsoid is unset.
- Silent-bug parameter auto-repairs (ground measure, static enums, gdal_calc
  operator spacing, -tap/resolution conflicts, curved cutlines, GPKG fid).
- Temporary VRT raster grid alignment for gdal:rastercalculator.
- Silent GeoTIFF truncation checks (reads first & last row via GDAL).
- Post-failure bounded invalid-geometry scanner (with NoAttributes).
- Layer-object retry & non-modified locked-file release helpers.
- Forgiving run_qgis_code namespace helpers (`layer()`, `layers()`).
"""

from __future__ import annotations

import ast
import difflib
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Any, Optional

_DATUM_LOCK = threading.Lock()
_DATUM_DEPTH = 0
_DATUM_PREV: Any = None
_DATUM_KEY = "projections/promptWhenMultipleTransformsExist"
_DATUM_SENTINEL = "Aery/datum_prompt_held"


@contextmanager
def suppress_datum_prompts():
    """Temporarily disable QGIS modal 'Select Datum Transformations' popups."""
    global _DATUM_DEPTH, _DATUM_PREV
    settings = None
    entered = False
    try:
        from qgis.core import QgsSettings
        settings = QgsSettings()
        with _DATUM_LOCK:
            if _DATUM_DEPTH == 0:
                _DATUM_PREV = settings.value(_DATUM_KEY, True)
                settings.setValue(_DATUM_SENTINEL, True)
                settings.setValue(_DATUM_KEY, False)
            _DATUM_DEPTH += 1
            entered = True
    except Exception:
        pass
    try:
        yield
    finally:
        if entered and settings is not None:
            try:
                with _DATUM_LOCK:
                    _DATUM_DEPTH = max(0, _DATUM_DEPTH - 1)
                    if _DATUM_DEPTH == 0:
                        settings.setValue(_DATUM_KEY, _DATUM_PREV)
                        settings.remove(_DATUM_SENTINEL)
            except Exception:
                pass


def restore_datum_prompt_after_crash() -> None:
    """Restore datum prompt setting on startup if QGIS crashed mid-run."""
    try:
        from qgis.core import QgsSettings
        settings = QgsSettings()
        if settings.value(_DATUM_SENTINEL, False):
            settings.setValue(_DATUM_KEY, True)
            settings.remove(_DATUM_SENTINEL)
    except Exception:
        pass


@contextmanager
def skip_invalid_geometries():
    """Temporarily skip invalid input geometries during Processing and restore afterwards."""
    cfg_cls = None
    prev_val = None
    entered = False
    try:
        from processing.core.ProcessingConfig import ProcessingConfig
        from qgis.core import QgsFeatureRequest

        cfg_cls = ProcessingConfig
        prev_val = cfg_cls.getSetting(cfg_cls.FILTER_INVALID_GEOMETRIES)
        skip_val = int(QgsFeatureRequest.InvalidGeometryCheck.GeometrySkipInvalid)
        cfg_cls.setSettingValue(cfg_cls.FILTER_INVALID_GEOMETRIES, skip_val)
        entered = True
    except Exception:
        pass
    try:
        yield
    finally:
        if entered and cfg_cls is not None:
            try:
                cfg_cls.setSettingValue(cfg_cls.FILTER_INVALID_GEOMETRIES, prev_val)
            except Exception:
                pass


_NODATA_GUARD_ALGS = {
    "gdal:cliprasterbymasklayer": "NODATA",
    "gdal:cliprasterbyextent": "NODATA",
    "gdal:warpreproject": "NODATA",
    "gdal:translate": "NODATA",
    "gdal:rastercalculator": "NO_DATA",
}


def ensure_raster_nodata_sentinel(
    algorithm_id: str,
    parameters: dict,
) -> tuple[dict, list[str]]:
    """Populate a safe NoData sentinel on GDAL raster algorithms to prevent silent 0-fill."""
    params = dict(parameters or {})
    alg_low = str(algorithm_id or "").strip().lower()
    key = _NODATA_GUARD_ALGS.get(alg_low)
    if not key:
        return params, []
    existing = params.get(key)
    if existing is not None and str(existing).strip() != "":
        try:
            float(existing)
            return params, []
        except (TypeError, ValueError):
            pass

    inp = _resolve_layer(params.get("INPUT") or params.get("INPUT_A"))
    if inp is None or not _is_local_gdal_raster(inp):
        return params, []
    try:
        import math as _math
        from qgis.core import Qgis

        prov = inp.dataProvider()
        if prov is None:
            return params, []
        if prov.sourceHasNoDataValue(1):
            nd = float(prov.sourceNoDataValue(1))
            if _math.isfinite(nd):
                params[key] = nd
                return params, [f"Preserved declared NoData={nd:g} on '{inp.name()}' ({key})."]
        dt = prov.dataType(1)
        signed_types = (
            Qgis.DataType.Int8,
            Qgis.DataType.Int16,
            Qgis.DataType.Int32,
            Qgis.DataType.Float32,
            Qgis.DataType.Float64,
        )
        if dt in signed_types:
            params[key] = -9999.0
            return params, [
                f"Applied NoData sentinel -9999.0 on '{inp.name()}' ({key}) to prevent silent 0-fill."
            ]
    except Exception:
        return params, []
    return params, []


def configure_ellipsoidal_context(ctx) -> bool:
    """Ensure ``QgsProcessingContext`` uses WGS84 when project ellipsoid is empty/NONE."""
    if ctx is None:
        return False
    try:
        from qgis.core import QgsDistanceArea, QgsProject
        proj = QgsProject.instance()
        ellip = str(proj.ellipsoid() or "").strip()
        if ellip and ellip.upper() != "NONE":
            return False
        if hasattr(ctx, "setEllipsoid"):
            ctx.setEllipsoid("WGS84")
        if hasattr(ctx, "distanceArea"):
            da = ctx.distanceArea()
            if da is None:
                da = QgsDistanceArea()
            da.setEllipsoid("EPSG:7030")
            if hasattr(ctx, "setDistanceArea"):
                ctx.setDistanceArea(da)
        return True
    except Exception:
        return False


def _resolve_layer(ref: Any):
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
        hits = proj.mapLayersByName(key)
        if hits:
            return hits[0]
        kl = key.lower()
        return next((l for l in proj.mapLayers().values() if l.name().lower() == kl), None)
    except Exception:
        return None


def _is_local_gdal_raster(layer) -> bool:
    try:
        from qgis.core import QgsRasterLayer
        if not isinstance(layer, QgsRasterLayer):
            return False
        if (layer.providerType() or "").lower() != "gdal":
            return False
        src = str(layer.source() or "").strip().lower()
        return bool(src) and not src.startswith(("/vsi", "http://", "https://", "ftp://"))
    except Exception:
        return False


def _rewrite_c_ternary(formula: str) -> Optional[str]:
    """Rewrite a top-level C-style ``cond ? a : b`` expression to ``where((cond), a, b)``."""
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    q_idx = -1
    c_idx = -1
    nested = 0
    for i, ch in enumerate(formula):
        if escaped:
            escaped = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            if ch == "?":
                if q_idx == -1:
                    q_idx = i
                else:
                    nested += 1
            elif ch == ":" and q_idx != -1:
                if nested == 0:
                    c_idx = i
                    break
                nested -= 1
    if q_idx <= 0 or c_idx <= q_idx + 1 or c_idx >= len(formula) - 1:
        return None
    cond = formula[:q_idx].strip()
    t_expr = formula[q_idx + 1 : c_idx].strip()
    f_expr = formula[c_idx + 1 :].strip()
    if not cond or not t_expr or not f_expr:
        return None
    candidate = f"where(({cond}), {t_expr}, {f_expr})"
    try:
        ast.parse(candidate, mode="eval")
        return candidate
    except Exception:
        return None


def _gdal_calc_formula_repair(formula: str) -> Optional[str]:
    """Repair C-style ternaries and normalize operator spacing for gdal:rastercalculator."""
    if not isinstance(formula, str):
        return None
    if "?" in formula and ":" in formula:
        rewritten = _rewrite_c_ternary(formula)
        if rewritten:
            return rewritten
    if not any(op in formula for op in ("<", ">", "|", "&", "^")):
        return None
    if " " in formula:
        return None
    try:
        tree = ast.parse(formula, mode="eval")
        repaired = ast.unparse(tree)
        if repaired and repaired != formula:
            return repaired
    except Exception:
        # Fallback: insert spaces around comparison/bitwise operators
        repaired = re.sub(r"\s*(<=|>=|!=|==|<|>|\||&|\^)\s*", r" \1 ", formula).strip()
        if repaired != formula:
            return repaired
    return None


def _linearize_curved_cutline(mask_layer) -> Optional[str]:
    """If ``mask_layer`` contains curved polygons, write a segmentized GeoPackage cutline."""
    try:
        from qgis.core import (
            QgsFeature,
            QgsFields,
            QgsGeometry,
            QgsProject,
            QgsVectorFileWriter,
            QgsVectorLayer,
            QgsWkbTypes,
        )
        if not isinstance(mask_layer, QgsVectorLayer):
            return None
        has_curved = False
        for idx, feat in enumerate(mask_layer.getFeatures()):
            if idx >= 500:
                break
            g = feat.geometry()
            if g is None or g.isEmpty():
                continue
            if QgsWkbTypes.isCurvedType(g.wkbType()):
                has_curved = True
                break
        if not has_curved:
            return None

        out_path = os.path.join(tempfile.gettempdir(), f"cutline_{int(time.time() * 1000)}.gpkg")
        tmp_uri = f"MultiPolygon?crs={mask_layer.crs().authid() or 'EPSG:4326'}"
        tmp_lyr = QgsVectorLayer(tmp_uri, "cutline", "memory")
        pr = tmp_lyr.dataProvider()
        new_feats = []
        for feat in mask_layer.getFeatures():
            g = feat.geometry()
            if g is None or g.isEmpty():
                continue
            try:
                if QgsWkbTypes.isCurvedType(g.wkbType()) and g.constGet() is not None:
                    seg = g.constGet().segmentize()
                    g = QgsGeometry(seg)
                g.convertToMultiType()
            except Exception:
                continue
            nf = QgsFeature(QgsFields())
            nf.setGeometry(g)
            new_feats.append(nf)
        if not new_feats:
            return None
        pr.addFeatures(new_feats)
        tmp_lyr.updateExtents()
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = "GPKG"
        opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
        res = QgsVectorFileWriter.writeAsVectorFormatV3(
            tmp_lyr, out_path, QgsProject.instance().transformContext(), opts
        )
        err = res[0] if isinstance(res, tuple) else res
        if err == QgsVectorFileWriter.WriterError.NoError and os.path.isfile(out_path):
            return out_path
    except Exception:
        return None
    return None


def _input_has_non_pk_fid(parameters: dict) -> bool:
    """Return True if any input QgsVectorLayer has a non-PK field named 'fid'."""
    try:
        from qgis.core import QgsVectorLayer
        for val in parameters.values():
            items = val if isinstance(val, (list, tuple)) else [val]
            for item in items:
                lyr = _resolve_layer(item)
                if not isinstance(lyr, QgsVectorLayer):
                    continue
                prov = lyr.dataProvider()
                try:
                    pk_idxs = set(prov.pkAttributeIndexes() or [])
                except Exception:
                    pk_idxs = set()
                for idx, fld in enumerate(lyr.fields()):
                    if fld.name().lower() == "fid" and idx not in pk_idxs:
                        return True
    except Exception:
        pass
    return False


def _pick_safe_fid_name(parameters: dict) -> str:
    existing: set[str] = set()
    try:
        from qgis.core import QgsVectorLayer
        for val in parameters.values():
            items = val if isinstance(val, (list, tuple)) else [val]
            for item in items:
                lyr = _resolve_layer(item)
                if isinstance(lyr, QgsVectorLayer):
                    existing.update(n.lower() for n in lyr.fields().names())
    except Exception:
        pass
    if "fid_gpkg" not in existing:
        return "fid_gpkg"
    n = 1
    while f"fid_gpkg_{n}" in existing:
        n += 1
    return f"fid_gpkg_{n}"


def repair_processing_params(
    alg,
    algorithm_id: str,
    parameters: dict,
) -> tuple[dict, list[str]]:
    """Apply 6 deterministic silent-bug repairs before running a Processing algorithm."""
    params = dict(parameters or {})
    notes: list[str] = []
    alg_id_low = (
        alg.id() if alg is not None and hasattr(alg, "id") and callable(alg.id) else str(algorithm_id or "")
    ).lower()

    # 1) Ground measure repair: force ellipsoidal CALC_METHOD/METHOD=2 on geographic/3857 layers
    if alg_id_low in (
        "qgis:exportaddgeometrycolumns",
        "native:exportaddgeometrycolumns",
        "native:addgeometryattributes",
    ):
        _m_param = "CALC_METHOD"
        try:
            _pnames = {d.name() for d in (alg.parameterDefinitions() if alg is not None else [])}
            if "CALC_METHOD" in _pnames:
                _m_param = "CALC_METHOD"
            elif "METHOD" in _pnames:
                _m_param = "METHOD"
        except Exception:
            pass
        if params.get(_m_param) in (None, ""):
            inp = _resolve_layer(params.get("INPUT"))
            if inp is not None and inp.crs().isValid():
                auth = (inp.crs().authid() or "").upper()
                if inp.crs().isGeographic() or auth == "EPSG:3857":
                    params[_m_param] = 2
                    notes.append(f"Auto-set {_m_param}=2 (ellipsoidal) for CRS {auth or 'geographic'}.")

    # 2) Static enum string repair
    try:
        defs = list(alg.parameterDefinitions()) if alg is not None else []
    except Exception:
        defs = []
    for defn in defs:
        try:
            uses_static = callable(getattr(defn, "usesStaticStrings", None)) and defn.usesStaticStrings()
            if not uses_static:
                continue
            name = defn.name()
            if name not in params or params[name] is None:
                continue
            opts = list(defn.options() or [])
            if not opts:
                continue
            val = params[name]
            if isinstance(val, int) and 0 <= val < len(opts):
                params[name] = opts[val]
                notes.append(f"Converted enum index {val} -> '{opts[val]}' for '{name}'.")
            elif isinstance(val, str) and val not in opts:
                vl = val.casefold()
                hit = next((o for o in opts if str(o).casefold() == vl), None)
                if hit is not None:
                    params[name] = hit
                    notes.append(f"Normalized enum casing '{val}' -> '{hit}' for '{name}'.")
        except Exception:
            continue

    # 2b) Common parameter alias repair for native:joinbynearest (missing INPUT_2)
    if alg_id_low == "native:joinbynearest" and params.get("INPUT_2") in (None, ""):
        for alias_key in ("TARGET", "NEAREST", "INPUT2", "JOIN_LAYER", "HUBS"):
            if params.get(alias_key) not in (None, ""):
                params["INPUT_2"] = params.pop(alias_key)
                notes.append(f"Mapped '{alias_key}' -> 'INPUT_2' for native:joinbynearest.")
                break

    # 3) gdal:rastercalculator formula operator spacing repair
    if alg_id_low == "gdal:rastercalculator" and isinstance(params.get("FORMULA"), str):
        fixed_formula = _gdal_calc_formula_repair(params["FORMULA"])
        if fixed_formula:
            params["FORMULA"] = fixed_formula
            notes.append(f"Normalized gdal:rastercalculator FORMULA spacing -> '{fixed_formula}'.")

    # 4) gdal:cliprasterbymasklayer -tap / KEEP_RESOLUTION conflict repair
    if alg_id_low == "gdal:cliprasterbymasklayer":
        if bool(params.get("SET_RESOLUTION")) and bool(params.get("KEEP_RESOLUTION")):
            params["KEEP_RESOLUTION"] = False
            notes.append("Disabled KEEP_RESOLUTION because SET_RESOLUTION=True.")
        extra = params.get("EXTRA")
        if isinstance(extra, str) and "-tap" in extra.split():
            if bool(params.get("SET_RESOLUTION")) or bool(params.get("TARGET_EXTENT")):
                cleaned = " ".join(tok for tok in extra.split() if tok != "-tap")
                if cleaned != extra:
                    params["EXTRA"] = cleaned
                    notes.append("Removed duplicate '-tap' flag from EXTRA.")

        # 5) Curved cutline linearization for gdalwarp
        msk = _resolve_layer(params.get("MASK"))
        if msk is not None:
            lin_path = _linearize_curved_cutline(msk)
            if lin_path:
                params["MASK"] = lin_path
                notes.append(f"Segmentized curved MASK geometry into linear cutline: {lin_path}")

    # 6) GeoPackage non-PK 'fid' collision protection on native:/qgis: algorithms
    if alg_id_low.startswith(("native:", "qgis:")) and _input_has_non_pk_fid(params):
        try:
            from qgis.core import QgsProcessingOutputLayerDefinition
            dest_names = set()
            for defn in defs:
                try:
                    if getattr(defn, "isDestination", lambda: False)():
                        dest_names.add(defn.name())
                except Exception:
                    continue
            for dname in dest_names:
                val = params.get(dname)
                if not isinstance(val, str):
                    continue
                low_v = val.strip().lower()
                base_part = low_v.split("|", 1)[0]
                if not base_part.endswith(".gpkg"):
                    continue
                safe_fid = _pick_safe_fid_name(params)
                out_def = QgsProcessingOutputLayerDefinition(val)
                opts = dict(out_def.createOptions or {})
                layer_opts = [str(o) for o in (opts.get("layerOptions") or [])]
                if not any(o.upper().startswith("FID=") for o in layer_opts):
                    layer_opts.append(f"FID={safe_fid}")
                opts["layerOptions"] = layer_opts
                out_def.createOptions = opts
                params[dname] = out_def
                notes.append(f"Protected GeoPackage output '{dname}' with FID={safe_fid}.")
        except Exception:
            pass

    return params, notes


def align_raster_inputs_to_vrt(
    algorithm_id: str,
    parameters: dict,
) -> tuple[dict, list[str]]:
    """Align mismatched local GDAL raster inputs to INPUT_A's grid via temporary VRTs."""
    alg_id_low = str(algorithm_id or "").lower()
    if alg_id_low != "gdal:rastercalculator":
        return parameters, []
    params = dict(parameters or {})
    notes: list[str] = []
    input_keys = [f"INPUT_{c}" for c in "ABCDEF"]

    try:
        from osgeo import gdal
        ref_lyr = _resolve_layer(params.get("INPUT_A"))
        if not _is_local_gdal_raster(ref_lyr):
            return params, []
        ref_src = ref_lyr.source()
        ref_ds = gdal.Open(ref_src, gdal.GA_ReadOnly)
        if ref_ds is None:
            return params, []
        ref_w = ref_ds.RasterXSize
        ref_h = ref_ds.RasterYSize
        ref_gt = ref_ds.GetGeoTransform()
        ref_proj = ref_ds.GetProjection()
        ref_ds = None
        if ref_w <= 0 or ref_h <= 0 or not ref_gt:
            return params, []
        xmin = ref_gt[0]
        ymax = ref_gt[3]
        xmax = xmin + ref_gt[1] * ref_w
        ymin = ymax + ref_gt[5] * ref_h
        bounds = (min(xmin, xmax), min(ymin, ymax), max(xmin, xmax), max(ymin, ymax))

        unsigned_types = {gdal.GDT_Byte, gdal.GDT_UInt16, gdal.GDT_UInt32}
        for key in input_keys[1:]:
            val = params.get(key)
            if val is None or val == "":
                continue
            cand = _resolve_layer(val)
            if not _is_local_gdal_raster(cand):
                continue
            c_ds = gdal.Open(cand.source(), gdal.GA_ReadOnly)
            if c_ds is None:
                continue
            c_w, c_h = c_ds.RasterXSize, c_ds.RasterYSize
            c_gt = c_ds.GetGeoTransform()
            c_proj = c_ds.GetProjection()
            c_band = c_ds.GetRasterBand(1)
            c_dt = c_band.DataType
            c_nd = c_band.GetNoDataValue()
            c_ds = None

            same_size = (c_w == ref_w and c_h == ref_h)
            same_crs = (ref_lyr.crs() == cand.crs()) or (c_proj == ref_proj)
            px_diff = (
                abs(abs(c_gt[1]) - abs(ref_gt[1])) / max(abs(ref_gt[1]), 1e-12)
                if ref_gt[1] != 0 else 0.0
            )
            origin_diff = (
                abs(c_gt[0] - ref_gt[0]) > abs(ref_gt[1]) * 0.01
                or abs(c_gt[3] - ref_gt[3]) > abs(ref_gt[5]) * 0.01
            )
            if same_size and same_crs and px_diff <= 0.01 and not origin_diff:
                continue

            vrt_path = os.path.join(
                tempfile.gettempdir(),
                f"aery_align_{key}_{int(time.time() * 1000)}.vrt",
            )
            warp_kwargs: dict[str, Any] = {
                "format": "VRT",
                "outputBounds": bounds,
                "width": ref_w,
                "height": ref_h,
                "dstSRS": ref_lyr.crs().toWkt() or ref_proj,
            }
            if c_nd is None and c_dt in unsigned_types:
                warp_kwargs["outputType"] = gdal.GDT_Float32
                warp_kwargs["dstNodata"] = -9999.0
            elif c_nd is not None:
                warp_kwargs["srcNodata"] = c_nd
                warp_kwargs["dstNodata"] = c_nd
            wds = gdal.Warp(vrt_path, cand.source(), **warp_kwargs)
            if wds is not None:
                wds = None
                params[key] = vrt_path
                notes.append(f"Aligned {key} ('{cand.name()}') to INPUT_A grid via {vrt_path}.")
    except Exception:
        return parameters, []
    return params, notes


def check_raster_file_readable(path: str) -> Optional[str]:
    """Verify a GeoTIFF is readable by reading band 1 row 0 and last band last row."""
    if not path or not isinstance(path, str):
        return None
    if not path.lower().endswith((".tif", ".tiff")):
        return None
    if not os.path.isfile(path):
        return f"Output raster file does not exist: {path}"
    if os.path.getsize(path) == 0:
        return f"Output raster file is empty (0 bytes): {path}"
    try:
        from osgeo import gdal
        ds = gdal.Open(path, gdal.GA_ReadOnly)
        if ds is None:
            return f"GDAL could not open output raster: {path}"
        xsize = ds.RasterXSize
        ysize = ds.RasterYSize
        nbands = ds.RasterCount
        if xsize <= 0 or ysize <= 0 or nbands <= 0:
            ds = None
            return f"Output raster has invalid dimensions ({xsize}x{ysize}, {nbands} bands): {path}"
        b1 = ds.GetRasterBand(1)
        first_row = b1.ReadRaster(0, 0, xsize, 1)
        blast = ds.GetRasterBand(nbands)
        last_row = blast.ReadRaster(0, ysize - 1, xsize, 1)
        ds = None
        if first_row is None or last_row is None:
            return f"Output raster appears truncated/unreadable (row read failed): {path}"
    except Exception as exc:
        return f"Output raster readability check failed ({path}): {exc}"
    return None


def find_first_invalid_geometry(
    parameters: dict,
    limit: int = 50000,
    timeout_s: float = 2.0,
) -> Optional[dict[str, Any]]:
    """Bounded post-failure scan for the first invalid geometry on local vector inputs."""
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    try:
        from qgis.core import QgsFeatureRequest, QgsVectorLayer
        for key in ("INPUT", "OVERLAY", "MASK", "INPUT_LAYER"):
            if key not in (parameters or {}):
                continue
            lyr = _resolve_layer(parameters[key])
            if not isinstance(lyr, QgsVectorLayer):
                continue
            if (lyr.providerType() or "").lower() in ("wfs", "oapif", "arcgisfeatureserver"):
                continue
            req = QgsFeatureRequest().setNoAttributes()
            for idx, feat in enumerate(lyr.getFeatures(req)):
                if idx >= limit or time.monotonic() >= deadline:
                    return None
                geom = feat.geometry()
                if geom is None or geom.isNull() or geom.isEmpty():
                    continue
                try:
                    if not geom.isGeosValid():
                        return {
                            "layer": lyr.name(),
                            "fid": int(feat.id()),
                            "hint": "Run native:fixgeometries before retrying.",
                        }
                except Exception:
                    continue
    except Exception:
        return None
    return None


def should_retry_with_layer_objects(err_msg: str) -> bool:
    """Return True when Processing failed to resolve a string layer reference."""
    low = str(err_msg or "").lower()
    return "could not load source layer for" in low and "not found" in low


def release_layers_at_path(path: str) -> list[str]:
    """Temporarily remove non-modified project layers holding ``path`` so overwrite succeeds."""
    released: list[str] = []
    if not path or not isinstance(path, str):
        return released
    try:
        from qgis.core import QgsProject
        target = os.path.normcase(os.path.abspath(path.split("|", 1)[0]))
        proj = QgsProject.instance()
        for lyr in list(proj.mapLayers().values()):
            src = str(lyr.source() or "").split("|", 1)[0].strip()
            if not src or src.lower().startswith(("/vsi", "http://", "https://", "memory:")):
                continue
            if os.path.normcase(os.path.abspath(src)) != target:
                continue
            try:
                if hasattr(lyr, "isModified") and lyr.isModified():
                    continue
            except Exception:
                pass
            released.append(lyr.name())
            proj.removeMapLayer(lyr.id())
    except Exception:
        pass
    return released


def _normalize_loose_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").casefold())


def make_code_helpers() -> dict[str, Any]:
    """Return forgiving ``layer()`` and ``layers()`` helpers for ``run_qgis_code``."""

    def _layers():
        from qgis.core import QgsProject
        return list(QgsProject.instance().mapLayers().values())

    def _layer(name_or_id: str):
        from qgis.core import QgsProject
        proj = QgsProject.instance()
        q = str(name_or_id or "").strip()
        if not q:
            raise KeyError("Layer name or ID cannot be empty.")
        lyr = proj.mapLayer(q)
        if lyr is not None:
            return lyr
        exact = proj.mapLayersByName(q)
        if exact:
            return exact[0]
        all_lyrs = list(proj.mapLayers().values())
        ql = q.casefold()
        ci_hit = next((l for l in all_lyrs if l.name().casefold() == ql), None)
        if ci_hit is not None:
            return ci_hit
        qn = _normalize_loose_name(q)
        if qn:
            loose_hit = next(
                (l for l in all_lyrs if _normalize_loose_name(l.name()) == qn),
                None,
            )
            if loose_hit is not None:
                return loose_hit
        names = [l.name() for l in all_lyrs]
        closest = difflib.get_close_matches(q, names, n=5, cutoff=0.35)
        hint = f" Closest: {closest}" if closest else f" Available: {names[:8]}"
        raise KeyError(f"Layer '{q}' not found.{hint}")

    return {"layer": _layer, "layers": _layers}
