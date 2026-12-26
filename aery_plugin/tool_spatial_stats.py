"""Spatial statistics (Gi*, Moran's I / LISA, SDE) and 6-rule vector topology QA.

Implements Wave 2 Tool 5: `analyze_spatial_stats(action, layer_name, ...)`
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Optional

import numpy as np


def _auto_utm_epsg(lon: float, lat: float) -> str:
    zone = max(1, min(60, int(math.floor((lon + 180.0) / 6.0)) + 1))
    return f"EPSG:{32600 + zone if lat >= 0 else 32700 + zone}"


def _find_vector(name_or_id: str):
    from qgis.core import QgsProject, QgsVectorLayer
    proj = QgsProject.instance()
    q = str(name_or_id or "").strip()
    hit = proj.mapLayer(q) or next(iter(proj.mapLayersByName(q)), None)
    if hit is None:
        ql = q.lower()
        hit = next((l for l in proj.mapLayers().values() if isinstance(l, QgsVectorLayer) and l.name().lower() == ql), None)
    if not isinstance(hit, QgsVectorLayer):
        raise ValueError(f"Vector layer '{name_or_id}' not found.")
    return hit


def _build_weights(geoms: list, mode: str = "queen", k: int = 8, dist_m: Optional[float] = None) -> list[list[int]]:
    """Build adjacency lists using QgsSpatialIndex."""
    from qgis.core import QgsFeature, QgsSpatialIndex

    n = len(geoms)
    if n <= 1:
        return [[] for _ in range(n)]

    idx = QgsSpatialIndex()
    for i, g in enumerate(geoms):
        f = QgsFeature(i)
        f.setGeometry(g)
        idx.addFeature(f)

    m = str(mode or "queen").strip().lower()
    centroids = [g.centroid().asPoint() for g in geoms]
    if m == "distance_band":
        if dist_m is None or dist_m <= 0:
            # Auto threshold: max nearest-neighbor distance * 1.1
            nn_dists = []
            for i in range(n):
                nbs = idx.nearestNeighbor(centroids[i], min(2, n))
                d_min = min(
                    (math.hypot(centroids[j].x() - centroids[i].x(), centroids[j].y() - centroids[i].y()) for j in nbs if j != i),
                    default=1.0,
                )
                nn_dists.append(d_min)
            dist_m = max(nn_dists) * 1.1 if nn_dists else 1000.0
        d2 = float(dist_m) ** 2
        weights = []
        for i, g in enumerate(geoms):
            cx, cy = centroids[i].x(), centroids[i].y()
            from qgis.core import QgsRectangle
            rect = QgsRectangle(cx - dist_m, cy - dist_m, cx + dist_m, cy + dist_m)
            cands = idx.intersects(rect)
            nbrs = [
                j for j in cands
                if j != i and ((centroids[j].x() - cx) ** 2 + (centroids[j].y() - cy) ** 2) <= d2
            ]
            weights.append(nbrs)
        return weights

    if m == "k_nearest":
        kk = max(1, min(n - 1, int(k or 8)))
        weights = []
        for i in range(n):
            nbs = [j for j in idx.nearestNeighbor(centroids[i], kk + 1) if j != i][:kk]
            weights.append(nbs)
        return weights

    # Queen / Rook contiguity
    weights = []
    for i, g in enumerate(geoms):
        cands = idx.intersects(g.boundingBox())
        nbrs = []
        for j in cands:
            if j == i:
                continue
            if not g.intersects(geoms[j]):
                continue
            if m == "rook":
                try:
                    inter = g.intersection(geoms[j])
                    if inter is None or inter.isEmpty() or float(inter.length()) <= 0.0:
                        continue
                except Exception:
                    continue
            nbrs.append(j)
        weights.append(nbrs)
    return weights


def _project_geoms_metric(vl):
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry, QgsProject
    proj = QgsProject.instance()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    crs = vl.crs()
    if crs.isValid() and not crs.isGeographic() and crs.authid() != "EPSG:3857":
        metric_crs = crs
        xf = None
    else:
        ctr = vl.extent().center()
        if crs.isValid() and crs != wgs84:
            ctr = QgsCoordinateTransform(crs, wgs84, proj.transformContext()).transform(ctr)
        metric_crs = QgsCoordinateReferenceSystem(_auto_utm_epsg(ctr.x(), ctr.y()))
        xf = QgsCoordinateTransform(crs, metric_crs, proj.transformContext()) if crs != metric_crs else None

    feats = []
    geoms = []
    for f in vl.getFeatures():
        g = QgsGeometry(f.geometry())
        if g.isNull() or g.isEmpty():
            continue
        if xf is not None:
            g.transform(xf)
        feats.append(f)
        geoms.append(g)
    return feats, geoms, metric_crs


def _bh_fdr_adjust(pvals: list[float]) -> list[float]:
    """Benjamini-Hochberg FDR adjusted q-values."""
    n = len(pvals)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: pvals[i])
    q = [1.0] * n
    prev = 1.0
    for rank in range(n - 1, -1, -1):
        idx = order[rank]
        val = min(prev, pvals[idx] * n / float(rank + 1))
        q[idx] = val
        prev = val
    return q


def _hotspots_gi_star(
    layer_name: str,
    field: str,
    weights_mode: str = "queen",
    k: int = 8,
    dist_m: Optional[float] = None,
    fdr: bool = False,
    iface=None,
) -> dict[str, Any]:
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsProject, QgsVectorLayer, QgsWkbTypes
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    vl = _find_vector(layer_name)
    if field not in vl.fields().names():
        raise ValueError(f"Field '{field}' not found in '{vl.name()}'. Available: {vl.fields().names()}")

    feats_raw, geoms_raw, metric_crs = _project_geoms_metric(vl)
    feats, geoms, vals = [], [], []
    for f, g in zip(feats_raw, geoms_raw):
        try:
            v = float(f[field])
            if math.isfinite(v):
                feats.append(f)
                geoms.append(g)
                vals.append(v)
        except (TypeError, ValueError):
            continue
    n = len(vals)
    if n < 3:
        raise ValueError(f"Need at least 3 valid numeric features for Gi*; got {n}.")

    arr = np.asarray(vals, dtype=np.float64)
    mean = float(arr.mean())
    s = float(arr.std(ddof=0))
    if s <= 0.0:
        raise ValueError(f"Field '{field}' has zero variance; cannot compute Gi*.")

    nbrs = _build_weights(geoms, mode=weights_mode, k=k, dist_m=dist_m)
    z_scores: list[float] = []
    p_vals: list[float] = []
    for i in range(n):
        w_idx = [i] + nbrs[i]  # Gi* includes self
        w_sum = float(len(w_idx))
        sum_wx = float(arr[w_idx].sum())
        denom = s * math.sqrt(max(1e-12, (n * w_sum - w_sum * w_sum) / max(1, n - 1)))
        z = (sum_wx - mean * w_sum) / denom
        p = math.erfc(abs(z) / math.sqrt(2.0))
        z_scores.append(z)
        p_vals.append(p)

    eff_p = _bh_fdr_adjust(p_vals) if fdr else p_vals
    gtype_str = QgsWkbTypes.geometryDisplayString(vl.geometryType())
    out = QgsVectorLayer(f"{gtype_str}?crs={metric_crs.authid()}", f"{vl.name()} Hotspots (Gi*)", "memory")
    op = out.dataProvider()
    op.addAttributes([
        QgsField("value", QMetaType.Type.Double),
        QgsField("gi_zscore", QMetaType.Type.Double),
        QgsField("gi_pvalue", QMetaType.Type.Double),
        QgsField("gi_bin", QMetaType.Type.QString),
    ])
    out.updateFields()
    counts: dict[str, int] = {}
    out_feats = []
    for i in range(n):
        z, p = z_scores[i], eff_p[i]
        if p <= 0.01:
            lbl = "Hot Spot (99%)" if z > 0 else "Cold Spot (99%)"
        elif p <= 0.05:
            lbl = "Hot Spot (95%)" if z > 0 else "Cold Spot (95%)"
        elif p <= 0.10:
            lbl = "Hot Spot (90%)" if z > 0 else "Cold Spot (90%)"
        else:
            lbl = "Not Significant"
        counts[lbl] = counts.get(lbl, 0) + 1
        nf = QgsFeature(out.fields())
        nf.setAttribute("value", float(arr[i]))
        nf.setAttribute("gi_zscore", round(z, 4))
        nf.setAttribute("gi_pvalue", round(p, 6))
        nf.setAttribute("gi_bin", lbl)
        nf.setGeometry(geoms[i])
        out_feats.append(nf)
    op.addFeatures(out_feats)
    out.updateExtents()
    QgsProject.instance().addMapLayer(out)
    try:
        apply_pro_layer_style(out.name(), mode="categorized", field="gi_bin")
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {
        "success": True,
        "action": "hotspots",
        "layer_name": out.name(),
        "features": n,
        "weights": weights_mode,
        "fdr": bool(fdr),
        "class_counts": counts,
    }


def _moran_lisa(
    layer_name: str,
    field: str,
    weights_mode: str = "queen",
    k: int = 8,
    dist_m: Optional[float] = None,
    permutations: int = 999,
    seed: int = 42,
    iface=None,
) -> dict[str, Any]:
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsProject, QgsVectorLayer, QgsWkbTypes
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    vl = _find_vector(layer_name)
    if field not in vl.fields().names():
        raise ValueError(f"Field '{field}' not found in '{vl.name()}'.")
    feats_raw, geoms_raw, metric_crs = _project_geoms_metric(vl)
    geoms, vals = [], []
    for f, g in zip(feats_raw, geoms_raw):
        try:
            v = float(f[field])
            if math.isfinite(v):
                geoms.append(g)
                vals.append(v)
        except (TypeError, ValueError):
            continue
    n = len(vals)
    if n < 4:
        raise ValueError(f"Need at least 4 valid numeric features for Moran's I; got {n}.")

    arr = np.asarray(vals, dtype=np.float64)
    z = arr - arr.mean()
    m2 = float((z * z).sum()) / n
    if m2 <= 0.0:
        raise ValueError(f"Field '{field}' has zero variance.")

    nbrs = _build_weights(geoms, mode=weights_mode, k=k, dist_m=dist_m)
    # Row-standardized spatial lag & Global Moran's I
    lag = np.zeros(n, dtype=np.float64)
    s0 = 0.0
    for i, nb in enumerate(nbrs):
        if nb:
            lag[i] = float(z[nb].mean())
            s0 += 1.0
    local_i = (z / m2) * lag
    global_i = float((z * lag).sum() / (s0 * m2)) if s0 > 0 else 0.0
    expected_i = -1.0 / max(1, n - 1)

    # Seeded Monte Carlo conditional permutations for Local Moran's I pseudo p-values
    rng = np.random.default_rng(int(seed))
    n_perm = max(99, min(4999, int(permutations or 999)))
    p_vals = np.ones(n, dtype=np.float64)
    for i, nb in enumerate(nbrs):
        deg = len(nb)
        if deg == 0:
            continue
        pool = np.delete(z, i)
        # Vectorized draw of (n_perm, deg) samples
        idx_mat = rng.integers(0, len(pool), size=(n_perm, deg))
        sim_lag = pool[idx_mat].mean(axis=1)
        sim_i = (z[i] / m2) * sim_lag
        obs = local_i[i]
        more_extreme = int(np.sum(np.abs(sim_i) >= abs(obs)))
        p_vals[i] = (more_extreme + 1.0) / (n_perm + 1.0)

    gtype_str = QgsWkbTypes.geometryDisplayString(vl.geometryType())
    out = QgsVectorLayer(f"{gtype_str}?crs={metric_crs.authid()}", f"{vl.name()} LISA (Moran's I)", "memory")
    op = out.dataProvider()
    op.addAttributes([
        QgsField("value", QMetaType.Type.Double),
        QgsField("local_i", QMetaType.Type.Double),
        QgsField("p_sim", QMetaType.Type.Double),
        QgsField("quadrant", QMetaType.Type.QString),
    ])
    out.updateFields()
    q_counts: dict[str, int] = {}
    out_feats = []
    for i in range(n):
        if p_vals[i] <= 0.05:
            if z[i] >= 0 and lag[i] >= 0:
                q_lbl = "HH"
            elif z[i] < 0 and lag[i] < 0:
                q_lbl = "LL"
            elif z[i] >= 0 and lag[i] < 0:
                q_lbl = "HL"
            else:
                q_lbl = "LH"
        else:
            q_lbl = "Not Significant"
        q_counts[q_lbl] = q_counts.get(q_lbl, 0) + 1
        nf = QgsFeature(out.fields())
        nf.setAttribute("value", float(arr[i]))
        nf.setAttribute("local_i", round(float(local_i[i]), 4))
        nf.setAttribute("p_sim", round(float(p_vals[i]), 4))
        nf.setAttribute("quadrant", q_lbl)
        nf.setGeometry(geoms[i])
        out_feats.append(nf)
    op.addFeatures(out_feats)
    out.updateExtents()
    QgsProject.instance().addMapLayer(out)
    try:
        apply_pro_layer_style(out.name(), mode="categorized", field="quadrant")
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {
        "success": True,
        "action": "moran",
        "layer_name": out.name(),
        "features": n,
        "global_morans_i": round(global_i, 4),
        "expected_i": round(expected_i, 4),
        "quadrant_counts": q_counts,
        "permutations": n_perm,
    }


def _standard_deviational_ellipses(
    layer_name: str,
    weight_field: str = "",
    group_field: str = "",
    n_std: float = 1.0,
    iface=None,
) -> dict[str, Any]:
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    vl = _find_vector(layer_name)
    feats_raw, geoms_raw, metric_crs = _project_geoms_metric(vl)

    groups: dict[str, list[tuple[float, float, float]]] = {}
    for f, g in zip(feats_raw, geoms_raw):
        pt = g.centroid().asPoint()
        w = 1.0
        if weight_field and weight_field in vl.fields().names():
            try:
                w = max(0.0, float(f[weight_field]))
            except (TypeError, ValueError):
                continue
        if w <= 0.0:
            continue
        grp = str(f[group_field]) if (group_field and group_field in vl.fields().names()) else "ALL"
        groups.setdefault(grp, []).append((pt.x(), pt.y(), w))

    out = QgsVectorLayer(f"Polygon?crs={metric_crs.authid()}", f"{vl.name()} SDE", "memory")
    op = out.dataProvider()
    op.addAttributes([
        QgsField("group", QMetaType.Type.QString),
        QgsField("center_x", QMetaType.Type.Double),
        QgsField("center_y", QMetaType.Type.Double),
        QgsField("semi_major_m", QMetaType.Type.Double),
        QgsField("semi_minor_m", QMetaType.Type.Double),
        QgsField("rotation_deg", QMetaType.Type.Double),
    ])
    out.updateFields()

    results = []
    out_feats = []
    scale = math.sqrt(2.0) * max(0.5, float(n_std or 1.0))
    for grp, pts in groups.items():
        if len(pts) < 3:
            continue
        xs = np.array([p[0] for p in pts], dtype=np.float64)
        ys = np.array([p[1] for p in pts], dtype=np.float64)
        ws = np.array([p[2] for p in pts], dtype=np.float64)
        wsum = float(ws.sum())
        cx = float((xs * ws).sum() / wsum)
        cy = float((ys * ws).sum() / wsum)
        dx = xs - cx
        dy = ys - cy
        cov_xx = float((ws * dx * dx).sum() / wsum)
        cov_yy = float((ws * dy * dy).sum() / wsum)
        cov_xy = float((ws * dx * dy).sum() / wsum)
        cov = np.array([[cov_xx, cov_xy], [cov_xy, cov_yy]])
        eigvals, eigvecs = np.linalg.eigh(cov)
        order = np.argsort(eigvals)[::-1]
        eigvals = np.maximum(eigvals[order], 0.0)
        eigvecs = eigvecs[:, order]
        a = scale * math.sqrt(float(eigvals[0]))
        b = scale * math.sqrt(float(eigvals[1]))
        angle = math.atan2(float(eigvecs[1, 0]), float(eigvecs[0, 0]))
        rot_deg = round((math.degrees(angle) + 360.0) % 180.0, 2)

        ring = []
        for step in range(73):
            th = (2.0 * math.pi * step) / 72.0
            px = a * math.cos(th)
            py = b * math.sin(th)
            rx = cx + px * math.cos(angle) - py * math.sin(angle)
            ry = cy + px * math.sin(angle) + py * math.cos(angle)
            ring.append(QgsPointXY(rx, ry))

        nf = QgsFeature(out.fields())
        nf.setAttribute("group", grp)
        nf.setAttribute("center_x", round(cx, 2))
        nf.setAttribute("center_y", round(cy, 2))
        nf.setAttribute("semi_major_m", round(a, 2))
        nf.setAttribute("semi_minor_m", round(b, 2))
        nf.setAttribute("rotation_deg", rot_deg)
        nf.setGeometry(QgsGeometry.fromPolygonXY([ring]))
        out_feats.append(nf)
        results.append({
            "group": grp,
            "semi_major_m": round(a, 2),
            "semi_minor_m": round(b, 2),
            "rotation_deg": rot_deg,
        })

    if out_feats:
        op.addFeatures(out_feats)
        out.updateExtents()
    QgsProject.instance().addMapLayer(out)
    try:
        apply_pro_layer_style(out.name(), outline_only=True, outline_color="#dc2626", outline_width=1.0)
    except Exception:
        pass
    auto_order_layers(iface=iface)
    return {"success": True, "action": "sde", "layer_name": out.name(), "ellipses": results}


def _topology_check(layer_name: str, rules: Optional[list[str]] = None) -> dict[str, Any]:
    from qgis.core import Qgis, QgsFeature, QgsGeometry, QgsSpatialIndex

    vl = _find_vector(layer_name)
    gtype = vl.geometryType()
    all_rules = set(r.lower() for r in (rules or ["validity", "duplicates", "multipart", "overlaps", "gaps", "dangles"]))

    feats = list(vl.getFeatures())
    geoms = [f.geometry() for f in feats]
    fids = [int(f.id()) for f in feats]

    report: dict[str, Any] = {
        "layer": vl.name(),
        "features": len(feats),
        "errors": {},
        "total_issues": 0,
    }

    if "validity" in all_rules:
        bad = []
        for fid, g in zip(fids, geoms):
            if g is None or g.isNull() or g.isEmpty():
                bad.append({"fid": fid, "reason": "empty"})
            elif not g.isGeosValid():
                bad.append({"fid": fid, "reason": "invalid"})
        if bad:
            report["errors"]["validity"] = bad[:50]
            report["total_issues"] += len(bad)

    if "multipart" in all_rules:
        mp = []
        for fid, g in zip(fids, geoms):
            if g is None or g.isEmpty() or not g.isMultipart():
                continue
            try:
                if len(g.asGeometryCollection()) > 1:
                    mp.append(fid)
            except Exception:
                continue
        if mp:
            report["errors"]["multipart"] = mp[:50]
            report["total_issues"] += len(mp)

    if "duplicates" in all_rules:
        by_hash: dict[str, list[tuple[int, Any]]] = {}
        dups = []
        for fid, g in zip(fids, geoms):
            if g is None or g.isEmpty():
                continue
            h = hashlib.sha1(bytes(g.asWkb())).hexdigest()
            bucket = by_hash.setdefault(h, [])
            if any((g.isTopologicallyEqual(prev_g) if hasattr(g, "isTopologicallyEqual") else g.isGeosEqual(prev_g)) for _, prev_g in bucket):
                dups.append(fid)
            else:
                bucket.append((fid, g))
        if dups:
            report["errors"]["duplicates"] = dups[:50]
            report["total_issues"] += len(dups)

    if gtype == Qgis.GeometryType.Polygon and ("overlaps" in all_rules or "gaps" in all_rules):
        if "overlaps" in all_rules:
            idx = QgsSpatialIndex()
            for i, g in enumerate(geoms):
                if g is not None and not g.isEmpty():
                    tf = QgsFeature(i)
                    tf.setGeometry(g)
                    idx.addFeature(tf)
            overlaps = []
            seen_pairs: set[tuple[int, int]] = set()
            for i, g in enumerate(geoms):
                if g is None or g.isEmpty():
                    continue
                for j in idx.intersects(g.boundingBox()):
                    if j <= i or (i, j) in seen_pairs:
                        continue
                    seen_pairs.add((i, j))
                    gj = geoms[j]
                    if gj is None or gj.isEmpty():
                        continue
                    try:
                        if g.isGeosValid() and gj.isGeosValid():
                            if g.intersects(gj):
                                inter = g.intersection(gj)
                                if inter is not None and not inter.isEmpty() and float(inter.area()) > 1e-9:
                                    overlaps.append({"fids": [fids[i], fids[j]], "area": round(float(inter.area()), 4)})
                    except Exception:
                        continue
            if overlaps:
                report["errors"]["overlaps"] = overlaps[:50]
                report["total_issues"] += len(overlaps)

        if "gaps" in all_rules:
            valid_g = [g for g in geoms if g is not None and not g.isEmpty() and g.isGeosValid()]
            if len(valid_g) >= 2:
                try:
                    union = QgsGeometry.unaryUnion(valid_g)
                    polys = union.asMultiPolygon() if union.isMultipart() else [union.asPolygon()]
                    gap_count = sum(max(0, len(p) - 1) for p in polys if p)
                    if gap_count > 0:
                        report["errors"]["gaps"] = gap_count
                        report["total_issues"] += gap_count
                except Exception:
                    pass

    if gtype == Qgis.GeometryType.Line and "dangles" in all_rules:
        ep_counts: dict[tuple[int, int], int] = {}
        for g in geoms:
            if g is None or g.isEmpty():
                continue
            lines = g.asMultiPolyline() if g.isMultipart() else [g.asPolyline()]
            for pts in lines:
                if len(pts) < 2:
                    continue
                for p in (pts[0], pts[-1]):
                    key = (int(round(p.x() * 1000)), int(round(p.y() * 1000)))
                    ep_counts[key] = ep_counts.get(key, 0) + 1
        dangles = sum(1 for c in ep_counts.values() if c == 1)
        if dangles > 0:
            report["errors"]["dangles"] = dangles
            report["total_issues"] += dangles

    report["status"] = "issues_found" if report["total_issues"] > 0 else "clean"
    return report


def analyze_spatial_stats(
    action: str,
    layer_name: str,
    field: str = "",
    weights_mode: str = "queen",
    k: int = 8,
    dist_m: Optional[float] = None,
    fdr: bool = False,
    permutations: int = 999,
    seed: int = 42,
    weight_field: str = "",
    group_field: str = "",
    n_std: float = 1.0,
    rules: Optional[list[str]] = None,
    iface=None,
) -> dict[str, Any]:
    """Dispatch hotspots (Gi*), moran (LISA), sde, or topology_check."""
    act = str(action or "").strip().lower()
    if act == "hotspots":
        return _hotspots_gi_star(layer_name, field, weights_mode=weights_mode, k=k, dist_m=dist_m, fdr=fdr, iface=iface)
    if act == "moran":
        return _moran_lisa(layer_name, field, weights_mode=weights_mode, k=k, dist_m=dist_m, permutations=permutations, seed=seed, iface=iface)
    if act == "sde":
        return _standard_deviational_ellipses(layer_name, weight_field=weight_field, group_field=group_field, n_std=n_std, iface=iface)
    if act == "topology_check":
        return _topology_check(layer_name, rules=rules)
    raise ValueError(f"Unknown analyze_spatial_stats action '{action}'. Use: hotspots, moran, sde, topology_check.")
