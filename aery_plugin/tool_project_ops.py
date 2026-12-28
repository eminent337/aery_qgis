"""Project hygiene, verification, persistence, checkpoints, packaging, plugins, and open-data search.

Provides Wave 2 Tools 1 & 2:
- `project_hygiene(action, ...)`: verify_run, diagnose, make_layers_permanent,
  checkpoint_save, checkpoint_undo, package_project, repair_paths, list_plugins,
  trigger_plugin_action.
- `search_open_data(query, portal='auto', ...)`: zero-account live search across
  HDX (CKAN), OpenDataSoft, CKAN, Socrata, and ArcGIS Hub.
"""

from __future__ import annotations

import configparser
import datetime as _dt
import json
import os
import re
import shutil
import tempfile
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

_USER_AGENT = "AeryQGIS/2.0 (desktop geospatial assistant)"


def _checkpoint_root() -> str:
    from qgis.core import QgsProject
    pf = QgsProject.instance().fileName()
    if pf:
        root = os.path.join(os.path.dirname(pf), ".aery_checkpoints")
    else:
        root = os.path.join(tempfile.gettempdir(), "aery_checkpoints")
    os.makedirs(root, exist_ok=True)
    return root


def _safe_table_name(name: str, fallback: str = "layer") -> str:
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", str(name or "").strip()).strip("_").lower()
    if not slug:
        slug = fallback
    if slug[0].isdigit():
        slug = f"l_{slug}"
    return slug[:60]


def _default_data_gpkg() -> str:
    from qgis.core import QgsProject
    pf = QgsProject.instance().fileName()
    if pf:
        stem = os.path.splitext(os.path.basename(pf))[0]
        return os.path.join(os.path.dirname(pf), f"{stem}_data.gpkg")
    return os.path.join(tempfile.gettempdir(), "aery_permanent_data.gpkg")


def _export_vector_to_gpkg(layer, gpkg_path: str, table_name: str, append: bool = True) -> str:
    from qgis.core import QgsProject, QgsVectorFileWriter

    os.makedirs(os.path.dirname(os.path.abspath(gpkg_path)), exist_ok=True)
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = "GPKG"
    opts.fileEncoding = "UTF-8"
    opts.layerName = table_name
    if append and os.path.isfile(gpkg_path):
        opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
    else:
        opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
    keep_idx = [i for i, f in enumerate(layer.fields()) if f.name().lower() != "fid"]
    if len(keep_idx) < len(layer.fields()):
        opts.attributes = keep_idx
    res = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, gpkg_path, QgsProject.instance().transformContext(), opts
    )
    err = res[0] if isinstance(res, tuple) else res
    if err != QgsVectorFileWriter.WriterError.NoError:
        msg = res[1] if isinstance(res, tuple) and len(res) > 1 else err
        raise RuntimeError(f"Failed exporting '{layer.name()}' to '{gpkg_path}': {msg}")
    return f"{gpkg_path}|layername={table_name}"


def _verify_run() -> dict[str, Any]:
    from qgis.core import Qgis, QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.gis_guards import layer_cover_report

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []

    for lyr in proj.mapLayers().values():
        entry: dict[str, Any] = {
            "id": lyr.id(),
            "name": lyr.name(),
            "crs": lyr.crs().authid() if lyr.crs() and lyr.crs().isValid() else "",
            "provider": lyr.providerType(),
        }
        node = root.findLayer(lyr.id()) if root is not None else None
        entry["visible"] = bool(node is None or node.isVisible())

        # Local file existence check
        src = str(lyr.source() or "").split("|", 1)[0].strip()
        low = src.lower()
        if (
            (lyr.providerType() or "").lower() in ("ogr", "gdal")
            and src
            and not low.startswith(("/vsi", "http://", "https://", "memory:", "dbname=", "postgres"))
            and not os.path.exists(src)
        ):
            entry["missing_file"] = src
            warnings.append(f"Layer '{lyr.name()}' missing backing file: {src}")

        if isinstance(lyr, QgsVectorLayer):
            try:
                cnt = int(lyr.featureCount())
            except Exception:
                cnt = -1
            entry["type"] = "vector"
            entry["features"] = cnt
            entry["empty"] = (cnt == 0)
            if cnt == 0:
                warnings.append(f"Layer '{lyr.name()}' has 0 features.")
            if cnt > 0 and (lyr.providerType() or "").lower() not in ("wfs", "oapif", "arcgisfeatureserver"):
                inv = 0
                sampled = 0
                for idx, feat in enumerate(lyr.getFeatures()):
                    if idx >= 50:
                        break
                    sampled += 1
                    g = feat.geometry()
                    if g is None or g.isEmpty():
                        continue
                    try:
                        if not g.isGeosValid():
                            inv += 1
                    except Exception:
                        pass
                entry["invalid_geometries"] = inv
                if inv > 0:
                    warnings.append(f"Layer '{lyr.name()}' has {inv}/{sampled} invalid geometries.")
        elif isinstance(lyr, QgsRasterLayer):
            entry["type"] = "raster"
            if (
                (lyr.providerType() or "").lower() == "gdal"
                and not low.startswith(("/vsi", "http://", "https://"))
            ):
                try:
                    stat_enum = getattr(Qgis, "RasterBandStatistic", None)
                    flag = stat_enum.Min | stat_enum.Max if stat_enum is not None else 0x04 | 0x08
                    st = lyr.dataProvider().bandStatistics(1, flag, lyr.extent(), 100000)
                    if st.minimumValue > st.maximumValue:
                        entry["all_nodata"] = True
                        warnings.append(f"Raster '{lyr.name()}' appears to contain only NoData pixels.")
                except Exception:
                    pass

        if entry["visible"] and root is not None:
            cov = layer_cover_report(lyr, root=root)
            if cov.get("hidden_by"):
                entry["hidden_by"] = cov["hidden_by"]
                warnings.append(
                    f"Layer '{lyr.name()}' is covered by opaque '{cov['hidden_by']}' — "
                    f"make '{cov['hidden_by']}' translucent (set_layer_style opacity=0.45..0.65 "
                    "or blend_mode='multiply') or reorder; do NOT hide requested analysis/GEE/Hillshade layers."
                )

        entries.append(entry)

    return {
        "verdict": "warning" if warnings else "ok",
        "project_crs": proj.crs().authid() if proj.crs() and proj.crs().isValid() else "",
        "ellipsoid": str(proj.ellipsoid() or ""),
        "layer_count": len(entries),
        "warnings": warnings,
        "layers": entries,
    }


def grade_run_outcome(
    verify_result: Optional[dict[str, Any]],
    visual_defects: Optional[list[str]] = None,
    ungrounded_numbers: Optional[list[str]] = None,
    tool_errors: int = 0,
    mutated: bool = False,
) -> dict[str, Any]:
    """Grade a finished run honestly into 'complete', 'partial', or 'attention'.

    Separates critical/gap issues (always shown on the HUD card) from routine
    verification metadata (tucked into a collapsible Details drawer).
    """
    vr = verify_result if isinstance(verify_result, dict) else {}
    layers = vr.get("layers") if isinstance(vr.get("layers"), list) else []
    layer_count = int(vr.get("layer_count") if vr.get("layer_count") is not None else len(layers))
    project_crs = str(vr.get("project_crs") or "")

    critical = False
    gap = False
    issues: list[str] = []
    seen: set[str] = set()

    def _add(msg: str) -> None:
        clean = str(msg or "").strip()
        if clean and clean not in seen and len(issues) < 8:
            seen.add(clean)
            issues.append(clean)

    for defect in visual_defects or []:
        if str(defect or "").strip():
            critical = True
            _add(str(defect))

    for entry in layers:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "layer")
        if entry.get("missing_file"):
            critical = True
            _add(f"Layer '{name}' is missing its backing file: {entry['missing_file']}")
        if entry.get("all_nodata"):
            critical = True
            _add(f"Raster '{name}' contains only NoData pixels.")
        if entry.get("visible") and entry.get("empty"):
            critical = True
            _add(f"Visible layer '{name}' has 0 features.")

    for w in vr.get("warnings") or []:
        if str(w or "").strip():
            gap = True
            _add(str(w))

    if ungrounded_numbers:
        gap = True
        nums = ", ".join(str(n) for n in list(ungrounded_numbers)[:5])
        _add(f"Unverified figure(s) not seen in tool outputs: {nums}")

    if critical:
        grade = "attention"
        label = "Needs attention"
    elif gap:
        grade = "partial"
        label = "Completed with gaps"
    else:
        grade = "complete"
        label = "Verified complete"

    details: list[str] = [f"{layer_count} layer(s) in project"]
    if project_crs:
        details.append(f"Project CRS: {project_crs}")
    if int(tool_errors or 0) > 0:
        details.append(f"Self-corrected {int(tool_errors)} tool error(s)")

    return {
        "grade": grade,
        "label": label,
        "issues": issues,
        "details": details,
        "layer_count": layer_count,
        "project_crs": project_crs,
    }


def build_pre_layout_crosscheck(
    user_request: str = "",
    active_plan: str = "",
    notes: str = "",
    tools_used: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Project-agnostic pre-layout cross-check comparing live QGIS state, deliverables, and notes to the request/plan."""
    import re
    import sqlite3

    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    from aery_plugin.context_utils import (
        _compact_style_summary,
        compute_layer_ground_metrics,
    )
    from aery_plugin.executor_canvas import (
        _detect_partial_raster_coverage,
        _detect_stroke_color_collisions,
    )
    from aery_plugin.layout_engine import audit_layout_notes_numbers

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    all_layers = list(proj.mapLayers().values())
    proj_file = proj.fileName() or ""
    project_dir = os.path.dirname(os.path.abspath(proj_file)) if proj_file else ""

    def _is_vis(lyr) -> bool:
        if root is None:
            return True
        node = root.findLayer(lyr.id())
        return node is None or bool(node.isVisible())

    vis_layers = [l for l in all_layers if l is not None and l.isValid() and _is_vis(l)]
    vr = _verify_run()

    issues: list[str] = []
    seen_issues: set[str] = set()

    def _add_issue(msg: str) -> None:
        clean = str(msg or "").strip()
        if clean and clean not in seen_issues and len(issues) < 12:
            seen_issues.add(clean)
            issues.append(clean)

    # 1) Universal live layer inventory (visible + hidden)
    visible_layers_info: list[dict[str, Any]] = []
    hidden_layers_info: list[dict[str, Any]] = []
    verified_metrics: list[dict[str, Any]] = []
    vis_vec_crs: set[str] = set()
    any_vis_vec_labeled = False

    for lyr in all_layers:
        if lyr is None or not lyr.isValid():
            continue
        is_v = _is_vis(lyr)
        crs_auth = lyr.crs().authid() if lyr.crs() is not None and lyr.crs().isValid() else ""
        try:
            op = round(float(lyr.opacity()), 2)
        except Exception:
            op = 1.0
        entry: dict[str, Any] = {
            "name": lyr.name(),
            "crs": crs_auth,
            "opacity": op,
            "style": _compact_style_summary(lyr),
        }
        if isinstance(lyr, QgsVectorLayer):
            gname = lyr.geometryType().name if hasattr(lyr.geometryType(), "name") else str(lyr.geometryType())
            entry["kind"] = f"vector/{gname}"
            entry["feature_count"] = int(lyr.featureCount())
            try:
                lbl_on = bool(lyr.labelsEnabled())
            except Exception:
                lbl_on = False
            entry["labels_enabled"] = lbl_on
            if is_v:
                if crs_auth:
                    vis_vec_crs.add(crs_auth.upper())
                if lbl_on:
                    any_vis_vec_labeled = True
                gm = compute_layer_ground_metrics(lyr)
                if gm:
                    gm["labels_enabled"] = lbl_on
                    if "area_km2" in gm:
                        entry["area_km2"] = gm["area_km2"]
                    if "length_km" in gm:
                        entry["length_km"] = gm["length_km"]
                    verified_metrics.append(gm)
        elif isinstance(lyr, QgsRasterLayer):
            entry["kind"] = "raster"
        else:
            entry["kind"] = "layer"

        if is_v:
            visible_layers_info.append(entry)
        else:
            hidden_layers_info.append(entry)

    # 2) Universal GIS defect checks (work on any GIS domain)
    for entry in vr.get("layers") or []:
        if entry.get("visible") and entry.get("kind") == "vector" and entry.get("features") == 0:
            _add_issue(f"Visible layer '{entry.get('name')}' has 0 features.")
        if entry.get("visible") and entry.get("all_nodata"):
            _add_issue(f"Visible raster '{entry.get('name')}' contains only NoData pixels.")

    for w in vr.get("warnings") or []:
        _add_issue(w)

    vis_name_counts: dict[str, tuple[str, int]] = {}
    for vl in vis_layers:
        vname = str(vl.name() or "").strip()
        if not vname:
            continue
        key = vname.lower()
        if key in vis_name_counts:
            orig, cnt = vis_name_counts[key]
            vis_name_counts[key] = (orig, cnt + 1)
        else:
            vis_name_counts[key] = (vname, 1)
    for orig_name, cnt in vis_name_counts.values():
        if cnt >= 2:
            _add_issue(
                f"Duplicate visible layer '{orig_name}' ({cnt} copies loaded) — "
                "remove the stale/duplicate copy so the legend and map render cleanly."
            )

    try:
        for hit in _detect_partial_raster_coverage(vis_layers, proj.crs()):
            _add_issue(hit.get("warning", ""))
    except Exception:
        pass

    try:
        for cw in _detect_stroke_color_collisions(vis_layers):
            _add_issue(cw)
    except Exception:
        pass

    if str(notes or "").strip():
        try:
            for nw in audit_layout_notes_numbers(notes, vis_layers):
                _add_issue(nw)
        except Exception:
            pass

    # 3) Dynamic checks parsed directly from the user request & active plan (zero hardcoding)
    req_text = f"{user_request or ''}\n{active_plan or ''}"
    req_low = req_text.lower()

    deliverables_checked: list[dict[str, Any]] = []
    if project_dir and req_text.strip():
        file_refs = re.findall(
            r"\b([A-Za-z0-9_.-]+\.(?:gpkg|model3|csv|geojson|html|tif|tiff|zip))\b",
            req_text,
            flags=re.IGNORECASE,
        )
        dir_refs = re.findall(
            r"\b([A-Za-z0-9_-]+(?:webmap|map_web|outputs?)/)",
            req_text,
            flags=re.IGNORECASE,
        )
        seen_refs: set[str] = set()
        for ref in file_refs + dir_refs:
            key = ref.lower()
            if key in seen_refs:
                continue
            seen_refs.add(key)
            cand_root = os.path.join(project_dir, ref.rstrip("/"))
            cand_out = os.path.join(project_dir, "outputs", ref.rstrip("/"))
            found = cand_root if os.path.exists(cand_root) else (cand_out if os.path.exists(cand_out) else "")
            d_entry: dict[str, Any] = {"target": ref, "exists": bool(found)}
            if found and ref.lower().endswith(".gpkg") and os.path.isfile(found):
                tables: list[dict[str, Any]] = []
                try:
                    con = sqlite3.connect(f"file:{found}?mode=ro", uri=True)
                    cur = con.cursor()
                    for (tname,) in cur.execute("SELECT table_name FROM gpkg_contents").fetchall():
                        try:
                            cnt = int(cur.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0])
                        except Exception:
                            cnt = -1
                        tables.append({"name": tname, "features": cnt})
                    con.close()
                except Exception:
                    pass
                d_entry["tables"] = tables
            elif not found:
                _add_issue(f"Requested deliverable '{ref}' does not exist yet in '{project_dir}'.")
            deliverables_checked.append(d_entry)
            if len(deliverables_checked) >= 10:
                break

    if req_text.strip() and visible_layers_info:
        epsg_hits = sorted({m.upper() for m in re.findall(r"\bEPSG:\d{4,6}\b", req_text, flags=re.IGNORECASE)})
        target_proj_crs = [c for c in epsg_hits if c not in ("EPSG:4326", "EPSG:3857")]
        if target_proj_crs and vis_vec_crs:
            for code in target_proj_crs:
                if code not in vis_vec_crs:
                    _add_issue(
                        f"Requested metric/projected CRS '{code}' is not used by any visible vector layer "
                        f"(current visible vector CRSs: {sorted(vis_vec_crs)})."
                    )

        if "label" in req_low and any(e.get("kind", "").startswith("vector/") for e in visible_layers_info):
            if not any_vis_vec_labeled:
                _add_issue("Labels were requested, but no visible vector layer currently has labels enabled.")

    if tools_used is not None and req_low:
        _used = {str(t).strip().lower() for t in tools_used if str(t).strip()}
        _coverage_rules = [
            (
                ("ndvi", "ndbi", "lulc", "land cover", "surface temperature", "lst", "sentinel", "landsat", "dynamic world"),
                ("run_gee_script", "evaluate_gee_expression"),
                "Brief asks for satellite/LULC/LST analysis, but no GEE tool (run_gee_script) was executed yet — run it or remove uncomputed EO claims.",
            ),
            (
                ("hotspot", "hot spot", "getis", "gi*", "moran"),
                ("analyze_spatial_stats",),
                "Brief asks for hotspot/clustering statistics, but analyze_spatial_stats was not executed yet.",
            ),
            (
                ("accessibility", "travel time", "isochrone", "service area"),
                ("analyze_network_access",),
                "Brief asks for accessibility/travel-time analysis, but analyze_network_access was not executed yet.",
            ),
        ]
        for _kws, _expected_tools, _msg in _coverage_rules:
            if any(_kw in req_low for _kw in _kws) and not (_used & set(_expected_tools)):
                _add_issue(_msg)

    return {
        "status": "issues_found" if issues else "ready",
        "issues": issues,
        "visible_layers": visible_layers_info[:15],
        "hidden_layers": hidden_layers_info[:15],
        "deliverables": deliverables_checked[:10],
        "verified_metrics": verified_metrics[:12],
        "warnings": list(vr.get("warnings") or [])[:8],
    }


def _diagnose() -> dict[str, Any]:
    from qgis.core import Qgis, QgsProject, QgsRasterLayer, QgsVectorLayer

    proj = QgsProject.instance()
    report: list[dict[str, Any]] = []
    for lyr in proj.mapLayers().values():
        prov_type = (lyr.providerType() or "").lower()
        src_low = str(lyr.source() or "").lower()
        is_remote = prov_type in ("wms", "wmts", "wcs", "wfs", "oapif", "arcgisfeatureserver") or src_low.startswith(("/vsi", "http://", "https://"))
        row: dict[str, Any] = {
            "name": lyr.name(),
            "provider": prov_type,
            "remote": is_remote,
            "is_memory": prov_type == "memory",
            "crs": lyr.crs().authid() if lyr.crs() and lyr.crs().isValid() else "",
            "scale_based_visibility": bool(lyr.hasScaleBasedVisibility()),
        }
        if isinstance(lyr, QgsVectorLayer):
            row["type"] = "vector"
            try:
                sp_idx = lyr.dataProvider().hasSpatialIndex()
                present_enum = getattr(Qgis.SpatialIndexPresence, "Present", None)
                row["has_spatial_index"] = (sp_idx == present_enum) if present_enum is not None else bool(sp_idx)
            except Exception:
                row["has_spatial_index"] = False
            try:
                row["features"] = int(lyr.featureCount()) if not is_remote else -1
            except Exception:
                row["features"] = -1
        elif isinstance(lyr, QgsRasterLayer):
            row["type"] = "raster"
            row["pixels"] = f"{lyr.width()}x{lyr.height()}"
            try:
                row["has_pyramids"] = bool(lyr.dataProvider().hasPyramids())
            except Exception:
                row["has_pyramids"] = False
        report.append(row)
    return {"layer_count": len(report), "layers": report}


def _is_on_gui_thread() -> bool:
    try:
        from PyQt6.QtCore import QCoreApplication, QThread
        app = QCoreApplication.instance()
        if app is not None:
            return QThread.currentThread() == app.thread()
    except Exception:
        pass
    return True


def _make_layers_permanent(output_gpkg: str = "", layer_names: Optional[list[str]] = None) -> dict[str, Any]:
    if not _is_on_gui_thread():
        return {"success": False, "count": 0, "error": "_make_layers_permanent must run on the QGIS main thread."}
    from qgis.core import QgsProject, QgsVectorLayer

    proj = QgsProject.instance()
    gpkg = str(output_gpkg or "").strip() or _default_data_gpkg()
    want = {str(n).strip().lower() for n in (layer_names or []) if str(n).strip()}

    targets = []
    for lyr in proj.mapLayers().values():
        if not isinstance(lyr, QgsVectorLayer):
            continue
        if want:
            if lyr.name().lower() in want or lyr.id().lower() in want:
                targets.append(lyr)
        elif (lyr.providerType() or "").lower() == "memory":
            targets.append(lyr)

    if not targets:
        return {"success": True, "gpkg": gpkg, "persisted": [], "message": "No memory/target vector layers to persist."}

    persisted: list[dict[str, str]] = []
    used_tables: set[str] = set()
    for lyr in targets:
        base_tbl = _safe_table_name(lyr.name())
        tbl = base_tbl
        idx = 1
        while tbl in used_tables:
            idx += 1
            tbl = f"{base_tbl}_{idx}"
        used_tables.add(tbl)

        qml_tmp = os.path.join(tempfile.gettempdir(), f"aery_style_{tbl}.qml")
        had_qml = False
        try:
            _, ok_s = lyr.saveNamedStyle(qml_tmp)
            had_qml = os.path.isfile(qml_tmp)
        except Exception:
            had_qml = False

        ds_uri = _export_vector_to_gpkg(lyr, gpkg, tbl, append=True)
        lyr.setDataSource(ds_uri, lyr.name(), "ogr")
        if had_qml:
            try:
                lyr.loadNamedStyle(qml_tmp)
                lyr.triggerRepaint()
            except Exception:
                pass
            try:
                os.remove(qml_tmp)
            except OSError:
                pass
        persisted.append({"name": lyr.name(), "table": tbl, "source": ds_uri})

    return {"success": True, "gpkg": gpkg, "persisted": persisted, "count": len(persisted)}


def _checkpoint_save(label: str = "") -> dict[str, Any]:
    if not _is_on_gui_thread():
        return {"success": False, "error": "_checkpoint_save must run on the QGIS main thread."}
    from qgis.core import QgsProject, QgsVectorLayer

    proj = QgsProject.instance()
    root = _checkpoint_root()
    cid = _dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    cdir = os.path.join(root, cid)
    os.makedirs(cdir, exist_ok=True)
    styles_dir = os.path.join(cdir, "styles")
    os.makedirs(styles_dir, exist_ok=True)

    # Back up memory layers into memory.gpkg
    mem_gpkg = os.path.join(cdir, "memory.gpkg")
    mem_entries: list[dict[str, str]] = []
    for lyr in proj.mapLayers().values():
        if isinstance(lyr, QgsVectorLayer) and (lyr.providerType() or "").lower() == "memory":
            tbl = _safe_table_name(lyr.name())
            _export_vector_to_gpkg(lyr, mem_gpkg, tbl, append=True)
            mem_entries.append({"id": lyr.id(), "name": lyr.name(), "table": tbl})
        qml_path = os.path.join(styles_dir, f"{_safe_table_name(lyr.id(), 's')}.qml")
        try:
            lyr.saveNamedStyle(qml_path)
        except Exception:
            pass

    # Write project XML copy without altering project.fileName(), dirty state, or firing projectSaved signals
    orig_file = proj.fileName()
    was_dirty = bool(proj.isDirty())
    proj_copy = os.path.join(cdir, "project.qgz")
    prev_blocked = proj.blockSignals(True)
    try:
        proj.write(proj_copy)
        proj.setFileName(orig_file)
        proj.setDirty(was_dirty)
    finally:
        proj.blockSignals(prev_blocked)

    manifest = {
        "id": cid,
        "label": str(label or "").strip() or cid,
        "created_at": _dt.datetime.now().isoformat(),
        "orig_file": orig_file,
        "layer_count": len(proj.mapLayers()),
        "memory_layers": mem_entries,
    }
    with open(os.path.join(cdir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return {"success": True, **manifest, "path": cdir}


def _checkpoint_undo(checkpoint_id: str = "") -> dict[str, Any]:
    from qgis.core import QgsProject, QgsVectorLayer

    root = _checkpoint_root()
    candidates = sorted(
        d for d in os.listdir(root)
        if os.path.isdir(os.path.join(root, d)) and os.path.isfile(os.path.join(root, d, "manifest.json"))
    )
    if not candidates:
        raise ValueError("No saved checkpoints available.")
    cid = str(checkpoint_id or "").strip() or candidates[-1]
    cdir = os.path.join(root, cid)
    manifest_path = os.path.join(cdir, "manifest.json")
    if not os.path.isfile(manifest_path):
        raise ValueError(f"Checkpoint '{cid}' not found. Available: {candidates[-5:]}")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)

    proj = QgsProject.instance()
    proj_copy = os.path.join(cdir, "project.qgz")
    if not os.path.isfile(proj_copy):
        raise FileNotFoundError(f"Checkpoint project file missing: {proj_copy}")
    proj.read(proj_copy)
    proj.setFileName(manifest.get("orig_file") or "")

    # Restore memory layers from memory.gpkg snapshot
    mem_gpkg = os.path.join(cdir, "memory.gpkg")
    if os.path.isfile(mem_gpkg):
        for entry in manifest.get("memory_layers") or []:
            lyr = proj.mapLayer(entry["id"]) or next(iter(proj.mapLayersByName(entry["name"])), None)
            src = f"{mem_gpkg}|layername={entry['table']}"
            if isinstance(lyr, QgsVectorLayer):
                lyr.setDataSource(src, entry["name"], "ogr")
            else:
                nl = QgsVectorLayer(src, entry["name"], "ogr")
                if nl.isValid():
                    proj.addMapLayer(nl)

    # Restore QML styles
    styles_dir = os.path.join(cdir, "styles")
    if os.path.isdir(styles_dir):
        for lyr in proj.mapLayers().values():
            qml_path = os.path.join(styles_dir, f"{_safe_table_name(lyr.id(), 's')}.qml")
            if os.path.isfile(qml_path):
                try:
                    lyr.loadNamedStyle(qml_path)
                    lyr.triggerRepaint()
                except Exception:
                    pass

    return {
        "success": True,
        "restored_id": cid,
        "label": manifest.get("label", cid),
        "layer_count": len(proj.mapLayers()),
    }


def _checkpoint_delete(checkpoint_id: str) -> dict[str, Any]:
    cid = str(checkpoint_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        raise ValueError(f"Invalid checkpoint id: {checkpoint_id!r}")
    root = os.path.abspath(_checkpoint_root())
    cdir = os.path.abspath(os.path.join(root, cid))
    if not cdir.startswith(root + os.sep) or not os.path.isdir(cdir):
        raise ValueError(f"Checkpoint '{cid}' not found.")
    shutil.rmtree(cdir)
    return {"success": True, "deleted": cid}


def _package_project(output_path: str, fmt: str = "gpkg") -> dict[str, Any]:
    from qgis.core import QgsProject, QgsVectorLayer

    proj = QgsProject.instance()
    out_p = str(output_path or "").strip()
    if not out_p:
        raise ValueError("output_path is required for package_project.")
    if not os.path.isabs(out_p) and proj.fileName():
        out_p = os.path.abspath(os.path.join(os.path.dirname(proj.fileName()), out_p))
    os.makedirs(os.path.dirname(os.path.abspath(out_p)), exist_ok=True)
    eff_fmt = str(fmt or "gpkg").strip().lower()

    if eff_fmt == "zip":
        if not out_p.lower().endswith(".zip"):
            out_p += ".zip"
        orig_file = proj.fileName()
        was_dirty = bool(proj.isDirty())
        tmp_qgz = os.path.join(tempfile.gettempdir(), f"aery_pkg_{_dt.datetime.now().strftime('%H%M%S')}.qgz")
        proj.write(tmp_qgz)
        proj.setFileName(orig_file)
        proj.setDirty(was_dirty)

        added: list[str] = []
        sidecar_exts = (".dbf", ".shx", ".prj", ".cpg", ".sbn", ".sbx", ".aux.xml", ".tfw", ".pgw", ".qml")
        with zipfile.ZipFile(out_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            arc_proj = os.path.basename(orig_file) if orig_file else "project.qgz"
            zf.write(tmp_qgz, arc_proj)
            added.append(arc_proj)
            seen: set[str] = set()
            for lyr in proj.mapLayers().values():
                src = str(lyr.source() or "").split("|", 1)[0].strip()
                if not src or src.lower().startswith(("/vsi", "http://", "https://", "memory:")):
                    continue
                if os.path.isfile(src) and src not in seen:
                    seen.add(src)
                    zf.write(src, os.path.join("data", os.path.basename(src)))
                    added.append(os.path.basename(src))
                    stem = os.path.splitext(src)[0]
                    for sc_ext in sidecar_exts:
                        sc = stem + sc_ext
                        if os.path.isfile(sc) and sc not in seen:
                            seen.add(sc)
                            zf.write(sc, os.path.join("data", os.path.basename(sc)))
        try:
            os.remove(tmp_qgz)
        except OSError:
            pass
        return {"success": True, "format": "zip", "output_path": out_p, "files": added, "bytes": os.path.getsize(out_p)}

    # Default: single-file GeoPackage containing all vectors + embedded project XML
    if not out_p.lower().endswith(".gpkg"):
        out_p += ".gpkg"
    stem = _safe_table_name(os.path.splitext(os.path.basename(out_p))[0], "project")
    exported_tables: list[str] = []
    used: set[str] = set()
    for lyr in proj.mapLayers().values():
        if not isinstance(lyr, QgsVectorLayer):
            continue
        tbl = _safe_table_name(lyr.name())
        idx = 1
        while tbl in used:
            idx += 1
            tbl = f"{tbl}_{idx}"
        used.add(tbl)
        _export_vector_to_gpkg(lyr, out_p, tbl, append=(len(exported_tables) > 0))
        exported_tables.append(tbl)

    orig_file = proj.fileName()
    was_dirty = bool(proj.isDirty())
    gpkg_proj_uri = f"geopackage:{out_p}?projectName={stem}"
    wrote_proj = bool(proj.write(gpkg_proj_uri))
    proj.setFileName(orig_file)
    proj.setDirty(was_dirty)
    return {
        "success": os.path.isfile(out_p),
        "format": "gpkg",
        "output_path": out_p,
        "tables": exported_tables,
        "project_embedded": wrote_proj,
        "bytes": os.path.getsize(out_p) if os.path.isfile(out_p) else 0,
    }


def _repair_paths(search_dir: str) -> dict[str, Any]:
    from qgis.core import QgsProject

    sdir = str(search_dir or "").strip()
    if not sdir or not os.path.isdir(sdir):
        raise ValueError(f"Search directory not found: {sdir}")
    index: dict[str, str] = {}
    base_depth = sdir.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(sdir):
        if root.count(os.sep) - base_depth >= 5:
            dirs[:] = []
        for fn in files:
            index.setdefault(fn.lower(), os.path.join(root, fn))

    proj = QgsProject.instance()
    repaired: list[dict[str, str]] = []
    still_missing: list[str] = []
    for lyr in proj.mapLayers().values():
        raw_src = str(lyr.source() or "")
        file_part, sep, suffix = raw_src.partition("|")
        file_part = file_part.strip()
        if not file_part or file_part.lower().startswith(("/vsi", "http://", "https://", "memory:")):
            continue
        if os.path.exists(file_part) and lyr.isValid():
            continue
        hit = index.get(os.path.basename(file_part).lower())
        if hit:
            new_uri = f"{hit}{sep}{suffix}" if sep else hit
            lyr.setDataSource(new_uri, lyr.name(), lyr.providerType())
            if lyr.isValid():
                repaired.append({"name": lyr.name(), "new_path": hit})
            else:
                still_missing.append(lyr.name())
        else:
            still_missing.append(lyr.name())
    return {"repaired": repaired, "still_missing": still_missing}


def _list_plugins(iface=None) -> dict[str, Any]:
    try:
        import qgis.utils as qu
    except Exception:
        return {"plugins": [], "note": "qgis.utils unavailable"}

    avail = list(getattr(qu, "available_plugins", None) or [])
    loaded = set((getattr(qu, "plugins", None) or {}).keys())
    roots = [os.path.realpath(p) for p in (getattr(qu, "plugin_paths", None) or []) if os.path.isdir(p)]
    plugins_out: list[dict[str, Any]] = []
    for folder in avail:
        pdir = next((os.path.join(r, folder) for r in roots if os.path.isfile(os.path.join(r, folder, "metadata.txt"))), "")
        if not pdir:
            continue
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cp.read(os.path.join(pdir, "metadata.txt"), encoding="utf-8")
            sec = dict(cp["general"]) if cp.has_section("general") else {}
        except Exception:
            sec = {}
        plugins_out.append({
            "folder": folder,
            "name": sec.get("name", folder),
            "version": sec.get("version", ""),
            "author": sec.get("author", ""),
            "description": str(sec.get("description", ""))[:160],
            "loaded": folder in loaded,
        })
    return {"count": len(plugins_out), "plugins": plugins_out}


def _trigger_plugin_action(plugin_name: str, action_text: str, iface=None) -> dict[str, Any]:
    if iface is None or not hasattr(iface, "mainWindow") or iface.mainWindow() is None:
        raise RuntimeError("QGIS mainWindow is unavailable for menu action triggering.")
    mb = iface.mainWindow().menuBar()
    if mb is None:
        raise RuntimeError("QGIS menuBar is unavailable.")
    p_want = str(plugin_name or "").strip().lower()
    a_want = str(action_text or "").strip().lower()

    def _walk(menu, path_prefix: str = ""):
        for act in menu.actions():
            if act.isSeparator():
                continue
            sub = act.menu()
            txt = act.text().replace("&", "").strip()
            full = f"{path_prefix}{txt}" if txt else path_prefix
            if sub is not None:
                res = _walk(sub, full + "/")
                if res is not None:
                    return res
            elif a_want and a_want in txt.lower() and (not p_want or p_want in full.lower()):
                return (act, full)
        return None

    hit = _walk(mb)
    if hit is None:
        raise ValueError(f"No menu action matching plugin='{plugin_name}', action='{action_text}'.")
    act, full_path = hit
    act.trigger()
    return {"triggered": True, "action": full_path}


def project_hygiene(
    action: str,
    output_path: str = "",
    output_gpkg: str = "",
    layer_names: Optional[list[str]] = None,
    label: str = "",
    checkpoint_id: str = "",
    format: str = "gpkg",
    search_dir: str = "",
    plugin_name: str = "",
    action_text: str = "",
    iface=None,
) -> dict[str, Any]:
    """Dispatch project health, persistence, checkpoint, packaging, and plugin actions."""
    act = str(action or "").strip().lower()
    if act == "verify_run":
        return _verify_run()
    if act == "diagnose":
        return _diagnose()
    if act == "make_layers_permanent":
        return _make_layers_permanent(output_gpkg=output_gpkg or output_path, layer_names=layer_names)
    if act == "checkpoint_save":
        return _checkpoint_save(label=label)
    if act == "checkpoint_undo":
        return _checkpoint_undo(checkpoint_id=checkpoint_id)
    if act == "package_project":
        return _package_project(output_path=output_path or output_gpkg, fmt=format)
    if act == "repair_paths":
        return _repair_paths(search_dir=search_dir)
    if act == "list_plugins":
        return _list_plugins(iface=iface)
    if act == "trigger_plugin_action":
        return _trigger_plugin_action(plugin_name=plugin_name, action_text=action_text, iface=iface)
    if act == "organize_layers":
        from aery_plugin.gis_guards import organize_layers_by_purpose
        return organize_layers_by_purpose(iface=iface)
    raise ValueError(
        f"Unknown project_hygiene action '{action}'. Use one of: verify_run, diagnose, "
        "make_layers_permanent, checkpoint_save, checkpoint_undo, package_project, "
        "repair_paths, list_plugins, trigger_plugin_action, organize_layers."
    )


# ---------------------------------------------------------------------------
# Tool 2: Live Zero-Account Open Data Portal Search
# ---------------------------------------------------------------------------

def _http_get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))


def _parse_ckan_results(data: dict, portal_label: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    geo_fmts = ("geojson", "shp", "shapefile", "gpkg", "geopackage", "tif", "tiff", "geotiff", "csv", "kml", "zip", "wms", "wfs")
    for pkg in ((data or {}).get("result") or {}).get("results") or []:
        resources = pkg.get("resources") or []
        best = None
        for r in resources:
            fmt = str(r.get("format") or "").strip().lower()
            url = str(r.get("url") or "").strip()
            if url and any(g in fmt or url.lower().endswith(f".{g}") for g in geo_fmts):
                best = r
                if any(p in fmt for p in ("geojson", "geopackage", "gpkg", "tif", "shp")):
                    break
        if best is None and resources:
            best = resources[0]
        dl_url = str((best or {}).get("url") or "")
        fmt_str = str((best or {}).get("format") or "").upper()
        hits.append({
            "title": str(pkg.get("title") or pkg.get("name") or ""),
            "portal": portal_label,
            "license": str(pkg.get("license_title") or pkg.get("license_id") or "unspecified"),
            "format": fmt_str or "LINK",
            "download_url": dl_url,
            "load_hint": "load_ogc_layer" if fmt_str in ("WMS", "WFS") else "load_layer / web_fetch",
        })
    return hits


def _parse_ods_results(data: dict, base_url: str, portal_label: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for ds in (data or {}).get("results") or []:
        ds_id = str(ds.get("dataset_id") or "")
        meta = (ds.get("metas") or {}).get("default") or {}
        dl_url = f"{base_url.rstrip('/')}/api/explore/v2.1/catalog/datasets/{urllib.parse.quote(ds_id)}/exports/geojson"
        hits.append({
            "title": str(meta.get("title") or ds_id),
            "portal": portal_label,
            "license": str(meta.get("license") or "unspecified"),
            "format": "GEOJSON",
            "download_url": dl_url,
            "load_hint": "load_layer or web_fetch",
        })
    return hits


def _parse_arcgis_hub_results(data: dict, portal_label: str = "ArcGIS Hub") -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for item in (data or {}).get("data") or []:
        attrs = item.get("attributes") or {}
        url = str(attrs.get("url") or "")
        hits.append({
            "title": str(attrs.get("name") or attrs.get("title") or ""),
            "portal": portal_label,
            "license": str(attrs.get("license") or "unspecified"),
            "format": "ARCGIS/REST" if "services" in url.lower() else str(attrs.get("type") or "DATASET").upper(),
            "download_url": url,
            "load_hint": "load_ogc_layer" if "FeatureServer" in url or "MapServer" in url else "web_fetch",
        })
    return hits


def _parse_socrata_results(data: dict, portal_label: str = "Socrata") -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for item in (data or {}).get("results") or []:
        res = item.get("resource") or {}
        rid = str(res.get("id") or "")
        domain = str((item.get("metadata") or {}).get("domain") or "")
        url = f"https://{domain}/api/geospatial/{rid}?method=export&format=GeoJSON" if domain and rid else str(item.get("permalink") or "")
        hits.append({
            "title": str(res.get("name") or rid),
            "portal": portal_label,
            "license": "open-data",
            "format": str(res.get("type") or "DATASET").upper(),
            "download_url": url,
            "load_hint": "load_layer or web_fetch",
        })
    return hits


def search_open_data(
    query: str,
    portal: str = "auto",
    portal_url: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """Search public open-data portals (HDX, OpenDataSoft, CKAN, Socrata, ArcGIS Hub)."""
    q = str(query or "").strip()
    if not q:
        raise ValueError("query is required for search_open_data.")
    cap = max(1, min(25, int(limit or 10)))
    eq = urllib.parse.quote(q)
    p = str(portal or "auto").strip().lower()
    custom = str(portal_url or "").strip().rstrip("/")

    def _query_one(pname: str) -> list[dict[str, Any]]:
        if pname == "hdx":
            base = custom or "https://data.humdata.org"
            return _parse_ckan_results(_http_get_json(f"{base}/api/3/action/package_search?q={eq}&rows={cap}"), "HDX")
        if pname == "ckan":
            base = custom or "https://catalog.data.gov"
            return _parse_ckan_results(_http_get_json(f"{base}/api/3/action/package_search?q={eq}&rows={cap}"), f"CKAN ({base})")
        if pname == "opendatasoft":
            base = custom or "https://data.opendatasoft.com"
            w = urllib.parse.quote(f'search("{q}")')
            return _parse_ods_results(_http_get_json(f"{base}/api/explore/v2.1/catalog/datasets?where={w}&limit={cap}"), base, "OpenDataSoft")
        if pname == "socrata":
            return _parse_socrata_results(_http_get_json(f"https://api.us.socrata.com/api/catalog/v1?q={eq}&limit={cap}"), "Socrata")
        if pname == "arcgis_hub":
            return _parse_arcgis_hub_results(_http_get_json(f"https://hub.arcgis.com/api/v3/datasets?q={eq}&page%5Bsize%5D={cap}"), "ArcGIS Hub")
        raise ValueError(f"Unsupported portal '{pname}'. Choose: auto, hdx, opendatasoft, ckan, socrata, arcgis_hub.")

    errors: list[str] = []
    results: list[dict[str, Any]] = []
    targets = ["hdx", "opendatasoft", "arcgis_hub"] if p == "auto" else [p]

    if len(targets) == 1:
        results = _query_one(targets[0])
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {t: pool.submit(_query_one, t) for t in targets}
            for t, fut in futs.items():
                try:
                    results.extend(fut.result(timeout=18))
                except Exception as exc:
                    errors.append(f"{t}: {exc}")

    # Deduplicate by download URL/title
    dedup: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in results:
        key = (r.get("download_url") or r.get("title") or "").lower()
        if not key or key in seen:
            continue
        seen.add(key)
        dedup.append(r)
        if len(dedup) >= cap:
            break

    return {
        "query": q,
        "portal": p,
        "count": len(dedup),
        "results": dedup,
        **({"errors": errors} if errors else {}),
    }
