"""Zero-dependency statistical charts, Word (.docx) OOXML reports, and self-contained HTML reports.

Implements Wave 2 Tool 7: `create_report_artifact(action, ...)`
"""

from __future__ import annotations

import base64
import html as _html
import math
import os
import tempfile
import zipfile
from typing import Any, Optional
from xml.sax.saxutils import escape as _xml_esc


def _resolve_out_path(output_path: str, default_name: str) -> str:
    from qgis.core import QgsProject
    out = str(output_path or "").strip()
    if not out:
        pf = QgsProject.instance().fileName()
        base = os.path.dirname(pf) if pf else tempfile.gettempdir()
        out = os.path.join(base, default_name)
    elif not os.path.isabs(out):
        pf = QgsProject.instance().fileName()
        if pf:
            out = os.path.abspath(os.path.join(os.path.dirname(pf), out))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    return out


def _create_chart(
    layer_name: str,
    x_field: str,
    output_path: str = "",
    chart_type: str = "histogram",
    y_field: str = "",
    title: str = "",
    color_by_renderer: bool = True,
) -> dict[str, Any]:
    """Render a 1600x1000 antialiased chart via Qt QPainter (zero matplotlib dependency)."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPen
    from qgis.core import QgsCategorizedSymbolRenderer, QgsProject, QgsVectorLayer

    proj = QgsProject.instance()
    vl = proj.mapLayer(layer_name) or next(iter(proj.mapLayersByName(layer_name)), None)
    if not isinstance(vl, QgsVectorLayer):
        raise ValueError(f"Vector layer '{layer_name}' not found.")
    if x_field not in vl.fields().names():
        raise ValueError(f"Field '{x_field}' not found in '{vl.name()}'.")

    out = _resolve_out_path(output_path, f"chart_{chart_type}.png")
    ctype = str(chart_type or "histogram").strip().lower()
    w, h = 1600, 1000
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor("#ffffff"))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    ml, mr, mt, mb = 120, 60, 110, 140
    pw, ph = w - ml - mr, h - mt - mb

    f_title = QFont("Sans Serif", 22)
    f_title.setBold(True)
    p.setFont(f_title)
    p.setPen(QColor("#0f172a"))
    p.drawText(ml, 62, str(title or f"{vl.name()} — {x_field}"))

    stats: dict[str, Any] = {"chart_type": ctype}
    cat_colors: dict[str, QColor] = {}
    if color_by_renderer and isinstance(vl.renderer(), QgsCategorizedSymbolRenderer):
        for cat in vl.renderer().categories():
            if cat.symbol() is not None:
                cat_colors[str(cat.value())] = cat.symbol().color()

    p.setPen(QPen(QColor("#cbd5e1"), 2))
    p.drawLine(ml, mt + ph, ml + pw, mt + ph)
    p.drawLine(ml, mt, ml, mt + ph)

    if ctype == "histogram":
        vals = []
        for f in vl.getFeatures():
            try:
                v = float(f[x_field])
                if math.isfinite(v):
                    vals.append(v)
            except (TypeError, ValueError):
                continue
        if not vals:
            raise ValueError(f"No numeric values in '{x_field}'.")
        n_bins = max(5, min(30, int(math.ceil(math.log2(len(vals))) + 1)))
        lo, hi = min(vals), max(vals)
        span = max(hi - lo, 1e-9)
        counts = [0] * n_bins
        for v in vals:
            bi = min(n_bins - 1, int(((v - lo) / span) * n_bins))
            counts[bi] += 1
        max_c = max(counts) or 1
        bw = pw / float(n_bins)
        p.setFont(QFont("Sans Serif", 13))
        for i, c in enumerate(counts):
            bh = (c / float(max_c)) * ph
            x0 = ml + i * bw + 4
            y0 = mt + ph - bh
            p.fillRect(int(x0), int(y0), max(2, int(bw - 8)), int(bh), QColor("#19868f"))
            if c > 0 and n_bins <= 20:
                p.setPen(QColor("#334155"))
                p.drawText(int(x0 + bw / 4), max(mt + 18, int(y0 - 8)), str(c))
        stats.update({"n": len(vals), "bins": n_bins, "min": round(lo, 3), "max": round(hi, 3)})

    elif ctype == "bar":
        buckets: dict[str, float] = {}
        for f in vl.getFeatures():
            key = str(f[x_field])
            if y_field and y_field in vl.fields().names():
                try:
                    buckets[key] = buckets.get(key, 0.0) + float(f[y_field])
                except (TypeError, ValueError):
                    continue
            else:
                buckets[key] = buckets.get(key, 0.0) + 1.0
        top = sorted(buckets.items(), key=lambda kv: kv[1], reverse=True)[:15]
        if not top:
            raise ValueError("No values to plot for bar chart.")
        max_v = max(v for _, v in top) or 1.0
        bw = pw / float(len(top))
        p.setFont(QFont("Sans Serif", 12))
        for i, (lbl, v) in enumerate(top):
            bh = (v / float(max_v)) * ph
            x0 = ml + i * bw + 8
            y0 = mt + ph - bh
            col = cat_colors.get(lbl, QColor("#0072B2"))
            p.fillRect(int(x0), int(y0), max(4, int(bw - 16)), int(bh), col)
            p.setPen(QColor("#0f172a"))
            p.drawText(int(x0), mt + ph + 32, lbl[:14])
            p.drawText(int(x0 + 4), max(mt + 18, int(y0 - 8)), f"{v:,.0f}")
        stats.update({"categories": len(top)})

    elif ctype in ("scatter", "line"):
        if not y_field or y_field not in vl.fields().names():
            raise ValueError(f"y_field is required for {ctype} chart.")
        pts = []
        for f in vl.getFeatures():
            try:
                xv, yv = float(f[x_field]), float(f[y_field])
                if math.isfinite(xv) and math.isfinite(yv):
                    pts.append((xv, yv))
            except (TypeError, ValueError):
                continue
        if len(pts) < 2:
            raise ValueError("Need at least 2 numeric points for scatter/line chart.")
        if ctype == "line":
            pts.sort(key=lambda t: t[0])
        xs = [t[0] for t in pts]
        ys = [t[1] for t in pts]
        xlo, xhi = min(xs), max(xs)
        ylo, yhi = min(ys), max(ys)
        xsp = max(xhi - xlo, 1e-9)
        ysp = max(yhi - ylo, 1e-9)

        if ctype == "scatter":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 114, 178, 160))
            for xv, yv in pts:
                px = ml + ((xv - xlo) / xsp) * pw
                py = mt + ph - ((yv - ylo) / ysp) * ph
                p.drawEllipse(int(px - 6), int(py - 6), 12, 12)
            mx = sum(xs) / len(xs)
            my = sum(ys) / len(ys)
            num = sum((x - mx) * (y - my) for x, y in pts)
            den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
            r_val = num / den if den > 0 else 0.0
            stats.update({"n": len(pts), "pearson_r": round(r_val, 4)})
        else:
            p.setPen(QPen(QColor("#19868f"), 4))
            for i in range(len(pts) - 1):
                x1 = ml + ((pts[i][0] - xlo) / xsp) * pw
                y1 = mt + ph - ((pts[i][1] - ylo) / ysp) * ph
                x2 = ml + ((pts[i + 1][0] - xlo) / xsp) * pw
                y2 = mt + ph - ((pts[i + 1][1] - ylo) / ysp) * ph
                p.drawLine(int(x1), int(y1), int(x2), int(y2))
            stats.update({"n": len(pts)})
    else:
        p.end()
        raise ValueError(f"Unsupported chart_type '{ctype}'. Use: histogram, bar, scatter, line.")

    # Footer provenance line
    p.setFont(QFont("Sans Serif", 11))
    p.setPen(QColor("#64748b"))
    p.drawText(ml, h - 28, f"Source layer: {vl.name()}  |  Features: {vl.featureCount()}  |  Generated by AeryQGIS")
    p.end()
    img.save(out, "PNG")
    return {"success": True, "action": "chart", "output_path": out, "bytes": os.path.getsize(out), **stats}


def _build_docx_report(
    title: str,
    subtitle: str = "",
    sections: Optional[list[dict[str, Any]]] = None,
    include_layers: bool = True,
    output_path: str = "",
) -> dict[str, Any]:
    """Zero-dependency pure-Python OOXML .docx builder (valid ZIP package)."""
    from qgis.core import QgsProject

    out = _resolve_out_path(output_path, "aery_report.docx")
    if not out.lower().endswith(".docx"):
        out += ".docx"

    secs = list(sections or [])
    if include_layers:
        rows = [["Layer", "Type", "CRS"]]
        for lyr in QgsProject.instance().mapLayers().values():
            rows.append([
                lyr.name(),
                type(lyr).__name__.replace("Qgs", "").replace("Layer", ""),
                lyr.crs().authid() if lyr.crs() and lyr.crs().isValid() else "N/A",
            ])
        if len(rows) > 1:
            secs.append({"heading": "Project Layers Summary", "table": rows})

    body_xml: list[str] = []
    media_files: list[tuple[str, str, str]] = []  # (rid, arc_name, disk_path)

    def _p(text: str, style: str = "") -> str:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{_xml_esc(str(text))}</w:t></w:r></w:p>'

    def _tbl(rows: list[list[Any]]) -> str:
        out_t = ['<w:tbl><w:tblPr><w:tblBorders><w:top w:val="single" w:sz="4"/><w:bottom w:val="single" w:sz="4"/><w:insideH w:val="single" w:sz="4"/></w:tblBorders></w:tblPr>']
        for row in rows:
            out_t.append("<w:tr>")
            for cell in row:
                out_t.append(f"<w:tc>{_p(cell)}</w:tc>")
            out_t.append("</w:tr>")
        out_t.append("</w:tbl>")
        return "".join(out_t)

    body_xml.append(_p(title or "Geospatial Analysis Report", "Title"))
    if subtitle:
        body_xml.append(_p(subtitle, "Subtitle"))

    for sec in secs:
        if sec.get("heading"):
            body_xml.append(_p(sec["heading"], "Heading1"))
        if sec.get("text"):
            for para in str(sec["text"]).split("\n"):
                if para.strip():
                    body_xml.append(_p(para))
        if sec.get("table"):
            body_xml.append(_tbl(sec["table"]))
        img_p = str(sec.get("image_path") or "").strip()
        if img_p and os.path.isfile(img_p):
            ext = os.path.splitext(img_p)[1].lower().lstrip(".") or "png"
            if ext == "jpg":
                ext = "jpeg"
            rid = f"rIdImg{len(media_files) + 1}"
            arc = f"media/image{len(media_files) + 1}.{ext}"
            media_files.append((rid, arc, img_p))
            # 16 cm width = 5760000 EMU; 10 cm height = 3600000 EMU
            cx, cy = 5760000, 3600000
            body_xml.append(
                '<w:p><w:r><w:drawing><wp:inline><wp:extent cx="' + str(cx) + '" cy="' + str(cy) + '"/>'
                '<wp:docPr id="' + str(len(media_files)) + '" name="Figure"/>'
                '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                '<pic:blipFill><a:blip r:embed="' + rid + '"/></pic:blipFill>'
                '</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
            )
            if sec.get("caption"):
                body_xml.append(_p(sec["caption"], "Caption"))

    body_xml.append('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/></w:sectPr>')

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
        f'<w:body>{"".join(body_xml)}</w:body></w:document>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:rPr><w:b/><w:sz w:val="40"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Subtitle"><w:name w:val="Subtitle"/><w:rPr><w:i/><w:sz w:val="24"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="Heading 1"/><w:rPr><w:b/><w:sz w:val="32"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="Caption"/><w:rPr><w:i/><w:sz w:val="18"/></w:rPr></w:style>'
        '</w:styles>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Default Extension="jpeg" ContentType="image/jpeg"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    doc_rels_parts = [
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    ]
    for rid, arc, _ in media_files:
        doc_rels_parts.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="{arc}"/>'
        )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(doc_rels_parts) + "</Relationships>"
    )

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("word/styles.xml", styles_xml)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
        for _rid, arc, disk_p in media_files:
            zf.write(disk_p, f"word/{arc}")

    return {"success": True, "action": "docx_report", "output_path": out, "bytes": os.path.getsize(out), "images": len(media_files)}


def _build_html_report(
    title: str,
    subtitle: str = "",
    sections: Optional[list[dict[str, Any]]] = None,
    kpis: Optional[list[dict[str, str]]] = None,
    output_path: str = "",
    iface=None,
) -> dict[str, Any]:
    """Build a single-file self-contained HTML report with base64 embedded figures."""
    out = _resolve_out_path(output_path, "aery_report.html")
    if not out.lower().endswith((".html", ".htm")):
        out += ".html"

    parts = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        f"<title>{_html.escape(title or 'AeryQGIS Report')}</title>",
        "<style>",
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:960px;margin:2rem auto;padding:0 1.25rem;color:#0f172a;background:#f8fafc;line-height:1.55}",
        "h1{margin:0;color:#0f172a;border-bottom:3px solid #19868f;padding-bottom:.4rem}",
        ".sub{color:#475569;margin:.4rem 0 1.5rem}",
        ".kpis{display:flex;gap:1rem;flex-wrap:wrap;margin:1rem 0 1.5rem}",
        ".kpi{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:.9rem 1.2rem;min-width:140px}",
        ".kpi .v{font-size:1.5rem;font-weight:700;color:#19868f}.kpi .l{font-size:.8rem;color:#64748b;text-transform:uppercase}",
        "section{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:1.25rem 1.5rem;margin-bottom:1.25rem}",
        "table{width:100%;border-collapse:collapse;margin:.75rem 0;font-size:.9rem}",
        "th,td{border-bottom:1px solid #e2e8f0;padding:.45rem .6rem;text-align:left}",
        "th{background:#f1f5f9;font-weight:600}",
        "figure{margin:1rem 0;text-align:center}figure img{max-width:100%;border-radius:8px;border:1px solid #cbd5e1}",
        "figcaption{font-size:.85rem;color:#64748b;margin-top:.35rem}",
        "</style></head><body>",
        f"<h1>{_html.escape(title or 'Geospatial Analysis Report')}</h1>",
    ]
    if subtitle:
        parts.append(f"<p class='sub'>{_html.escape(subtitle)}</p>")
    if kpis:
        parts.append("<div class='kpis'>")
        for k in kpis:
            parts.append(f"<div class='kpi'><div class='v'>{_html.escape(str(k.get('value', '')))}</div><div class='l'>{_html.escape(str(k.get('label', '')))}</div></div>")
        parts.append("</div>")

    embedded_imgs = 0
    for sec in (sections or []):
        parts.append("<section>")
        if sec.get("heading"):
            parts.append(f"<h2>{_html.escape(str(sec['heading']))}</h2>")
        if sec.get("text"):
            parts.append(f"<p>{_html.escape(str(sec['text'])).replace(chr(10), '<br>')}</p>")
        if sec.get("table"):
            parts.append("<table>")
            for ri, row in enumerate(sec["table"]):
                tag = "th" if ri == 0 else "td"
                cells = "".join(f"<{tag}>{_html.escape(str(c))}</{tag}>" for c in row)
                parts.append(f"<tr>{cells}</tr>")
            parts.append("</table>")
        img_ref = str(sec.get("image_path") or "").strip()
        if img_ref:
            b64 = ""
            mime = "image/png"
            if img_ref == "canvas" or img_ref.startswith("layout:"):
                try:
                    from aery_plugin.layout_engine import render_look
                    if img_ref == "canvas":
                        b64 = render_look(iface=iface, target="canvas").get("image_base64", "")
                    else:
                        b64 = render_look(iface=iface, target="layout", layout_name=img_ref.split(":", 1)[1]).get("image_base64", "")
                except Exception:
                    b64 = ""
            elif os.path.isfile(img_ref):
                ext = os.path.splitext(img_ref)[1].lower()
                mime = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
                with open(img_ref, "rb") as fh:
                    b64 = base64.b64encode(fh.read()).decode("ascii")
            if b64:
                embedded_imgs += 1
                cap = f"<figcaption>{_html.escape(str(sec.get('caption') or ''))}</figcaption>" if sec.get("caption") else ""
                parts.append(f"<figure><img src='data:{mime};base64,{b64}' alt='figure'>{cap}</figure>")
        parts.append("</section>")

    parts.append("</body></html>")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))
    return {"success": True, "action": "html_report", "output_path": out, "bytes": os.path.getsize(out), "images": embedded_imgs}


def create_report_artifact(
    action: str,
    output_path: str = "",
    title: str = "",
    subtitle: str = "",
    layer_name: str = "",
    x_field: str = "",
    y_field: str = "",
    chart_type: str = "histogram",
    color_by_renderer: bool = True,
    sections: Optional[list[dict[str, Any]]] = None,
    kpis: Optional[list[dict[str, str]]] = None,
    include_layers: bool = True,
    iface=None,
) -> dict[str, Any]:
    """Dispatch chart, docx_report, or html_report generation."""
    act = str(action or "").strip().lower()
    if act == "chart":
        return _create_chart(
            layer_name=layer_name,
            x_field=x_field,
            output_path=output_path,
            chart_type=chart_type,
            y_field=y_field,
            title=title,
            color_by_renderer=color_by_renderer,
        )
    if act == "docx_report":
        return _build_docx_report(
            title=title,
            subtitle=subtitle,
            sections=sections,
            include_layers=include_layers,
            output_path=output_path,
        )
    if act == "html_report":
        return _build_html_report(
            title=title,
            subtitle=subtitle,
            sections=sections,
            kpis=kpis,
            output_path=output_path,
            iface=iface,
        )
    raise ValueError(f"Unknown create_report_artifact action '{action}'. Use: chart, docx_report, html_report.")
